"""The maps are rebuilt only when the browse catalog changed, or once a day."""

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


def _item(iid: str, title: str = "t") -> dict:
    ring = [[0, 0], [0.01, 0], [0.01, 0.01], [0, 0.01], [0, 0]]
    return {
        "type": "Feature",
        "stac_version": "1.0.0",
        "id": iid,
        "collection": "fingerprint-test",
        "geometry": {"type": "Polygon", "coordinates": [ring]},
        "bbox": [0, 0, 0.01, 0.01],
        "properties": {"datetime": "2024-01-01T00:00:00Z", "title": title},
        "links": [],
        "assets": {},
    }


def test_fingerprint_changes_on_upload_edit_and_delete(monkeypatch):
    if not DSN:
        pytest.skip("PGSTAC_TEST_DSN not set")
    monkeypatch.setattr(gen, "FOOTPRINT_COLLECTIONS", ["fingerprint-test"])
    collection = {
        "type": "Collection",
        "stac_version": "1.0.0",
        "id": "fingerprint-test",
        "description": "x",
        "license": "CC-BY-4.0",
        "extent": {
            "spatial": {"bbox": [[-180, -90, 180, 90]]},
            "temporal": {"interval": [[None, None]]},
        },
        "links": [],
    }

    def load(*items):
        conn.execute("SELECT pgstac.upsert_items(%s::jsonb)", [json.dumps(items)])

    with psycopg.connect(DSN) as conn, conn.transaction(force_rollback=True):
        conn.execute(
            "SELECT pgstac.create_collection(%s::jsonb)", [json.dumps(collection)]
        )
        load(_item("a"))
        seen = [gen.catalog_fingerprint(conn)]
        assert gen.catalog_fingerprint(conn) == seen[0]  # stable

        load(_item("b"))  # upload
        seen.append(gen.catalog_fingerprint(conn))
        load(_item("b", title="renamed"))  # edit
        seen.append(gen.catalog_fingerprint(conn))
        conn.execute("DELETE FROM pgstac.items WHERE id = 'a'")  # delete
        seen.append(gen.catalog_fingerprint(conn))
        assert len(set(seen)) == 4


def _published(
    monkeypatch, fingerprint="fp", age=timedelta(hours=1), error=None, no_s3=False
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


def test_maps_up_to_date_when_built_from_this_catalog_today(monkeypatch):
    _published(monkeypatch)
    assert gen.maps_up_to_date("fp")


@pytest.mark.parametrize(
    "published",
    [
        {"fingerprint": "other"},  # the catalog changed
        {"age": timedelta(days=1, minutes=1)},  # 7/30-day counts are stale
        {"error": S3Error("NoSuchKey", "", "", "", "", None)},  # never published
        {"no_s3": True},  # local run
    ],
)
def test_maps_rebuilt(monkeypatch, published):
    _published(monkeypatch, **published)
    assert not gen.maps_up_to_date("fp")
