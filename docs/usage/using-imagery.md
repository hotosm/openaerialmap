# Using OAM Imagery

Three ways to pull OAM imagery into another application, depending on
what you need.

All endpoints below send `Access-Control-Allow-Origin: *`, including on
redirects, so they work from browser JavaScript.

> The old `tiles.openaerialmap.org` service is deprecated. It does not
> send CORS headers on its redirect, so it fails in clients that fetch
> tiles with `fetch()` (Rapid, for example). Use the URLs below instead.

## Global mosaic TMS

A plain XYZ raster endpoint for clients that can't read PMTiles, such as
QGIS, JOSM and iD:

```text
https://global.imagery.hotosm.org/{z}/{x}/{y}.png
```

- z0-13 renders the coverage grid, squares labelled with the number of
  images in each cell.
- z14+ redirects to TiTiler and serves the real imagery.

## Global coverage PMTiles

For clients that support PMTiles, read the coverage archive directly.
This avoids the raster round trip and lets you restyle the footprints:

```text
https://s3.amazonaws.com/oin-hotosm-prod/global-coverage.pmtiles
```

The archive has a single vector layer, `density`, covering z0-13. Each
feature is a grid square with an image count.

In MapLibre, register the PMTiles protocol first:

```js
import { Protocol } from "pmtiles";

maplibregl.addProtocol("pmtiles", new Protocol().tile);

map.addSource("oam-coverage", {
  type: "vector",
  url: "pmtiles://https://s3.amazonaws.com/oin-hotosm-prod/global-coverage.pmtiles",
});
```

The archive is regenerated every 15 minutes.

## Tiles for one image

To render a single image rather than the mosaic, use the per-item TiTiler
endpoint with that image's STAC item ID:

```text
https://tiles.imagery.hotosm.org/raster/collections/openaerialmap/items/{item_id}/tiles/WebMercatorQuad/{z}/{x}/{y}?assets=visual
```

For example, the Freetown 2025 dataset:

```text
https://tiles.imagery.hotosm.org/raster/collections/openaerialmap/items/68beefef128fd7aac0cd73ec/tiles/WebMercatorQuad/{z}/{x}/{y}?assets=visual&nodata=0
```

Add `&nodata=0` for older images, which have black borders otherwise.

To find an item ID, search the catalog in
[STAC Browser](https://api.imagery.hotosm.org/browser/) or query
`https://api.imagery.hotosm.org/stac/search` directly. The ID is the last
part of the item URL.

To combine a few specific images into one layer, use the mosaic endpoint
with a comma separated `ids` list instead:

```text
https://tiles.imagery.hotosm.org/raster/collections/openaerialmap/tiles/WebMercatorQuad/{z}/{x}/{y}?ids=68beefef128fd7aac0cd73ec,688666a220cfbaea039c043b&assets=visual
```

The same endpoint accepts `bbox` and `datetime` filters. See the
[API docs](https://hotosm.github.io/swagger/?url=https://api.imagery.hotosm.org/raster/api)
for the full parameter list.

## PMTiles for one image

Some items also carry a `pmtiles` asset, a pre-rendered raster archive of
that single image. Check the item's assets for the `pmtiles` key and use
its `href`, `minzoom` and `maxzoom`.

If the asset isn't there yet, ask the packager to build it either
via the web UI, or a terminal:

```bash
curl -X POST "https://packager.imagery.hotosm.org/tilepacks/{item_id}?format=pmtiles"
```

It returns 202 while the worker runs and 200 with the URL once the
archive is on S3 and registered in STAC.

With the PMTiles protocol registered as above, add it as a raster source:

```js
map.addSource("oam-image", {
  type: "raster",
  url: "pmtiles://<pmtiles asset href>",
  tileSize: 256,
});

map.addLayer({ id: "oam-image", type: "raster", source: "oam-image" });
```

## Opening downloads in QGIS

The image card in browse offers three files per image. Which one to use
in QGIS depends on what you need:

- **Download GeoTIFF** (`.tif`): the item's `visual` asset, a Cloud
  Optimized GeoTIFF in the imagery's own CRS.
- **PMTiles** (`.pmtiles`): tiles for the item in a single archive, read
  by web clients over HTTP range requests.
- **MBTiles** (`.mbtiles`): the same tiles in an SQLite-based archive
  that desktop GIS reads natively.

PMTiles and MBTiles are generated on demand, so the first click can
take a minute for large images. Click the button again to check status.

### GeoTIFF

Drag the file onto the map canvas, or use
**Layer > Add Layer > Add Raster Layer**. QGIS reads the CRS stored in
the file, often UTM for drone orthophotos, and reprojects it to the
project CRS on the fly.

### MBTiles

Drag the file onto the map canvas, or add it with
**Layer > Add Layer > Add Raster Layer**. The tiles are Web Mercator
(EPSG:3857); QGIS reprojects them if your project uses another CRS.

### PMTiles

PMTiles is meant for static hosting and browser clients rather than
desktop GIS. Many QGIS builds ship an older GDAL that cannot read raster
PMTiles yet, so use the MBTiles download instead. It contains the same
tiles.

### TMS instead of a download

If you want the imagery as a basemap layer rather than a file, add the
[global mosaic TMS](#global-mosaic-tms) connection: in the Browser
panel, right-click **XYZ Tiles > New Connection**, then use the URL
above.
