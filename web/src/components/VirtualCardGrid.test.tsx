import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";

(
  globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }
).IS_REACT_ACT_ENVIRONMENT = true;

import { VirtualCardGrid } from "@/components/VirtualCardGrid";
import {
  CARD_GAP_PX,
  cardColumnsFor,
  estimateCardRowHeight,
} from "@/hooks/useCardColumns";

class FakeResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

const WIDTH = 1200;
const VIEWPORT = 800;
const ROW_HEIGHT = 300;

type Item = { id: string };
const items: Item[] = Array.from({ length: 3000 }, (_, i) => ({
  id: String(i),
}));

let container: HTMLDivElement;
let root: Root;
let scrollEl: HTMLElement;
let rendered: Map<string, number>;

function renderItem(item: Item) {
  rendered.set(item.id, (rendered.get(item.id) ?? 0) + 1);
  return <div data-card={item.id} />;
}

async function mount() {
  await act(async () => {
    root.render(
      <VirtualCardGrid
        items={items}
        itemKey={(item) => item.id}
        renderItem={renderItem}
      />,
    );
  });
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", FakeResizeObserver);
  // happy-dom has no layout: give every element the content width and
  // the scroll element a viewport height.
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    width: WIDTH,
    height: VIEWPORT,
    top: 0,
    left: 0,
    right: WIDTH,
    bottom: VIEWPORT,
  } as DOMRect);
  rendered = new Map();
  scrollEl = document.createElement("main");
  scrollEl.setAttribute("data-scroll-container", "");
  // The virtualizer sizes the viewport from clientWidth / clientHeight
  // and measures each mounted row through offsetWidth / offsetHeight.
  Object.defineProperty(scrollEl, "clientWidth", { value: WIDTH });
  Object.defineProperty(scrollEl, "clientHeight", { value: VIEWPORT });
  vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(WIDTH);
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(
    function (this: HTMLElement) {
      return this === scrollEl ? VIEWPORT : ROW_HEIGHT;
    },
  );
  container = document.createElement("div");
  scrollEl.appendChild(container);
  document.body.appendChild(scrollEl);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  document.body.removeChild(scrollEl);
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("estimateCardRowHeight", () => {
  it("grows with the card width and includes the row gap", () => {
    const narrow = estimateCardRowHeight(1000, cardColumnsFor(1000));
    const wide = estimateCardRowHeight(1000, 2);
    expect(wide).toBeGreaterThan(narrow);
    // A row is never shorter than its square cover plus the gap.
    const cardWidth = (1000 - CARD_GAP_PX) / 2;
    expect(wide).toBeGreaterThan(cardWidth - 32 + CARD_GAP_PX);
  });

  it("is zero before the width is measured", () => {
    expect(estimateCardRowHeight(0, 0)).toBe(0);
  });
});

describe("VirtualCardGrid", () => {
  it("mounts only the rows near the viewport of a large library", async () => {
    await mount();
    const cards = container.querySelectorAll("[data-card]");
    expect(cards.length).toBeGreaterThan(0);
    // A few screens' worth, not three thousand.
    expect(cards.length).toBeLessThan(200);
    expect(cards[0].getAttribute("data-card")).toBe("0");
  });

  it("fills each row with as many cards as fit across", async () => {
    await mount();
    const columns = cardColumnsFor(WIDTH);
    const rows = container.querySelectorAll(".grid");
    expect(rows.length).toBeGreaterThan(1);
    for (const row of rows) {
      expect(row.children.length).toBe(columns);
    }
    expect(rows[1].firstElementChild?.getAttribute("data-card")).toBe(
      String(columns),
    );
  });

  it("does not re-render mounted cards when the list scrolls", async () => {
    await mount();
    const before = rendered.get("0");
    expect(before).toBeGreaterThan(0);
    await act(async () => {
      scrollEl.scrollTop = 120;
      scrollEl.dispatchEvent(new Event("scroll"));
    });
    // The scroll moved the rows (the virtualizer re-rendered) but the
    // first card stayed mounted and was not rendered again.
    expect(container.querySelector('[data-card="0"]')).not.toBeNull();
    expect(rendered.get("0")).toBe(before);
  });
});
