import { useEffect, useRef, useState, type ReactNode } from "react";
import ImageCard from "./ImageCard";
import type { ImageFeature } from "../utils/types";
import { SIDEBAR_PAGE_SIZE } from "../utils/constants";

interface Props {
  features: ImageFeature[];
  onSelect: (f: ImageFeature | null) => void;
  selectedFeature: ImageFeature | null;
  // The rest replace the viewport wording, for lists that are not "what is
  // in view", such as My imagery.
  header?: string;
  headerAction?: ReactNode;
  empty?: ReactNode;
  // Shown once every card is visible, e.g. to fetch the next page.
  footer?: ReactNode;
  // Pagination resets when this changes. Defaults to the list of ids, so a
  // list that only grows should pass something stable.
  resetKey?: string;
  onClose?: () => void;
}

export default function Sidebar({
  features,
  onSelect,
  selectedFeature,
  header,
  headerAction,
  empty,
  footer,
  resetKey,
  onClose,
}: Props) {
  const [visibleCount, setVisibleCount] = useState(SIDEBAR_PAGE_SIZE);
  const listRef = useRef<HTMLDivElement | null>(null);
  // Track the previous feature-id list in state (not a ref) so React's
  // lint rules for refs-during-render stay happy. React docs endorse
  // this pattern for "reset derived state when a prop changes":
  //   https://react.dev/reference/react/useState#storing-information-from-previous-renders
  // setState-during-render short-circuits when the values equal.
  const [prevIds, setPrevIds] = useState("");

  // Reset pagination when the *set* of feature ids changes
  // (i.e. viewport moved, not just a selection made).
  const ids = resetKey ?? features.map((f) => f.properties.id).join(",");
  if (ids !== prevIds) {
    setPrevIds(ids);
    setVisibleCount(SIDEBAR_PAGE_SIZE);
  }

  // The scroll reset is a DOM side-effect (not React state), so it
  // stays in useEffect.
  useEffect(() => {
    if (!selectedFeature && listRef.current) {
      // Only reset scroll when we've just reset pagination.
      if (visibleCount === SIDEBAR_PAGE_SIZE) {
        listRef.current.scrollTop = 0;
      }
    }
  }, [visibleCount, selectedFeature]);

  // If the selected feature is beyond the currently-visible slice,
  // extend visibleCount so its card renders. Same setState-in-render
  // pattern: guarded by a stale-check so we don't loop.
  if (selectedFeature) {
    const selIdx = features.findIndex((f) => f.properties.id === selectedFeature.properties.id);
    if (selIdx >= visibleCount) {
      setVisibleCount(selIdx + 5);
    }
  }

  // Empty features here means the map is below FOOTPRINT_MIN_ZOOM (see
  // Map.tsx emitVisibleFeatures) OR the viewport contains no imagery.
  // We can't distinguish those two cases from features alone, but the
  // "zoom in" copy is the right prompt either way: at low zoom the
  // PMTiles source only carries a drop-densest'd subset (see the block
  // comment on FOOTPRINT_MIN_ZOOM in utils/constants.ts), and at high
  // zoom over an empty region the fix is also to zoom / pan.
  const headerText =
    header ??
    (features.length === 0
      ? "Zoom in to see images"
      : `${features.length} image${features.length !== 1 ? "s" : ""} in view`);

  const visible = features.slice(0, visibleCount);

  return (
    <div
      ref={listRef}
      className="flex-1 overflow-y-auto bg-gray-50 relative scroll-smooth font-sans"
    >
      <div className="p-5 border-b border-gray-200 bg-white sticky top-0 z-20 shadow-sm">
        <div className="flex items-center justify-between gap-2">
          <p className="text-xs font-bold text-gray-400 uppercase tracking-wider flex items-center gap-2">
            <span className="w-2 h-2 rounded-full bg-cyan-500" />
            {headerText}
          </p>
          <div className="flex shrink-0 items-center gap-3">
            {headerAction}
            {onClose && (
              <button
                type="button"
                aria-label="Close image list"
                className="-mr-2 flex h-8 w-8 shrink-0 cursor-pointer items-center justify-center rounded-full text-gray-500 transition-colors hover:bg-gray-100 hover:text-gray-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-cyan-600 md:hidden"
                onClick={onClose}
              >
                <wa-icon
                  name="xmark"
                  variant="solid"
                  auto-width
                  class="text-sm"
                  aria-hidden="true"
                />
              </button>
            )}
          </div>
        </div>
      </div>

      <div className="p-4 space-y-4">
        {features.length > 0 ? (
          <>
            {visible.map((feature) => (
              <ImageCard
                key={feature.properties.id}
                feature={feature}
                onSelect={onSelect}
                isSelected={
                  !!selectedFeature && selectedFeature.properties.id === feature.properties.id
                }
              />
            ))}
            {visibleCount < features.length && (
              <wa-button
                appearance="outlined"
                size="s"
                class="w-full"
                onClick={() =>
                  setVisibleCount((prev) => Math.min(prev + SIDEBAR_PAGE_SIZE, features.length))
                }
              >
                Load More ({features.length - visibleCount} remaining)
              </wa-button>
            )}
            {visibleCount >= features.length && footer}
          </>
        ) : (
          (empty ?? (
            <p className="text-center text-gray-500 py-8 px-6">
              Zoom in to see imagery footprints. The grid squares on the map show where imagery is
              available; individual images appear once you zoom in far enough.
            </p>
          ))
        )}
      </div>
    </div>
  );
}
