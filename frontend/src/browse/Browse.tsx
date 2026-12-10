import { useEffect, useRef, useState } from "react";
import type { Map as MapLibreMap } from "maplibre-gl";
import SiteHeader from "../SiteHeader";
import Map from "./components/Map";
import Sidebar from "./components/Sidebar";
import MapFilterBar from "./components/MapFilterBar";
import Toolbar from "./components/Toolbar";
import type { Basemap } from "./utils/basemaps";
import MiniMap from "./components/MiniMap";
import type { Filters, ImageFeature } from "./utils/types";
import { EMPTY_FILTERS } from "./utils/types";
import type { BBox } from "./utils/geo";
import { readInitialFilters, readSelectedId, writeFilters, writeSelectedId } from "./utils/url";

export default function Browse() {
  const [features, setFeatures] = useState<ImageFeature[]>([]);
  const [seenCollections, setSeenCollections] = useState<string[]>([]);
  const [selectedFeature, setSelectedFeature] = useState<ImageFeature | null>(null);
  const [mapBbox, setMapBbox] = useState<BBox | null>(null);

  const [mapInstance, setMapInstance] = useState<MapLibreMap | null>(null);
  const [mapCenter, setMapCenter] = useState<[number, number]>([0, 20]);
  const [mapBounds, setMapBounds] = useState<BBox | null>(null);

  const initialUrlSelectionDone = useRef(false);

  const [previewsEnabled, setPreviewsEnabled] = useState(true);
  const [hoveredFeatureId, setHoveredFeatureId] = useState<string | null>(null);
  const [basemap, setBasemap] = useState<Basemap>("light");
  const [sidebarOpen, setSidebarOpen] = useState(true);

  const [filters, setFilters] = useState<Filters>(() => {
    const f = readInitialFilters();
    return { ...EMPTY_FILTERS, ...f };
  });

  const handleSelectFeature = (feature: ImageFeature | null) => {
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
    if (!initialUrlSelectionDone.current && newFeatures.length > 0) {
      initialUrlSelectionDone.current = true;
      const urlSelectedId = readSelectedId();
      if (urlSelectedId) {
        const feat = newFeatures.find((f) => f.properties.id === urlSelectedId);
        if (feat) {
          setSelectedFeature(feat);
        }
      }
    }
  };

  const handleFilterChange = (newFilters: Filters) => {
    setFilters(newFilters);
    writeFilters(newFilters);
  };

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
          <Sidebar
            features={features}
            onSelect={handleSelectFeature}
            selectedFeature={selectedFeature}
            onClose={() => setSidebarOpen(false)}
          />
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
          />
        </div>
      </div>
    </div>
  );
}
