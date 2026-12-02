from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import orjson
import pytest
from app.main import app
from fastapi.testclient import TestClient


@pytest.mark.parametrize(
    ("endpoint", "params"),
    [
        ("/collections", {"query": "maxar"}),
        ("/search", {"query": "maxar"}),
        ("/search", {"filter": "{not json", "filter-lang": "cql2-json"}),
        ("/collections", {"filter": "{not json", "filter-lang": "cql2-json"}),
        ("/search", {"intersects": "{not json"}),
    ],
)
def test_malformed_params_return_400(endpoint: str, params: dict[str, str]) -> None:
    response = TestClient(app, raise_server_exceptions=False).get(
        endpoint, params=params
    )
    assert response.status_code == 400, response.text


@pytest.fixture
def connection(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    connection = AsyncMock()

    @asynccontextmanager
    async def get_connection(request, mode):
        yield connection

    monkeypatch.setattr(app.state, "get_connection", get_connection, raising=False)
    return connection


@pytest.mark.parametrize(
    "params", [{"query": "maxar"}, {"filter": "{", "filter-lang": "cql-json"}]
)
@pytest.mark.parametrize("exists", [True, False])
def test_collection_items_malformed_json(
    connection: AsyncMock, params: dict[str, str], exists: bool
) -> None:
    connection.fetchval.return_value = {"id": "demo", "links": []} if exists else None
    response = TestClient(app, raise_server_exceptions=False).get(
        "/collections/demo/items", params=params
    )
    connection.fetchval.assert_awaited_once()
    assert response.status_code == (400 if exists else 404), response.text


def test_database_decode_error_remains_500(connection: AsyncMock) -> None:
    connection.fetchval.side_effect = orjson.JSONDecodeError(
        "invalid stored JSON", "x", 0
    )
    response = TestClient(app, raise_server_exceptions=False).get(
        "/collections", params={"query": '{"id":{"eq":"demo"}}'}
    )
    connection.fetchval.assert_awaited_once()
    assert response.status_code == 500, response.text
