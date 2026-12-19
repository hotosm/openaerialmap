"""Writes to stored Items, against a pgstac that speaks just enough SQL."""

import copy
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone

import psycopg
import pytest

from app.uploads import pgstac

_OWNER = "oam:owner_id"


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def fetchall(self):
        return self._rows


class _Pgstac:
    """Items in a dict, a transaction that undoes itself on error, and conflicts."""

    def __init__(self, *items):
        self.items = {item["id"]: item for item in items}
        # Writes that fail as a concurrent transaction would make them fail.
        self.conflicts = 0
        self.writes = 0
        # Rows a lock skips once, as when it waited on an `update_item`.
        self.rewritten = set()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    @asynccontextmanager
    async def transaction(self):
        before = copy.deepcopy(self.items)
        try:
            yield
        except BaseException:
            self.items = before
            raise

    async def execute(self, sql, params=None):
        if "pgstac.get_item" in sql:
            return _Cursor([(copy.deepcopy(self.items.get(params["id"])),)])
        if "pgstac.update_item" in sql:
            if self.conflicts:
                self.conflicts -= 1
                raise psycopg.errors.SerializationFailure
            item = params["item"].obj
            self.items[item["id"]] = copy.deepcopy(item)
            self.writes += 1
        if "FOR UPDATE" in sql:
            item = self.items.get(params["id"])
            if item is None or params["id"] in self.rewritten:
                self.rewritten.discard(params["id"])
                return _Cursor([])
            return _Cursor([(item["properties"].get("expires"),)])
        if "pgstac.delete_item" in sql:
            del self.items[params["id"]]
        return _Cursor([])


@pytest.fixture
def catalogue(monkeypatch):
    """One stored Item with tilepack assets, owned by a user."""
    store = _Pgstac(
        {
            "id": "item-1",
            "properties": {_OWNER: "hotosm|me", "title": "Ward 5"},
            "assets": {"visual": {"href": "v.tif"}, "pmtiles": {"href": "t.pmtiles"}},
        }
    )

    async def connect(*args, **kwargs):
        return store

    monkeypatch.setattr(pgstac.psycopg.AsyncConnection, "connect", connect)
    return store


@pytest.mark.asyncio
async def test_a_patch_keeps_everything_it_does_not_change(catalogue):
    item = await pgstac.patch_properties(
        "item-1", {_OWNER: "hotosm-org|org-1"}, expect={_OWNER: "hotosm|me"}
    )

    stored = catalogue.items["item-1"]
    assert item == stored
    assert stored["properties"] == {_OWNER: "hotosm-org|org-1", "title": "Ward 5"}
    # A rebuild would drop these (ADR 0011).
    assert set(stored["assets"]) == {"visual", "pmtiles"}


@pytest.mark.asyncio
async def test_a_patch_on_an_item_that_changed_writes_nothing(catalogue):
    with pytest.raises(pgstac.ItemChanged):
        await pgstac.patch_properties(
            "item-1", {_OWNER: "hotosm|me"}, expect={_OWNER: "hotosm-org|org-1"}
        )

    assert catalogue.writes == 0
    assert catalogue.items["item-1"]["properties"][_OWNER] == "hotosm|me"


@pytest.mark.asyncio
async def test_a_patch_on_a_missing_item_is_none(catalogue):
    assert await pgstac.patch_properties("nope", {_OWNER: "hotosm|me"}) is None
    assert catalogue.writes == 0


@pytest.mark.asyncio
async def test_a_patch_retries_a_write_another_transaction_got_in_first(catalogue):
    catalogue.conflicts = pgstac._MAX_ATTEMPTS - 1

    await pgstac.patch_properties("item-1", {_OWNER: "hotosm-org|org-1"})

    assert catalogue.writes == 1
    assert catalogue.items["item-1"]["properties"][_OWNER] == "hotosm-org|org-1"


@pytest.mark.asyncio
async def test_a_patch_gives_up_after_its_retries(catalogue):
    catalogue.conflicts = pgstac._MAX_ATTEMPTS

    with pytest.raises(psycopg.errors.SerializationFailure):
        await pgstac.patch_properties("item-1", {_OWNER: "hotosm-org|org-1"})

    assert catalogue.items["item-1"]["properties"][_OWNER] == "hotosm|me"


_NOW = datetime(2026, 12, 23, 10, tzinfo=UTC)


@pytest.mark.parametrize(
    ("value", "expired"),
    [
        ("2026-12-23T10:00:00Z", True),
        ("2026-12-23T09:59:59Z", True),
        ("2026-12-23T10:00:01Z", False),
        # 08:00 at UTC-3 is 11:00 UTC.
        ("2026-12-23T08:00:00-03:00", False),
        ("2026-12-23T12:00:00+03:00", True),
        # No timezone: not a time anyone can be sure of.
        ("2026-12-01T00:00:00", False),
        ("next tuesday", False),
        ("", False),
        (None, False),
    ],
)
def test_what_counts_as_expired(value, expired):
    assert pgstac._expired(value, _NOW) is expired


def _deleted(catalogue, expires):
    catalogue.items["item-1"]["properties"]["expires"] = expires


@pytest.mark.asyncio
async def test_an_expired_item_is_deleted(catalogue):
    _deleted(catalogue, "2026-12-01T00:00:00Z")

    assert await pgstac.delete_item("item-1", expired_by=_NOW) is True
    assert "item-1" not in catalogue.items


@pytest.mark.asyncio
async def test_an_item_undeleted_before_its_purge_is_kept(catalogue):
    with pytest.raises(pgstac.ItemChanged):
        await pgstac.delete_item("item-1", expired_by=_NOW)

    assert "item-1" in catalogue.items


@pytest.mark.asyncio
async def test_an_item_still_in_its_grace_period_is_kept(catalogue):
    _deleted(catalogue, (_NOW + timedelta(days=1)).isoformat())

    with pytest.raises(pgstac.ItemChanged):
        await pgstac.delete_item("item-1", expired_by=_NOW)

    assert "item-1" in catalogue.items


@pytest.mark.asyncio
async def test_an_admin_purge_deletes_without_the_expiry_check(catalogue):
    assert await pgstac.delete_item("item-1") is True
    assert "item-1" not in catalogue.items


@pytest.mark.asyncio
async def test_a_missing_item_is_not_an_error(catalogue):
    assert await pgstac.delete_item("nope", expired_by=_NOW) is False


@pytest.mark.asyncio
async def test_an_item_rewritten_while_waiting_for_the_lock_is_still_found(catalogue):
    """Taking it for gone would delete its files and leave it in the catalogue."""
    _deleted(catalogue, "2026-12-01T00:00:00Z")
    catalogue.rewritten.add("item-1")

    assert await pgstac.delete_item("item-1", expired_by=_NOW) is True
    assert "item-1" not in catalogue.items


def test_expires_is_stored_in_utc_to_the_second():
    when = datetime(2026, 12, 23, 7, 0, 0, 123456, tzinfo=timezone(timedelta(hours=-3)))

    assert pgstac.expires_value(when) == "2026-12-23T10:00:00Z"
