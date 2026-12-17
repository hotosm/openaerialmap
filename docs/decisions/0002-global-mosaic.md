# Pre-render a global coverage mosaic as PMTiles from STAC metadata

## Context and Problem Statement

We need a way for the frontend (and any downstream client) to answer
"where is imagery available worldwide?" without hitting the STAC API
for every pan or zoom.

- OAM has ~21k images spread globally, and this grows over time.
- Fetching every footprint from the API on each viewport change would
  overload the STAC database and feel slow.
- Other clients (QGIS, scripts) also want one cheap endpoint for global
  coverage.

The STAC catalogue already has the footprint and metadata of every image,
so the coverage layer can be derived from it.

### "Mosaic" in this MADR

- A **raster mosaic** stitches the pixels of many images into one. The
  previous OAM stack tried this server-side, and TiTiler still does it on
  demand at high zoom (MADR 0003).
- A **vector coverage layer** has no pixels, only each image's footprint
  and metadata. Clients use it to show where imagery is, then load the
  real tiles for an image.

This MADR is about the second.

## Considered Options

- **Aggregate on the client from the STAC API on the fly**: query cost
  grows with the viewport, and world zoom becomes unusable.
- **Server-side vector tile API from PostGIS**: another live service
  to run, and each tile still goes through the database.
- **Pre-render a global raster mosaic** (e.g. `gen_mosaic_hybrid.py`):
  expensive to build, and runs out of memory on small pods. It adds
  nothing at world zoom, and TiTiler already covers high zoom (MADR 0003).
- **Pre-render vector PMTiles derived from STAC footprints**: build
  once and serve static objects from S3.

## Decision Outcome

Build a **vector** coverage layer as PMTiles in a Kubernetes CronJob, and
upload it to S3 for public read. The job (`backend/global-mosaic/`) reads
footprints from pgSTAC and writes two files, both for z0-13:

1. **`global-coverage.pmtiles`**: a grid with the number of images in each
   cell, built with [tippecanoe](https://github.com/felt/tippecanoe). It
   shows where imagery is when zoomed out. `global-tms` also serves it to
   clients that can't read PMTiles (e.g. QGIS). MADR 0009 covers how it
   works across collections.
2. **`global-data.pmtiles`**: a footprint per image with its metadata, built
   with [tylertoo](https://github.com/geoparquet-io/tylertoo). The frontend
   uses it for outlines, the sidebar and filters, without STAC API calls.

From z14, the frontend and `global-tms` use TiTiler for the real imagery.

There are two files because the grid is small and complete at world zoom,
while the footprints are much larger and incomplete there. Clients only
download the one they need.

The same job publishes the catalog statistics as JSON, for the landing and
statistics pages.

It runs every 15 minutes, but only rebuilds if something changed or it's
the first run of the day (UTC). Any change rebuilds both the statistics
and the maps. `backend/global-mosaic/scripts/README.md` has the details.

### Consequences

- ✅ Cheap to serve: static files on S3, with no database load per request.
- ✅ Fast for clients: they only download the tiles they need.
- ✅ The catalogue stays the source of truth, and the files can be rebuilt
  from it at any time.
- ✅ Cheap to build: it only reads footprints and metadata, not imagery.
- ❌ Not real-time. New imagery shows up after the next run, up to ~15
  minutes later. Fine for a coverage map.
- ❌ The last-7/30-day map filters can be up to a day behind when nothing
  else changes.
- ❌ Footprints are incomplete at low zoom, to keep tiles small. The frontend
  shows the grid there instead.
- ❌ No real imagery in these files. For that, clients need TiTiler
  (MADR 0003).
