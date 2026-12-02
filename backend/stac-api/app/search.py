"""JSON parameter validation for pgstac GET searches."""

from urllib.parse import unquote_plus

import orjson
from fastapi import Request
from stac_fastapi.pgstac.core import CoreCrudClient
from stac_fastapi.types.errors import InvalidQueryParameter
from stac_fastapi.types.stac import Collections, ItemCollection


def _check_json(name: str, value: str) -> None:
    try:
        orjson.loads(value)
    except orjson.JSONDecodeError as exc:
        raise InvalidQueryParameter(f"{name} must contain valid JSON: {exc}") from exc


def _validate_json_params(params: dict) -> None:
    # pgstac URL-decodes query and intersects, but reads JSON filters as supplied.
    for name in ("query", "intersects"):
        if value := params.get(name):
            _check_json(name, unquote_plus(value))
    if params.get("filter_expr") and params.get("filter_lang") in (
        "cql2-json",
        "cql-json",
    ):
        _check_json("filter", params["filter_expr"])


class SearchClient(CoreCrudClient):
    """Classify decode errors only while reading client-supplied JSON."""

    async def get_search(self, request: Request, **kwargs) -> ItemCollection:
        _validate_json_params(kwargs)
        return await super().get_search(request=request, **kwargs)

    async def all_collections(self, request: Request, **kwargs) -> Collections:
        _validate_json_params(kwargs)
        return await super().all_collections(request=request, **kwargs)

    async def item_collection(
        self, collection_id: str, request: Request, **kwargs
    ) -> ItemCollection:
        try:
            _validate_json_params(kwargs)
        except InvalidQueryParameter:
            # pgstac checks collection existence before parsing an items request.
            await self.get_collection(collection_id, request=request)
            raise
        return await super().item_collection(collection_id, request=request, **kwargs)
