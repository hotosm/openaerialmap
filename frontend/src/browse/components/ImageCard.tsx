import { useEffect, useId, useRef, useState } from "react";
import bbox from "@turf/bbox";
import type { ImageFeature } from "../utils/types";
import {
  COLLECTION_ID,
  STAC_BROWSER_URL,
  STAC_TITILER_URL,
  STAC_URL,
  collectionLabel,
} from "../utils/constants";
import { formatDate, formatPlatform, formatSensor } from "../utils/format";
import { triggerTilepack, type TilepackFormat } from "../utils/tilepack";
import { DEFAULT_MAX_ZOOM, fetchItemMaxZoom } from "../utils/tiles";

interface Props {
  feature: ImageFeature;
  onSelect: (f: ImageFeature | null) => void;
  isSelected: boolean;
}

// TiTiler-PgSTAC tile URL template for iD / JOSM handoff and the "Copy
// TMS" button. Uses the exact same endpoint MapLibre consumes for the
// full-res raster overlay (see utils/tiles.ts:getTmsUrl); editors read
// the `{z}/{x}/{y}` placeholders directly, no rewriting required.
//
// Mirror getTmsUrl exactly: append the baked render params (bidx/rescale/
// colormap/nodata) for non-RGB items so DEM/SAR/multispectral display
// correctly in editors too, and only fall back to nodata=0 (visual black
// border -> transparent) when there are none. A blanket nodata=0 would wrongly
// hole out valid zero samples (e.g. sea-level elevation).
function tmsTemplate(p: ImageFeature["properties"]): string {
  if (!p.id) return "";
  const base =
    `${STAC_TITILER_URL}/collections/${p.collection || COLLECTION_ID}/items/${p.id}` +
    `/tiles/WebMercatorQuad/{z}/{x}/{y}?assets=${p.assetName}`;
  return p.renderParams ? `${base}&${p.renderParams}` : `${base}&nodata=0`;
}

// STAC Browser (https://github.com/radiantearth/stac-browser) reads a
// remote catalog via `/external/<url without protocol>` and renders a
// rich metadata page for the item - useful for anything beyond the
// compact grid the sidebar can show. The OAM deployment uses history-
// mode routing (path segment, no `#/`), so the ingress rewrite handles
// the SPA route.
function stacBrowserItemUrl(itemId: string, collection: string): string {
  const stacHostPath = STAC_URL.replace(/^https?:\/\//, "");
  return `${STAC_BROWSER_URL}/external/${stacHostPath}/collections/${collection || COLLECTION_ID}/items/${itemId}`;
}

// One state machine per format. The button always presents as
// "Download <format>" - user does not need to know whether the
// archive already exists. Behind the scenes:
//   idle       -> nothing in flight; click POSTs to the packager
//   working    -> POST in flight; render spinner + "Generating..."
//   pending    -> POST returned 202 (worker still running); render
//                 spinner + "Generating..." and let the user re-click
//                 to re-check status (no background polling)
//   ready      -> URL known from a previous "ready" packager response;
//                 click just downloads without re-POSTing
//   error      -> last request failed; button offers a retry
function formatWait(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.ceil(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest ? `${hours}h ${rest} min` : `${hours}h`;
}

type TilepackState =
  | { kind: "idle" }
  | { kind: "working" }
  | { kind: "pending" }
  | { kind: "ready"; url: string }
  | { kind: "error"; message: string };

export default function ImageCard({ feature, onSelect, isSelected }: Props) {
  const [isExpanded, setIsExpanded] = useState(isSelected);
  const [copyFeedback, setCopyFeedback] = useState<string | null>(null);
  const moreActionsId = useId();
  const [pmtilesState, setPmtilesState] = useState<TilepackState>({
    kind: "idle",
  });
  const [mbtilesState, setMbtilesState] = useState<TilepackState>({
    kind: "idle",
  });
  const cardRef = useRef<HTMLDivElement | null>(null);
  // Guards the tilepack POST callback: cards unmount when the sidebar
  // pages or the user pans away, so a resolving fetch can otherwise
  // call setState on a dead component.
  const unmountedRef = useRef(false);
  useEffect(() => {
    unmountedRef.current = false;
    return () => {
      unmountedRef.current = true;
    };
  }, []);
  // Track previous selection in state (not a ref - see
  // react-hooks/refs) so we can reset local expansion when the prop
  // flips. Users can still toggle "Show/Hide Details" mid-selection.
  const [prevSelected, setPrevSelected] = useState(isSelected);

  if (isSelected !== prevSelected) {
    setPrevSelected(isSelected);
    setIsExpanded(isSelected);
  }

  // Scroll-into-view is a DOM side effect, so it stays in useEffect.
  useEffect(() => {
    if (!isSelected) return;
    const t = setTimeout(() => {
      cardRef.current?.scrollIntoView({
        behavior: "smooth",
        block: "center",
      });
    }, 100);
    return () => clearTimeout(t);
  }, [isSelected]);

  const p = feature.properties;

  // Fire (or re-check) a canonical tilepack build. When the packager
  // reports ready we open the archive URL so the user's click behaves
  // like a real download - no extra "click again to download" step.
  const runTilepack = async (format: TilepackFormat) => {
    if (!p.id) return;
    const setState = format === "pmtiles" ? setPmtilesState : setMbtilesState;
    setState({ kind: "working" });
    try {
      const res = await triggerTilepack(p.id, format);
      if (unmountedRef.current) return;
      if (res.status === "ready" && res.url) {
        setState({ kind: "ready", url: res.url });
        window.open(res.url, "_blank", "noopener,noreferrer");
      } else if (res.status === "started" || res.status === "in_progress") {
        setState({ kind: "pending" });
      } else if (res.status === "rate_limited" || res.status === "busy") {
        // Both are 429 and retryable; neither carries a message.
        const wait = res.retry_after ?? 30;
        setState({
          kind: "error",
          message:
            res.status === "busy"
              ? `Packager is busy. Try again in ${wait}s.`
              : `Rate limited. Try again in ${wait}s.`,
        });
      } else {
        // Failed Jobs cannot be retried until their TTL expires.
        const failure = res.message || `Request failed (${res.httpStatus}).`;
        setState({
          kind: "error",
          message: res.retry_after
            ? `${failure} Retry available in ${formatWait(res.retry_after)}.`
            : failure,
        });
      }
    } catch (err) {
      if (unmountedRef.current) return;
      setState({
        kind: "error",
        message: err instanceof Error ? err.message : "Request failed.",
      });
    }
  };

  const stop = (e: React.MouseEvent) => e.stopPropagation();
  const handleCopy = async (e: React.MouseEvent, text: string, feedbackId: string) => {
    e.stopPropagation();
    try {
      await navigator.clipboard.writeText(text);
      setCopyFeedback(feedbackId);
    } catch {
      setCopyFeedback(`${feedbackId}-failed`);
    }
    setTimeout(() => setCopyFeedback(null), 2000);
  };

  const copyLabel = (feedbackId: string, defaultLabel: string) => {
    if (copyFeedback === feedbackId) return "Copied!";
    if (copyFeedback === `${feedbackId}-failed`) return "Copy failed";
    return defaultLabel;
  };

  const shareUrl = () => {
    const url = new URL(window.location.href);
    if (p.id) url.searchParams.set("selected_id", p.id);
    return url.toString();
  };

  // JOSM Remote Control: `url` must be a plain template (no `tms[22]:` prefix,
  // see #336) and the last parameter. `bounds` (minlat,minlon,maxlat,maxlon)
  // stops JOSM requesting tiles outside the footprint. `max_zoom` is the item's
  // own TileJSON `maxzoom`, so JOSM neither stops short of the image's native
  // detail nor over-zooms past it; it falls back to 22 if that can't be read.
  const handleOpenJosm = async (e: React.MouseEvent) => {
    e.stopPropagation();
    const url = tmsTemplate(p);
    const title = `OAM - ${p.title || p.id}`;
    const [left, bottom, right, top] = bbox(feature);
    const maxZoom = (await fetchItemMaxZoom(p.id, p.collection, p.assetName)) ?? DEFAULT_MAX_ZOOM;
    const josm = "http://127.0.0.1:8111";
    const zoomUrl = `${josm}/zoom?left=${left}&right=${right}&top=${top}&bottom=${bottom}`;
    const imageryUrl =
      `${josm}/imagery?type=tms&max_zoom=${maxZoom}&bounds=${bottom},${left},${top},${right}` +
      `&title=${encodeURIComponent(title)}&url=${encodeURIComponent(url)}`;
    try {
      await fetch(zoomUrl);
      const res = await fetch(imageryUrl);
      if (!res.ok) throw new Error(`JOSM returned ${res.status}`);
    } catch {
      alert(
        "Could not connect to JOSM. Make sure JOSM is running and 'Remote Control' is enabled.",
      );
    }
  };

  const handleOpenId = (e: React.MouseEvent) => {
    e.stopPropagation();
    const url = tmsTemplate(p);
    const featureBbox = bbox(feature);
    const centerX = (featureBbox[0] + featureBbox[2]) / 2;
    const centerY = (featureBbox[1] + featureBbox[3]) / 2;
    const zoom = 16;
    const backgroundParam = `custom:${url}`;
    const idUrl = `https://www.openstreetmap.org/edit?editor=id#map=${zoom}/${centerY}/${centerX}&background=${encodeURIComponent(
      backgroundParam,
    )}`;
    window.open(idUrl, "_blank");
  };

  return (
    <div
      ref={cardRef}
      onClick={() => onSelect(feature)}
      className={`group border-b transition-all duration-200 relative ${
        isSelected
          ? "bg-white border-l-4 border-l-cyan-500 shadow-md my-2 rounded-r-md"
          : "border-gray-100 bg-white hover:bg-gray-50 border-l-4 border-l-transparent"
      }`}
    >
      <span className="sr-only" aria-live="polite" aria-atomic="true">
        {copyFeedback
          ? copyFeedback.endsWith("-failed")
            ? `Could not copy the ${copyFeedback.startsWith("link") ? "link" : "TMS URL"}. Try again.`
            : `${copyFeedback === "link" ? "Link" : "TMS URL"} copied to clipboard.`
          : ""}
      </span>
      {isSelected && (
        // Prominent deselect affordance. When an image is selected the
        // map fades non-selected footprints, so the user needs an
        // obvious way back to the unfiltered view. Dark circle with a
        // white glyph reads clearly against both the white card and
        // the image thumbnail below it. Also see Browse.tsx for the
        // Escape-key shortcut.
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            onSelect(null);
          }}
          className="absolute top-2 right-2 w-8 h-8 flex items-center justify-center bg-gray-900 text-white hover:bg-cyan-600 rounded-full z-10 cursor-pointer shadow-md transition-colors ring-2 ring-white"
          title="Deselect image (Esc)"
          aria-label="Deselect image"
        >
          <wa-icon name="xmark" variant="solid" auto-width />
        </button>
      )}

      <div className="p-4">
        <div className="aspect-video bg-gray-100 rounded-md mb-3 overflow-hidden relative border border-gray-200 shadow-inner">
          {p.thumbnail ? (
            <img
              src={p.thumbnail}
              alt="Preview"
              className="w-full h-full object-cover"
              loading="lazy"
            />
          ) : (
            <div className="flex items-center justify-center h-full text-gray-400 text-xs">
              No Preview
            </div>
          )}
        </div>

        <div className="flex justify-between items-start gap-2 pr-6">
          <h3
            className={`font-bold text-sm leading-tight ${
              isSelected ? "text-cyan-700" : "text-gray-800"
            }`}
          >
            {p.title}
          </h3>
        </div>

        <div className="flex items-center gap-2 text-xs text-gray-500 mt-2 flex-wrap">
          <span className="font-medium text-gray-700">{formatDate(p.date)}</span>
          <span className="text-gray-300">•</span>
          <span className="truncate max-w-[130px]" title={p.provider}>
            {p.provider}
          </span>
          <span className="ml-auto flex items-center gap-1 shrink-0">
            {p.ownerName && (
              <span
                className="px-2 py-0.5 rounded-full border border-amber-200 bg-amber-50 text-[10px] font-medium text-amber-800"
                title="Owner"
              >
                {p.ownerName}
              </span>
            )}
            <span
              className="px-2 py-0.5 rounded-full border border-gray-200 bg-gray-50 text-[10px] font-medium tracking-wide text-gray-600 uppercase"
              title={`STAC source: ${p.collection}`}
            >
              {collectionLabel(p.collection)}
            </span>
          </span>
        </div>

        <div className="flex items-center gap-2 mt-3 pt-3 border-t border-gray-100">
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              setIsExpanded((v) => !v);
            }}
            className="flex-1 text-xs font-semibold text-gray-500 hover:text-cyan-600 flex items-center justify-center gap-1 py-1.5 transition-colors cursor-pointer"
          >
            {isExpanded ? "Hide Details" : "Show Details"}
            <wa-icon
              name={isExpanded ? "chevron-up" : "chevron-down"}
              variant="solid"
              auto-width
              class="text-[10px]"
            />
          </button>
          {p.uuid && (
            <wa-button
              size="s"
              variant="brand"
              appearance="filled"
              class="flex-1"
              onClick={(e) => {
                e.stopPropagation();
                window.open(p.uuid!, "_blank", "noopener,noreferrer");
              }}
            >
              <wa-icon slot="start" name="download" variant="solid" />
              GeoTIFF
            </wa-button>
          )}
          <wa-button
            size="s"
            appearance="outlined"
            class="flex-1"
            onClick={(e) => handleCopy(e, tmsTemplate(p), "tms")}
          >
            <wa-icon slot="start" name="copy" variant="regular" />
            {copyLabel("tms", "TMS")}
          </wa-button>
        </div>
      </div>

      {isExpanded && (
        <div className="bg-gray-50 px-4 py-4 text-xs border-t border-gray-100 text-gray-600">
          <div className="mb-4 pb-3 border-b border-gray-200">
            <div className="flex items-center justify-between mb-2">
              <span className="text-[10px] font-semibold text-gray-400 uppercase tracking-wider">
                Image actions
              </span>
              <button
                type="button"
                className="flex items-center gap-1 rounded-sm text-xs font-semibold text-cyan-600 transition-colors cursor-pointer hover:text-cyan-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-cyan-600"
                onClick={(e) => handleCopy(e, shareUrl(), "link")}
              >
                <wa-icon
                  name="link"
                  variant="solid"
                  auto-width
                  class="text-[11px]"
                  aria-hidden="true"
                />
                {copyLabel("link", "Copy link")}
              </button>
            </div>
            <div className="flex gap-2">
              <wa-button size="s" appearance="outlined" class="flex-1" onClick={handleOpenId}>
                Open iD Editor
              </wa-button>
              <wa-button
                id={moreActionsId}
                size="s"
                appearance="outlined"
                title="More options"
                aria-label="More options"
                onClick={stop}
              >
                <wa-icon name="ellipsis" variant="solid" />
              </wa-button>
            </div>
            <wa-popover for={moreActionsId} placement="bottom-end" onClick={stop}>
              <div className="flex flex-col gap-2">
                <wa-button size="s" appearance="outlined" class="flex-1" onClick={handleOpenJosm}>
                  Open JOSM
                </wa-button>
                <TilepackButton
                  format="pmtiles"
                  state={pmtilesState}
                  onGenerate={() => runTilepack("pmtiles")}
                />
                <TilepackButton
                  format="mbtiles"
                  state={mbtilesState}
                  onGenerate={() => runTilepack("mbtiles")}
                />
              </div>
            </wa-popover>
            {(pmtilesState.kind === "pending" || mbtilesState.kind === "pending") && (
              <p className="text-[11px] leading-snug text-gray-500">
                This can take a few minutes for large images. Click the button again to check
                status; no need to wait on this page.
              </p>
            )}
            {pmtilesState.kind === "error" && (
              <wa-callout variant="danger" size="s" class="text-[11px] leading-snug">
                PMTiles: {pmtilesState.message}
              </wa-callout>
            )}
            {mbtilesState.kind === "error" && (
              <wa-callout variant="danger" size="s" class="text-[11px] leading-snug">
                MBTiles: {mbtilesState.message}
              </wa-callout>
            )}
          </div>
          <div className="grid grid-cols-2 gap-y-3 gap-x-4">
            <div>
              <span className="block text-[10px] uppercase text-gray-400 font-bold">
                Platform Type
              </span>
              {formatPlatform(p.platform)}
            </div>
            <div>
              <span className="block text-[10px] uppercase text-gray-400 font-bold">Sensor</span>
              {formatSensor(p.sensor)}
            </div>
            <div>
              <span className="block text-[10px] uppercase text-gray-400 font-bold">
                GSD (Resolution)
              </span>
              {p.gsd}
            </div>
            <div>
              <span className="block text-[10px] uppercase text-gray-400 font-bold">File Size</span>
              {p.file_size || "Unknown"}
            </div>
            <div>
              <span className="block text-[10px] uppercase text-gray-400 font-bold">License</span>
              <a
                href="https://creativecommons.org/licenses/"
                target="_blank"
                rel="noreferrer"
                className="hover:underline hover:text-cyan-600 truncate block"
                title={p.license}
              >
                {p.license}
              </a>
            </div>
            <div className="min-w-0">
              <span className="block text-[10px] uppercase text-gray-400 font-bold">ID</span>
              <span
                className="font-mono text-[10px] text-gray-500 block truncate select-all cursor-text bg-gray-100 px-1 rounded"
                title={p.id}
              >
                {p.id}
              </span>
            </div>
          </div>
          {p.id && (
            <div className="mt-4 pt-3 border-t border-gray-200 text-right">
              <a
                href={stacBrowserItemUrl(p.id, p.collection)}
                target="_blank"
                rel="noopener noreferrer"
                onClick={stop}
                className="text-[11px] font-semibold text-cyan-700 hover:text-cyan-800 hover:underline inline-flex items-center gap-1"
              >
                Open in STAC Browser
                <span aria-hidden="true">→</span>
              </a>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

interface TilepackButtonProps {
  format: TilepackFormat;
  state: TilepackState;
  onGenerate: () => void;
}

function TilepackButton({ format, state, onGenerate }: TilepackButtonProps) {
  const label = format === "pmtiles" ? "PMTiles" : "MBTiles";

  // Ready: we already have a URL (either from an earlier "ready"
  // response in this session, or the packager returned 200 on the
  // triggering click). Open in a new tab so the browser handles
  // download semantics.
  if (state.kind === "ready") {
    return (
      <wa-button
        size="s"
        variant="brand"
        appearance="filled"
        class="flex-1"
        onClick={(e) => {
          e.stopPropagation();
          window.open(state.url, "_blank", "noopener,noreferrer");
        }}
      >
        <wa-icon slot="start" name="download" variant="solid" />
        {label}
      </wa-button>
    );
  }

  // Working (POST in flight) or pending (server returned 202) both
  // show the spinner. Pending is still clickable so the user can
  // re-check without waiting on background polling.
  if (state.kind === "working" || state.kind === "pending") {
    const disabled = state.kind === "working";
    return (
      <wa-button
        size="s"
        variant="warning"
        appearance="outlined"
        class="flex-1"
        disabled={disabled}
        onClick={(e) => {
          e.stopPropagation();
          if (!disabled) onGenerate();
        }}
        title={state.kind === "pending" ? "Still generating - click to check status" : undefined}
      >
        <wa-spinner slot="start" style={{ fontSize: "0.875rem" }} />
        Generating…
      </wa-button>
    );
  }

  // Idle or error. Error surfaces a danger-variant button; the
  // accompanying message is rendered by the parent below the button
  // row.
  const errored = state.kind === "error";
  return (
    <wa-button
      size="s"
      variant={errored ? "danger" : "neutral"}
      appearance="outlined"
      class="flex-1"
      onClick={(e) => {
        e.stopPropagation();
        onGenerate();
      }}
    >
      <wa-icon slot="start" name="download" variant="solid" />
      {label}
    </wa-button>
  );
}
