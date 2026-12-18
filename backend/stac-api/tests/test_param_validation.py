from unittest.mock import AsyncMock, MagicMock

import orjson
import pytest
from app.main import app
from asyncpg import Pool
from fastapi.testclient import TestClient
from stac_fastapi.pgstac import db
from starlette.datastructures import State


@pytest.mark.parametrize(
    ("endpoint", "params"),
    [
        ("/collections", {"query": "maxar"}),
        ("/search", {"query": "maxar"}),
        ("/search", {"filter": "{not json", "filter-lang": "cql2-json"}),
    ],
)
def test_malformed_params_return_400(endpoint: str, params: dict[str, str]) -> None:
    response = TestClient(app, raise_server_exceptions=False).get(
        endpoint, params=params
    )
    assert response.status_code == 400, response.text


def test_collection_database_decode_error_returns_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = MagicMock(spec=Pool)
    fetchval = pool.acquire.return_value.__aenter__.return_value.fetchval
    fetchval.side_effect = orjson.JSONDecodeError("invalid database result", "x", 0)

    # Run the real lifespan and connection getter with an isolated pool.
    monkeypatch.setattr(app, "state", State(app.state._state.copy()))
    monkeypatch.setattr(db, "PostgresSettings", MagicMock())
    monkeypatch.setattr(db.DB, "create_pool", AsyncMock(return_value=pool))
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/collections", params={"query": '{"id":{"eq":"demo"}}'})

    fetchval.assert_awaited_once()
    assert response.status_code == 500, response.text
