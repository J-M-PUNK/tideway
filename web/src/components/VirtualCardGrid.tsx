import { Fragment } from "react";
import type React from "react";
import { Grid } from "@/components/Grid";
import { VirtualList } from "@/components/VirtualList";
import {
  CARD_GAP_PX,
  estimateCardRowHeight,
  useCardColumns,
} from "@/hooks/useCardColumns";

/**
 * Card grid that mounts only the rows near the viewport.
 *
 * The plain `Grid` mounts every child. That is right for the shelves on
 * Home or an artist page, but a library of a few thousand favorites
 * turned into ~50k DOM nodes. Every scroll frame, filter keystroke and
 * favorites refresh then paid for all of them. Here the items are cut
 * into rows of exactly as many cards as fit across, and only the rows
 * near the scroll viewport are mounted.
 */
export function VirtualCardGrid<T>({
  items,
  itemKey,
  renderItem,
}: {
  items: T[];
  itemKey: (item: T) => string;
  renderItem: (item: T) => React.ReactNode;
}) {
  const [measureRef, columns, width] = useCardColumns();
  const rowCount = columns > 0 ? Math.ceil(items.length / columns) : 0;

  return (
    <div ref={measureRef}>
      {rowCount > 0 && (
        <VirtualList
          count={rowCount}
          estimateSize={estimateCardRowHeight(width, columns)}
          // Keyed by the row's first item and the column count, so a
          // resize that reflows the rows drops measurements taken at
          // the old width instead of reusing them.
          rowKey={(row) => `${columns}:${itemKey(items[row * columns])}`}
          renderRow={(row) => (
            <div style={{ paddingBottom: CARD_GAP_PX }}>
              <Grid columns={columns}>
                {items
                  .slice(row * columns, row * columns + columns)
                  .map((item) => (
                    <Fragment key={itemKey(item)}>{renderItem(item)}</Fragment>
                  ))}
              </Grid>
            </div>
          )}
        />
      )}
    </div>
  );
}
