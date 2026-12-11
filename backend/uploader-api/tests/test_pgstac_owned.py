"""Listing the Items an account owns, against a pgstac that records its SQL."""

import pytest

from app.config import settings
from app.uploads import pgstac

_OWNERS = ["hotosm|me", "hotosm-org|org-1"]


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def fetchall(self):
        return self._rows


class _Pgstac:
    def __init__(self):
        self.rows = []
        self.queries = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, params=None):
        self.queries.append((sql, params))
        return _Cursor(self.rows)


@pytest.fixture
def catalogue(monkeypatch):
    store = _Pgstac()

    async def connect(*args, **kwargs):
        return store

    monkeypatch.setattr(pgstac.psycopg.AsyncConnection, "connect", connect)
    return store


@pytest.mark.asyncio
async def test_the_count_and_the_page_filter_the_same_owners(catalogue):
    catalogue.rows = [(45,)]
    assert await pgstac.count_owned(_OWNERS, "hotosm|me") == 45

    catalogue.rows = [({"id": "a"},), ({"id": "b"},)]
    items = await pgstac.owned_items(_OWNERS, "hotosm|me", limit=20, offset=40)

    assert [item["id"] for item in items] == ["a", "b"]
    (_, count_params), (page_sql, page_params) = catalogue.queries
    for params in (count_params, page_params):
        assert params["owners"] == _OWNERS
        assert params["collection"] == settings.STAC_COLLECTION
        # Imagery nobody owns yet is still its uploader's to see.
        assert params["uploader"] == "hotosm|me"
    assert (page_params["limit"], page_params["offset"]) == (20, 40)
    # Hydrated, or the Items lack what pgstac keeps on the collection.
    assert "pgstac.content_hydrate" in page_sql
    assert "'created' DESC NULLS LAST" in page_sql


@pytest.mark.asyncio
async def test_deleted_imagery_is_neither_counted_nor_listed(catalogue):
    catalogue.rows = [(0,)]
    await pgstac.count_owned(_OWNERS, "hotosm|me")
    catalogue.rows = []
    await pgstac.owned_items(_OWNERS, "hotosm|me", limit=20, offset=0)

    for sql, _ in catalogue.queries:
        assert "NOT (content->'properties' ? 'expires')" in sql
