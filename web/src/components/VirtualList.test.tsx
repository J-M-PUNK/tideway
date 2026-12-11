import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";

(
  globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }
).IS_REACT_ACT_ENVIRONMENT = true;

import { VirtualList } from "@/components/VirtualList";

class FakeResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

const VIEWPORT = 800;
const ROW = 56;
// Taller than the list's overscan (10 rows of 56px), like a playlist
// hero with a long description above its track list.
const HEADER = 1000;

let container: HTMLDivElement;
let root: Root;
let scrollEl: HTMLElement;

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", FakeResizeObserver);
  scrollEl = document.createElement("main");
  scrollEl.setAttribute("data-scroll-container", "");
  Object.defineProperty(scrollEl, "clientWidth", { value: 1000 });
  Object.defineProperty(scrollEl, "clientHeight", { value: VIEWPORT });
  // happy-dom has no layout. The scroll element sits at the top of the
  // window; everything inside it starts HEADER px down its content.
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
    function (this: HTMLElement) {
      const top = this === scrollEl ? 0 : HEADER - scrollEl.scrollTop;
      return { top, bottom: top + VIEWPORT, height: VIEWPORT } as DOMRect;
    },
  );
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(
    function (this: HTMLElement) {
      return this === scrollEl ? VIEWPORT : ROW;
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

describe("VirtualList", () => {
  it("mounts the rows in view when a tall header sits above the list", async () => {
    await act(async () => {
      root.render(
        <VirtualList
          count={3000}
          estimateSize={ROW}
          rowKey={(i) => String(i)}
          renderRow={(i) => <div data-row={i} />}
        />,
      );
    });
    // Scroll so row 30 is the first row in view.
    await act(async () => {
      scrollEl.scrollTop = HEADER + 30 * ROW;
      scrollEl.dispatchEvent(new Event("scroll"));
    });
    const mounted = [...container.querySelectorAll("[data-row]")].map((el) =>
      Number(el.getAttribute("data-row")),
    );
    const lastInView = 30 + Math.ceil(VIEWPORT / ROW);
    for (let row = 30; row <= lastInView; row++) {
      expect(mounted).toContain(row);
    }
  });
});
