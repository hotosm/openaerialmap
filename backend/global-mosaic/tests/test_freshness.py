"""Stats and maps are rebuilt only when their inputs changed, or on a new day."""

import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import gen_coverage_vector as gen
import psycopg
import pytest
from minio.error import S3Error

DSN = os.environ.get("PGSTAC_TEST_DSN")
COLLECTION = "fingerprint-test"


def _collection(description: str = "x") -> dict:
    return {
        "type": "Collection",
        "stac_version": "1.0.0",
        "id": COLLECTION,
        "description": description,
        "license": "CC-BY-4.0",
        "extent": {
            "spatial": {"bbox": [[-180, -90, 180, 90]]},
            "temporal": {"interval": [[None, None]]},
        },
        "links": [],
    }


def _item(iid: str, title: str = "t") -> dict:
    ring = [[0, 0], [0.01, 0], [0.01, 0.01], [0, 0.01], [0, 0]]
    return {
        "type": "Feature",
        "stac_version": "1.0.0",
        "id": iid,
        "collection": COLLECTION,
        "geometry": {"type": "Polygon", "coordinates": [ring]},
        "bbox": [0, 0, 0.01, 0.01],
        "properties": {"datetime": "2024-01-01T00:00:00Z", "title": title},
        "links": [],
        "assets": {},
    }


@pytest.fixture
def conn():
    if not DSN:
        pytest.skip("PGSTAC_TEST_DSN not set")
    with psycopg.connect(DSN) as conn, conn.transaction(force_rollback=True):
        conn.execute(
            "SELECT pgstac.create_collection(%s::jsonb)", [json.dumps(_collection())]
        )
        yield conn


def _fingerprint(conn) -> str:
    return gen.inputs_fingerprint(conn, [COLLECTION])


def _load(conn, *items):
    conn.execute("SELECT pgstac.upsert_items(%s::jsonb)", [json.dumps(items)])


def test_fingerprint_changes_with_the_catalog(conn):
    seen = [_fingerprint(conn)]  # empty collection
    _load(conn, _item("a"))
    seen.append(_fingerprint(conn))
    assert _fingerprint(conn) == seen[-1]  # stable

    _load(conn, _item("b"))  # upload
    seen.append(_fingerprint(conn))
    _load(conn, _item("b", title="renamed"))  # edit
    seen.append(_fingerprint(conn))
    conn.execute("DELETE FROM pgstac.items WHERE id = 'a'")  # delete
    seen.append(_fingerprint(conn))
    conn.execute(  # collection edit
        "SELECT pgstac.update_collection(%s::jsonb)",
        [json.dumps(_collection(description="y"))],
    )
    seen.append(_fingerprint(conn))
    assert all(isinstance(fp, str) for fp in seen)
    assert len(set(seen)) == 6


def test_fingerprint_changes_with_the_tiling(conn, monkeypatch):
    before = _fingerprint(conn)
    monkeypatch.setattr(gen, "ZOOM_MAX", gen.ZOOM_MAX + 1)
    assert _fingerprint(conn) != before


def _published(
    monkeypatch, fingerprint="fp", age=timedelta(0), error=None, no_s3=False
):
    client = MagicMock()
    if error:
        client.stat_object.side_effect = error
    else:
        client.stat_object.return_value = SimpleNamespace(
            metadata={f"x-amz-meta-{gen.FINGERPRINT_KEY}": fingerprint},
            last_modified=datetime.now(UTC) - age,
        )
    monkeypatch.setattr(gen, "_s3_client", lambda: None if no_s3 else client)


def test_fresh_when_built_from_these_inputs_today(monkeypatch):
    _published(monkeypatch)
    assert gen.is_fresh("m", "fp")


@pytest.mark.parametrize(
    "published",
    [
        {"fingerprint": "other"},  # the inputs changed
        {"age": timedelta(days=1)},  # built yesterday: 7/30-day counts, history
        {"error": S3Error("NoSuchKey", "", "", "", "", None)},  # never published
        {"no_s3": True},  # local run
    ],
)
def test_rebuilt(monkeypatch, published):
    _published(monkeypatch, **published)
    assert not gen.is_fresh("m", "fp")


def test_upload_reports_a_failed_file_and_still_uploads_the_rest(monkeypatch, tmp_path):
    client = MagicMock()
    client.fput_object.side_effect = [
        S3Error("InternalError", "", "", "", "", None),
        None,
    ]
    monkeypatch.setattr(gen, "_s3_client", lambda: client)
    files = [tmp_path / "a.json", tmp_path / "b.json"]
    for f in files:
        f.write_text("{}")
    artifacts = [(str(f), "application/json") for f in files]

    assert not gen.upload_artifacts(artifacts)
    assert client.fput_object.call_count == 2

    client.fput_object.side_effect = None
    assert gen.upload_artifacts(artifacts)


def test_upload_without_s3_reports_nothing_uploaded(monkeypatch, tmp_path):
    monkeypatch.setattr(gen, "_s3_client", lambda: None)
    assert not gen.upload_artifacts([(str(tmp_path / "a.json"), "application/json")])
