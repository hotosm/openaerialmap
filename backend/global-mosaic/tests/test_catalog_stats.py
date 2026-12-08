"""catalog_stats against a real pgstac, loaded with a small catalog.

Runs only when PGSTAC_TEST_DSN is set (``just test global-mosaic`` does). The
database's pgstac items and collections are wiped first.
"""

import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta

import catalog_stats
import gen_coverage_vector
import psycopg
import pytest

DSN = os.environ.get("PGSTAC_TEST_DSN")
LICENSES = {
    "openaerialmap": "various",
    "maxar-opendata": "CC-BY-NC-4.0",
    "vantor-opendata": "CC-BY-NC-4.0",
    "noaa-emergency-response": "CC0-1.0",
    "cop-dem-glo-30": "proprietary",
}


def item(
    iid,
    cid,
    year,
    km2=None,
    x=0,
    size=0.01,
    platform=None,
    visual=None,
    outline=False,
    **props,
) -> dict:
    """An item on a square footprint, captured on 1 January of `year`. With
    `outline`, the square has a point mid-edge, like a traced outline."""
    ring = [[x, 0], [x + size, 0], [x + size, size], [x, size], [x, 0]]
    if outline:
        ring = [[x, 0], [x + size / 2, 0], *ring[1:]]
    if km2 is not None:
        props["oam:footprint_area"] = km2 * 1e6
    if platform:
        props["oam:platform_type"] = platform
    return {
        "type": "Feature",
        "stac_version": "1.0.0",
        "id": iid,
        "collection": cid,
        "geometry": {"type": "Polygon", "coordinates": [ring]},
        "bbox": [x, 0, x + size, size],
        "properties": {"datetime": f"{year:04}-01-01T00:00:00Z", **props},
        "links": [],
        "assets": {"visual": {"href": f"s3://b/{iid}.tif", **visual}} if visual else {},
    }


def cog(width, height, size) -> dict:
    """A visual asset recording its pixel dimensions and file size."""
    return {"proj:shape": [height, width], "file:size": size}


def days_ago(days) -> str:
    """An added date relative to now: the query compares it with now()."""
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


OAM, CC = "openaerialmap", "CC-BY-4.0"
DUP = {
    "x": 10,
    "platform": "uav",
    "gsd": 0.03,
    "title": "t",
    "license": CC,
    "visual": cog(50, 50, 3e8),
    "created": "2024-03-01T10:00:00Z",
}
ITEMS = [
    item(
        "drone",
        OAM,
        2020,
        1,
        platform="UAV",
        gsd=0.05,
        license=CC,
        visual=cog(200, 100, 1e9),
        created="2024-01-05T10:00:00Z",
        **{"oam:footprint_source": "mask"},  # exact, though only four corners
    ),
    # No license of its own: falls back to the collection's. Records pixels only.
    item(
        "aircraft",
        OAM,
        2021,
        2,
        platform="aircraft",
        gsd=0.2,
        visual={"proj:shape": [10, 10]},
        created="2024-01-20T10:00:00Z",
    ),
    # Exact duplicates: two entries and two images, but the area counts once.
    *[item(f"dup-{n}", OAM, 2022, 3, **DUP) for n in (1, 2)],
    # Continent-sized with an absurd GSD: an image, but set aside from area.
    # Its file is still real, so its pixels and size count.
    item(
        "continent",
        OAM,
        2019,
        x=-60,
        size=50,
        gsd=4e5,
        created="2024-03-02T10:00:00Z",
        license=CC,
        visual=cog(1, 1, 1e7),
    ),
    # Year 26: an invalid date, left out of the by-year figures and capture range.
    # No visual asset: counted as not recording pixels or size. No created
    # date either, so it lands in the unknown month; its footprint is the
    # drone's, so it adds no unique area.
    item("year-26", OAM, 26, 1, platform="uav", gsd=0.05, license="CC-BY-SA-4.0"),
    # Federated: three Maxar tiles of one capture are one image.
    *[
        item(f"maxar-{n}", "maxar-opendata", 2023, 10, x=n, gsd=0.3, catalog_id="c")
        for n in (1, 2, 3)
    ],
    # Maxar records no added date. 0.5 m sits on the upper bound, so it lands
    # in the coarsest class. Vantor's footprint is a traced outline.
    item(
        "vantor",
        "vantor-opendata",
        2024,
        5,
        gsd=0.5,
        outline=True,
        published=days_ago(3),
    ),
    # A zero GSD counts as unknown; no platform falls back to the default.
    # Same square as vantor, in another class.
    item(
        "noaa",
        "noaa-emergency-response",
        2024,
        4,
        gsd=0,
        ingestion_datetime=days_ago(100),
    ),
    item("dem", "cop-dem-glo-30", 2021, gsd=30),
]

NOW = datetime(2026, 11, 16, tzinfo=UTC)


@pytest.fixture(scope="module")
def conn():
    if not DSN:
        pytest.skip("PGSTAC_TEST_DSN not set")
    with psycopg.connect(DSN, autocommit=True) as conn:
        (count,) = conn.execute(
            "SELECT count(*) FROM (SELECT 1 FROM pgstac.items LIMIT %s) s",
            [len(ITEMS) + 1],
        ).fetchone()
        if count > len(ITEMS):
            pytest.fail("PGSTAC_TEST_DSN looks like a real catalog; not wiping it")
        conn.execute("DELETE FROM pgstac.items")
        conn.execute("DELETE FROM pgstac.collections")
        for cid, license in LICENSES.items():
            collection = {
                "type": "Collection",
                "stac_version": "1.0.0",
                "id": cid,
                "description": cid,
                "license": license,
                "extent": {
                    "spatial": {"bbox": [[-180, -90, 180, 90]]},
                    "temporal": {"interval": [[None, None]]},
                },
                "links": [],
            }
            conn.execute(
                "SELECT pgstac.create_collection(%s::jsonb)", [json.dumps(collection)]
            )
        conn.execute("SELECT pgstac.create_items(%s::jsonb)", [json.dumps(ITEMS)])
        yield conn


@pytest.fixture(scope="module")
def docs(conn):
    return catalog_stats.compute(conn, NOW)


@pytest.fixture(scope="module")
def square_km2(conn):
    """The true area of one 0.01 degree fixture square at the equator."""
    (km2,) = conn.execute(
        "SELECT ST_Area(ST_MakeEnvelope(0, 0, 0.01, 0.01, 4326)::geography) / 1e6"
    ).fetchone()
    return km2


def by(rows: list[dict], field: str) -> dict:
    return {row[field]: row for row in rows}


def test_hosted_totals(docs):
    hosted = docs["index.json"]["hosted"]
    assert (hosted["images"], hosted["entries"]) == (6, 6)
    # drone 1 + duplicates 3 (once) + year-0026 1; aircraft 2; continent set aside
    assert hosted["area_km2"] == {
        "under_10cm": 5.0,
        "10_50cm": 2.0,
        "over_50cm": 0.0,
        "unknown": 0.0,
    }
    assert (hosted["duplicates"], hosted["invalid_dates"]) == (1, 1)
    assert hosted["set_aside"]["items"] == 1
    assert hosted["set_aside"]["area_km2"] > 10_000_000
    assert hosted["earliest_capture"].year == 2019
    assert hosted["latest_capture"].year == 2022


def test_hosted_pixels_and_size(docs):
    hosted = docs["index.json"]["hosted"]
    # drone 20,000 + aircraft 100 + duplicates 2,500 (once) + continent 1
    assert hosted["pixels"] == 22_601
    # drone 1 GB + both duplicate copies 0.3 GB each + continent 0.01 GB
    assert hosted["size_gb"] == 1.61
    # year-26 has no visual asset; aircraft has no file:size
    assert hosted["items_without"] == {"added_date": 1, "pixels": 1, "size": 2}
    assert "pixels" not in docs["index.json"]["federated"]


def test_hosted_unique_area(docs, square_km2):
    """Footprints, not oam:footprint_area: drone, aircraft and year-26 share
    the square at x=0, the duplicates the one at x=10; continent is set aside."""
    unique = docs["index.json"]["hosted"]["unique_area_km2"]
    approx = pytest.approx
    assert unique["under_10cm"] == approx(2 * square_km2, rel=1e-2)
    assert unique["10_50cm"] == approx(square_km2, rel=1e-2)
    assert unique["over_50cm"] == unique["unknown"] == 0
    # The classes overlap at x=0, so the total is less than their sum.
    assert unique["total"] == approx(2 * square_km2, rel=1e-2)


def test_federated_unique_area(docs, square_km2):
    """Three Maxar squares side by side; vantor and noaa share a fourth."""
    unique = docs["index.json"]["federated"]["unique_area_km2"]
    approx = pytest.approx
    assert unique["10_50cm"] == approx(3 * square_km2, rel=1e-2)
    assert unique["over_50cm"] == unique["unknown"] == approx(square_km2, rel=1e-2)
    assert unique["total"] == approx(4 * square_km2, rel=1e-2)


def test_coverage_geojson(docs):
    coverage = docs["coverage.geojson"]
    assert coverage["type"] == "FeatureCollection"
    # Only classes with ground: hosted has nothing over 50 cm or unknown.
    assert sorted(
        (f["properties"]["group"], f["properties"]["gsd_class"])
        for f in coverage["features"]
    ) == [
        ("federated", "10_50cm"),
        ("federated", "over_50cm"),
        ("federated", "unknown"),
        ("hosted", "10_50cm"),
        ("hosted", "under_10cm"),
    ]
    index = docs["index.json"]
    for f in coverage["features"]:
        p = f["properties"]
        assert (
            p["unique_area_km2"] == index[p["group"]]["unique_area_km2"][p["gsd_class"]]
        )
        # Back in WGS84 degrees, around the fixture squares.
        lons = [pt[0] for poly in _polygons(f["geometry"]) for pt in poly[0]]
        assert -1 < min(lons) and max(lons) < 11


def _polygons(geometry: dict) -> list:
    if geometry["type"] == "Polygon":
        return [geometry["coordinates"]]
    return geometry["coordinates"]


def test_set_aside_list(docs):
    doc = docs["set-aside.json"]
    assert [i["id"] for i in doc["hosted"]] == ["continent"]
    assert doc["hosted"][0]["gsd"] == 4e5
    assert doc["hosted"][0]["area_km2"] > 10_000_000
    assert doc["federated"] == []


def test_footprints(docs):
    index = docs["index.json"]
    # drone by its footprint source; vantor by its points
    assert index["hosted"]["footprints"] == {"exact": 1, "corners_only": 5}
    assert index["federated"]["footprints"] == {"exact": 1, "corners_only": 4}


def test_recently_added(docs):
    federated = docs["index.json"]["federated"]
    # vantor 3 days ago (5 km²), noaa 100 days ago (4 km²); Maxar has no date.
    assert federated["recently_added"] == {
        "7d": {"images": 1, "area_km2": 5.0},
        "30d": {"images": 1, "area_km2": 5.0},
        "90d": {"images": 1, "area_km2": 5.0},
        "365d": {"images": 2, "area_km2": 9.0},
    }
    assert federated["items_without"] == {"added_date": 3}
    # Hosted items were all added in 2024.
    hosted = docs["index.json"]["hosted"]["recently_added"]
    assert {w["images"] for w in hosted.values()} == {0}


def test_monthly(docs, square_km2):
    monthly = docs["monthly.json"]
    months = by(monthly["hosted"], "month")
    assert list(months) == ["2024-01", "2024-03"]
    jan, mar = months["2024-01"], months["2024-03"]
    assert (jan["images"], jan["entries"], jan["area_km2"]) == (2, 2, 3.0)
    # drone and aircraft overlap: one square of new ground
    assert jan["unique_area_km2"] == pytest.approx(square_km2, rel=1e-2)
    assert (jan["pixels"], jan["size_gb"]) == (20_100, 1.0)
    # duplicates (area once) and the set-aside continent (no area)
    assert (mar["images"], mar["entries"], mar["area_km2"]) == (3, 3, 3.0)
    assert mar["unique_area_km2"] == pytest.approx(square_km2, rel=1e-2)
    assert (mar["pixels"], mar["size_gb"]) == (2_501, 0.61)

    unknown = monthly["hosted_unknown_month"]
    assert (unknown["images"], unknown["unique_area_km2"]) == (1, 0)
    # Months and the unknown bucket add up to the headline figures.
    total = docs["index.json"]["hosted"]
    every = [*monthly["hosted"], unknown]
    assert sum(m["entries"] for m in every) == total["entries"]
    assert sum(m["pixels"] for m in every) == total["pixels"]
    assert sum(m["unique_area_km2"] for m in every) == pytest.approx(
        total["unique_area_km2"]["total"], abs=0.02
    )


def test_federated_totals(docs):
    federated = docs["index.json"]["federated"]
    assert (federated["images"], federated["entries"]) == (3, 5)  # DEM excluded
    assert federated["area_km2"] == {
        "under_10cm": 0.0,
        "10_50cm": 30.0,
        "over_50cm": 5.0,
        "unknown": 4.0,
    }


def test_platforms(docs):
    hosted = docs["platforms.json"]["hosted"]
    assert hosted[0]["platform"] == "uav"  # most images first
    assert hosted[0]["images"] == 4  # "UAV" and "uav" merge
    federated = by(docs["platforms.json"]["federated"], "platform")
    assert federated["aircraft"]["images"] == 1  # NOAA default
    assert federated["satellite"]["images"] == 2


def test_by_year_skips_invalid_dates(docs):
    years = docs["by-year.json"]["hosted"]
    assert [r["year"] for r in years] == [2019, 2020, 2021, 2022]
    assert by(years, "year")[2022]["images"] == 2


def test_licenses_fall_back_to_collection(docs):
    hosted = by(docs["licenses.json"]["hosted"], "license")
    assert set(hosted) == {"CC-BY-4.0", "CC-BY-SA-4.0", "various"}
    assert hosted["various"]["images"] == 1
    assert by(docs["licenses.json"]["federated"], "license")["CC0-1.0"]["images"] == 1


def test_collections(docs):
    federated = docs["collections.json"]["federated"]
    assert [c["collection"] for c in federated] == [
        "maxar-opendata",
        "noaa-emergency-response",
        "vantor-opendata",
    ]
    assert (federated[0]["images"], federated[0]["entries"]) == (1, 3)


def test_landing(docs, square_km2):
    assert catalog_stats.landing(docs) == {
        "generated_at": NOW,
        "collection": "openaerialmap",
        "items": 6,
        "area_km2": round(2 * square_km2),  # unique
        "area_km2_total": 7,
        "latest_capture": docs["index.json"]["hosted"]["latest_capture"],
        "catalog": {"total_items": 11, "collections": 4},
    }


def test_warns_about_ungrouped_collections(conn, caplog, monkeypatch):
    monkeypatch.setattr(catalog_stats, "EXCLUDED", [])
    with caplog.at_level(logging.WARNING):
        catalog_stats.compute(conn, NOW)
    assert "cop-dem-glo-30" in caplog.text


def test_empty_group_is_zeroed(conn):
    """A group with no items (staging has no federated imagery) is still listed."""
    with conn.transaction(force_rollback=True):
        conn.execute(
            "DELETE FROM pgstac.items WHERE NOT collection = ANY(%s)",
            [catalog_stats.HOSTED],
        )
        docs = catalog_stats.compute(conn, NOW)
    index = docs["index.json"]
    assert index["hosted"]["entries"] == 6
    assert index["hosted"]["pixels"] == 22_601
    assert index["federated"] == {
        "images": 0,
        "entries": 0,
        "area_km2": dict.fromkeys(catalog_stats.GSD_CLASSES, 0.0),
        "earliest_capture": None,
        "latest_capture": None,
        "invalid_dates": 0,
        "duplicates": 0,
        "set_aside": {"items": 0, "area_km2": 0.0},
        "footprints": {"exact": 0, "corners_only": 0},
        "recently_added": {
            f"{d}d": {"images": 0, "area_km2": 0.0} for d in catalog_stats.WINDOWS
        },
        "items_without": {"added_date": 0},
        "unique_area_km2": {
            **dict.fromkeys(catalog_stats.GSD_CLASSES, 0.0),
            "total": 0.0,
        },
    }
    assert docs["set-aside.json"]["federated"] == []
    assert catalog_stats.landing(docs)["catalog"]["total_items"] == 6


def test_write_stats_timestamps_are_whole_seconds(conn, tmp_path, monkeypatch):
    """generated_at keeps the whole-second form the landing page had before."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 30, 10, 15, 2, 730451, tzinfo=tz)

    monkeypatch.setattr(gen_coverage_vector, "datetime", Clock)
    monkeypatch.setattr(gen_coverage_vector, "PG_DSN", DSN)
    monkeypatch.setattr(
        gen_coverage_vector, "OUTPUT_STATS", str(tmp_path / "stats.json")
    )
    gen_coverage_vector.write_stats()

    for path in (tmp_path / "stats.json", tmp_path / "stats" / "index.json"):
        generated_at = json.loads(path.read_text())["generated_at"]
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", generated_at), path
        assert generated_at == "2026-11-30T10:15:02Z"
    coverage = json.loads((tmp_path / "stats" / "coverage.geojson").read_text())
    assert coverage["generated_at"] == "2026-11-30T10:15:02Z"
