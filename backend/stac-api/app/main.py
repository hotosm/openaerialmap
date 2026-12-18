"""FastAPI application using PGStac.

Enables the extensions specified as a comma-delimited list in
the ENABLED_EXTENSIONS environment variable (e.g. `transactions,sort,query`).
If the variable is not set, enables all extensions.

NOTE the API docs can be found here: https://api.imagery.hotosm.org/stac/api.html
"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

import orjson
from app.settings import Settings
from asyncpg import Connection
from asyncpg.exceptions import InvalidParameterValueError
from brotli_asgi import BrotliMiddleware
from fastapi import FastAPI, Request
from fastapi.responses import ORJSONResponse
from lark.exceptions import LarkError
from stac_fastapi.api.app import StacApi
from stac_fastapi.api.errors import DEFAULT_STATUS_CODES
from stac_fastapi.api.middleware import CORSMiddleware, ProxyHeaderMiddleware
from stac_fastapi.api.models import (
    EmptyRequest,
    ItemCollectionUri,
    create_get_request_model,
    create_post_request_model,
    create_request_model,
)
from stac_fastapi.extensions.core import (
    CollectionSearchExtension,
    CollectionSearchFilterExtension,
    FieldsExtension,
    FreeTextExtension,
    ItemCollectionFilterExtension,
    OffsetPaginationExtension,
    SearchFilterExtension,
    SortExtension,
    TokenPaginationExtension,
    TransactionExtension,
)
from stac_fastapi.extensions.core.fields import FieldsConformanceClasses
from stac_fastapi.extensions.core.free_text import FreeTextConformanceClasses
from stac_fastapi.extensions.core.query import QueryConformanceClasses
from stac_fastapi.extensions.core.sort import SortConformanceClasses
from stac_fastapi.extensions.third_party import BulkTransactionExtension
from stac_fastapi.pgstac.core import CoreCrudClient
from stac_fastapi.pgstac.db import close_db_connection, connect_to_db, get_connection
from stac_fastapi.pgstac.extensions import QueryExtension
from stac_fastapi.pgstac.extensions.filter import FiltersClient
from stac_fastapi.pgstac.transactions import BulkTransactionsClient, TransactionsClient
from stac_fastapi.pgstac.types.search import PgstacSearch
from starlette.middleware import Middleware

settings = Settings()

# search extensions
search_extensions_map = {
    "query": QueryExtension(),
    "sort": SortExtension(),
    "fields": FieldsExtension(),
    "filter": SearchFilterExtension(client=FiltersClient()),
    "pagination": TokenPaginationExtension(),
}

# collection_search extensions
cs_extensions_map = {
    "query": QueryExtension(conformance_classes=[QueryConformanceClasses.COLLECTIONS]),
    "sort": SortExtension(conformance_classes=[SortConformanceClasses.COLLECTIONS]),
    "fields": FieldsExtension(
        conformance_classes=[FieldsConformanceClasses.COLLECTIONS]
    ),
    "filter": CollectionSearchFilterExtension(client=FiltersClient()),
    "free_text": FreeTextExtension(
        conformance_classes=[FreeTextConformanceClasses.COLLECTIONS],
    ),
    "pagination": OffsetPaginationExtension(),
}

# item_collection extensions
itm_col_extensions_map = {
    "query": QueryExtension(
        conformance_classes=[QueryConformanceClasses.ITEMS],
    ),
    "sort": SortExtension(
        conformance_classes=[SortConformanceClasses.ITEMS],
    ),
    "fields": FieldsExtension(conformance_classes=[FieldsConformanceClasses.ITEMS]),
    "filter": ItemCollectionFilterExtension(client=FiltersClient()),
    "pagination": TokenPaginationExtension(),
}

enabled_extensions = {
    *search_extensions_map.keys(),
    *cs_extensions_map.keys(),
    *itm_col_extensions_map.keys(),
    "collection_search",
}

application_extensions = []

# NOTE
# Transactions API extension source:
# https://github.com/stac-utils/stac-fastapi/blob/
# 3b342d28a1aa71cd077a90cb009d9ed0d25f93ac/stac_fastapi/extensions/stac_fastapi/extensions
# /core/transaction/transaction.py#L159
#
# Transactions API endpoint source:
# https://github.com/stac-utils/stac-fastapi/blob/
# 3b342d28a1aa71cd077a90cb009d9ed0d25f93ac/stac_fastapi/extensions/stac_fastapi/extensions
# /core/transaction/client.py#L16
#
# Here we have the option to enable the transactions API, but decided against it,
# as this would mean we need to integrate with our unified HOT auth and complicate
# things. It's disabled in the helm values in k8s-infra, as an env var on the
# deployment. The transactions API simply wraps pgstac database functions anyway:
#
# 1. The stac-fastapi-pgstac wrapper
# https://github.com/stac-utils/stac-fastapi-pgstac/blob/
# 6824d49cf49d0864a37af86c4a998011a6e465f0/stac_fastapi/pgstac/transactions.py#L147
#
# 2. The stac-utils pgstac wrapper (calls pgstac funcs)
# https://github.com/stac-utils/pgstac/blob/3ddcfceadafb62c4b591ba39f296d3893806e88f
# /src/pgstac/sql/003a_items.sql#L301
#
# 3. The STAC entry input validation:
# https://github.com/stac-utils/stac-pydantic/blob/
# d5087b1650cf07ee596e82c9bec183bdf9440941/stac_pydantic/extensions.py#L26
# (this enables the ID is valid + the extensions all have the required metadata)
#
# Instead, to save the hassle of adding auth and exposing these endpoints,
# we simply use the pgstac db functions directly (same as tilepack-api).
#
# When doing this, we need to be very careful to validate the STAC data ourselves:
# - Implement the same ID check: https://github.com/stac-utils/stac-fastapi-pgstac/blob/
#   6824d49cf49d0864a37af86c4a998011a6e465f0/stac_fastapi/pgstac/transactions.py#L38
# - Import `from stac_pydantic.extensions import validate_extensions` and run the
#   new STAC entry JSON through it for validation.

if os.environ.get("ENABLE_TRANSACTIONS_EXTENSIONS", "").lower() in ["yes", "true", "1"]:
    application_extensions.append(
        TransactionExtension(
            client=TransactionsClient(),
            settings=settings,
            response_class=ORJSONResponse,
        ),
    )

    application_extensions.append(
        BulkTransactionExtension(client=BulkTransactionsClient()),
    )

# /search models
search_extensions = [
    extension
    for key, extension in search_extensions_map.items()
    if key in enabled_extensions
]
post_request_model = create_post_request_model(
    search_extensions, base_model=PgstacSearch
)
get_request_model = create_get_request_model(search_extensions)
application_extensions.extend(search_extensions)

# /collections/{collectionId}/items model
items_get_request_model = ItemCollectionUri
itm_col_extensions = [
    extension
    for key, extension in itm_col_extensions_map.items()
    if key in enabled_extensions
]
if itm_col_extensions:
    items_get_request_model = create_request_model(
        model_name="ItemCollectionUri",
        base_model=ItemCollectionUri,
        extensions=itm_col_extensions,
        request_type="GET",
    )
    application_extensions.extend(itm_col_extensions)

# /collections model
collections_get_request_model = EmptyRequest
if "collection_search" in enabled_extensions:
    cs_extensions = [
        extension
        for key, extension in cs_extensions_map.items()
        if key in enabled_extensions
    ]
    collection_search_extension = CollectionSearchExtension.from_extensions(
        cs_extensions
    )
    collections_get_request_model = collection_search_extension.GET
    application_extensions.append(collection_search_extension)


@asynccontextmanager
async def get_stac_connection(
    request: Request, readwrite: Literal["r", "w"] = "r"
) -> AsyncIterator[Connection]:
    """Keep database result decoding failures separate from request JSON errors."""
    async with get_connection(request, readwrite) as conn:
        try:
            yield conn
        except orjson.JSONDecodeError as exc:
            raise RuntimeError("Could not decode JSON returned by pgstac") from exc


@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI Lifespan."""
    await connect_to_db(app, get_conn=get_stac_connection)
    yield
    await close_db_connection(app)


api = StacApi(
    app=FastAPI(
        openapi_url=settings.openapi_url,
        docs_url=settings.docs_url,
        redoc_url=None,
        root_path=settings.root_path,
        title=settings.stac_fastapi_title,
        version=settings.stac_fastapi_version,
        description=settings.stac_fastapi_description,
        lifespan=lifespan,
    ),
    settings=settings,
    extensions=application_extensions,
    client=CoreCrudClient(pgstac_search_model=post_request_model),
    # Malformed GET `query`/`filter` values are client errors, not 500s.
    exceptions={
        **DEFAULT_STATUS_CODES,
        orjson.JSONDecodeError: 400,
        LarkError: 400,
        InvalidParameterValueError: 400,
    },
    response_class=ORJSONResponse,
    items_get_request_model=items_get_request_model,
    search_get_request_model=get_request_model,
    search_post_request_model=post_request_model,
    collections_get_request_model=collections_get_request_model,
    middlewares=[
        Middleware(BrotliMiddleware),
        Middleware(ProxyHeaderMiddleware),
        Middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=settings.cors_methods,
        ),
    ],
)
app = api.app


def run():
    """Run app from command line using uvicorn if available."""
    try:
        import uvicorn

        uvicorn.run(
            "app.main:app",
            host=settings.app_host,
            port=settings.app_port,
            log_level="info",
            reload=settings.reload,
            root_path=os.getenv("UVICORN_ROOT_PATH", ""),
        )
    except ImportError as e:
        raise RuntimeError("Uvicorn must be installed in order to use command") from e


if __name__ == "__main__":
    run()
