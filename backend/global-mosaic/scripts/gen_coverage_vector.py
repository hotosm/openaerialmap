"""
Generate the OAM global PMTiles archives from the pgSTAC catalogue.

Produces two independent PMTiles files:

- ``global-coverage.pmtiles`` (``density`` layer): Web-Mercator grid
  cells at z0-13 with total and per-collection image counts. Rendered by
  chiitiler over z0-13 (see ``backend/global-tms``); TiTiler serves real
  imagery at z14+.

- ``global-data.pmtiles`` (``globalcoverage`` layer): per-image
  polygon footprints at z0-13 with rich metadata (title, provider,
  platform, gsd, sensor, license, acquisition_end, thumbnail, uuid,
  tms, file_size, owner_id). The frontend reads this layer client-side
  to drive sidebar cards, filters, and TMS handoff without any STAC
  API calls.

Artifacts are produced and uploaded in ascending order of cost so
a failure in a later stage never leaves a downstream service without
a fresh input:

  1. ``stats.json`` and ``stats/`` (landing and statistics pages)
  2. ``global-coverage.pmtiles`` density grid (global-tms)
  3. ``global-data.pmtiles`` footprints (frontend browser)
"""

import hashlib
import importlib.metadata
import json
import logging
import math
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import catalog_stats
import pyarrow as pa
import pyarrow.parquet as pq
import tylertoo
from minio import Minio
from minio.error import S3Error
from psycopg import connect

PG_DSN = os.getenv("PG_DSN")
if not PG_DSN:
    PGHOST = os.getenv("PGHOST")
    PGUSER = os.getenv("PGUSER")
    PGPASSWORD = os.getenv("PGPASSWORD")
    PGPORT = int(os.getenv("PGPORT", "5432"))
    PGDATABASE = os.getenv("PGDATABASE", "eoapi")

    if not (PGHOST and PGUSER and PGPASSWORD):
        raise ValueError("Must set either PG_DSN, or (PGHOST,PGUSER,PGPASSWORD)")

    PG_DSN = f"postgresql://{PGUSER}:{PGPASSWORD}@{PGHOST}:{PGPORT}/{PGDATABASE}"

COLLECTION = os.getenv("COLLECTION", "openaerialmap")

# Deployment allowlist for collections shown in the browser.
# Footprints and density use it; stats use catalog_stats.py's groups.
FOOTPRINT_COLLECTIONS = [
    c.strip()
    for c in os.getenv("FOOTPRINT_COLLECTIONS", COLLECTION).split(",")
    if c.strip()
]

# Density stores total and per-collection counts for the allowlist.
OUTPUT_DENSITY_GEOJSON = os.getenv(
    "OUTPUT_DENSITY_GEOJSON", "/app/output/global-density.geojson"
)
OUTPUT_DENSITY_PMTILES = os.getenv(
    "OUTPUT_DENSITY_PMTILES", "/app/output/global-coverage.pmtiles"
)

# Footprints (per-image polygons with rich metadata) - powers the
# frontend. Named "data" to distinguish from the density aggregation.
OUTPUT_FOOTPRINTS_PARQUET = os.getenv(
    "OUTPUT_FOOTPRINTS_PARQUET", "/app/output/global-data.parquet"
)
# tylertoo's intermediate zoom pyramid, read back to write the PMTiles.
OUTPUT_FOOTPRINTS_OVERVIEW = os.getenv(
    "OUTPUT_FOOTPRINTS_OVERVIEW", "/app/output/global-data-overview.parquet"
)
OUTPUT_FOOTPRINTS_PMTILES = os.getenv(
    "OUTPUT_FOOTPRINTS_PMTILES", "/app/output/global-data.pmtiles"
)

OUTPUT_STATS = os.getenv("OUTPUT_STATS", "/app/output/stats.json")
ZOOM_MIN = int(os.getenv("ZOOM_MIN", "0"))
# Both archives cover z0-13. z14+ is served by TiTiler.
ZOOM_MAX = int(os.getenv("ZOOM_MAX", "13"))

# Density grid runs the full TMS range: z0-13. Above z13, TiTiler serves
# real imagery.
DENSITY_MAX_ZOOM = ZOOM_MAX
# Offset = 4 produces ~16x16 cells per rendered tile. At display z0
# that's a 256-cell world grid (each cell ~1250 km wide), fine enough
# that regions without imagery show as visible gaps instead of being
# swallowed by a handful of oversized 5000 km squares. At display z9+
# the cap below clamps cell_zoom to a fixed resolution so cells don't
# keep shrinking indefinitely.
DENSITY_ZOOM_OFFSET = 4
# Cap follows DENSITY_MAX_ZOOM + offset so cells scale with display zoom
# at every level (no saturation).
DENSITY_CELL_ZOOM_CAP = DENSITY_MAX_ZOOM + DENSITY_ZOOM_OFFSET

# GeoParquet footer for WKB footprints. No `crs` means lon/lat (OGC:CRS84),
# and an empty `geometry_types` means "any".
GEOPARQUET_METADATA = {
    "version": "1.1.0",
    "primary_column": "geometry",
    "columns": {"geometry": {"encoding": "WKB", "geometry_types": []}},
}

# tylertoo 0.8.0 caps the raw MVT at 512 KB, where tippecanoe caps 500 KB
# gzipped. Its default merges the densest footprints away at z6-10.
FOOTPRINT_RAW_TILE_LIMIT = 2_000_000

TEST_MODE = os.getenv("TEST_MODE", "").lower() in {"true", "1", "yes"}

# Each stage stores a hash of its inputs on its marker object, uploaded last
# and only if the stage's other uploads succeeded. The stage is skipped while
# that hash matches and the marker was built today (UTC).
FINGERPRINT_KEY = "inputs-fingerprint"

S3_BUCKET = os.getenv("S3_BUCKET", "oin-hotosm-prod")

BBOX: tuple[float, float, float, float] = (
    (-20.0, 0.0, 10.0, 30.0)  # large test bbox
    if TEST_MODE
    else (-180.0, -85.05112878, 180.0, 85.05112878)
)


logging.basicConfig(
    stream=sys.stdout,
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s: %(message)s",
)
log = logging.getLogger("gen_mosaic")


# --- Web Mercator tile math (matches the client-side helpers) ---
def _lon2tile(lon: float, zoom: int) -> int:
    return math.floor((lon + 180.0) / 360.0 * (1 << zoom))


def _lat2tile(lat: float, zoom: int) -> int:
    rad = math.radians(lat)
    return math.floor(
        (1.0 - math.log(math.tan(rad) + 1.0 / math.cos(rad)) / math.pi)
        / 2.0
        * (1 << zoom)
    )


def _tile2lon(x: int, zoom: int) -> float:
    return x / (1 << zoom) * 360.0 - 180.0


def _tile2lat(y: int, zoom: int) -> float:
    n = math.pi - 2.0 * math.pi * y / (1 << zoom)
    return math.degrees(math.atan(math.sinh(n)))


# =====================================================================
# DENSITY
# =====================================================================


# Bucket keys must match the frontend filter values in
# frontend/src/browse/utils/filters.ts (densityCountKey). Any change
# here needs a matching change on the client.
PLATFORM_BUCKETS = {
    "uav": "count_uav",
    "drone": "count_uav",
    "satellite": "count_satellite",
}
# Anything not in PLATFORM_BUCKETS (including null / unknown) rolls up
# into the "aircraft" bucket, which the frontend surfaces as "Other".
PLATFORM_DEFAULT_BUCKET = "count_aircraft"


def _resolution_bucket(gsd: float | None) -> str | None:
    """
    Map a numeric GSD (metres) onto one of four resolution buckets.
    Boundaries match matchesResolution / buildFilter on the frontend
    exactly: <0.5 | [0.5, 2] | (2, 10] | >10. Returns None when the
    ingester didn't record a GSD - those images don't participate in
    any resolution-filtered count, and the frontend's per-image filter
    likewise drops unknown-GSD items when a resolution filter is
    active, so the two surfaces stay in agreement.
    """
    if gsd is None:
        return None
    if gsd < 0.5:
        return "count_gsd_lt_05"
    if gsd <= 2:
        return "count_gsd_05_2"
    if gsd <= 10:
        return "count_gsd_2_10"
    return "count_gsd_gt_10"


def _license_bucket(license_str: str | None) -> str | None:
    """
    Map a raw STAC license string onto one of the three buckets the
    frontend filter offers. Returns None for licenses that don't match
    any bucket (unknown / non-CC) so those images don't inflate any
    filtered count.
    """
    if not license_str:
        return None
    norm = license_str.replace(" ", "").replace("-", "").lower()
    if "nc" in norm:
        return "count_lic_by_nc"
    if "sa" in norm:
        return "count_lic_by_sa"
    if "by" in norm:
        return "count_lic_by"
    return None


def _date_buckets(acq_ts: datetime | None, now: datetime) -> list[str]:
    """
    Bucket an image's acquisition timestamp into:
      - `count_year_YYYY` (always, if a valid date)
      - `count_last_7d` / `count_last_30d` (moving windows relative to
        `now` at generation time)

    Moving windows are frozen at generation time - the client's "Past
    Week" preset really means "past week relative to the last pmtiles
    build". Small drift (up to a day between builds) is acceptable and
    documented in the frontend filter tooltip.
    """
    if not acq_ts:
        return []
    if acq_ts.tzinfo is None:
        acq_ts = acq_ts.replace(tzinfo=UTC)
    keys = [f"count_year_{acq_ts.year}"]
    delta = now - acq_ts
    if timedelta(0) <= delta <= timedelta(days=7):
        keys.append("count_last_7d")
    if timedelta(0) <= delta <= timedelta(days=30):
        keys.append("count_last_30d")
    return keys


def _image_buckets(
    platform: str | None,
    license_str: str | None,
    acq_ts: datetime | None,
    gsd: float | None,
    now: datetime,
    collection: str | None = None,
) -> tuple[str, ...]:
    """
    All bucket keys an image increments. Kept as a tuple so the inner
    binning loop just iterates without allocating a new list per image.
    """
    buckets: list[str] = []
    if collection:
        buckets.append(f"count_col_{collection}")
    plat = (platform or "").lower()
    buckets.append(PLATFORM_BUCKETS.get(plat, PLATFORM_DEFAULT_BUCKET))
    lb = _license_bucket(license_str)
    if lb:
        buckets.append(lb)
    rb = _resolution_bucket(gsd)
    if rb:
        buckets.append(rb)
    buckets.extend(_date_buckets(acq_ts, now))
    return tuple(buckets)


def get_density_features() -> None:
    """
    Query PgSTAC for image centroids + bboxes and pre-bin them into
    Web-Mercator tile-cell grids at multiple zoom levels. Each grid cell
    carries:

    - `count`: total number of image centroids inside the cell
    - `bboxW/S/E/N`: union of contained-image bboxes, so clicking the
      cell in the frontend can `fitBounds` to where the imagery actually
      is (rather than to the whole cell, which is mostly empty for
      clusters in a corner).
    - Optional per-filter breakdown counts (only emitted when >0):
        - `count_uav`, `count_satellite`, `count_aircraft`
        - `count_lic_by`, `count_lic_by_nc`, `count_lic_by_sa`
        - `count_gsd_lt_05`, `count_gsd_05_2`, `count_gsd_2_10`,
          `count_gsd_gt_10` (resolution / GSD tiers)
        - `count_year_YYYY` (one per year of imagery present)
        - `count_last_7d`, `count_last_30d`
      These let the frontend show accurate filtered counts at world
      zoom by reading e.g. `count_uav` instead of the total `count`.
      See frontend/src/browse/utils/filters.ts (densityCountKey).

    Each cell is tagged with tippecanoe `minzoom`/`maxzoom` so it only
    appears at its target display zoom.
    """
    # ST_XMin/XMax/YMin/YMax return the polygon extent; we aggregate
    # those per cell instead of just centroids so click-to-zoom lands
    # on the imagery rather than the cell corner.
    #
    # NB: the STAC ingester (stactools-hotosm) writes the platform value
    # under `oam:platform_type`, not the bare `platform` key. Reading the
    # wrong key returns NULL for every item and lumps everything into
    # `count_aircraft`, so the frontend's satellite/uav filters match
    # nothing.
    centroid_query = """
        SELECT collection::text AS collection,
               ST_X(ST_Centroid(geometry)) AS lon,
               ST_Y(ST_Centroid(geometry)) AS lat,
               ST_XMin(geometry) AS xmin,
               ST_YMin(geometry) AS ymin,
               ST_XMax(geometry) AS xmax,
               ST_YMax(geometry) AS ymax,
               content->'properties'->>'oam:platform_type' AS platform,
               COALESCE(
                   content->'properties'->>'license',
                   content->>'license'
               ) AS license,
               COALESCE(
                   (content->'properties'->>'datetime')::timestamptz,
                   (content->'properties'->>'end_datetime')::timestamptz,
                   (content->'properties'->>'start_datetime')::timestamptz
               ) AS acq_ts,
               -- STAC spec says gsd is a number, but the ingester does
               -- no schema validation - user-supplied metadata (drone
               -- flight logs, provider CSVs) has landed here as strings
               -- like "unknown" before. A single bad row would kill the
               -- whole density job mid-scan (InvalidTextRepresentation),
               -- so gate the cast on jsonb_typeof and let non-numbers
               -- surface as NULL. Frontend already handles missing gsd.
               CASE
                   WHEN jsonb_typeof(content->'properties'->'gsd') = 'number'
                   THEN (content->'properties'->>'gsd')::double precision
               END AS gsd
        FROM pgstac.items
        WHERE collection = ANY(%s)
          AND geometry && ST_MakeEnvelope(%s, %s, %s, %s, 4326)
    """
    params = [FOOTPRINT_COLLECTIONS] + list(BBOX)

    log.info(
        f"Fetching centroids + bboxes for density grid "
        f"(collections={FOOTPRINT_COLLECTIONS}, bbox={BBOX})..."
    )
    now = datetime.now(UTC)
    # Each record: (lon, lat, xmin, ymin, xmax, ymax, buckets)
    records: list[tuple[float, float, float, float, float, float, tuple[str, ...]]] = []
    try:
        with connect(PG_DSN) as conn, conn.cursor() as cur:
            cur.execute(centroid_query, params)
            for (
                collection,
                lon,
                lat,
                xmin,
                ymin,
                xmax,
                ymax,
                platform,
                license_str,
                acq_ts,
                gsd,
            ) in cur:
                if lon is None or lat is None:
                    continue
                # Clamp latitude to Web Mercator's valid range
                if lat > 85.05112878 or lat < -85.05112878:
                    continue
                records.append(
                    (
                        float(lon),
                        float(lat),
                        float(xmin),
                        float(ymin),
                        float(xmax),
                        float(ymax),
                        _image_buckets(
                            platform,
                            license_str,
                            acq_ts,
                            float(gsd) if gsd is not None else None,
                            now,
                            collection,
                        ),
                    )
                )
    except Exception as e:
        log.error(f"Density centroid query failed: {e}")
        raise

    log.info(f"Binning {len(records)} images into per-zoom grids...")
    Path(OUTPUT_DENSITY_GEOJSON).parent.mkdir(parents=True, exist_ok=True)
    total_cells = 0
    with open(OUTPUT_DENSITY_GEOJSON, "w") as f:
        for display_zoom in range(DENSITY_MAX_ZOOM + 1):
            cell_zoom = min(display_zoom + DENSITY_ZOOM_OFFSET, DENSITY_CELL_ZOOM_CAP)
            # cell key -> [count, xmin, ymin, xmax, ymax, buckets_dict].
            # Mutating a list in the dict is cheaper than allocating
            # tuples each update - this loop runs ~21k × 14 zooms = ~300k
            # times.
            cells: dict[tuple[int, int], list] = {}
            for lon, lat, xmin, ymin, xmax, ymax, buckets in records:
                key = (_lon2tile(lon, cell_zoom), _lat2tile(lat, cell_zoom))
                acc = cells.get(key)
                if acc is None:
                    acc = cells[key] = [1, xmin, ymin, xmax, ymax, {}]
                else:
                    acc[0] += 1
                    acc[1] = min(acc[1], xmin)
                    acc[2] = min(acc[2], ymin)
                    acc[3] = max(acc[3], xmax)
                    acc[4] = max(acc[4], ymax)
                bkt = acc[5]
                for bk in buckets:
                    bkt[bk] = bkt.get(bk, 0) + 1

            # Database row order is undefined; sort cells for reproducible output.
            for (x, y), (count, bw, bs, be, bn, bkt) in sorted(cells.items()):
                w = _tile2lon(x, cell_zoom)
                e = _tile2lon(x + 1, cell_zoom)
                n = _tile2lat(y, cell_zoom)
                s = _tile2lat(y + 1, cell_zoom)
                clamp = {"minzoom": display_zoom, "maxzoom": display_zoom}

                # 4dp ≈ 11m at the equator; plenty for a fitBounds
                # target, keeps the tile payload lean.
                props = {
                    "count": int(count),
                    "bboxW": round(bw, 4),
                    "bboxS": round(bs, 4),
                    "bboxE": round(be, 4),
                    "bboxN": round(bn, 4),
                    # Breakdown counts. Only non-zero buckets are
                    # emitted so tippecanoe doesn't pack empty keys.
                    **bkt,
                }

                # Polygon drives density-fill and the click target.
                # Labels use the point below so tile clipping does not
                # move anchors onto cell edges.
                polygon_feature = {
                    "type": "Feature",
                    # Tippecanoe only reads zoom clamps at feature top level.
                    "tippecanoe": clamp,
                    "properties": props,
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[[w, n], [e, n], [e, s], [w, s], [w, n]]],
                    },
                }
                f.write(json.dumps(polygon_feature))
                f.write("\n")

                # Point drives density-count labels. Carries the same
                # breakdown counts so the label can swap to a filtered
                # value without a second source lookup.
                cx = (w + e) / 2
                cy = (n + s) / 2
                point_feature = {
                    "type": "Feature",
                    "tippecanoe": clamp,
                    "properties": {"count": int(count), **bkt},
                    "geometry": {"type": "Point", "coordinates": [cx, cy]},
                }
                f.write(json.dumps(point_feature))
                f.write("\n")

                total_cells += 2

    log.info(
        f"Wrote {total_cells} density cells across zooms "
        f"0..{DENSITY_MAX_ZOOM} to {OUTPUT_DENSITY_GEOJSON}"
    )


def density_to_pmtiles() -> None:
    """
    Run tippecanoe to build a density PMTiles archive with a single
    `density` layer of pre-binned grid cells (polygons for fill + points
    for labels).
    """
    log.info("Generating density PMTiles with tippecanoe...")

    if not Path(OUTPUT_DENSITY_GEOJSON).exists():
        raise FileNotFoundError(
            f"{OUTPUT_DENSITY_GEOJSON} not found - cannot build PMTiles"
        )

    args = [
        "tippecanoe",
        "-o",
        OUTPUT_DENSITY_PMTILES,
        "--force",
        "--name=openaerialmap-global-density",
        f"--description=OAM global density grid (z{ZOOM_MIN}-{DENSITY_MAX_ZOOM})",
        f"--minimum-zoom={ZOOM_MIN}",
        f"--maximum-zoom={ZOOM_MAX}",
        "--drop-densest-as-needed",
        # Progress bar uses \r updates that k8s log streams turn into
        # thousands of separate lines, drowning out real messages.
        "--no-progress-indicator",
        "-L",
        f"density:{OUTPUT_DENSITY_GEOJSON}",
    ]

    try:
        subprocess.run(args, check=True)
    except subprocess.CalledProcessError as e:
        log.error(f"Tippecanoe (density) failed with exit code {e.returncode}")
        raise
    log.info(f"Density PMTiles written to {OUTPUT_DENSITY_PMTILES}")


# =====================================================================
# FOOTPRINTS (powers the frontend)
# =====================================================================


def _build_render_query(renders: dict) -> str | None:
    """Encode the browse render as TiTiler query parameters.

    The frontend adds assets separately. Return None when no hints exist.
    """
    browse = (renders or {}).get("browse") or {}
    parts: list[str] = []
    for band in browse.get("bidx") or []:
        parts.append(f"bidx={int(band)}")
    for pair in browse.get("rescale") or []:
        parts.append(f"rescale={quote(f'{pair[0]},{pair[1]}')}")
    if browse.get("colormap_name"):
        parts.append(f"colormap_name={quote(str(browse['colormap_name']))}")
    if browse.get("colormap"):
        # TiTiler expects explicit palettes as JSON.
        parts.append(f"colormap={quote(json.dumps(browse['colormap']))}")
    if browse.get("nodata") is not None:
        parts.append(f"nodata={quote(str(browse['nodata']))}")
    return "&".join(parts) or None


def _extract_feature_properties(
    feature_id: str, content: dict, collection: str | None = None
) -> dict:
    """
    Flatten STAC Item content into the minimal property set the browser
    consumes. Missing fields are omitted so tiles don't carry
    null-valued keys.

    Kept in one place because the same field names are read on the
    client (see frontend/src/browse/utils/format.ts).
    """
    props = content.get("properties") or {}
    assets = content.get("assets") or {}

    providers = props.get("providers") or content.get("providers") or []
    provider_name = providers[0].get("name") if providers else None

    instruments = props.get("instruments") or []
    sensor = instruments[0] if instruments else props.get("sensor")

    # Prefer `visual` (STAC convention for a display-ready COG); fall
    # back to `data` (OAM's older naming) so we still produce a URL for
    # legacy items. The chosen name has to be threaded through to the
    # frontend so it can call TiTiler-pgstac with the right `?assets=`
    # query param.
    if assets.get("visual"):
        asset_name = "visual"
    elif assets.get("data"):
        asset_name = "data"
    else:
        asset_name = None
    visual = assets.get(asset_name) if asset_name else {}

    thumbnail = assets.get("thumbnail") or {}
    tms_asset = assets.get("tms") or assets.get("wmts") or {}

    # file:size is the STAC file extension; fall back to a bare `size`
    # if the ingester wrote that instead.
    file_size = visual.get("file:size") or visual.get("size")

    # `_id` (not `id`) is the property key the browser expects - it
    # uses MapLibre's `promoteId: '_id'` to hoist this into feature.id,
    # which is required for expression filters like ['==', '_id', ...].
    # See frontend/src/browse/components/Map.tsx.
    out = {
        "_id": feature_id,
        # Additive for compatibility with clients that only know `_id`.
        "collection": collection,
        "title": props.get("title"),
        "provider": provider_name,
        "platform": props.get("oam:platform_type"),
        "sensor": sensor,
        "gsd": props.get("gsd"),
        "license": props.get("license") or content.get("license"),
        # Frontend reads `acquisition_end` (matches OAM legacy naming);
        # datetime is the canonical STAC field.
        "acquisition_end": (
            props.get("datetime")
            or props.get("end_datetime")
            or props.get("start_datetime")
        ),
        "thumbnail": thumbnail.get("href"),
        # `uuid` carries the visual COG's S3 path. Kept for the
        # GeoTIFF-download link on each card and as a debug reference;
        # tile URLs go through TiTiler-pgstac via `_id` + `asset_name`.
        "uuid": visual.get("href"),
        "tms": tms_asset.get("href"),
        # Which asset name the frontend should pass to TiTiler-pgstac's
        # `?assets=` query param. Usually `visual`, occasionally `data`
        # on older items.
        "asset_name": asset_name,
        # Preserve STAC render hints for non-RGB imagery. The frontend defaults
        # plain visual items to nodata=0.
        "render_params": _build_render_query(props.get("renders") or {}),
        "file_size": file_size,
        # Lets the map highlight one account's imagery. Absent on Items
        # without an owner, e.g. anonymous uploads.
        "owner_id": props.get("oam:owner_id"),
    }

    return {k: v for k, v in out.items() if v is not None}


def get_footprint_features() -> None:
    """
    Query PgSTAC for imagery features and write them as GeoParquet
    with per-image metadata that the browser can render sidebar cards
    and filter on without any STAC API calls.
    """
    where_bbox = "AND geometry && ST_MakeEnvelope(%s, %s, %s, %s, 4326)"
    params = [FOOTPRINT_COLLECTIONS] + list(BBOX)
    query = f"""
        SELECT
            id::text AS id,
            collection::text AS collection,
            ST_AsBinary(geometry) AS geom,
            -- Raw content is dehydrated: missing item_assets keys are "𒍟※" strings.
            pgstac.content_hydrate(items) AS content
        FROM pgstac.items AS items
        WHERE collection = ANY(%s)
        {where_bbox}
        ORDER BY datetime DESC NULLS LAST;
    """

    log.info(
        f"Querying PgSTAC for footprints "
        f"(collections={FOOTPRINT_COLLECTIONS}, bbox={BBOX})..."
    )
    Path(OUTPUT_FOOTPRINTS_PARQUET).parent.mkdir(parents=True, exist_ok=True)
    rows = []
    try:
        with connect(PG_DSN) as conn, conn.cursor() as cur:
            cur.execute(query, params)
            for feature_id, collection, geom_wkb, content in cur:
                if not geom_wkb:
                    continue
                properties = _extract_feature_properties(
                    feature_id, content or {}, collection
                )
                rows.append({**properties, "geometry": geom_wkb})
    except Exception as e:
        log.error(f"Footprint query failed: {e}")
        raise

    # Rows omit null properties, so the columns are every key seen.
    columns = dict.fromkeys(key for row in rows for key in row)
    table = pa.table({key: [row.get(key) for row in rows] for key in columns})
    table = table.replace_schema_metadata({"geo": json.dumps(GEOPARQUET_METADATA)})
    pq.write_table(table, OUTPUT_FOOTPRINTS_PARQUET)

    log.info(f"Wrote {len(rows)} footprints to {OUTPUT_FOOTPRINTS_PARQUET}")


def footprints_to_pmtiles() -> None:
    """
    Run tylertoo to build the footprints PMTiles archive with a single
    `globalcoverage` layer of per-image polygons + metadata.

    The sidebar lists tile features from z8 (`FOOTPRINT_MIN_ZOOM` in
    the frontend), so every footprint must survive there. tylertoo's
    default thinning, simplification and density budget all drop small
    polygons, so they are turned off. Polygons too small for a zoom
    become placeholder squares that keep their properties.

    Low-zoom tiles can still be incomplete. The `density` layer in
    `global-coverage.pmtiles` covers those zooms (see `README.md`).
    """
    log.info("Generating footprints PMTiles with tylertoo...")

    if not Path(OUTPUT_FOOTPRINTS_PARQUET).exists():
        raise FileNotFoundError(
            f"{OUTPUT_FOOTPRINTS_PARQUET} not found - cannot build PMTiles"
        )

    tylertoo.overview(
        OUTPUT_FOOTPRINTS_PARQUET,
        OUTPUT_FOOTPRINTS_OVERVIEW,
        min_zoom=ZOOM_MIN,
        max_zoom=ZOOM_MAX,
        polygon_thinning=0.0,
        polygon_visibility=0.0,
        density_drop=False,
        simplify_factor=0.0,
        collapse_square=True,
    )
    tylertoo.export_pmtiles(
        OUTPUT_FOOTPRINTS_OVERVIEW,
        OUTPUT_FOOTPRINTS_PMTILES,
        layer_name="globalcoverage",
        tile_size_limit=FOOTPRINT_RAW_TILE_LIMIT,
    )
    log.info(f"Footprints PMTiles written to {OUTPUT_FOOTPRINTS_PMTILES}")


# =====================================================================
# STATS + S3
# =====================================================================


def write_stats() -> dict[str, list[tuple[str, str]]]:
    """
    Compute the catalog figures (see catalog_stats.py) and write them as JSON:
    ``stats.json`` for the landing page, ``stats/*.json`` for the statistics
    page, and ``stats/history/<date>.json`` keeping one headline snapshot per
    day. Returns the files to upload, by object key prefix.
    """
    log.info("Computing catalog stats...")
    now = datetime.now(UTC).replace(microsecond=0)
    with connect(PG_DSN, autocommit=True) as conn:
        docs = catalog_stats.compute(conn, now)

    landing = catalog_stats.landing(docs)
    stats_dir = Path(OUTPUT_STATS).parent / "stats"
    files = [(Path(OUTPUT_STATS), "", landing)]
    files += [(stats_dir / name, "stats/", doc) for name, doc in docs.items()]
    files.append(
        (
            stats_dir / "history" / f"{now.date()}.json",
            "stats/history/",
            docs["index.json"],
        )
    )
    uploads: dict[str, list[tuple[str, str]]] = {}
    for path, prefix, doc in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc, indent=2, default=_iso) + "\n")
        uploads.setdefault(prefix, []).append((str(path), "application/json"))
    log.info(f"Stats written: {landing}")
    return uploads


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _s3_client() -> Minio | None:
    endpoint = os.getenv("S3_ENDPOINT", "s3.amazonaws.com")
    access_key = os.getenv("S3_ACCESS_KEY")
    secret_key = os.getenv("S3_SECRET_KEY")
    region = os.getenv("S3_REGION", "us-east-1")

    if not (access_key and secret_key):
        log.warning("S3 upload skipped: missing required env vars.")
        return None

    return Minio(
        endpoint,
        access_key=access_key,
        secret_key=secret_key,
        region=region,
        secure=True,
    )


def upload_artifacts(
    artifacts: list[tuple[str, str]], prefix: str = "", metadata: dict | None = None
) -> bool:
    """
    Upload a list of (local_path, content_type) pairs to the OAM S3
    bucket, keying by prefix + basename. Logs and skips, rather than raises,
    when S3 creds are missing (local runs), a file doesn't exist (the caller
    may invoke this after a failed generation step) or an upload fails.
    Returns whether every file was uploaded.
    """
    client = _s3_client()
    if client is None:
        return False

    bucket = S3_BUCKET
    try:
        if not client.bucket_exists(bucket):
            log.error(f"Bucket {bucket} does not exist. Exiting upload.")
            return False
    except S3Error as e:
        log.error(f"Error checking bucket: {e}")
        return False

    uploaded = True

    for path, content_type in artifacts:
        if not Path(path).exists():
            log.warning(f"Skipping upload of {path}: file not found")
            uploaded = False
            continue
        obj_key = prefix + Path(path).name
        log.info(f"Uploading {path} to s3://{bucket}/{obj_key}")
        try:
            client.fput_object(
                bucket,
                obj_key,
                path,
                content_type=content_type,
                metadata={"x-amz-acl": "public-read", **(metadata or {})},
            )
            log.info(f"Upload complete: s3://{bucket}/{obj_key}")
        except S3Error as e:
            log.error(f"S3 upload failed for {path}: {e}")
            uploaded = False
    return uploaded


def inputs_fingerprint(conn, collections: list[str]) -> str:
    """
    Hash everything a stage's output depends on: the items and the collections
    (content_hydrate merges a collection's base_item into its items), the code
    of this script, catalog_stats.py and tylertoo, and the env-set tiling.
    """
    items, colls = conn.execute(
        """
        SELECT
            (SELECT coalesce(md5(string_agg(
                        id || md5(content::text) || md5(ST_AsBinary(geometry)),
                        ',' ORDER BY id)), '')
             FROM pgstac.items WHERE collection = ANY(%(c)s)),
            (SELECT coalesce(md5(string_agg(id || md5(content::text), ',' ORDER BY id)), '')
             FROM pgstac.collections WHERE id = ANY(%(c)s))
        """,
        {"c": collections},
    ).fetchone()
    digest = hashlib.md5(f"{items},{colls}".encode())
    for source in (__file__, catalog_stats.__file__):
        digest.update(Path(source).read_bytes())
    digest.update(importlib.metadata.version("tylertoo").encode())
    digest.update(json.dumps([ZOOM_MIN, ZOOM_MAX, BBOX]).encode())
    return digest.hexdigest()


def is_fresh(marker: str, fingerprint: str) -> bool:
    """The marker was built from these inputs, today (UTC)."""
    client = _s3_client()
    if client is None:
        return False
    try:
        stat = client.stat_object(S3_BUCKET, marker)
    except S3Error:
        return False
    built_from = stat.metadata.get(f"x-amz-meta-{FINGERPRINT_KEY}")
    built_today = stat.last_modified.astimezone(UTC).date() == datetime.now(UTC).date()
    return built_from == fingerprint and built_today


if __name__ == "__main__":
    log.info(f"Starting global PMTiles generation (TEST_MODE={TEST_MODE})")

    # Stages run in ascending order of cost / descending order of
    # blast-radius-if-stale: cheap+critical artifacts land on S3 first
    # so a failure or timeout in a later stage never leaves a downstream
    # service without a fresh input.

    with connect(PG_DSN, autocommit=True) as conn:
        stats_fp = inputs_fingerprint(
            conn, catalog_stats.HOSTED + catalog_stats.FEDERATED
        )
        maps_fp = inputs_fingerprint(conn, FOOTPRINT_COLLECTIONS)

    # --- Stage 1: stats (small JSON, landing and statistics pages) ----
    if is_fresh(Path(OUTPUT_STATS).name, stats_fp):
        log.info("Stats inputs unchanged today; skipping stats.")
    else:
        uploads = write_stats()
        landing = uploads.pop("")
        # Upload every prefix before checking: a failure must not stop the rest.
        results = [upload_artifacts(a, prefix) for prefix, a in uploads.items()]
        ok = all(results)
        upload_artifacts(landing, metadata={FINGERPRINT_KEY: stats_fp} if ok else None)

    if is_fresh(Path(OUTPUT_FOOTPRINTS_PMTILES).name, maps_fp):
        log.info("Map inputs unchanged today; skipping density and footprints.")
        sys.exit(0)

    # --- Stage 2: density (small PMTiles, TMS-critical) ---------------
    if not Path(OUTPUT_DENSITY_PMTILES).exists():
        get_density_features()
        density_to_pmtiles()
    else:
        log.info(f"{OUTPUT_DENSITY_PMTILES} already exists, skipping density gen.")
    density_ok = upload_artifacts([(OUTPUT_DENSITY_PMTILES, "application/vnd.pmtiles")])

    # --- Stage 3: footprints (larger PMTiles, powers frontend) --------
    if not Path(OUTPUT_FOOTPRINTS_PMTILES).exists():
        get_footprint_features()
        footprints_to_pmtiles()
    else:
        log.info(f"{OUTPUT_FOOTPRINTS_PMTILES} already exists, skipping footprint gen.")
    upload_artifacts(
        [(OUTPUT_FOOTPRINTS_PMTILES, "application/vnd.pmtiles")],
        metadata={FINGERPRINT_KEY: maps_fp} if density_ok else None,
    )
