import { COLLECTION_ID, STAC_TITILER_URL } from "./constants";
import type { RawTileProperties } from "./types";

// PgSTAC resolves asset locations, so storage changes need no frontend update.
// Legacy footprints without an asset name use `visual`.
export function getTmsUrl(p: RawTileProperties): string | null {
  if (!p._id) return null;
  const asset = p.asset_name || "visual";
  const collection = p.collection || COLLECTION_ID;
  const base =
    `${STAC_TITILER_URL}/collections/${collection}/items/${p._id}` +
    `/tiles/WebMercatorQuad/{z}/{x}/{y}?assets=${asset}`;
  // Preserve STAC render hints for non-RGB data. Legacy items use nodata=0.
  return p.render_params ? `${base}&${p.render_params}` : `${base}&nodata=0`;
}

// Query param avoids browser cache conflict with sidebar <img> tags,
// which fetch the same thumbnail without CORS.
export function thumbUrl(url: string | null | undefined): string | null {
  return url ? `${url}?x-map=1` : null;
}

// Fetch the STAC item's bounds (WGS84) from TiTiler-PgSTAC. Used to
// bound the MapLibre raster source so we only request tiles where the
// image actually has data - prevents 404 floods when panning outside
// the image extent. Cached per item id in the caller's map.
//
// Cache entry shapes:
//   number[]          - resolved bounds, ready to use
//   "fetching"        - request in flight, dedupe
//   { failedAt: ms }  - last attempt failed, retry after COG_FAILURE_TTL
//
// See ItemBoundsCache below for the LRU wrapper.
export type ItemBoundsEntry = number[] | "fetching" | { failedAt: number };

export const COG_BOUNDS_CACHE_MAX = 500;
export const COG_BOUNDS_FAILURE_TTL_MS = 30_000;

// Small LRU with size cap. `insertion order = LRU order` in JS Maps,
// so we delete + re-set on read to promote entries. Cheap enough for
// the ~500-item budget; avoids pulling in an LRU dep.
export class ItemBoundsCache {
  private map = new Map<string, ItemBoundsEntry>();

  get(id: string): ItemBoundsEntry | undefined {
    const entry = this.map.get(id);
    if (entry === undefined) return undefined;
    // Refresh recency
    this.map.delete(id);
    this.map.set(id, entry);
    return entry;
  }

  set(id: string, entry: ItemBoundsEntry): void {
    if (this.map.has(id)) this.map.delete(id);
    this.map.set(id, entry);
    while (this.map.size > COG_BOUNDS_CACHE_MAX) {
      const oldest = this.map.keys().next().value;
      if (oldest === undefined) break;
      this.map.delete(oldest);
    }
  }

  delete(id: string): void {
    this.map.delete(id);
  }

  // A failed lookup is considered "cache miss" once its TTL expires so
  // a transient TiTiler blip doesn't permanently blank an item's TMS
  // overlay. Callers should treat this as "not cached, please fetch".
  isFresh(entry: ItemBoundsEntry): boolean {
    if (Array.isArray(entry)) return true;
    if (entry === "fetching") return true;
    return Date.now() - entry.failedAt < COG_BOUNDS_FAILURE_TTL_MS;
  }
}

// TileJSON of one item. titiler-pgstac 3.0 dropped the item `/bounds` route;
// tilejson.json carries the WGS84 [minx, miny, maxx, maxy] under `bounds` and
// the zoom range the item's resolution supports under `minzoom` / `maxzoom`.
function itemTileJsonUrl(
  itemId: string,
  collection: string | undefined,
  assetName: string | undefined,
): string {
  const asset = assetName || "visual";
  return (
    `${STAC_TITILER_URL}/collections/${collection || COLLECTION_ID}/items/${itemId}` +
    `/WebMercatorQuad/tilejson.json?assets=${asset}`
  );
}

// Zoom cap used when an item's own `maxzoom` cannot be read.
export const DEFAULT_MAX_ZOOM = 22;

// Full extent and highest native zoom level of an item, read from its TileJSON.
// Never rejects. A value is `null` when the request fails, times out or the
// value is not sensible, so callers can fall back to a default.
export async function fetchItemTileJson(
  itemId: string,
  collection: string | undefined,
  assetName: string | undefined,
): Promise<{ bounds: number[] | null; maxZoom: number | null }> {
  try {
    const res = await fetch(itemTileJsonUrl(itemId, collection, assetName), {
      signal: AbortSignal.timeout(5000),
    });
    const data = res.ok ? await res.json() : null;
    const maxzoom: unknown = data?.maxzoom;
    return {
      bounds: Array.isArray(data?.bounds) && data.bounds.length === 4 ? data.bounds : null,
      maxZoom:
        typeof maxzoom === "number" && Number.isInteger(maxzoom) && maxzoom > 0 && maxzoom <= 30
          ? maxzoom
          : null,
    };
  } catch {
    return { bounds: null, maxZoom: null };
  }
}

export function fetchItemBounds(
  cache: ItemBoundsCache,
  itemId: string,
  collection: string | undefined,
  assetName: string | undefined,
  onLoad: () => void,
  isUnmounted: () => boolean,
): void {
  const existing = cache.get(itemId);
  if (existing !== undefined && cache.isFresh(existing)) return;
  cache.set(itemId, "fetching");
  const url = itemTileJsonUrl(itemId, collection, assetName);
  fetch(url)
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => {
      if (isUnmounted()) return;
      if (Array.isArray(data?.bounds) && data.bounds.length === 4) {
        cache.set(itemId, data.bounds as number[]);
        onLoad();
      } else {
        cache.set(itemId, { failedAt: Date.now() });
      }
    })
    .catch(() => {
      if (isUnmounted()) return;
      cache.set(itemId, { failedAt: Date.now() });
    });
}
