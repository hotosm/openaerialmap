"""Write STAC items through pgstac database functions.

The STAC transactions extension stays disabled, and workflow pods never receive
database credentials.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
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
    -- Deleted imagery is left out: its owners can no longer act on it (ADR 0012).
    AND NOT (content->'properties' ? 'expires')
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

    `expect` names property values the Item must still have; `ItemChanged`
    otherwise, so a stale decision is not written.
    """
    return await _patch_item(
        item_id,
        lambda item: item.setdefault("properties", {}).update(changes),
        expect=expect,
    )


TIMESTAMPS_EXTENSION = "https://stac-extensions.github.io/timestamps/v1.1.0/schema.json"


def expires_value(expires: datetime) -> str:
    """Return `expires` as it is stored: UTC to the second, with a `Z`."""
    when = expires.astimezone(UTC).replace(microsecond=0)
    return when.isoformat().replace("+00:00", "Z")


async def set_expires(
    item_id: str, expires: datetime, *, expect: dict[str, Any]
) -> dict[str, Any] | None:
    """Mark a stored Item as deleted until `expires`.

    Returns the Item, or None if it is not stored; `ItemChanged` as for
    `patch_properties`.
    """

    def change(item: dict[str, Any]) -> None:
        props = item.setdefault("properties", {})
        props["expires"] = expires_value(expires)
        extensions = item.setdefault("stac_extensions", [])
        if TIMESTAMPS_EXTENSION not in extensions:
            extensions.append(TIMESTAMPS_EXTENSION)

    return await _patch_item(item_id, change, expect=expect)


async def clear_expires(
    item_id: str, *, expect: dict[str, Any]
) -> dict[str, Any] | None:
    """Undo `set_expires`, so the stored Item is no longer deleted.

    Returns the Item, or None if it is not stored; `ItemChanged` as for
    `patch_properties`.
    """

    def change(item: dict[str, Any]) -> None:
        item.get("properties", {}).pop("expires", None)

        item["stac_extensions"] = [
            e for e in item.get("stac_extensions", []) if e != TIMESTAMPS_EXTENSION
        ]

    return await _patch_item(item_id, change, expect=expect)


async def _patch_item(
    item_id: str,
    change: Callable[[dict[str, Any]], None],
    *,
    expect: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Change a stored Item in place and write it back.

    The read and write share a serializable transaction, like tilepack's, so an
    asset added meanwhile is not lost.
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
                    props = item.get("properties", {})
                    for key, value in (expect or {}).items():
                        if props.get(key) != value:
                            raise ItemChanged(key)
                    change(item)
                    await conn.execute(
                        "SELECT pgstac.update_item(%(item)s::jsonb);",
                        {"item": Jsonb(item)},
                    )
                    return item
            except psycopg.errors.SerializationFailure:
                if attempt == _MAX_ATTEMPTS:
                    raise
                attempt += 1


async def delete_item(item_id: str, *, expired_by: datetime | None = None) -> bool:
    """Delete a stored Item of the configured collection; False if it was not there.

    Not stored is not an error: a purge that died after this step runs again.
    With `expired_by`, the Item must still carry an `expires` at or before it;
    `ItemChanged` otherwise, so imagery an admin restored meanwhile is kept.
    """
    async with await psycopg.AsyncConnection.connect(settings.PGSTAC_DB_URL) as conn:
        try:
            async with conn.transaction():
                row = await _lock_expires(conn, item_id)
                if row is None:
                    # `update_item` deletes and inserts: a lock that waited on
                    # one skips the old row and its snapshot misses the new one.
                    row = await _lock_expires(conn, item_id)
                if row is None:
                    return False
                if expired_by is not None and not _expired(row[0], expired_by):
                    raise ItemChanged("expires")
                await conn.execute(
                    "SELECT pgstac.delete_item(%(id)s, %(collection)s);",
                    {"id": item_id, "collection": settings.STAC_COLLECTION},
                )
        except psycopg.errors.NoDataFound:
            # pgstac deletes `INTO STRICT`, so a missing Item raises.
            return False
    return True


async def _lock_expires(conn: psycopg.AsyncConnection, item_id: str) -> tuple | None:
    """Lock a stored Item's row and return its `expires`, or None if not stored."""
    cur = await conn.execute(
        """
        SELECT content->'properties'->>'expires' FROM pgstac.items
        WHERE id = %(id)s AND collection = %(collection)s
        FOR UPDATE;
        """,
        {"id": item_id, "collection": settings.STAC_COLLECTION},
    )
    return await cur.fetchone()


def _expired(value: str | None, by: datetime) -> bool:
    """Return whether a stored `expires` is a readable time at or before `by`."""
    try:
        expires = datetime.fromisoformat(value or "")
    except ValueError:
        return False
    return expires.tzinfo is not None and expires <= by


async def items_with_expires() -> list[tuple[str, str]]:
    """Return `(id, expires)` for every stored Item of the collection marked deleted.

    The value is returned as stored: a provider could write anything there, and
    one bad date should not stop the purge of the others.
    """
    async with await psycopg.AsyncConnection.connect(settings.PGSTAC_DB_URL) as conn:
        cur = await conn.execute(
            """
            SELECT id, content->'properties'->>'expires' FROM pgstac.items
            WHERE collection = %(collection)s
              AND content->'properties' ? 'expires';
            """,
            {"collection": settings.STAC_COLLECTION},
        )
        return await cur.fetchall()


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
                      -- Deleted imagery is going, so uploading it again is fine.
                      AND NOT (content->'properties' ? 'expires')
                    LIMIT 1;
                    """,
                    {"collection": settings.STAC_COLLECTION, "checksum": checksum},
                )
                row = await cur.fetchone()
                return row[0] if row else None
    except Exception as exc:  # noqa: BLE001
        log.warning("pgstac checksum lookup failed (treating as no match): %s", exc)
        return None
