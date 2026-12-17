# Global Mosaic Scripts

- `gen_coverage_vector.py`: the deployed job.
- `catalog_stats.py`: the statistics it publishes, and the counting rules.
- `archive/`: earlier attempts, kept for reference.

## What a run does

Each stage uploads to S3 before the next one starts. The cheapest go first, so
a late failure doesn't hold up the earlier files.

1. **Statistics** (~75 s, mostly the unique area and monthly series)
   - `stats.json` for the landing page
   - `stats/*.json` for the statistics page
   - `stats/history/<date>.json`, one snapshot per day
2. **`global-coverage.pmtiles`**, used by the browse map when zoomed out and by
   `global-tms`. Its `density` layer is a grid with image counts per cell.
3. **`global-data.pmtiles`**, used by the browse map and sidebar. Its
   `globalcoverage` layer has one footprint per image, with the metadata the
   frontend needs to avoid calling the STAC API.

Both maps cover z0-13. From z14, TiTiler serves the real imagery.

## When a run is skipped

A run stops early if nothing changed since the last complete build that day
(UTC). It compares a fingerprint stored on `global-data.pmtiles`, which covers:

- items: row count and `xmin`, the transaction that last wrote each row
- collections, the two scripts, and the collection, zoom and bbox settings

Other changes, such as a tylertoo upgrade, show up in the next daily rebuild.

## Tiling choices

- **Footprints are incomplete at low zoom.** They can't all fit in one tile, so
  some are dropped or merged. The frontend only shows them from
  `FOOTPRINT_MIN_ZOOM` (`frontend/src/browse/utils/constants.ts`) and uses the
  density grid below that.
- **tylertoo's thinning and simplification are off.** With the defaults, only
  ~1.8k of ~22k footprints survive at z8, which empties the sidebar.
- **The raw tile limit is 2 MB**, or roughly 500 KB gzipped. Don't remove it: a
  z0 tile with every footprint would be a multi-MB download of dots.
- **The density grid uses tippecanoe**, because it needs a `minzoom` and
  `maxzoom` per feature, which tylertoo 0.8.0 doesn't support. Set them in
  `tippecanoe` at the top level of the feature. Inside `properties` they are
  silently ignored, so every cell is drawn at every zoom and runs take hours.

## Archived scripts

Newest first:

- `gen_density_vector.py`: density grid only. Replaced by
  `gen_coverage_vector.py`, which adds the footprints.
- `gen_coverage_raster.py`: footprints as grey PNG tiles. Expensive to render,
  and less flexible for clients than vector tiles.
- `gen_mosaic_hybrid.py`: grey coverage at z0-10 and real imagery at z11-14,
  like konturio/oam-mosaic-map. Ran out of memory on a 2 CPU / 2 GB pod.
- `gen_mosaic_manual.py`: picks and stitches COGs in Python. Repeats what
  TiTiler does, with slower reads.
