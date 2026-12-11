import { memo, useLayoutEffect, useRef, useState } from "react";
import type React from "react";
import { useVirtualizer } from "@tanstack/react-virtual";

/**
 * Generic windowed list. Only the rows intersecting the scroll
 * viewport (plus overscan) are mounted, so a 200- or 500-row stats
 * list mounts ~20 rows instead of all of them — and, just as
 * importantly, only those rows run their per-row art-lookup hooks.
 *
 * Mirrors the virtualization `TrackList` already uses: it latches
 * onto the nearest `[data-scroll-container]` (the main element from
 * App.tsx) and self-corrects row heights via `measureElement`, so
 * `estimateSize` only needs to be approximately right.
 */
export function VirtualList({
  count,
  estimateSize,
  rowKey,
  renderRow,
}: {
  count: number;
  estimateSize: number;
  rowKey: (index: number) => string;
  renderRow: (index: number) => React.ReactNode;
}) {
  const anchorRef = useRef<HTMLDivElement | null>(null);
  const [scrollEl, setScrollEl] = useState<HTMLElement | null>(null);

  // useLayoutEffect so the scroll-container lookup lands before
  // paint — otherwise the first pass renders nothing and flashes.
  useLayoutEffect(() => {
    const el = anchorRef.current?.closest(
      "[data-scroll-container]",
    ) as HTMLElement | null;
    setScrollEl(el);
  }, []);

  // Distance from the top of the scroll content to the top of this
  // list. The virtualizer counts offsets from the scroll element's top,
  // and pages put a header and toolbar above their lists. Without this
  // it picks rows as though the list began at the top, which a short
  // header hides under overscan, but a grid row taller than the header
  // does not.
  const [scrollMargin, setScrollMargin] = useState(0);
  useLayoutEffect(() => {
    const anchor = anchorRef.current;
    if (!scrollEl || !anchor) return;
    const measure = () => {
      const margin =
        anchor.getBoundingClientRect().top -
        scrollEl.getBoundingClientRect().top +
        scrollEl.scrollTop;
      setScrollMargin((prev) => (Math.abs(prev - margin) < 1 ? prev : margin));
    };
    measure();
    // Whatever sits above the list (a filter row that appears once
    // data lands, an error banner) changes the size of the parent.
    const parent = anchor.parentElement;
    if (!parent || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(measure);
    ro.observe(parent);
    return () => ro.disconnect();
  }, [scrollEl]);

  const virtualizer = useVirtualizer({
    count,
    getScrollElement: () => scrollEl,
    estimateSize: () => estimateSize,
    // Measured heights are cached per row key rather than per index, so
    // a caller that regroups its rows (a card grid gaining a column)
    // doesn't place rows by heights measured for different contents.
    getItemKey: rowKey,
    scrollMargin,
    overscan: 10,
  });

  // Until the scroll element is latched, render only the anchor —
  // getScrollElement returning null logs a virtualizer warning. The
  // pages show their own skeleton while data is still loading.
  if (!scrollEl) {
    return <div ref={anchorRef} />;
  }

  const items = virtualizer.getVirtualItems();
  const totalHeight = virtualizer.getTotalSize() - scrollMargin;

  return (
    <div ref={anchorRef} className="relative" style={{ height: totalHeight }}>
      {items.map((vi) => (
        <div
          key={rowKey(vi.index)}
          data-index={vi.index}
          ref={virtualizer.measureElement}
          className="absolute inset-x-0"
          style={{ transform: `translateY(${vi.start - scrollMargin}px)` }}
        >
          <Row index={vi.index} renderRow={renderRow} />
        </div>
      ))}
    </div>
  );
}

/**
 * One row's content. The virtualizer re-renders the list on every
 * scroll event to move rows; only the wrapper's transform changes, so
 * the content is memoized on its index and the caller's `renderRow`.
 * Without this, every mounted row re-rendered on every scroll frame:
 * ~80 cards a frame in a card grid. A caller that re-renders passes a
 * new `renderRow`, so its rows still pick up new data.
 */
const Row = memo(function Row({
  index,
  renderRow,
}: {
  index: number;
  renderRow: (index: number) => React.ReactNode;
}) {
  return <>{renderRow(index)}</>;
});
