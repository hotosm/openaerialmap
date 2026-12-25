"""Write STAC items through pgstac database functions.

The STAC transactions extension stays disabled, and workflow pods never receive
database credentials.
"""

import logging
from typing import Any

import psycopg
from litestar import status_codes as status
from litestar.exceptions import HTTPException
from psycopg.types.json import Jsonb
from stac_pydantic import Item
from stac_pydantic.extensions import validate_extensions

from app.config import settings

log = logging.getLogger(__name__)


def validate_item(
    item: dict[str, Any], expected_id: str, collection: str
) -> dict[str, Any]:
    """Validate and normalize a STAC item before writing it.

    The item ID must match the authorized upload, and the server controls its
    collection. Extension validation may be relaxed for remote schema failures.
    """
    item_id = item.get("id")
    if not isinstance(item_id, str) or not item_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="item.id is missing"
        )
    if item_id != expected_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="item.id does not match the authorised upload",
        )

    # pgstac requires an explicit datetime; STAC 1.1 items that carry only
    # start/end_datetime must send datetime: null.
    props = item.setdefault("properties", {})
    if "datetime" not in props and (
        "start_datetime" in props or "end_datetime" in props
    ):
        props["datetime"] = None

    # Use the collection from server configuration.
    item["collection"] = collection
    # Items with a collection also need collection and parent links.
    collection_href = f"{settings.STAC_URL.rstrip('/')}/collections/{collection}"
    links = item.setdefault("links", [])
    have = {link.get("rel") for link in links if isinstance(link, dict)}
    for rel in ("collection", "parent"):
        if rel not in have:
            links.append(
                {"rel": rel, "href": collection_href, "type": "application/json"}
            )

    try:
        Item.model_validate(item)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"invalid STAC item: {exc}",
        ) from exc

    # Only in strict mode: validation fetches each extension's schema over HTTP.
    if item.get("stac_extensions") and settings.STAC_STRICT_EXTENSIONS:
        try:
            validate_extensions(item, reraise_exception=True)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"STAC extension validation failed: {exc}",
            ) from exc

    return item


async def upsert_item(item: dict[str, Any]) -> None:
    """Insert or update a STAC item.

    Idempotency makes workflow retries safe. The collection must already exist.
    """
    async with await psycopg.AsyncConnection.connect(settings.PGSTAC_DB_URL) as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT pgstac.upsert_item(%s::jsonb);", (Jsonb(item),))


class ItemChanged(Exception):
    """The Item no longer matches what the caller saw, so the change was not made."""


# Same retry budget as the tilepack API, the other writer of stored Items.
_MAX_ATTEMPTS = 3


async def get_item(item_id: str) -> dict[str, Any] | None:
    """Return a stored Item of the configured collection, or None."""
    async with await psycopg.AsyncConnection.connect(settings.PGSTAC_DB_URL) as conn:
        return await _get_item(conn, item_id)


async def _get_item(conn: psycopg.AsyncConnection, item_id: str) -> dict | None:
    cur = await conn.execute(
        "SELECT pgstac.get_item(%(id)s, %(collection)s);",
        {"id": item_id, "collection": settings.STAC_COLLECTION},
    )
    row = await cur.fetchone()
    return row[0] if row else None


# Imagery is listed for its owners, and imagery nobody owns for whoever uploaded
# it: only HOT accounts get an owner, and older Items carry only the uploader.
_OWNED = """
    collection = %(collection)s
    AND (
        content->'properties'->>'oam:owner_id' = ANY(%(owners)s)
        OR (
            content->'properties'->>'oam:owner_id' IS NULL
            AND content->'properties'->>'oam:uploader_id' = %(uploader)s
        )
    )
"""


async def count_owned(owner_ids: list[str], uploader_id: str) -> int:
    """Count the Items `owner_ids` own, and the unowned ones `uploader_id` sent."""
    async with await psycopg.AsyncConnection.connect(settings.PGSTAC_DB_URL) as conn:
        cur = await conn.execute(
            f"SELECT count(*) FROM pgstac.items WHERE {_OWNED};",
            {
                "collection": settings.STAC_COLLECTION,
                "owners": owner_ids,
                "uploader": uploader_id,
            },
        )
        row = await cur.fetchone()
        return row[0]


async def owned_items(
    owner_ids: list[str], uploader_id: str, *, limit: int, offset: int
) -> list[dict[str, Any]]:
    """Return a page of the Items `count_owned` counts, newest published first.

    An offset, not pgstac's search tokens: the Manage page links to page numbers.
    """
    async with await psycopg.AsyncConnection.connect(settings.PGSTAC_DB_URL) as conn:
        cur = await conn.execute(
            f"""
            SELECT pgstac.content_hydrate(i) FROM pgstac.items i WHERE {_OWNED}
            ORDER BY content->'properties'->>'created' DESC NULLS LAST,
                     datetime DESC, id
            LIMIT %(limit)s OFFSET %(offset)s;
            """,
            {
                "collection": settings.STAC_COLLECTION,
                "owners": owner_ids,
                "uploader": uploader_id,
                "limit": limit,
                "offset": offset,
            },
        )
        return [row[0] for row in await cur.fetchall()]


async def patch_properties(
    item_id: str, changes: dict[str, Any], *, expect: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Set properties on a stored Item and return it, or None if it is not stored.

    The read and write share a serializable transaction, like tilepack's, so an
    asset added meanwhile is not lost. `expect` names property values the Item
    must still have; `ItemChanged` otherwise, so a stale decision is not written.
    """
    async with await psycopg.AsyncConnection.connect(settings.PGSTAC_DB_URL) as conn:
        attempt = 1
        while True:
            try:
                async with conn.transaction():
                    await conn.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE;")
                    item = await _get_item(conn, item_id)
                    if item is None:
                        return None
                    props = item.setdefault("properties", {})
                    for key, value in (expect or {}).items():
                        if props.get(key) != value:
                            raise ItemChanged(key)
                    props.update(changes)
                    await conn.execute(
                        "SELECT pgstac.update_item(%(item)s::jsonb);",
                        {"item": Jsonb(item)},
                    )
                    return item
            except psycopg.errors.SerializationFailure:
                if attempt == _MAX_ATTEMPTS:
                    raise
                attempt += 1


async def find_item_by_checksum(checksum: str) -> str | None:
    """Return an item whose archived original has identical bytes, if any.

    Advisory only, so an unreachable catalogue degrades to "no match" rather
    than breaking an upload that is otherwise fine. Compares the `original`
    asset, not the COG, whose bytes depend on the converter version.
    """
    if not checksum:
        return None
    try:
        async with await psycopg.AsyncConnection.connect(
            settings.PGSTAC_DB_URL
        ) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT id FROM pgstac.items
                    WHERE collection = %(collection)s
                      AND content->'assets'->'original'->>'file:checksum'
                          = %(checksum)s
                    LIMIT 1;
                    """,
                    {"collection": settings.STAC_COLLECTION, "checksum": checksum},
                )
                row = await cur.fetchone()
                return row[0] if row else None
    except Exception as exc:  # noqa: BLE001
        log.warning("pgstac checksum lookup failed (treating as no match): %s", exc)
        return None
