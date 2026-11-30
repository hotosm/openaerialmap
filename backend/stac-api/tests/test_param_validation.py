import pytest
from app.main import app
from fastapi.testclient import TestClient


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
