import { useEffect, useMemo, useState } from "react";
import type { Map as MapLibreMap } from "maplibre-gl";
import SiteHeader from "../SiteHeader";
import { useAuthUser } from "../auth";
import Map from "./components/Map";
import Sidebar from "./components/Sidebar";
import MapFilterBar from "./components/MapFilterBar";
import Toolbar from "./components/Toolbar";
import ViewTabs from "./components/ViewTabs";
import type { Basemap } from "./utils/basemaps";
import MiniMap from "./components/MiniMap";
import { useMyImagery, type MyImagery } from "./useMyImagery";
import { useOwners, type Owner, type Owners } from "./useOwners";
import { UPLOADER_URL } from "./utils/constants";
import { matchesFilters } from "./utils/filters";
import { toImageFeature } from "./utils/format";
import type { BrowseMode, Filters, ImageFeature, RawFeature } from "./utils/types";
import { EMPTY_FILTERS } from "./utils/types";
import { footprintBbox, type BBox } from "./utils/geo";
import {
  readInitialFilters,
  readInitialMode,
  readSelectedId,
  writeFilters,
  writeMode,
  writeSelectedId,
} from "./utils/url";

// Filters apply to the pages loaded so far, so say so while more remain.
function myImageryHeader(mine: MyImagery, shown: number): string {
  if (mine.loading) return "Loading your imagery";
  if (mine.error) return "Your imagery";
  const total = mine.features.length;
  const count = mine.hasMore ? `${total}+` : `${total}`;
  if (shown === total) return `${count} image${total === 1 && !mine.hasMore ? "" : "s"}`;
  return `${shown} of ${count} match the filters`;
}

function MyImageryEmpty({ mine }: { mine: MyImagery }) {
  if (mine.loading) {
    return (
      <p className="flex items-center justify-center gap-2 text-gray-500 py-8">
        <wa-spinner /> Loading your imagery…
      </p>
    );
  }
  if (mine.error) {
    return (
      <div className="px-2 py-6 space-y-3">
        <wa-callout variant="danger" size="s" class="text-xs">
          Could not load your imagery ({mine.error}). Try again, or reload the page if it keeps
          failing.
        </wa-callout>
        <wa-button size="s" appearance="outlined" class="w-full" onClick={mine.retry}>
          Try again
        </wa-button>
      </div>
    );
  }
  if (mine.features.length > 0) {
    // Filters apply to the loaded pages, so more may still match.
    return (
      <div className="space-y-4">
        <p className="text-center text-gray-500 py-8 px-6">
          None of your imagery loaded so far matches the filters. Clear the filters or load more.
        </p>
        <MyImageryMore mine={mine} />
      </div>
    );
  }
  return (
    <div className="text-center text-gray-500 py-8 px-6 space-y-4">
      <p>
        Imagery you upload while signed in to your HOT account, or publish for one of your
        organisations, will appear here.
      </p>
      <wa-button size="s" variant="brand" appearance="filled" href={UPLOADER_URL}>
        Upload imagery
      </wa-button>
    </div>
  );
}

function MyImageryMore({ mine }: { mine: MyImagery }) {
  if (!mine.hasMore) return null;
  return (
    <div className="space-y-2">
      <wa-button
        appearance="outlined"
        size="s"
        class="w-full"
        loading={mine.loadingMore}
        onClick={mine.loadMore}
      >
        Load more of your imagery
      </wa-button>
      {mine.moreError && (
        <wa-callout variant="danger" size="s" class="text-xs">
          Could not load more ({mine.moreError}). Try again.
        </wa-callout>
      )}
    </div>
  );
}

// Login has to answer before the search can run, so its state comes first.
function withAccount(mine: MyImagery, account: Owners): MyImagery {
  if (account.error) return { ...mine, loading: false, error: account.error, retry: account.retry };
  if (account.loading) return { ...mine, loading: true };
  return mine;
}

// Narrows My imagery to one owner. Shown only to members of an organisation.
function OwnerSelect({
  owners,
  value,
  onChange,
}: {
  owners: Owner[];
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <label className="flex items-center gap-2 px-4 py-2 bg-white border-b border-gray-200 text-xs font-semibold text-gray-600">
      Owner
      <select
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className="flex-1 min-w-0 rounded border border-gray-300 bg-white px-2 py-1 text-xs font-normal text-gray-800 cursor-pointer"
      >
        <option value="">You and your organisations</option>
        {owners.map((o) => (
          <option key={o.id} value={o.id}>
            {o.name}
          </option>
        ))}
      </select>
    </label>
  );
}

export default function Browse() {
  const user = useAuthUser();
  const account = useOwners(user);
  const { ownerIds } = account;
  // "" lists every owner; a choice no longer on offer falls back to that.
  const [ownerChoice, setOwnerChoice] = useState("");
  const ownerScope = ownerChoice && ownerIds?.includes(ownerChoice) ? ownerChoice : "";
  const listedOwners = ownerScope ? [ownerScope] : ownerIds;
  const [mode, setMode] = useState<BrowseMode>(readInitialMode);
  // A `view=mine` link opened while signed out shows all imagery instead.
  const showingMine = mode === "mine" && user !== null;
  const search = useMyImagery(showingMine ? listedOwners : null);
  const mine = withAccount(search, account);

  const [features, setFeatures] = useState<ImageFeature[]>([]);
  const [seenCollections, setSeenCollections] = useState<string[]>([]);
  const [selectedFeature, setSelectedFeature] = useState<ImageFeature | null>(null);
  const [mapBbox, setMapBbox] = useState<BBox | null>(null);

  const [mapInstance, setMapInstance] = useState<MapLibreMap | null>(null);
  const [mapCenter, setMapCenter] = useState<[number, number]>([0, 20]);
  const [mapBounds, setMapBounds] = useState<BBox | null>(null);

  // One-shot restore of ?selected_id, from whichever list carries it first:
  // the viewport (see handleFeaturesUpdate) or My imagery (below). It waits
  // for the Item itself, since the viewport usually answers before the search
  // and a fresh upload is not on the PMTiles yet. State rather than a ref so
  // the render-time check stays lint-clean.
  const [urlSelectedId] = useState(readSelectedId);
  const [urlSelectionDone, setUrlSelectionDone] = useState(!urlSelectedId);

  const [previewsEnabled, setPreviewsEnabled] = useState(true);
  const [hoveredFeatureId, setHoveredFeatureId] = useState<string | null>(null);
  const [basemap, setBasemap] = useState<Basemap>("light");
  const [sidebarOpen, setSidebarOpen] = useState(true);

  const [filters, setFilters] = useState<Filters>(() => {
    const f = readInitialFilters();
    return { ...EMPTY_FILTERS, ...f };
  });

  const handleSelectFeature = (feature: ImageFeature | null) => {
    // A choice made before the restore fires wins over the URL.
    setUrlSelectionDone(true);
    setSelectedFeature(feature);
    writeSelectedId(feature ? feature.properties.id : null);
    // On mobile the list covers the map, so reveal the selected image.
    if (feature && window.matchMedia("(max-width: 767px)").matches) {
      setSidebarOpen(false);
    }
  };

  // Escape deselects. The selected footprint fades surrounding
  // imagery, so users need a keyboard escape hatch as well as the
  // card X button.
  useEffect(() => {
    if (!selectedFeature) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") handleSelectFeature(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selectedFeature]);

  // Handle features arriving from the map. Also handles the one-shot
  // URL restore: if the incoming URL had ?selected_id and we haven't
  // restored yet, look for it in this batch and select it. Doing this
  // in the callback (rather than a features-watching effect) keeps the
  // setState out of an effect body - see react-hooks/set-state-in-effect.
  const handleFeaturesUpdate = (newFeatures: ImageFeature[]) => {
    setFeatures(newFeatures);
    if (!urlSelectionDone) {
      const feat = newFeatures.find((f) => f.properties.id === urlSelectedId);
      if (feat) {
        setUrlSelectionDone(true);
        setSelectedFeature(feat);
      }
    }
  };

  const handleFilterChange = (newFilters: Filters) => {
    setFilters(newFilters);
    writeFilters(newFilters);
  };

  const handleModeChange = (next: BrowseMode) => {
    setMode(next);
    writeMode(next);
  };

  // The filter bar applies to My imagery too, on the client. Memoised because
  // Map re-sends its GeoJSON source whenever this identity changes.
  const myFeatures = useMemo<RawFeature[] | null>(
    () => (showingMine ? mine.features.filter((f) => matchesFilters(f.properties, filters)) : null),
    [showingMine, mine.features, filters],
  );
  const myCards = (myFeatures ?? []).map((f) => {
    const card = toImageFeature(f.geometry, f.properties);
    const owner = account.owners?.find((o) => o.id === card.properties.ownerId);
    return owner ? { ...card, properties: { ...card.properties, ownerName: owner.name } } : card;
  });

  // The My imagery half of the ?selected_id restore. Its list arrives from
  // the search, not the map, so the check runs here; setState during render
  // short-circuits once done, the pattern Sidebar.tsx uses.
  if (!urlSelectionDone) {
    const feat = myCards.find((f) => f.properties.id === urlSelectedId);
    if (feat) {
      setUrlSelectionDone(true);
      setSelectedFeature(feat);
    }
  }

  const handleLocationSelect = (bbox: BBox) => setMapBbox(bbox);

  const handleMapMoveEnd = (_bbox: BBox, center: [number, number], exactBounds: BBox) => {
    setMapCenter(center);
    setMapBounds(exactBounds);
  };

  // Accumulate collections so filtering and panning cannot remove source options.
  const handleCollectionsUpdate = (ids: string[]) => {
    setSeenCollections((prev) => {
      const next = new Set(prev);
      let changed = false;
      for (const c of ids) {
        if (!next.has(c)) {
          next.add(c);
          changed = true;
        }
      }
      return changed ? Array.from(next).sort() : prev;
    });
  };

  return (
    <div className="flex flex-col h-screen overflow-hidden">
      <SiteHeader />

      <div className="relative flex flex-1 w-full min-h-0 bg-gray-100 font-sans">
        <div
          className={`absolute inset-y-0 left-0 z-40 flex h-full w-96 max-w-[85vw] flex-col border-r border-gray-200 bg-white shadow-xl transition-transform duration-200 motion-reduce:transition-none md:static md:z-auto md:w-96 md:max-w-none md:translate-x-0 ${
            sidebarOpen ? "translate-x-0" : "-translate-x-full"
          }`}
        >
          {user && <ViewTabs mode={showingMine ? "mine" : "all"} onChange={handleModeChange} />}
          {showingMine && account.owners && account.owners.length > 1 && (
            <OwnerSelect owners={account.owners} value={ownerScope} onChange={setOwnerChoice} />
          )}
          {showingMine && account.orgsError && (
            <wa-callout variant="warning" size="s" class="text-xs m-3">
              Could not load your organisations: {account.orgsError} Only your own imagery is
              listed; reload the page to try again.
            </wa-callout>
          )}
          {showingMine ? (
            <Sidebar
              key="mine"
              features={myCards}
              onSelect={handleSelectFeature}
              selectedFeature={selectedFeature}
              onClose={() => setSidebarOpen(false)}
              header={myImageryHeader(mine, myCards.length)}
              headerAction={
                <div className="flex shrink-0 items-center gap-4 text-xs font-semibold text-cyan-600">
                  {/* Shown for an empty list too: uploads still processing are only there. */}
                  <a className="hover:text-cyan-700" href={`${UPLOADER_URL}/imagery`}>
                    Manage
                  </a>
                  {myFeatures && myFeatures.length > 0 && (
                    <button
                      type="button"
                      className="hover:text-cyan-700 cursor-pointer"
                      onClick={() => setMapBbox(footprintBbox(myFeatures))}
                    >
                      Show on map
                    </button>
                  )}
                </div>
              }
              empty={<MyImageryEmpty mine={mine} />}
              footer={<MyImageryMore mine={mine} />}
              resetKey={listedOwners?.join(",")}
            />
          ) : (
            <Sidebar
              key="all"
              features={features}
              onSelect={handleSelectFeature}
              selectedFeature={selectedFeature}
              onClose={() => setSidebarOpen(false)}
            />
          )}
        </div>

        <div className="flex-1 h-full relative">
          <div className="absolute top-4 left-4 right-4 z-30 max-w-4xl">
            <MapFilterBar
              filters={filters}
              onChange={handleFilterChange}
              availableCollections={seenCollections}
            />
          </div>

          <wa-button
            pill
            size="s"
            variant="neutral"
            appearance="filled"
            class="absolute left-2 top-1/2 z-30 -translate-y-1/2 md:hidden"
            onClick={() => setSidebarOpen(true)}
          >
            Images
          </wa-button>

          <div className="absolute bottom-12 right-4 z-30">
            <MiniMap center={mapCenter} bounds={mapBounds} />
          </div>

          <Toolbar
            className="absolute bottom-36 left-4 z-30"
            mapInstance={mapInstance}
            onLocationSelect={handleLocationSelect}
            basemap={basemap}
            setBasemap={setBasemap}
          />

          <Map
            onMapInit={setMapInstance}
            selectedFeature={selectedFeature}
            onSelect={handleSelectFeature}
            onFeaturesUpdate={handleFeaturesUpdate}
            onCollectionsUpdate={handleCollectionsUpdate}
            searchBbox={mapBbox}
            onSearchArea={handleMapMoveEnd}
            previewsEnabled={previewsEnabled}
            setPreviewsEnabled={setPreviewsEnabled}
            hoveredFeatureId={hoveredFeatureId}
            onHover={setHoveredFeatureId}
            basemap={basemap}
            filters={filters}
            ownerIds={ownerIds}
            myImagery={myFeatures}
          />
        </div>
      </div>
    </div>
  );
}
