/**
 * Tests for the pure pickPrevIndex helper used by the prev (back-skip)
 * button. The actual button-disabled wiring (`hasPrev`) and the
 * "restart this track when there's no previous" branch in the `prev`
 * callback both depend on this function returning `null` cleanly on
 * the first track of a queue.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { api } from "@/api/client";
import {
  buildShuffleOrder,
  fetchRadioTakeover,
  pickNextIndex,
  pickPrevIndex,
  shuffleOrderAfterInsert,
  shuffleOrderAfterRemove,
  shuffleTracks,
  usePlayer,
} from "./usePlayer";
import type { PlayerState } from "./usePlayer";
import type { PlayerSnapshot, Track } from "@/api/types";

function _track(id: string, artistId = "a1"): Track {
  return {
    kind: "track",
    id,
    name: `Track ${id}`,
    duration: 180,
    track_num: 1,
    explicit: false,
    artists: [{ id: artistId, name: "Artist" }],
    album: null,
  };
}

function _state(overrides: Partial<PlayerState>): PlayerState {
  return {
    track: null,
    playing: false,
    currentTime: 0,
    duration: 0,
    loading: false,
    error: null,
    volume: 1,
    muted: false,
    queue: [],
    queueIndex: -1,
    shuffle: false,
    shuffleOrder: [],
    repeat: "off",
    streamInfo: null,
    source: null,
    forceVolume: false,
    pausedByDevice: null,
    ...overrides,
  };
}

describe("pickPrevIndex", () => {
  it("returns null on an empty queue", () => {
    expect(pickPrevIndex(_state({ queue: [], queueIndex: -1 }))).toBeNull();
  });

  it("returns null on the first track with shuffle off", () => {
    // This is the case that drove the back-button fix: previously the
    // button was disabled (`hasPrev: queueIndex > 0`), so pressing it
    // never reached the `prev` callback's restart-the-track branch.
    // The function STILL returns null here; the callback now treats a
    // null return as "restart current track" rather than "no-op".
    const s = _state({
      queue: [
        { id: "1" } as unknown as PlayerState["queue"][number],
        { id: "2" } as unknown as PlayerState["queue"][number],
      ],
      queueIndex: 0,
      shuffle: false,
    });
    expect(pickPrevIndex(s)).toBeNull();
  });

  it("returns the previous index in the queue with shuffle off", () => {
    const s = _state({
      queue: [
        { id: "1" } as unknown as PlayerState["queue"][number],
        { id: "2" } as unknown as PlayerState["queue"][number],
        { id: "3" } as unknown as PlayerState["queue"][number],
      ],
      queueIndex: 2,
      shuffle: false,
    });
    expect(pickPrevIndex(s)).toBe(1);
  });

  it("returns a non-current index when shuffle is on and queue has multiple tracks", () => {
    const s = _state({
      queue: [
        { id: "1" } as unknown as PlayerState["queue"][number],
        { id: "2" } as unknown as PlayerState["queue"][number],
        { id: "3" } as unknown as PlayerState["queue"][number],
      ],
      queueIndex: 1,
      shuffle: true,
    });
    const result = pickPrevIndex(s);
    expect(result).not.toBeNull();
    expect(result).not.toBe(1);
  });

  it("returns 0 when shuffle is on but the queue has only one track", () => {
    const s = _state({
      queue: [{ id: "1" } as unknown as PlayerState["queue"][number]],
      queueIndex: 0,
      shuffle: true,
    });
    expect(pickPrevIndex(s)).toBe(0);
  });
});

describe("pickNextIndex with shuffle", () => {
  const queueOf = (n: number) =>
    Array.from(
      { length: n },
      (_, i) => ({ id: String(i) }) as unknown as PlayerState["queue"][number],
    );

  it("gives the same answer every time it is asked", () => {
    // The bug behind #291. "What plays next?" is asked twice per
    // track — once ~10s in to prime the preload the crossfade will
    // fade into, once when the track actually ends — and shuffle used
    // to answer with a fresh Math.random() each time. The crossfade
    // then faded into one track while the queue advanced to another,
    // which the user hears as an interruption at every song change.
    const s = _state({
      queue: queueOf(8),
      queueIndex: 3,
      shuffle: true,
      shuffleOrder: buildShuffleOrder(8, 3),
    });
    const answers = new Set(
      Array.from({ length: 20 }, () => pickNextIndex(s, true)),
    );
    expect(answers.size).toBe(1);
  });

  it("plays every track once before any repeats", () => {
    const order = buildShuffleOrder(6, 0);
    let s = _state({
      queue: queueOf(6),
      queueIndex: 0,
      shuffle: true,
      shuffleOrder: order,
    });
    const visited = [0];
    for (let i = 0; i < 5; i++) {
      const next = pickNextIndex(s, true);
      expect(next).not.toBeNull();
      visited.push(next as number);
      s = { ...s, queueIndex: next as number };
    }
    expect([...visited].sort((a, b) => a - b)).toEqual([0, 1, 2, 3, 4, 5]);
  });

  it("ends the queue at the end of the order unless repeat is on", () => {
    const order = buildShuffleOrder(4, 0);
    const last = order[order.length - 1];
    const s = _state({
      queue: queueOf(4),
      queueIndex: last,
      shuffle: true,
      shuffleOrder: order,
    });
    expect(pickNextIndex(s, true)).toBeNull();
    expect(pickNextIndex({ ...s, repeat: "all" }, true)).toBe(order[0]);
  });

  it("keeps the current track first so enabling shuffle doesn't skip", () => {
    const order = buildShuffleOrder(10, 7);
    expect(order[0]).toBe(7);
    expect([...order].sort((a, b) => a - b)).toEqual([
      0, 1, 2, 3, 4, 5, 6, 7, 8, 9,
    ]);
  });

  it("plays an appended radio tail after the shuffled queue", () => {
    // End-of-queue autoplay appends to the queue the user is already
    // shuffling through; the new positions aren't in the order yet.
    const s = _state({
      queue: queueOf(5),
      queueIndex: 2,
      shuffle: true,
      shuffleOrder: [2, 0, 1],
    });
    expect(pickNextIndex(s, true)).toBe(0);
    expect(pickNextIndex({ ...s, queueIndex: 1 }, true)).toBe(3);
  });

  it("ignores order entries left over from a shorter queue", () => {
    const s = _state({
      queue: queueOf(2),
      queueIndex: 0,
      shuffle: true,
      shuffleOrder: [0, 9, 1],
    });
    expect(pickNextIndex(s, true)).toBe(1);
  });
});

describe("hasNext under shuffle", () => {
  // hasNext has to agree with pickNextIndex or the Next button lies.
  // The old queue-position test disabled the button whenever the
  // current track sat at the last *queue* index, regardless of how
  // much of the shuffle order was left.
  const queueOf = (n: number) =>
    Array.from(
      { length: n },
      (_, i) => ({ id: String(i) }) as unknown as PlayerState["queue"][number],
    );
  const hasNext = (s: PlayerState) => {
    if (s.queueIndex < 0) return false;
    const n = pickNextIndex(s);
    return n !== null && n !== s.queueIndex;
  };

  it("is true on the last queue position when the order has more", () => {
    const s = _state({
      queue: queueOf(4),
      queueIndex: 3,
      shuffle: true,
      shuffleOrder: [3, 1, 0, 2],
    });
    expect(hasNext(s)).toBe(true);
  });

  it("is false at the end of the order with repeat off", () => {
    const s = _state({
      queue: queueOf(4),
      queueIndex: 2,
      shuffle: true,
      shuffleOrder: [3, 1, 0, 2],
    });
    expect(hasNext(s)).toBe(false);
    expect(hasNext({ ...s, repeat: "all" })).toBe(true);
  });

  it("is false on a single-track queue", () => {
    const s = _state({ queue: queueOf(1), queueIndex: 0, shuffle: true });
    expect(hasNext(s)).toBe(false);
  });
});

describe("shuffle order under queue edits", () => {
  it("moves a play-next insert to right after the current track", () => {
    // Queue [A,B,C,D] playing B (index 1), order B,D,A,C. Inserting at
    // index 2 shifts C and D up one.
    const next = shuffleOrderAfterInsert([1, 3, 0, 2], 2, 1);
    expect(next).toEqual([1, 2, 4, 0, 3]);
  });

  it("closes the gap when a track is removed", () => {
    expect(shuffleOrderAfterRemove([1, 3, 0, 2], 2)).toEqual([1, 2, 0]);
  });

  it("shifts the current track too when the insert lands before it", () => {
    // Queue [A,B,C,D] playing C (index 2), order C,A,D,B. Inserting at
    // index 1 pushes C to 3, so the new track must land after 3 — not
    // after whatever happens to sit at the stale index 2.
    expect(shuffleOrderAfterInsert([2, 0, 3, 1], 1, 2)).toEqual([
      3, 1, 0, 4, 2,
    ]);
  });
});

describe("shuffleTracks", () => {
  it("returns a permutation without mutating the input", () => {
    const input = ["1", "2", "3", "4", "5"].map((id) => _track(id));
    const before = input.map((t) => t.id);
    const out = shuffleTracks(input);
    expect(out).toHaveLength(input.length);
    expect(new Set(out.map((t) => t.id))).toEqual(new Set(before));
    // Input array is untouched (we queue a copy).
    expect(input.map((t) => t.id)).toEqual(before);
  });
});

describe("fetchRadioTakeover", () => {
  afterEach(() => vi.restoreAllMocks());

  it("seeds TRACK radio from the last song and dedupes the played queue", async () => {
    const queue = [_track("1"), _track("2")];
    vi.spyOn(api, "trackRadio").mockResolvedValue([
      _track("2"), // already played — must be deduped out
      _track("3"),
      _track("4"),
    ]);
    const artistSpy = vi.spyOn(api, "artistRadio");

    const res = await fetchRadioTakeover(_state({ queue, queueIndex: 1 }));

    expect(res).not.toBeNull();
    expect(res!.source).toEqual({ type: "TRACK", id: "2" });
    // Original queue preserved, then the deduped radio tail appended.
    const tailIds = new Set(res!.newQueue.slice(2).map((t) => t.id));
    expect(tailIds).toEqual(new Set(["3", "4"]));
    expect(res!.index).toBe(2);
    // Track radio answered, so the artist fallback must not fire.
    expect(artistSpy).not.toHaveBeenCalled();
  });

  it("does not seed Tidal radio from a local-library file", async () => {
    const trackSpy = vi.spyOn(api, "trackRadio");
    const artistSpy = vi.spyOn(api, "artistRadio");
    const queue = [_track("1"), _track("local:abc", "")];

    const res = await fetchRadioTakeover(_state({ queue, queueIndex: 1 }));

    expect(res).toBeNull();
    expect(trackSpy).not.toHaveBeenCalled();
    expect(artistSpy).not.toHaveBeenCalled();
  });

  it("falls back to ARTIST radio when track radio is empty", async () => {
    vi.spyOn(api, "trackRadio").mockResolvedValue([]);
    vi.spyOn(api, "artistRadio").mockResolvedValue([_track("9", "a1")]);

    const res = await fetchRadioTakeover(
      _state({ queue: [_track("1", "a1")], queueIndex: 0 }),
    );

    expect(res).not.toBeNull();
    expect(res!.source).toEqual({ type: "ARTIST", id: "a1" });
  });

  it("returns null when both radios are empty", async () => {
    vi.spyOn(api, "trackRadio").mockResolvedValue([]);
    vi.spyOn(api, "artistRadio").mockResolvedValue([]);
    const res = await fetchRadioTakeover(
      _state({ queue: [_track("1")], queueIndex: 0 }),
    );
    expect(res).toBeNull();
  });

  it("returns null on an empty queue", async () => {
    const res = await fetchRadioTakeover(_state({ queue: [], queueIndex: -1 }));
    expect(res).toBeNull();
  });
});

describe("player SSE output changes", () => {
  it("accepts a new output's lower sequence and rejects stale frames on the same output", async () => {
    class ReplayEventSource {
      static CLOSED = 2;
      static streams = new Map<string, ReplayEventSource>();
      listener: ((event: { data: string }) => void) | null = null;
      addEventListener(
        _name: string,
        listener: (event: { data: string }) => void,
      ) {
        if (_name === "player") this.listener = listener;
      }
      removeEventListener() {
        this.listener = null;
      }
      onerror: (() => void) | null = null;
      readyState = 1;
      close = vi.fn();

      constructor(url: string) {
        ReplayEventSource.streams.set(url, this);
      }

      emit(snapshot: PlayerSnapshot) {
        this.listener?.({ data: JSON.stringify(snapshot) });
      }
    }

    vi.stubGlobal("EventSource", ReplayEventSource);
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    const storage = new Map<string, string>();
    vi.stubGlobal("localStorage", {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    });
    vi.spyOn(api.player, "preloadClear").mockResolvedValue({ ok: true });
    vi.spyOn(api.nowPlayingState, "get").mockResolvedValue({ state: null });
    vi.spyOn(api.settings, "get").mockRejectedValue(new Error("offline"));
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    let latest: ReturnType<typeof usePlayer> | undefined;
    function Probe() {
      latest = usePlayer();
      return null;
    }

    const snapshot = (
      seq: number,
      position_ms: number,
      output_id?: string,
    ): PlayerSnapshot => ({
      seq,
      position_ms,
      output_id,
      state: "playing",
      track_id: null,
      duration_ms: 180000,
      volume: 20,
      muted: false,
      error: null,
      stream_info: null,
    });

    try {
      await act(async () => root.render(createElement(Probe)));
      const stream = ReplayEventSource.streams.get("/api/events");
      expect(stream).toBeDefined();

      act(() => stream!.emit(snapshot(400, 40000)));
      expect(latest!.currentTime).toBe(40);
      expect(latest!.volume).toBe(0.2);

      // The WiiM owns a separate clock; its seq 3 follows local seq 400.
      act(() =>
        stream!.emit({ ...snapshot(3, 3000, "wiim"), volume: 40, muted: true }),
      );
      expect(latest!.currentTime).toBe(3);
      expect(latest!.volume).toBe(0.4);
      expect(latest!.muted).toBe(true);

      act(() => stream!.emit(snapshot(2, 99000, "wiim")));
      expect(latest!.currentTime).toBe(3);

      // A position-only update with the same seq still advances the clock.
      act(() => stream!.emit(snapshot(3, 3500, "wiim")));
      expect(latest!.currentTime).toBe(3.5);

      act(() => stream!.emit(snapshot(401, 41000)));
      expect(latest!.currentTime).toBe(41);
      expect(latest!.volume).toBe(0.2);
      expect(latest!.muted).toBe(false);

      act(() => stream!.emit(snapshot(400, 99000)));
      expect(latest!.currentTime).toBe(41);
    } finally {
      act(() => root.unmount());
      container.remove();
      vi.restoreAllMocks();
      vi.unstubAllGlobals();
    }
  });
});

describe("receiver queue advancement", () => {
  it.each(["session", "track", "ended", "pause"] as const)(
    "advances only on track errors and completion (%s)",
    async (scope) => {
      let emit: (snapshot: PlayerSnapshot) => void = () => {};
      class ReplayEventSource {
        static CLOSED = 2;
        listener: ((event: { data: string }) => void) | null = null;
        addEventListener(
          _name: string,
          listener: (event: { data: string }) => void,
        ) {
          if (_name === "player") this.listener = listener;
        }
        removeEventListener() {
          this.listener = null;
        }
        onerror = null;
        readyState = 1;
        close = vi.fn();
        constructor(url: string) {
          if (url === "/api/events") {
            emit = (snapshot) =>
              this.listener?.({ data: JSON.stringify(snapshot) });
          }
        }
      }
      vi.stubGlobal("EventSource", ReplayEventSource);
      vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
      const storage = new Map<string, string>();
      vi.stubGlobal("localStorage", {
        getItem: (key: string) => storage.get(key) ?? null,
        setItem: (key: string, value: string) => storage.set(key, value),
        removeItem: (key: string) => storage.delete(key),
      });
      vi.stubGlobal(
        "fetch",
        vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) }),
      );
      const paused: PlayerSnapshot = {
        seq: 1,
        output_id: "receiver",
        state: "paused",
        track_id: "1",
        position_ms: 5000,
        duration_ms: 180000,
        volume: 20,
        muted: false,
        error: null,
        stream_info: null,
      };
      const play = vi.spyOn(api.player, "playTrack").mockResolvedValue(paused);
      vi.spyOn(api.player, "preloadClear").mockResolvedValue({ ok: true });
      vi.spyOn(api.nowPlayingState, "get").mockResolvedValue({ state: null });
      vi.spyOn(api.settings, "get").mockRejectedValue(new Error("offline"));
      const container = document.createElement("div");
      document.body.appendChild(container);
      const root = createRoot(container);
      let latest: ReturnType<typeof usePlayer> | undefined;
      function Probe() {
        latest = usePlayer();
        return null;
      }
      try {
        await act(async () => root.render(createElement(Probe)));
        await act(async () =>
          latest!.play(_track("1"), [_track("1"), _track("2"), _track("3")]),
        );
        await act(async () => emit(paused));
        expect(latest!.playing).toBe(false);
        play.mockClear();
        if (scope === "ended") {
          // Within-album advancement must work even with auto-radio off.
          window.dispatchEvent(
            new CustomEvent("tidal-settings-updated", {
              detail: { continue_playing_after_queue_ends: false },
            }),
          );
        }
        const update: PlayerSnapshot = {
          ...paused,
          seq: 2,
          state:
            scope === "ended"
              ? "ended"
              : scope === "pause"
                ? "paused"
                : "error",
          error:
            scope === "session" || scope === "track" ? "Receiver error" : null,
          error_scope: scope === "session" || scope === "track" ? scope : null,
        };
        await act(async () => emit(update));
        if (scope === "session" || scope === "pause") {
          expect(play).not.toHaveBeenCalled();
          expect(latest!.track!.id).toBe("1");
          expect(latest!.playing).toBe(false);
          expect(latest!.error).toBe(
            scope === "session" ? "Receiver error" : null,
          );
        } else {
          expect(play).toHaveBeenCalledOnce();
          expect(play.mock.calls[0][0]).toBe("2");
          if (scope === "ended") {
            await act(async () => emit(update));
            await act(async () => emit({ ...update, seq: 3 }));
            expect(play).toHaveBeenCalledOnce();
            expect(latest!.queueIndex).toBe(1);
          }
        }
      } finally {
        act(() => root.unmount());
        container.remove();
        vi.restoreAllMocks();
        vi.unstubAllGlobals();
      }
    },
  );
});

it("follows native duplicate positions and synchronizes paused edits without playing", async () => {
  let emit: (snapshot: PlayerSnapshot) => void = () => {};
  class ReceiverEvents {
    static CLOSED = 2;
    listener: ((event: { data: string }) => void) | null = null;
    addEventListener(
      name: string,
      listener: (event: { data: string }) => void,
    ) {
      if (name === "player") this.listener = listener;
    }
    removeEventListener() {
      this.listener = null;
    }
    onerror = null;
    readyState = 1;
    close = vi.fn();
    constructor(url: string) {
      if (url === "/api/events")
        emit = (s) => this.listener?.({ data: JSON.stringify(s) });
    }
  }
  vi.stubGlobal("EventSource", ReceiverEvents);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const storage = new Map<string, string>();
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => storage.set(key, value),
    removeItem: (key: string) => storage.delete(key),
  });
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) }),
  );
  const snapshot: PlayerSnapshot = {
    seq: 1,
    output_id: "receiver",
    state: "paused",
    track_id: "1",
    position_ms: 5000,
    duration_ms: 180000,
    volume: 20,
    muted: false,
    error: null,
    stream_info: null,
    queue_owner: "receiver",
    queue_index: 0,
  };
  const play = vi.spyOn(api.player, "playTrack").mockResolvedValue(snapshot);
  const edit = vi
    .spyOn(api.player, "queue")
    .mockResolvedValue({ updated: true });
  const preload = vi.spyOn(api.player, "preload");
  vi.spyOn(api.player, "preloadClear").mockResolvedValue({ ok: true });
  vi.spyOn(api.nowPlayingState, "get").mockResolvedValue({ state: null });
  vi.spyOn(api.settings, "get").mockRejectedValue(new Error("offline"));
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  let latest: ReturnType<typeof usePlayer> | undefined;
  function Probe() {
    latest = usePlayer();
    return null;
  }
  try {
    await act(async () => root.render(createElement(Probe)));
    await act(async () =>
      latest!.play(_track("1"), [_track("1"), _track("2"), _track("1")]),
    );
    const context = play.mock.calls[0][2]!;
    expect(context.track_ids).toEqual(["1", "2", "1"]);
    expect(context.order).toEqual([0, 1, 2]);
    await act(async () => emit({ ...snapshot, queue_token: context.token }));
    play.mockClear();
    // Native transitions can reach another occurrence of the same ID.
    await act(async () =>
      emit({
        ...snapshot,
        seq: 2,
        queue_token: context.token,
        queue_index: 2,
        state: "playing",
      }),
    );
    expect(latest!.queueIndex).toBe(2);
    expect(play).not.toHaveBeenCalled();
    expect(preload).not.toHaveBeenCalled();
    await act(async () =>
      emit({ ...snapshot, seq: 3, queue_token: context.token, queue_index: 2 }),
    );
    await act(async () => latest!.addToQueue(_track("3")));
    expect(edit).toHaveBeenCalledOnce();
    expect(edit.mock.calls[0][0].track_ids).toEqual(["1", "2", "1", "3"]);
    expect(edit.mock.calls[0][0].index).toBe(2);
    expect(latest!.playing).toBe(false);
    expect(play).not.toHaveBeenCalled();
    await act(async () => latest!.setSleepTimer("end-of-track"));
    expect(
      edit.mock.calls[edit.mock.calls.length - 1][0].stop_after_current,
    ).toBe(true);
    await act(async () => latest!.clearSleepTimer());
    expect(
      edit.mock.calls[edit.mock.calls.length - 1][0].stop_after_current,
    ).toBe(false);
    await act(async () =>
      emit({
        ...snapshot,
        seq: 4,
        queue_index: 2,
        queue_token: edit.mock.calls[edit.mock.calls.length - 1][0].token,
        position_ms: 0,
      }),
    );
    await act(async () => latest!.prev());
    expect(play).toHaveBeenCalledOnce();
    expect(play.mock.calls[0][0]).toBe("2");
  } finally {
    act(() => root.unmount());
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});
