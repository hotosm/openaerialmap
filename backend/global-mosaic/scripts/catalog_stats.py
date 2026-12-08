"""
Catalog figures for the statistics and landing pages, from two pgSTAC queries:
one for the counts and summed area, one for the footprints behind the unique
area, the coverage map, the monthly series and the set-aside list.

Counting rules (agreed in hotosm/openaerialmap#353):

- Hosted and federated imagery are reported separately, never added together.
  Federated means provider collections indexed in this catalog while the
  imagery stays with the provider (``FEDERATED``), not other OAM instances
  (hotosm/openaerialmap#248).
- An *image* is a scene (Maxar tiles sharing a ``catalog_id`` are one image);
  an *entry* is a catalog item.
- Area is in km², split by GSD class. Overlapping images each count in full.
- Items coarser than 5 m (hosted) / 50 m (federated) GSD, or larger than
  10,000 km² / 50,000 km², still count as images and entries but are set
  aside from area: a few hosted items have broken, continent-sized footprints.
  ``set-aside.json`` lists them so they can be fixed.
- Exact duplicates (same collection, geometry, capture time and title) add
  their area once.
- Unique area counts each place once, from the union of the in-area footprints
  in equal-area EPSG:6933, per GSD class and overall (classes overlap, so the
  overall figure is less than their sum). The landing page's ``area_km2`` is
  the overall hosted unique area. ``coverage.geojson`` holds the same unions,
  simplified to 50 m with ~1 m precision, one feature per group and GSD class.
- An item's added date is ``created``, else ``published``, else
  ``ingestion_datetime``; Maxar and NOAA items have none. Recently added counts
  items added on or after the date 7/30/90/365 days ago.
- The monthly series (hosted) goes by the month an item was added. Months
  before the stats existed are reconstructed from it, so deleted items are
  missing; items without an added date are grouped as unknown. A month's unique
  area is what it adds on top of all earlier months.
- A footprint is exact if ``oam:footprint_source`` says ``mask``, or, without
  a source, if it has more than four corners per polygon. The rest only trace
  the image's corners, so their area is an upper bound.
- Capture dates outside 1990..tomorrow (UTC) are counted as invalid and left
  out of the by-year figures and the capture range.
- Hosted only: pixels are width x height of the ``visual`` COG
  (``proj:shape``), counted once per duplicate like area; size is the sum of
  the ``visual`` COGs' ``file:size``, every stored copy included. Items that
  don't record either are counted, not estimated.
"""

import logging
import time
from datetime import datetime

import shapely
from psycopg import Connection
from psycopg.rows import dict_row

log = logging.getLogger(__name__)

GROUPS = ("hosted", "federated")
HOSTED = ["openaerialmap"]
FEDERATED = ["maxar-opendata", "vantor-opendata", "noaa-emergency-response"]
# An elevation model, not imagery.
EXCLUDED = ["cop-dem-glo-30"]
GSD_CLASSES = ("under_10cm", "10_50cm", "over_50cm", "unknown")
# Breakdown dimension -> (file, field naming the value in each row).
BREAKDOWNS = {
    "platform": ("platforms.json", "platform"),
    "year": ("by-year.json", "year"),
    "license": ("licenses.json", "license"),
    "collection": ("collections.json", "collection"),
}
# Recently added windows, in days.
WINDOWS = (7, 30, 90, 365)

# Shared by QUERY and COVERAGE_QUERY, so both apply the same rules.
CTES = """
WITH items AS (
    SELECT i.id,
           i.collection,
           i.datetime,  -- the pgstac column; most hosted items lack properties.datetime
           i.geometry,
           i.content -> 'properties' AS p,
           i.content -> 'assets' -> 'visual' AS visual,
           c.content ->> 'license' AS collection_license,
           CASE WHEN i.collection = ANY(%(hosted)s) THEN 'hosted' ELSE 'federated' END AS grp
    FROM pgstac.items i
    JOIN pgstac.collections c ON c.id = i.collection
    WHERE i.collection = ANY(%(hosted)s) OR i.collection = ANY(%(federated)s)
),
typed AS (
    SELECT *,
           -- A GSD of zero or less counts as unknown.
           CASE WHEN jsonb_typeof(p -> 'gsd') = 'number'
                THEN nullif(greatest((p ->> 'gsd')::float8, 0), 0) END AS gsd,
           coalesce(
               CASE WHEN jsonb_typeof(p -> 'oam:footprint_area') = 'number'
                    THEN (p ->> 'oam:footprint_area')::float8 END,
               ST_Area(geometry::geography)
           ) AS area_m2,
           CASE WHEN datetime >= '1990-01-01' AND datetime < now() + interval '1 day'
                THEN datetime END AS captured,
           CASE WHEN jsonb_typeof(visual -> 'proj:shape') = 'array'
                     AND jsonb_array_length(visual -> 'proj:shape') = 2
                     AND jsonb_typeof(visual -> 'proj:shape' -> 0) = 'number'
                     AND jsonb_typeof(visual -> 'proj:shape' -> 1) = 'number'
                THEN (visual -> 'proj:shape' ->> 0)::float8::bigint
                     * (visual -> 'proj:shape' ->> 1)::float8::bigint END AS pixels,
           CASE WHEN jsonb_typeof(visual -> 'file:size') = 'number'
                THEN (visual ->> 'file:size')::float8::bigint END AS size_bytes,
           coalesce(p ->> 'created', p ->> 'published', p ->> 'ingestion_datetime')
               AS added
    FROM items
),
f AS (
    SELECT grp,
           id,
           collection,
           p ->> 'title' AS title,
           geometry,
           coalesce(p ->> 'catalog_id', id) AS scene,
           -- Compared as text, so a malformed date can't fail the query.
           CASE WHEN added ~ '^\\d{4}-\\d{2}-\\d{2}' THEN left(added, 10) END AS added_day,
           CASE WHEN added ~ '^\\d{4}-\\d{2}' THEN left(added, 7) END AS added_month,
           CASE p ->> 'oam:footprint_source'
                WHEN 'mask' THEN true
                WHEN 'bbox' THEN false
                ELSE ST_NPoints(geometry) > 5 * ST_NumGeometries(geometry)
           END AS exact_footprint,
           coalesce(
               lower(p ->> 'oam:platform_type'),
               CASE collection WHEN 'noaa-emergency-response' THEN 'aircraft'
                               WHEN 'maxar-opendata' THEN 'satellite'
                               WHEN 'vantor-opendata' THEN 'satellite' END,
               'unknown'
           ) AS platform,
           coalesce(p ->> 'license', collection_license, 'unspecified') AS license,
           extract(year FROM captured)::int AS year_captured,
           captured,
           gsd,
           area_m2,
           pixels,
           size_bytes,
           coalesce(gsd > CASE grp WHEN 'hosted' THEN 5 ELSE 50 END, false)
               OR coalesce(area_m2 > CASE grp WHEN 'hosted' THEN 1e10 ELSE 5e10 END, false)
               AS set_aside,
           row_number() OVER (
               PARTITION BY collection,
                            md5(encode(ST_AsBinary(ST_SnapToGrid(geometry, 1e-6)), 'hex')
                                || coalesce(datetime::text, '') || coalesce(p ->> 'title', ''))
               ORDER BY id
           ) > 1 AS duplicate
    FROM typed
),
counted AS (
    SELECT *, NOT set_aside AND NOT duplicate AS in_area FROM f
)
"""

QUERY = (
    CTES
    + """
SELECT CASE WHEN GROUPING(platform) = 0 THEN 'platform'
            WHEN GROUPING(year_captured) = 0 THEN 'year'
            WHEN GROUPING(license) = 0 THEN 'license'
            WHEN GROUPING(collection) = 0 THEN 'collection'
            ELSE 'group' END AS dim,
       grp,
       coalesce(platform, year_captured::text, license, collection) AS key,
       count(DISTINCT scene) AS images,
       count(*) AS entries,
       coalesce(sum(area_m2) FILTER (WHERE in_area AND gsd < 0.1), 0) AS area_under_10cm,
       coalesce(sum(area_m2) FILTER (WHERE in_area AND gsd >= 0.1 AND gsd < 0.5), 0)
           AS area_10_50cm,
       coalesce(sum(area_m2) FILTER (WHERE in_area AND gsd >= 0.5), 0) AS area_over_50cm,
       coalesce(sum(area_m2) FILTER (WHERE in_area AND gsd IS NULL), 0) AS area_unknown,
       count(*) FILTER (WHERE set_aside) AS set_aside,
       coalesce(sum(area_m2) FILTER (WHERE set_aside AND NOT duplicate), 0)
           AS set_aside_area,
       count(*) FILTER (WHERE duplicate) AS duplicates,
       count(*) FILTER (WHERE captured IS NULL) AS invalid_dates,
       min(captured) AS earliest,
       max(captured) AS latest,
       coalesce(sum(pixels) FILTER (WHERE NOT duplicate), 0) AS pixels,
       coalesce(sum(size_bytes), 0) AS size_bytes,
       count(*) FILTER (WHERE pixels IS NULL) AS without_pixels,
       count(*) FILTER (WHERE size_bytes IS NULL) AS without_size,
       count(*) FILTER (WHERE added_day IS NULL) AS without_added_date,
       count(*) FILTER (WHERE exact_footprint) AS exact_footprints,
       count(*) FILTER (WHERE NOT exact_footprint) AS corner_footprints,
"""
    + ",\n".join(
        """       count(DISTINCT scene) FILTER (WHERE added_day >= {since}) AS added_{d}d,
       coalesce(sum(area_m2) FILTER (WHERE in_area AND added_day >= {since}), 0)
           AS added_{d}d_area""".format(
            d=d, since=f"to_char(now() - interval '{d} days', 'YYYY-MM-DD')"
        )
        for d in WINDOWS
    )
    + """
FROM counted
GROUP BY GROUPING SETS (
    (grp), (grp, platform), (grp, year_captured), (grp, license), (grp, collection)
)
"""
)

# One row per item; the footprint only where it counts towards area.
COVERAGE_QUERY = (
    CTES
    + """
SELECT grp,
       id,
       collection,
       title,
       gsd,
       set_aside,
       in_area,
       added_month,
       scene,
       CASE WHEN gsd < 0.1 THEN 'under_10cm'
            WHEN gsd < 0.5 THEN '10_50cm'
            WHEN gsd >= 0.5 THEN 'over_50cm'
            ELSE 'unknown' END AS gsd_class,
       area_m2,
       CASE WHEN NOT duplicate THEN pixels ELSE 0 END AS pixels,
       size_bytes,
       CASE WHEN in_area
            THEN ST_AsBinary(ST_Transform(
                ST_CollectionExtract(ST_MakeValid(geometry), 3), 6933
            )) END AS geom
FROM counted
"""
)

# The coverage shapes back in WGS84, for coverage.geojson.
TO_GEOJSON = """
SELECT ST_AsGeoJSON(ST_Transform(ST_SetSRID(ST_GeomFromWKB(%s), 6933), 4326), 5)::json
"""


# A group with no items, as a query row: index.json lists every group in GROUPS.
EMPTY_ROW = {
    "images": 0,
    "entries": 0,
    **{f"area_{c}": 0 for c in GSD_CLASSES},
    "set_aside": 0,
    "set_aside_area": 0,
    "duplicates": 0,
    "invalid_dates": 0,
    "earliest": None,
    "latest": None,
    "pixels": 0,
    "size_bytes": 0,
    "without_pixels": 0,
    "without_size": 0,
    "without_added_date": 0,
    "exact_footprints": 0,
    "corner_footprints": 0,
    **{f"added_{d}d": 0 for d in WINDOWS},
    **{f"added_{d}d_area": 0 for d in WINDOWS},
}


def _km2(m2: float) -> float:
    return round(m2 / 1e6, 2)


def _figures(row: dict) -> dict:
    return {
        "images": row["images"],
        "entries": row["entries"],
        "area_km2": {c: _km2(row[f"area_{c}"]) for c in GSD_CLASSES},
    }


def _dates(row: dict) -> dict:
    return {"earliest_capture": row["earliest"], "latest_capture": row["latest"]}


def _group_totals(grp: str, row: dict) -> dict:
    """One group's index.json entry, from its query row or EMPTY_ROW."""
    totals = {
        **_figures(row),
        **_dates(row),
        "invalid_dates": row["invalid_dates"],
        "duplicates": row["duplicates"],
        "set_aside": {
            "items": row["set_aside"],
            "area_km2": _km2(row["set_aside_area"]),
        },
        "footprints": {
            "exact": row["exact_footprints"],
            "corners_only": row["corner_footprints"],
        },
        "recently_added": {
            f"{d}d": {
                "images": row[f"added_{d}d"],
                "area_km2": _km2(row[f"added_{d}d_area"]),
            }
            for d in WINDOWS
        },
        "items_without": {"added_date": row["without_added_date"]},
    }
    if grp == "hosted":  # federated files are the provider's, not ours
        totals["pixels"] = int(row["pixels"])
        totals["size_gb"] = round(float(row["size_bytes"]) / 1e9, 2)
        totals["items_without"] |= {
            "pixels": row["without_pixels"],
            "size": row["without_size"],
        }
    return totals


def documents(rows: list[dict], generated_at: datetime) -> dict[str, dict]:
    """Turn the query rows into {file name: JSON document}."""
    docs = {
        "index.json": {
            "generated_at": generated_at,
            **{grp: _group_totals(grp, EMPTY_ROW) for grp in GROUPS},
        }
    }
    for name, _ in BREAKDOWNS.values():
        docs[name] = {"generated_at": generated_at, "hosted": [], "federated": []}

    for row in rows:
        if row["dim"] == "group":
            docs["index.json"][row["grp"]] = _group_totals(row["grp"], row)
        elif row["key"] is not None:  # invalid dates have no year
            name, field = BREAKDOWNS[row["dim"]]
            value = int(row["key"]) if row["dim"] == "year" else row["key"]
            extra = _dates(row) if row["dim"] == "collection" else {}
            docs[name][row["grp"]].append({field: value, **_figures(row), **extra})

    for dim, (name, field) in BREAKDOWNS.items():
        for grp in GROUPS:
            by_name = dim in ("year", "collection")
            docs[name][grp].sort(
                key=lambda r: r[field] if by_name else (-r["images"], r[field])
            )
    return docs


def landing(docs: dict[str, dict]) -> dict:
    """The stats.json shape the landing page reads, from the same figures."""
    index = docs["index.json"]
    hosted = index["hosted"]
    return {
        "generated_at": index["generated_at"],
        "collection": HOSTED[0],
        "items": hosted["entries"],
        "area_km2": round(hosted["unique_area_km2"]["total"]),
        "area_km2_total": round(sum(hosted["area_km2"].values())),
        "latest_capture": hosted["latest_capture"],
        "catalog": {
            "total_items": sum(index[g]["entries"] for g in GROUPS),
            "collections": sum(len(docs["collections.json"][g]) for g in GROUPS),
        },
    }


def coverage(rows: list[dict]) -> tuple[dict, dict]:
    """Per group, the union of the in-area footprints by GSD class (EPSG:6933),
    and the unique area in km² by class and overall."""
    shapes, unique = {}, {}
    for grp in GROUPS:
        shapes[grp] = {
            c: shapely.union_all(
                [r["geom"] for r in rows if (r["grp"], r["gsd_class"]) == (grp, c)]
            )
            for c in GSD_CLASSES
        }
        unique[grp] = {c: _km2(g.area) for c, g in shapes[grp].items()}
        unique[grp]["total"] = _km2(shapely.union_all(list(shapes[grp].values())).area)
    return shapes, unique


def monthly(rows: list[dict], generated_at: datetime) -> dict:
    """The monthly.json document, from the hosted rows."""
    # Periods in the order the ground was added; unknown months go last.
    months = sorted({r["added_month"] for r in rows if r["added_month"]})
    periods = [*months, None]
    rank = {month: i for i, month in enumerate(periods)}
    footprints = [r for r in rows if r["geom"] is not None]
    tree = shapely.STRtree([r["geom"] for r in footprints])

    figures = {}
    for i, month in enumerate(periods):
        period = [r for r in rows if r["added_month"] == month]
        geoms = [r["geom"] for r in period if r["geom"] is not None]
        added = shapely.union_all(geoms)
        # Only earlier footprints touching this period's can overlap it, so the
        # union stays local instead of growing with the whole catalog.
        hits = tree.query(added, predicate="intersects")
        earlier = shapely.union_all(
            [
                footprints[j]["geom"]
                for j in hits
                if rank[footprints[j]["added_month"]] < i
            ]
        )
        figures[month] = {
            "images": len({r["scene"] for r in period}),
            "entries": len(period),
            "area_km2": _km2(sum(r["area_m2"] for r in period if r["in_area"])),
            "unique_area_km2": _km2(added.area - added.intersection(earlier).area),
            "pixels": sum(r["pixels"] or 0 for r in period),
            "size_gb": round(sum(r["size_bytes"] or 0 for r in period) / 1e9, 2),
        }

    return {
        "generated_at": generated_at,
        "hosted": [{"month": m, **figures[m]} for m in months],
        "hosted_unknown_month": figures[None],
    }


def set_aside(rows: list[dict], generated_at: datetime) -> dict:
    """The set-aside.json document: the items left out of area, largest first."""
    doc = {"generated_at": generated_at, **{grp: [] for grp in GROUPS}}
    for r in sorted(rows, key=lambda r: -r["area_m2"]):
        if r["set_aside"]:
            doc[r["grp"]].append(
                {
                    "id": r["id"],
                    "collection": r["collection"],
                    "title": r["title"],
                    "gsd": r["gsd"],
                    "area_km2": _km2(r["area_m2"]),
                }
            )
    return doc


def coverage_geojson(
    conn: Connection, shapes: dict, unique: dict, generated_at: datetime
) -> dict:
    """The coverage.geojson document: one feature per group and GSD class."""
    features = []
    for grp, classes in shapes.items():
        for gsd_class, shape in classes.items():
            if shape.is_empty:
                continue
            simple = shapely.simplify(shape, 50, preserve_topology=True)
            (geometry,) = conn.execute(TO_GEOJSON, [shapely.to_wkb(simple)]).fetchone()
            features.append(
                {
                    "type": "Feature",
                    "properties": {
                        "group": grp,
                        "gsd_class": gsd_class,
                        "unique_area_km2": unique[grp][gsd_class],
                    },
                    "geometry": geometry,
                }
            )
    return {
        "type": "FeatureCollection",
        "generated_at": generated_at,
        "features": features,
    }


def compute(conn: Connection, generated_at: datetime) -> dict[str, dict]:
    # UTC, so capture years and added dates don't depend on the server's time zone.
    conn.execute("SET TimeZone = 'UTC'")
    ungrouped = conn.execute(
        "SELECT id FROM pgstac.collections WHERE NOT id = ANY(%s) ORDER BY id",
        [HOSTED + FEDERATED + EXCLUDED],
    ).fetchall()
    if ungrouped:
        log.warning(
            "Stats skip collections in no group: %s",
            ", ".join(r[0] for r in ungrouped),
        )
    with conn.cursor(row_factory=dict_row) as cur:
        params = {"hosted": HOSTED, "federated": FEDERATED}
        rows = cur.execute(QUERY, params).fetchall()
        docs = documents(rows, generated_at)

        started = time.monotonic()
        items = cur.execute(COVERAGE_QUERY, params).fetchall()
    for r in items:
        r["geom"] = shapely.from_wkb(r["geom"]) if r["geom"] else None

    shapes, unique = coverage(items)
    for grp in GROUPS:
        docs["index.json"][grp]["unique_area_km2"] = unique[grp]
    docs["coverage.geojson"] = coverage_geojson(conn, shapes, unique, generated_at)
    docs["monthly.json"] = monthly(
        [r for r in items if r["grp"] == "hosted"], generated_at
    )
    docs["set-aside.json"] = set_aside(items, generated_at)
    log.info(
        "Unique area, coverage, monthly series: %.1fs for %d items",
        time.monotonic() - started,
        len(items),
    )
    return docs
