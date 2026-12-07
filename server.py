"""FastAPI backend for the Tideway web UI.

Wraps the existing `app/` package (TidalClient, Downloader, Settings) and
exposes it over HTTP + SSE so a React frontend can drive it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import platform
import re
import subprocess
import tempfile
import webbrowser
import sys
import threading
import time
import traceback
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Generator, Optional, Literal
from urllib.parse import quote, urljoin, urlparse

import tidalapi
import tidalapi.page as _tidal_page
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import album_collections
from app import aoty as aoty_module
from app import aoty_clearance
from app import aoty_resolver
from app import deezer_import
from app import rec_analytics
from app import global_keys as global_keys_mod
from app.audio.eq import (
    default_parametric_bands,
    manual_eq_alters_audio,
    manual_eq_config,
    MANUAL_GAIN_ABS_MAX_DB,
    parametric_presets,
    parse_parametric_bands,
)
from app.audio.macos_now_playing import MacOSNowPlayingBridge
from app.mpris import MprisBridge
from app.windows_media_session import WindowsMediaSessionBridge
from app.audio.player import PCMPlayer
from app import playlist_import
from app import spotify_import
from app import tidal_realtime
from app.downloader import DownloadItem, DownloadStatus, Downloader
from app.http import SESSION, network_error_classes
from app.lastfm import _LASTFM_CONCURRENCY, LastFmClient
from app.local_index import LocalIndex
from app.local_library import (
    AUDIO_EXTENSIONS as _AUDIO_EXTENSIONS,
    LocalLibrary,
    cover_for as _local_cover_for,
    is_local_id,
)
from app import now_playing_state
from app import search_ranking
from app.paths import bundled_resource_dir, user_data_dir
from app.play_reporter import PlayReporter, PlaySession, recent_log as play_report_recent_log
from app.release_keys import TRUSTED_RELEASE_PUBKEYS
from app.release_verify import SignatureError, verify_artifact
from app.settings import Settings, load_settings, save_settings
from app.tidal_client import (
    TidalBackoffError,
    TidalClient,
    tidal_backoff_state,
    tidal_jitter_sleep,
)


logger = logging.getLogger("tidal-downloader.server")
# Uvicorn doesn't configure our namespace by default; attach to the same
# stderr handler it uses so our warnings/errors actually show up next to
# the access log lines instead of being silently dropped.
if not logger.handlers:
    _h = logging.StreamHandler(sys.stderr)
    _h.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
    logger.addHandler(_h)
    logger.setLevel(logging.INFO)
    logger.propagate = False

# TEMP debug: emit app.audio.upnp debug lines to stderr during DLNA
# hardware bring-up. Remove before commit.
_upnp_log = logging.getLogger("app.audio.upnp")
_upnp_log.setLevel(logging.DEBUG)
if not any(isinstance(_x, logging.StreamHandler) for _x in _upnp_log.handlers):
    _uh = logging.StreamHandler(sys.stderr)
    _uh.setFormatter(logging.Formatter("[upnp][debug] %(message)s"))
    _upnp_log.addHandler(_uh)
    _upnp_log.propagate = False


# Tidal's V2 home feed delivers "Because you liked X" / "Because you
# listened to Y" modules as HORIZONTAL_LIST_WITH_CONTEXT with the
# related album/artist/track nested under `header.data`. tidalapi's
# PageCategoryV2._parse_base only copies title/subtitle/description
# off the raw dict and drops `header`, so our server sees an empty
# subtitle and the UI renders "Because you liked" with nothing after
# it. Patch the base parser to synthesize a subtitle from the header
# when the category didn't ship one explicitly.
_orig_parse_base = _tidal_page.PageCategoryV2._parse_base


def _header_context_label(header: dict) -> Optional[str]:
    data = header.get("data") or {}
    htype = (header.get("type") or "").upper()
    if htype in ("ALBUM", "TRACK", "PLAYLIST", "MIX"):
        title = data.get("title")
        artists = data.get("artists") or []
        artist = artists[0].get("name") if artists and isinstance(artists[0], dict) else None
        if title and artist:
            return f"{title} · {artist}"
        return title
    if htype == "ARTIST":
        return data.get("name")
    return None


def _patched_parse_base(self, list_item):
    _orig_parse_base(self, list_item)
    # Stash the raw header so _serialize_page can build a clickable
    # context badge ("Because you liked X" with X's cover).
    # (viewAll / showMore are already captured by _parse_base into
    # self._more.api_path — no need to copy them ourselves.)
    header = list_item.get("header")
    if isinstance(header, dict):
        self._raw_header = header
        if not self.subtitle:
            label = _header_context_label(header)
            if label:
                self.subtitle = label


_tidal_page.PageCategoryV2._parse_base = _patched_parse_base


# tidalapi's SimpleList.get_item silently returns None for any item type
# it doesn't recognize, and only logs at WARNING level on its own
# "tidalapi.page" logger which we don't forward. Wrap it so both the
# "type not implemented" case and the "parse raised an exception" case
# surface to stderr with the raw shape, so a row that suddenly renders
# short tells us which item types got dropped.
_orig_get_item = _tidal_page.SimpleList.get_item


def _patched_get_item(self, json_obj):
    try:
        result = _orig_get_item(self, json_obj)
    except Exception as exc:
        try:
            data_preview = json.dumps(json_obj)[:400]
        except Exception:
            data_preview = repr(json_obj)[:400]
        print(
            f"[page] SimpleList.get_item raised on "
            f"type={json_obj.get('type')!r}: {exc} | data={data_preview}",
            file=sys.stderr,
            flush=True,
        )
        return None
    if result is None:
        print(
            f"[page] SimpleList.get_item dropped item type="
            f"{json_obj.get('type')!r} (not in item_types map)",
            file=sys.stderr,
            flush=True,
        )
    return result


_tidal_page.SimpleList.get_item = _patched_get_item
# Tidal now names each daily mix in its `description` ("Contemporary
# Indie Pop and Bedroom Dream Pop"), which is what its own app shows,
# while `title` stays the generic "My Mix 1". tidalapi's mix parsers
# don't read `description`, so keep it on the object for
# _mix_display_name.
import tidalapi.mix as _tidal_mix
def _mix_description_text(raw) -> Optional[str]:
    """The text of a mix's `description`. The v1 mix endpoints send a
    plain string; the v2 home feed sends {"text": ..., "color": ...}."""
    if isinstance(raw, dict):
        raw = raw.get("text")
    return raw if isinstance(raw, str) else None
def _keep_mix_description(cls):
    orig = cls.parse
    def parse(self, json_obj):
        result = orig(self, json_obj)
        desc = _mix_description_text(
            json_obj.get("description") if isinstance(json_obj, dict) else None
        )
        # tidalapi's parse returns a copy of the object rather than self,
        # so set it on what the caller actually receives.
        for obj in (self, result):
            if obj is not None:
                obj.description = desc
        return result
    cls.parse = parse
_keep_mix_description(_tidal_mix.Mix)
_keep_mix_description(_tidal_mix.MixV2)


def _mix_display_name(title: Optional[str], description: Optional[str]) -> str:
    """The name Tidal's app shows for a mix: its descriptive name when
    Tidal sends one, else the plain title (My Daily Discovery, My New
    Arrivals and older mixes have no description)."""
    return (description or "").strip() or (title or "")


tidal = TidalClient()
lastfm = LastFmClient()
play_reporter = PlayReporter(tidal)
# macOS Now Playing bridge — claims the system "active media player"
# role so media keys route to Tideway instead of Apple Music when our
# window isn't focused. Constructed empty; the lifespan startup hook
# fills in base_url and calls .start(). No-ops on non-macOS so this
# is safe to instantiate unconditionally.
macos_now_playing_bridge = MacOSNowPlayingBridge()
# Linux counterpart: exposes org.mpris.MediaPlayer2 on the session
# bus so desktop media widgets, the lock screen, and playerctl can
# see and drive playback. Same lifecycle contract as the macOS
# bridge — constructed empty, no-ops off Linux.
mpris_bridge = MprisBridge()
# Windows counterpart: a System Media Transport Controls session, so
# media keys and the volume flyout route to Tideway. Same lifecycle
# contract — constructed empty, no-ops off Windows.
windows_media_session_bridge = WindowsMediaSessionBridge()
settings: Settings = load_settings()
# Guards the `settings` rebind + downloader.settings swap so workers never
# see a torn state (new global, old downloader field or vice versa).
_settings_lock = threading.Lock()
# tidal.load_session() is intentionally NOT called here. It does a Tidal
# network round-trip (a /sessions call inside load_oauth_session, plus
# check_login) that used to block the entire module import — and thus
# uvicorn startup and the app window — on a server response. It now runs
# on a background boot thread (see `_boot_tidal_session` below); anything
# that needs the loaded session waits on `_session_ready`.

# Shared single-worker pool for bulk endpoints. Keeping it at max_workers=1
# serializes Tidal RPCs across all bulk requests — tidalapi isn't
# documented thread-safe for concurrent token refresh, and sequentially
# running a batch is what the UI expects anyway. Using a pool (rather
# than spawning a fresh thread per request) also bounds the total
# concurrent work a client can trigger: a second bulk call is queued
# behind the first instead of racing it.
_BULK_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bulk")

_oauth_lock = threading.Lock()
_oauth_state: dict[str, Any] = {"url": None, "user_code": None, "future": None}

# check_login() hits Tidal over the network. Cache the result briefly so a
# page load that fires a dozen authed requests doesn't fan out to a dozen
# round-trips (and risk rate-limiting). Past the TTL a signed-in result is
# re-checked in the background rather than on the request (see
# _is_logged_in). `gen` is bumped by _invalidate_auth_cache so a check
# that was already in flight can't write its older answer over a logout;
# `refreshing` keeps it to one background re-check at a time.
_AUTH_CACHE_TTL = 30.0
_auth_cache: dict[str, Any] = {
    "at": 0.0,
    "ok": False,
    "gen": 0,
    "refreshing": False,
}
_auth_cache_lock = threading.Lock()

# Set once the background boot thread has finished loading the Tidal
# session from disk (and its initial network validation). `_is_logged_in`
# waits on this before its first check — otherwise it would inspect a
# still-empty session, decide "logged out", and cache that for the whole
# 30s TTL, flashing the login screen on every cold start. Loading the
# session off the import path is what lets the window open without first
# waiting on a Tidal round-trip.
_session_ready = threading.Event()

# Tidal stream URLs are signed and valid for several minutes. Cache the
# resolved preview URL per track so browser seek/reload doesn't re-hit the
# API on every range request.
_PREVIEW_CACHE_TTL = 120.0
_preview_cache: dict[tuple[int, str], tuple[float, str]] = {}
_preview_cache_lock = threading.Lock()

# Multi-segment DASH tracks get buffered to a temp file so Range/seek work
# and the scrub bar tracks duration. Cache the buffered file per
# (track_id, quality) so scrub-seeks (which fire fresh Range requests)
# don't re-download every segment, and replaying the same track within a
# few minutes is instant. TTL is long enough to cover a full track play
# plus some idle time.
_STREAM_FILE_CACHE_TTL = 600.0
# (ts, path, mime) — mime is stored so cache-hit path doesn't need the
# manifest's ext hint to pick Content-Type.
_stream_file_cache: dict[tuple[int, str], tuple[float, Path, str]] = {}
_stream_file_cache_lock = threading.Lock()

# Manifest (urls + ext) cache. Tidal signs segment URLs for several
# minutes; a short TTL here means repeated clicks on the same track
# (quality-switch, play-again, etc.) skip the tidalapi round-trip.
_MANIFEST_CACHE_TTL = 90.0
_manifest_cache: dict[
    tuple[int, str], tuple[float, list[str], Optional[str]]
] = {}
_manifest_cache_lock = threading.Lock()

# Editorial page cache. `tidal.session.home()` and friends each block on
# a synchronous Tidal API call (200-800 ms typical). The frontend already
# has its own SWR cache so a *single* user session reuses payloads, but
# this server-side cache covers two cases the client cache can't:
#   - First-ever cold load after the app starts (client cache empty).
#   - Two browser windows / page reloads pointed at the same local
#     server, where each gets its own client cache.
# 60s is short enough that an editorial row reorder during a multi-
# minute browsing session won't read as broken, and long enough that
# back/forward navigation between Home and detail pages is instant.
_PAGE_CACHE_TTL = 60.0
_page_cache: dict[str, tuple[float, dict]] = {}
_page_cache_lock = threading.Lock()

# Detail-page cache for the /api/album/{id}, /api/mix/{id}, and
# /api/playlist/{id} endpoints. Each blocks on multiple synchronous
# Tidal API calls (album fans out 5 parallel; playlist hits track
# list + metadata; mix grabs items). Keyed by "kind:id". 5-minute
# TTL — album / mix / playlist payloads don't churn minute-to-
# minute, and any in-app mutation invalidates the affected entry
# explicitly via `_invalidate_detail_cache_entry`.
#
# Note: artist detail keeps its own cache below — predates this
# generic one and works fine, no need to migrate.
_DETAIL_CACHE_TTL = 300.0
_detail_cache: dict[str, tuple[float, dict]] = {}
_detail_cache_lock = threading.Lock()


def _evict_expired_stream_files(now: float) -> None:
    """Drop and unlink any cached temp files past TTL. Called lazily on
    cache access — a periodic sweeper thread would be cleaner but this
    keeps the bookkeeping in one place."""
    stale: list[tuple[tuple[int, str], Path]] = []
    with _stream_file_cache_lock:
        for key, (ts, path, _mime) in list(_stream_file_cache.items()):
            if now - ts > _STREAM_FILE_CACHE_TTL:
                stale.append((key, path))
                _stream_file_cache.pop(key, None)
    for _, path in stale:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass


def _lookup_stream_cache(
    key: tuple[int, str],
) -> Optional[tuple[Path, str]]:
    """Cache-hit lookup: returns (path, mime) if the cached file still
    exists and hasn't expired, else None. Touches the timestamp on hit
    so active tracks stay warm."""
    now = time.monotonic()
    _evict_expired_stream_files(now)
    with _stream_file_cache_lock:
        cached = _stream_file_cache.get(key)
        if cached and cached[1].exists():
            _stream_file_cache[key] = (now, cached[1], cached[2])
            return cached[1], cached[2]
    return None


def _install_stream_cache(key: tuple[int, str], path: Path, mime: str) -> None:
    """Install a freshly-buffered temp file into the cache. If an older
    entry existed (rare — two concurrent first-plays racing), unlink
    the stale file so we don't leak a tempfile until TTL sweep."""
    with _stream_file_cache_lock:
        old = _stream_file_cache.get(key)
        _stream_file_cache[key] = (time.monotonic(), path, mime)
    if old and old[1] != path:
        try:
            old[1].unlink(missing_ok=True)
        except Exception:
            pass


# Connection-level failures from either HTTP transport (requests or
# curl-cffi). _is_logged_in must tell these apart from a real auth
# rejection: no network ≠ signed out.
_NETWORK_ERRORS = network_error_classes()


def _is_logged_in() -> bool:
    import time

    # The session loads on a background thread so the window can open
    # without blocking on a Tidal round-trip. Wait for that to finish
    # before the first check, or we'd inspect an empty session and cache
    # "logged out" for the whole TTL. Bounded so a wedged/slow load can
    # never hang the auth endpoint — past the timeout we fall through to
    # check_login(), which does its own network call as before.
    _session_ready.wait(timeout=15.0)
    now = time.monotonic()
    with _auth_cache_lock:
        if now - _auth_cache["at"] < _AUTH_CACHE_TTL:
            return bool(_auth_cache["ok"])
        if _auth_cache["ok"]:
            # Signed in, but the answer has aged out. Every player
            # endpoint runs this gate, so re-checking here put a Tidal
            # round-trip (300 ms to over a second) in front of whichever
            # request came first after the TTL — a play click after a
            # few minutes of listening, typically. Answer from the
            # known-good result and re-check in the background. Losing
            # the login is still noticed: a Tidal call that fails auth
            # invalidates the cache through tidal.on_auth_lost, and the
            # re-check itself records a rejection for the next request.
            if not _auth_cache["refreshing"]:
                _auth_cache["refreshing"] = True
                threading.Thread(
                    target=_recheck_login,
                    args=(_auth_cache["gen"],),
                    name="auth-recheck",
                    daemon=True,
                ).start()
            return True
        gen = _auth_cache["gen"]
    # Nothing known-good to answer from (first check, signed out, or
    # just invalidated): this request has to wait for the answer.
    return _recheck_login(gen)


def _recheck_login(gen: int) -> bool:
    """Ask Tidal whether the session is still signed in and cache the
    answer, unless _invalidate_auth_cache ran meanwhile (`gen` moved):
    a check that started before a logout must not record "signed in"
    after it."""
    import time

    now = time.monotonic()
    try:
        ok = bool(tidal.session.check_login())
        if not ok and tidal.session_load_deferred():
            # check_login() short-circuits to False — no exception, no
            # round-trip — when session.user / session_id are unset,
            # which is exactly the state a boot with no network leaves
            # behind. The credentials on disk are fine, so this is the
            # same "signed in, but offline" case the except-branch below
            # handles; it just arrives as a return value instead of a
            # raise. Reporting it as logged-out 401'd the local library
            # for anyone who launched offline (#292).
            ok = True
    except _NETWORK_ERRORS:
        # Network unreachable is not "logged out". check_login() only
        # gets as far as the HTTP round-trip when the session has
        # credentials loaded (it returns False early otherwise), so a
        # connection-level failure means "signed in, but offline".
        # Treating it as logged-out used to 401 the local-only
        # endpoints (downloaded library, cached playback) the moment
        # the wifi dropped, and flash the login screen at a user
        # whose session is fine (#261).
        ok = True
    except TidalBackoffError:
        # Same reasoning: a rate-limit backoff window refuses the
        # check before it leaves the process. The session is intact.
        ok = True
    except Exception:
        ok = False
    with _auth_cache_lock:
        if _auth_cache["gen"] == gen:
            _auth_cache["at"] = now
            _auth_cache["ok"] = ok
            _auth_cache["refreshing"] = False
    return ok


def _invalidate_auth_cache() -> None:
    with _auth_cache_lock:
        _auth_cache["at"] = 0.0
        _auth_cache["ok"] = False
        _auth_cache["gen"] += 1
        # A re-check still in flight belongs to the old generation and
        # won't record anything; let the next stale answer start a new
        # one.
        _auth_cache["refreshing"] = False


# When a hard refresh failure logs the user out (dead refresh
# token), drop the cached auth state immediately so the very next
# /auth/status returns logged_in=false and the frontend bounces to
# Login, instead of waiting out the cache TTL while play silently
# fails.
tidal.on_auth_lost = _invalidate_auth_cache


def _invalidate_preview_cache() -> None:
    with _preview_cache_lock:
        _preview_cache.clear()


def _lookup_page_cache(key: str) -> Optional[dict]:
    now = time.monotonic()
    with _page_cache_lock:
        entry = _page_cache.get(key)
        if entry is None:
            return None
        ts, value = entry
        if now - ts > _PAGE_CACHE_TTL:
            del _page_cache[key]
            return None
        return value


def _store_page_cache(key: str, value: dict) -> None:
    now = time.monotonic()
    with _page_cache_lock:
        _page_cache[key] = (now, value)


def _invalidate_page_cache() -> None:
    with _page_cache_lock:
        _page_cache.clear()


def _lookup_detail_cache(key: str) -> Optional[dict]:
    now = time.monotonic()
    with _detail_cache_lock:
        entry = _detail_cache.get(key)
        if entry is None:
            return None
        ts, value = entry
        if now - ts > _DETAIL_CACHE_TTL:
            del _detail_cache[key]
            return None
        return value


def _store_detail_cache(key: str, value: dict) -> None:
    now = time.monotonic()
    with _detail_cache_lock:
        _detail_cache[key] = (now, value)


def _invalidate_detail_cache_entry(key: str) -> None:
    """Drop a single `kind:id` entry. Used by mutation endpoints
    (playlist edit / add / remove / move) so a follow-up GET sees
    the post-mutation state instead of the pre-mutation cached
    payload."""
    with _detail_cache_lock:
        _detail_cache.pop(key, None)


def _invalidate_detail_cache() -> None:
    """Drop every entry — used on auth-state changes."""
    with _detail_cache_lock:
        _detail_cache.clear()


# ---------------------------------------------------------------------------
# Download broker — bridges thread-based Downloader callbacks to SSE clients
# ---------------------------------------------------------------------------


# Cap per-subscriber queue size so a disconnected/slow client can't balloon
# memory with every download-progress event. Worst case: we drop an oldest
# `item` event for that subscriber — those are idempotent snapshots and
# the next emission for the same track resyncs the UI.
_SUBSCRIBER_QUEUE_MAXSIZE = 256


def _drop_one_item_event(q: asyncio.Queue) -> bool:
    """Scan the queue and pull out one idempotent `item` event, preserving
    ordering of everything else. Returns True if one was dropped.
    """
    # Drain all, keep non-item ones, requeue in order, signal drop of first item.
    dropped = False
    saved: list = []
    while True:
        try:
            evt = q.get_nowait()
        except Exception:
            break
        if not dropped and isinstance(evt, dict) and evt.get("type") == "item":
            dropped = True
            continue
        saved.append(evt)
    for evt in saved:
        try:
            q.put_nowait(evt)
        except Exception:
            break
    return dropped


def _drain(q: asyncio.Queue) -> None:
    """Remove all pending events from `q` without blocking."""
    while True:
        try:
            q.get_nowait()
        except Exception:
            break


class DownloadBroker:
    def __init__(self) -> None:
        self._items: dict[str, DownloadItem] = {}
        self._items_lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._subs: set[asyncio.Queue] = set()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def snapshot(self) -> list[DownloadItem]:
        with self._items_lock:
            return list(self._items.values())

    def get(self, item_id: str) -> Optional[DownloadItem]:
        with self._items_lock:
            return self._items.get(item_id)

    async def subscribe(self) -> asyncio.Queue:
        # Build the snapshot BEFORE registering the queue so a concurrent
        # publish can't interleave a live delta between snapshot events.
        # Deliver the whole snapshot as a SINGLE reset event so a client
        # reconnecting after a backend restart or network blip wipes any
        # ghost items left over from the previous session — replaying
        # individual `item` events would leave stale rows intact.
        q: asyncio.Queue = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_MAXSIZE)
        snapshot = self.snapshot()
        await q.put(
            {"type": "reset", "items": [item_to_dict(i) for i in snapshot]}
        )
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def _publish(self, payload: dict) -> None:
        if not self._loop:
            return
        # "remove" and "downloaded" events aren't idempotent — dropping one
        # leaves the UI with a ghost row or a missing Saved badge forever.
        # `item` events are snapshots so losing one is harmless.
        idempotent = payload.get("type") == "item"

        def dispatch() -> None:
            for q in list(self._subs):
                try:
                    q.put_nowait(payload)
                except asyncio.QueueFull:
                    # Slow consumer. We drop an *old* item event to free
                    # space — never a remove/downloaded. If the only events
                    # in the queue are non-idempotent ones, we'd rather
                    # drop the NEW item event than lose state.
                    if not _drop_one_item_event(q):
                        if not idempotent:
                            # Still can't fit a state-changing event. Rather
                            # than silently drop (which leaves the client
                            # permanently out of sync), drain the queue and
                            # push a desync marker — event_gen breaks on
                            # that marker, EventSource reconnects, and
                            # subscribe() re-sends a fresh reset snapshot.
                            _drain(q)
                            try:
                                q.put_nowait({"type": "__desync__"})
                            except Exception:
                                pass
                        # Else: new event is also just an item; swallow.
                        continue
                    try:
                        q.put_nowait(payload)
                    except Exception:
                        pass
                except Exception:
                    pass

        self._loop.call_soon_threadsafe(dispatch)

    def on_add(self, item: DownloadItem) -> None:
        with self._items_lock:
            self._items[item.item_id] = item
        self._publish({"type": "item", "item": item_to_dict(item)})

    def on_update(self, item: DownloadItem) -> None:
        with self._items_lock:
            self._items[item.item_id] = item
        self._publish({"type": "item", "item": item_to_dict(item)})

    def on_remove(self, item_id: str) -> None:
        with self._items_lock:
            self._items.pop(item_id, None)
        self._publish({"type": "remove", "id": item_id})

    def clear_completed(self) -> None:
        terminal = {DownloadStatus.COMPLETE, DownloadStatus.FAILED}
        with self._items_lock:
            to_remove = [i for i, it in self._items.items() if it.status in terminal]
            for i in to_remove:
                self._items.pop(i, None)
            remaining = list(self._items.values())
        self._publish({"type": "reset", "items": [item_to_dict(i) for i in remaining]})


broker = DownloadBroker()
local_index = LocalIndex()
local_library = LocalLibrary(
    user_data_dir() / "local_library.json",
    on_tidal_track=local_index.add,
)


def _local_library_roots(s: Settings) -> list[Path]:
    """The output folder first, then the folders added in Settings."""
    return [Path(s.output_dir).expanduser()] + [
        Path(folder).expanduser() for folder in s.local_library_folders
    ]


def _on_file_ready(track_id: str, path: Path) -> None:
    local_index.add(track_id, path)
    local_library.add_file(path)
    # Push a live event so open clients can flip the "downloaded" dot on
    # every row for this track ID without polling.
    broker._publish({"type": "downloaded", "track_id": track_id})


downloader = Downloader(
    tidal,
    settings,
    broker.on_add,
    broker.on_update,
    on_remove=broker.on_remove,
    on_file_ready=_on_file_ready,
)

def _restore_pending_downloads() -> None:
    """Re-enqueue downloads left pending from a previous run.

    Gated on a valid session by every caller: submits without one each
    fail in their expand thread and surface as loud FAILED rows the user
    can't act on until they sign in.
    """
    import sys as _sys

    try:
        downloader.restore()
    except Exception as exc:  # noqa: BLE001
        print(
            f"[server] downloader.restore() failed: {exc!r}",
            file=_sys.stderr,
            flush=True,
        )


def _on_session_restored() -> None:
    """A session deferred at boot (no network, or a Tidal backoff
    window) has finally validated.

    Two things were left undone while it looked signed out. The auth
    cache holds the stand-in answer the deferral produced, whose
    username reads "Tidal User" because session.user was unset; drop it
    so the next /auth/status reports the real account. And the boot
    thread skipped re-enqueueing pending downloads, which nothing else
    re-runs — without this they stay lost for the rest of the process.
    """
    _invalidate_auth_cache()
    _restore_pending_downloads()


tidal.on_session_restored = _on_session_restored


def _boot_tidal_session() -> None:
    """Load the persisted Tidal session, then re-enqueue pending
    downloads — both off the import critical path so the app window can
    open without waiting on Tidal's session-validation round-trip.

    Signals `_session_ready` as soon as the session is loaded (whether or
    not it's valid), so `_is_logged_in` unblocks the moment the answer is
    knowable. The download restore runs afterward; it's gated on a valid
    session because submits without one each fail in their expand thread
    and surface as loud FAILED rows the user can't act on until they sign
    in. load_session() already returned the login result, so we reuse it
    instead of a second check_login() round-trip.
    """
    import sys as _sys

    logged_in = False
    try:
        logged_in = bool(tidal.load_session())
    except Exception as exc:  # noqa: BLE001
        print(
            f"[server] load_session() failed: {exc!r}",
            file=_sys.stderr,
            flush=True,
        )
    finally:
        _session_ready.set()
    if logged_in:
        _restore_pending_downloads()


threading.Thread(
    target=_boot_tidal_session, daemon=True, name="tidal-session-boot"
).start()


def _cleanup_part_files(root: Path) -> None:
    """Remove orphaned *.part files left behind by a crashed process.

    The downloader writes atomically via `<name>.part` → rename. If the
    process is killed mid-download (OOM, SIGKILL, reboot), the `.part`
    never gets cleaned. `_find_existing` only matches completed extensions
    so these files accumulate invisibly over time.
    """
    if not root.exists():
        return
    try:
        for p in root.rglob("*.part"):
            try:
                p.unlink()
            except OSError:
                # Not fatal — another process may hold it, or the user may
                # have tightened permissions. Skip and move on.
                continue
    except OSError:
        pass


def _prefetch_persisted_now_playing() -> None:
    """Warm the manifest cache for the track that was playing when
    the user last quit. Run from lifespan startup on its own thread;
    see the comment there."""
    try:
        persisted = now_playing_state.read_state()
    except Exception:
        return
    if not isinstance(persisted, dict):
        return
    track_id = persisted.get("trackId")
    if not isinstance(track_id, str) or not track_id:
        return
    # Warm at the quality the restore will ask for. The cache is
    # keyed on (track, quality), and the restore always passes the
    # user's streaming quality, so warming at the session default
    # (quality=None) was a guaranteed miss: the relaunch paid the
    # full resolve anyway. Snapshots written before the frontend
    # recorded the quality have none, which keeps the old guess.
    quality = persisted.get("quality")
    if not isinstance(quality, str) or not quality:
        quality = None
    try:
        player = _native_player()
    except Exception:
        return
    try:
        player.prefetch(str(track_id), quality, warm_bytes=True)
    except Exception:
        # prefetch() should already swallow internally, but
        # belt-and-braces — startup must not raise.
        pass


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    broker.bind_loop(asyncio.get_running_loop())
    from app.routers.hotkey import bus as _hotkey_bus
    _hotkey_bus.bind_loop(asyncio.get_running_loop())
    output_root = Path(settings.output_dir).expanduser()
    _cleanup_part_files(output_root)
    local_library.set_roots(_local_library_roots(settings))

    # Load the AutoEQ profile catalog from BOTH the bundled
    # snapshot (~7 starter profiles) AND the user's cache dir
    # populated by Phase 7's "Update profile catalog" button.
    # Cache wins on conflict — if a downloaded version exists
    # for a profile we also bundle, the downloaded one (likely
    # newer) takes precedence. Missing dirs are silently
    # skipped.
    try:
        from app.audio.autoeq.index import INDEX as _AUTOEQ_INDEX
        from app.audio.autoeq.index import default_data_dir as _autoeq_data_dir
        from app.audio.autoeq.updater import cache_dir as _autoeq_cache_dir
        _AUTOEQ_INDEX.load_directories(
            [_autoeq_data_dir(), _autoeq_cache_dir()]
        )
    except Exception as exc:
        print(f"[autoeq] startup index load failed: {exc}", flush=True)

    # Windows: register a media session (SMTC) so Windows routes the
    # media keys to Tideway when it's the current player, and to
    # nobody else. Started before the pynput listener because its
    # result decides whether that listener runs at all. No-ops off
    # Windows. See app/windows_media_session.py.
    windows_session_active = False
    try:
        port = int(os.environ.get("TIDAL_DL_PORT", "47823"))
        windows_media_session_bridge.set_base_url(f"http://127.0.0.1:{port}")
        windows_session_active = windows_media_session_bridge.start()
    except OSError as exc:
        # WinRT surfaces activation failures as OSError (HRESULT).
        print(f"[win-media] startup failed: {exc}", flush=True)

    # Start the global media-key listener. Publishes events to
    # _hotkey_bus → /api/hotkey/events SSE → frontend maps to
    # usePlayer actions. On macOS, pynput needs Accessibility
    # permission; when it doesn't have it, start() succeeds but no
    # events arrive. The user can grant permission later without a
    # restart (the listener picks it up automatically).
    #
    # Skipped when the Windows media session is up. pynput sees every
    # media key without claiming it, so alongside the session a key
    # routed to Tideway would toggle twice, and a key routed to
    # another app (#489) would still reach Tideway too.
    stop_hotkeys = None
    if not windows_session_active:
        try:
            port = int(os.environ.get("TIDAL_DL_PORT", "47823"))
            stop_hotkeys = global_keys_mod.start_global_hotkeys(port)
        except Exception as exc:
            print(f"[global-keys] startup failed: {exc}", flush=True)

    # Register Tideway with macOS Now Playing so media keys
    # (Cmd-F8, hardware keys on a connected keyboard, the Touch
    # Bar's play/pause button, the Control Center widget) route
    # to us instead of Apple Music when Tideway isn't focused.
    # No-ops on non-macOS. See app/audio/macos_now_playing.py.
    try:
        port = int(os.environ.get("TIDAL_DL_PORT", "47823"))
        macos_now_playing_bridge.set_base_url(f"http://127.0.0.1:{port}")
        macos_now_playing_bridge.start()
    except Exception as exc:
        print(f"[macos-np] startup failed: {exc}", flush=True)

    # Linux: register on the session bus as an MPRIS player so the
    # desktop's media layer (GNOME/KDE widgets, lock screen, media
    # keys, playerctl) can see and drive playback. No-ops off Linux
    # or without dbus-next. See app/mpris.py.
    try:
        port = int(os.environ.get("TIDAL_DL_PORT", "47823"))
        mpris_bridge.set_base_url(f"http://127.0.0.1:{port}")
        mpris_bridge.start()
    except Exception as exc:
        print(f"[mpris] startup failed: {exc}", flush=True)

    # Begin Cast device discovery in the background. Cheap — opens
    # one zeroconf browser thread that gets pruned on shutdown. The
    # picker reads from `cast_manager.list_devices()` lazily, so
    # there's no hot loop here, just a continuously-updated cache.
    # See app/audio/cast.py.
    try:
        from app.audio.cast import cast_manager as _cast_manager
        _cast_manager.start_discovery()
        # Wire the local-output silencer so PCMPlayer mutes its
        # sounddevice output while a Cast session is open. PCM tap
        # to the Cast encoder happens BEFORE the silencer in the
        # callback ordering, so the device still gets full audio
        # while local goes quiet.
        try:
            _cast_manager.set_local_silencer(
                _native_player().set_external_output_active
            )
        except Exception as exc:
            print(f"[cast] silencer wire failed: {exc}", flush=True)
    except Exception as exc:
        print(f"[cast] startup failed: {exc}", flush=True)

    # Wire the Tidal Connect manager to the audio engine. Silencer
    # mutes local sounddevice output while a TC session is open
    # (shares the same PCMPlayer flag Cast uses, so they don't
    # fight over the local-output state). Track URL resolver lets
    # the manager mint signed Tidal stream URLs via tidalapi and
    # pack them into the DIDL-Lite metadata that's handed to the
    # OpenHome Playlist.Insert call.
    try:
        from app.audio.tidal_connect import get_manager as _tc_get_manager
        from app.audio.openhome import TrackMetadata as _TrackMetadata
        _tc_mgr = _tc_get_manager()
        _tc_mgr.set_local_silencer(
            _native_player().set_external_output_active
        )

        def _tc_url_resolver(track_id: int):
            """Tidal track id → (stream_url, TrackMetadata).

            Goes through the same tidalapi path the local player
            uses for stream resolution. Hands the device the FIRST
            URL from the manifest — for DASH/HLS that's the
            manifest playlist URL, which OpenHome devices that
            speak DASH/HLS internally will fetch and play.

            This is the bet from the scoping doc: Tidal Connect
            targets accept signed Tidal URLs as DIDL-Lite <res>
            content. If hardware testing shows the bet is wrong,
            fix is localized to this resolver. We'll know in the
            first minute of real-device testing.
            """
            track = tidal.session.track(int(track_id))
            stream = track.get_stream()
            manifest = stream.get_stream_manifest()
            urls = list(getattr(manifest, "urls", []) or [])
            if not urls:
                raise RuntimeError(
                    f"track {track_id}: manifest has no URLs"
                )
            stream_url = urls[0]
            artists = getattr(track, "artists", None) or []
            artist_name = (
                artists[0].name if artists and getattr(artists[0], "name", None)
                else getattr(track, "artist", None)
                and getattr(track.artist, "name", "")
                or ""
            )
            album = getattr(track, "album", None)
            album_name = getattr(album, "name", "") if album else ""
            cover_id = getattr(album, "cover", None) if album else None
            cover_url = (
                f"https://resources.tidal.com/images/"
                f"{(cover_id or '').replace('-', '/')}/640x640.jpg"
                if cover_id
                else ""
            )
            duration_s = int(getattr(track, "duration", 0) or 0)
            codec = (
                getattr(manifest, "codecs", None)
                or getattr(manifest, "get_codecs", lambda: None)()
                or ""
            )
            mime_type = (
                "audio/flac" if "flac" in str(codec).lower()
                else "audio/mp4"
            )
            metadata = _TrackMetadata(
                title=getattr(track, "name", "") or "",
                artist=artist_name,
                album=album_name,
                duration_s=duration_s,
                cover_url=cover_url,
                track_uri=stream_url,
                mime_type=mime_type,
            )
            return (stream_url, metadata)

        _tc_mgr.set_track_url_resolver(_tc_url_resolver)
    except Exception as exc:
        print(f"[tidal-connect] startup wiring failed: {exc}", flush=True)

    # Wire the real Tidal Connect controller. Sister of the OpenHome
    # `tidal_connect` block above. Once verified against hardware,
    # this supersedes the OpenHome path for any device discovered
    # under `_tidalconnect._tcp.local`. See
    # private/features/tidal-connect-real-spec.md for the migration
    # plan.
    #
    # Phase A: just lifecycle. mDNS discovery runs in the background,
    # but no UI surface yet, nothing routes commands to it, the
    # local-output silencer isn't wired, and no URL resolver. Later
    # phases add those.
    #
    # token_provider returns the Tidal user id as a string. That's
    # the exact `sessionCredential` the official desktop client
    # ships on `startSession` (verified against a fake-receiver rig;
    # see private/tools/tidal-connect-capture/).
    try:
        from app.audio import tidal_connect_real as _tcr

        def _tcr_user_id() -> Optional[str]:
            try:
                sess = getattr(tidal, "session", None)
                user = getattr(sess, "user", None) if sess is not None else None
                uid = getattr(user, "id", None) if user is not None else None
                return str(uid) if uid is not None else None
            except Exception:
                return None

        _tcr_mgr = _tcr.start_manager(
            token_provider=_tcr_user_id,
            on_notification=lambda _: None,
        )
        # Silencer mutes the local sounddevice output while a real-TC
        # session is open, same flag Cast / OpenHome / DLNA all use.
        # Audio still streams to its destination. This only gates
        # the local playback path so the user doesn't hear two
        # simultaneous outputs.
        _tcr_mgr.set_local_silencer(
            _native_player().set_external_output_active
        )

        _tcr_mgr.set_track_url_resolver(_tcr_track_queue)
        from app.audio.tidal_connect_queue import (
            QueueProvider, create_playback_queue, update_playback_queue, create_media_info,
        )

        def _tcr_queue_resolver(context, autoplay, position):
            quality = tidal.clamp_quality_to_subscription(context.quality) or "hi_res_lossless"
            wire_quality = {
                "hi_res_lossless": "HI_RES_LOSSLESS", "high_lossless": "LOSSLESS",
                "low_320k": "HIGH", "low_96k": "LOW",
            }.get(quality, "LOSSLESS")
            return create_playback_queue(
                tidal.session, context.ordered_ids, context.order.index(context.index), wire_quality,
                "off" if context.stop_after_current else context.repeat, autoplay, position,
            )

        _tcr_mgr.set_queue_provider(QueueProvider(
            create=_tcr_queue_resolver,
            update=lambda cloud, ids, index, item_id: update_playback_queue(tidal.session, cloud, ids, index, item_id),
            media_info=lambda tid, item_id: create_media_info(tidal.session, tid, item_id),
        ))
    except Exception as exc:
        print(f"[tidal-connect-real] startup failed: {exc}", flush=True)

    # Wire the DLNA / UPnP renderer manager. Same silencer pattern
    # Cast and Tidal Connect use. When the user sends audio to a
    # DLNA target the local sounddevice output goes silent so the
    # two don't fight. Discovery is on-demand (the picker triggers
    # /api/dlna/refresh when its dropdown opens) so there's no
    # background browser to start here. See app/audio/upnp.py.
    try:
        from app.audio.upnp import upnp_manager as _upnp_manager
        _upnp_manager.set_local_silencer(
            _native_player().set_external_output_active
        )
        _upnp_manager.set_source_provider(
            _native_player().get_current_dlna_source
        )
        _upnp_manager.set_metadata_provider(
            _native_player().get_current_track_metadata
        )
        _upnp_manager.set_track_identity_provider(
            _native_player().get_current_track_identity
        )
        _upnp_manager.set_position_provider(
            _native_player().get_current_position_s
        )
        # A preload may already exist when the DLNA session connects (the
        # user switched output mid-track). Let connect() stage it on the
        # renderer so it has a `next` and doesn't stop at track end.
        _upnp_manager.set_next_source_provider(
            _native_player().get_preloaded_source
        )
        # Renderers with a format ceiling (Sonos: 48 kHz) refuse streams
        # above it. The manager re-resolves an out-of-range track at a
        # tier that fits through this.
        _upnp_manager.set_capped_source_resolver(
            _native_player().resolve_stream_urls
        )
        # The renderer is the DLNA playback clock. When its watchdog sees
        # the current bounded track reach the real end, the player emits
        # `ended` so the frontend advances its queue at the renderer's
        # boundary instead of the desktop decoder's earlier EOF.
        _upnp_manager.set_renderer_ended_callback(
            _native_player().on_renderer_track_ended
        )
    except Exception as exc:
        print(f"[upnp] startup wiring failed: {exc}", flush=True)

    # Cold-start prefetch: warm the manifest cache for whatever was
    # playing when the user last quit, BEFORE the React shell even
    # mounts. By the time the frontend's restore-on-launch effect
    # fires `api.player.load(persisted_track)`, the cache hit skips
    # the three Tidal API roundtrips (track / stream / manifest) +
    # the init + first-media segment fetches — taking ~500-1500 ms
    # off the click-to-audio time on the user's first play after
    # launching the app.
    #
    # Fires in a daemon thread so a slow (or failing) Tidal session
    # doesn't block lifespan startup. Failures inside `prefetch()`
    # are already swallowed; if Tidal auth hasn't been refreshed
    # yet at this moment, the prefetch is a silent no-op and the
    # user pays the same cold-start cost they pay today.
    threading.Thread(
        target=_prefetch_persisted_now_playing,
        name="cold-start-prefetch",
        daemon=True,
    ).start()

    # AOTY pre-warm. The Home page's two AOTY rows take 30-60s to
    # populate on a fully cold cache (HTML fetch is ~1s, Tidal
    # resolution of 30+60 albums via 3 jittered workers is the
    # bottleneck). Per-album resolutions are cached on disk for 30
    # days, so warm launches mostly skip the resolve work and the
    # cost reduces to the ~1s HTML fetch. First launch on a new
    # install (or after a cache wipe) still pays the full cost, but
    # it pays it in the background instead of after the user opens
    # Home, so by the time they navigate the rows are populated.
    #
    # Daemon thread for the same reason as the prefetch above:
    # don't block lifespan startup on Tidal or AOTY availability.
    # If Tidal auth isn't ready yet, individual resolves return
    # None for `tidal_album` and aoty_resolver doesn't persist
    # those misses, so when the user later navigates to Home the
    # resolver re-runs from scratch. Worst case the user pays
    # the cost they pay today; we never cache a poisoned listing.
    def _prewarm_aoty() -> None:
        try:
            # AOTY is behind a Cloudflare managed challenge, cleared by
            # the desktop shell's webview (app/aoty_clearance.py). That
            # solver registers from `desktop.py` once pywebview is up,
            # which is a few seconds after this lifespan startup runs.
            # Warming before then would burn the prewarm on a fetch that
            # cannot succeed, so wait for the shell to be ready. Times
            # out silently under `run.sh` / `--browser`, where no solver
            # ever registers and the rows stay empty by design.
            aoty_clearance.wait_for_solver(60.0)
            # The only place allowed to solve: the Home rows never wait
            # on a solve, they use the clearance this earns or show the
            # "unavailable" notice at once.
            with aoty_clearance.solving_allowed():
                year = datetime.now().year
                listing_top = aoty_module.top_albums_of_year(year, limit=30)
                aoty_resolver.resolve_listing(listing_top)
                listing_new = aoty_module.recent_releases(limit=60)
                aoty_resolver.resolve_listing(listing_new)
        except Exception:
            # Best-effort. If pre-warm fails the user just pays
            # the cost on first navigation, same as today.
            pass

    # Skip the pre-warm thread under pytest. The daemon thread runs
    # against `server.tidal` and `server.album_to_dict`; if a different
    # test later swaps those out via monkeypatch, the still-running
    # pre-warm thread silently lands extra calls on the stubbed
    # versions and breaks any test that asserts on call counts
    # (test_aoty_resolver.test_cache_hit_short_circuits_search). The
    # pre-warm has zero value during tests anyway since they tear down
    # the app before any frontend request lands.
    if "pytest" not in sys.modules:
        threading.Thread(
            target=_prewarm_aoty,
            name="aoty-prewarm",
            daemon=True,
        ).start()

    # Tidal realtime listener: pauses local playback when another
    # device on the user's Tidal account starts playing. The listener
    # itself is currently a scaffold; the protocol-specific bits
    # (WebSocket URL, frame parser) need a packet capture from the
    # Tidal web client to land before this does anything. Until then
    # start() reports phase=disabled and never opens a connection.
    # Wiring it now so the settings toggle, status endpoint, and
    # lifespan hook are in place when the protocol capture lands.
    def _on_other_device_started(payload: dict) -> None:
        if not getattr(settings, "pause_on_other_device", True):
            # User opted out: keep playing through cross-device events.
            return
        global _cross_device_pause_device
        # Record which device caused the pause BEFORE actually
        # pausing so a fast frontend poll of /api/player/state right
        # after the SSE pause event already sees the reason. The
        # _on_player_state callback clears this on the next play.
        device = (payload.get("clientDisplayName") if payload else None) or "another device"
        _cross_device_pause_device = str(device)
        try:
            _native_player().pause()
        except Exception as exc:
            print(
                f"[tidal-realtime] pause-on-other-device failed: {exc!r}",
                flush=True,
            )

    def _tidal_token_provider() -> Optional[str]:
        try:
            return getattr(tidal.session, "access_token", None)
        except Exception:
            return None

    try:
        _rt_listener = tidal_realtime.start_listener(
            token_provider=_tidal_token_provider,
            on_other_device_started=_on_other_device_started,
        )
    except Exception as exc:
        print(f"[tidal-realtime] startup failed: {exc!r}", flush=True)
        _rt_listener = None

    # When PCMPlayer transitions into the playing state, send a
    # USER_ACTION frame on the Pushkin WebSocket. That's how
    # Tidal's backend learns "this device is now the active one"
    # and pushes PRIVILEGED_SESSION_NOTIFICATION to the other
    # devices on the same account so they pause. Without this,
    # cross-device pause only works one way: other devices can
    # interrupt Tideway, but Tideway can't interrupt them.
    if _rt_listener is not None:
        _last_was_playing = [False]

        def _on_player_state(snapshot) -> None:
            global _cross_device_pause_device
            is_playing = getattr(snapshot, "state", None) == "playing"
            if is_playing and not _last_was_playing[0]:
                _rt_listener.signal_user_action_sync()
                # Clear the cross-device pause banner the moment
                # the user resumes (or starts a new track). The
                # banner only makes sense while paused-by-someone-
                # else; once the local user takes over again the
                # message is stale.
                _cross_device_pause_device = None
            _last_was_playing[0] = is_playing

        try:
            _native_player().subscribe(_on_player_state)
        except Exception as exc:
            print(
                f"[tidal-realtime] subscribe to player failed: {exc!r}",
                flush=True,
            )

    try:
        yield
    finally:
        # Disconnect any active Tidal Connect session before
        # shutting down. Sends Stop to the device so it doesn't
        # keep playing whatever was loaded.
        try:
            from app.audio.tidal_connect import get_manager as _tc_get_manager
            _tc_get_manager().disconnect()
        except Exception:
            pass
        # Tear down the real Tidal Connect manager. Closes any active
        # session so the device doesn't keep playing whatever was
        # loaded, and stops the mDNS browser cleanly.
        try:
            from app.audio.tidal_connect_real import stop_manager as _tcr_stop
            _tcr_stop()
        except Exception:
            pass
        if stop_hotkeys is not None:
            try:
                stop_hotkeys()
            except Exception:
                pass
        # Stop Cast discovery — releases the zeroconf socket and the
        # browser thread. Best-effort; we don't block shutdown on it.
        try:
            from app.audio.cast import cast_manager as _cast_manager
            _cast_manager.stop_discovery()
        except Exception:
            pass
        # Disconnect any active DLNA / UPnP session so the device
        # gets AVTransport.Stop on the way out and isn't left
        # holding a dead HTTP pull. Best-effort.
        try:
            from app.audio.upnp import upnp_manager as _upnp_manager
            _upnp_manager.disconnect()
        except Exception:
            pass
        # Cancel the Tidal realtime listener task. No-op when the
        # listener stayed disabled (protocol capture still pending).
        try:
            tidal_realtime.stop_listener()
        except Exception:
            pass
        # Close the shared requests session so sockets in its connection pool
        # are released cleanly on reload/shutdown.
        try:
            SESSION.close()
        except Exception:
            pass


# ORJSONResponse hands serialization off to orjson, which is a Rust
# extension and releases the GIL during encoding. For the artist
# endpoint's ~270KB response (built from 150+ dict comprehensions),
# this drops the JSON-encode portion of the GIL hold from ~3-5ms to
# under 1ms and stops blocking the audio callback during that window.
# Routes that already return a `Response` subclass (StreamingResponse,
# HTMLResponse for the Spotify callback, etc.) are unaffected — only
# the dict-returning routes route through it.
#
# Defined here rather than imported from fastapi.responses, which
# deprecated its ORJSONResponse on the grounds that FastAPI's own
# Pydantic-based serialization "is faster and doesn't need a custom
# response class". Measured on a 161 KB artist-shaped payload, it is
# not: orjson 0.09 ms, pydantic-core 0.58 ms, stdlib json 0.87 ms.
# Taking the deprecation's advice would make the encode roughly six
# times longer, which is the GIL hold this class exists to keep off the
# audio callback.
#
# Only the import was deprecated, not orjson. The body below is what
# FastAPI's class does, options included; keeping our own drops the
# warning without giving up the measurement.
import orjson  # noqa: E402
from starlette.responses import JSONResponse as _JSONResponse  # noqa: E402


class _ORJSONResponse(_JSONResponse):
    def render(self, content: Any) -> bytes:
        return orjson.dumps(
            content,
            option=orjson.OPT_NON_STR_KEYS | orjson.OPT_SERIALIZE_NUMPY,
        )


app = FastAPI(
    title="Tideway",
    lifespan=lifespan,
    default_response_class=_ORJSONResponse,
)


# Any Tidal request inside a backoff window raises this. FastAPI would
# otherwise render it as a raw 500 — convert to a clean 503 with a
# Retry-After-style message. Anything asking for Tidal data lands here
# so the UI can fail gracefully (and the TidalBackoffBanner is already
# explaining the situation at the top of the screen).
from fastapi.requests import Request as _FastAPIRequest
from fastapi.responses import JSONResponse as _FastAPIJSONResponse
@app.exception_handler(TidalBackoffError)
async def _tidal_backoff_handler(request: _FastAPIRequest, exc: TidalBackoffError):
    return _FastAPIJSONResponse(
        status_code=503,
        content={
            "detail": (
                "Tideway is holding off Tidal requests after a rate-limit "
                "or abuse-detection response. Try again in "
                f"{int(exc.seconds_remaining)}s."
            ),
            "tidal_backoff": True,
            "seconds_remaining": exc.seconds_remaining,
            "reason": exc.reason,
        },
        headers={"Retry-After": str(max(1, int(exc.seconds_remaining)))},
    )

# Localhost-only tool: restrict CORS to the Vite dev server origin and list
# only the methods/headers we actually use. In production (single-origin
# serving from FastAPI) this middleware is effectively a no-op.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type"],
    allow_credentials=True,
)

# --- concurrency diagnostics ---------------------------------------
#
# Nearly every endpoint in this file is a sync `def`, which Starlette
# runs on anyio's worker threadpool rather than the event loop. That
# pool defaults to 40 threads and nothing here raises it, so a 41st
# concurrent request waits for a thread instead of being served.
#
# Measured on a synthetic app with the same shape (sync endpoints,
# default limiter): a latency-sensitive endpoint answers in 1-2 ms with
# 39 slow requests in flight, 273 ms at 45, 951 ms at 60 and 1951 ms at
# 100. It is a cliff, not a slope — nothing at all until the pool is
# full, then queue-depth times however long the blocking calls take.
#
# What was never established is whether Tideway reaches 40 in normal
# use. That matters because it is the leading explanation for four
# separate reports — UI lag, "Fetch is aborted", covers not rendering,
# and pause feeling unresponsive — and nobody has confirmed or killed
# it. Rather than manufacture load to find out, this records what real
# sessions actually do, so a user who hits the lag can read the answer
# off /api/diagnostics/concurrency afterwards.
#
# Deliberately cheap: two integer updates under a lock held for a few
# microseconds, on a path that is already doing network I/O. Nothing
# here allocates per request beyond one dict entry that is removed in a
# finally block.
_conc_lock = threading.Lock()
# Requests currently accepted but not yet returned, keyed by a counter.
# Value is (path, started_monotonic). Bounded by concurrency, so tens
# of entries at worst.
_conc_active: dict = {}
_conc_next_id = 0
_conc_stats = {
    "requests": 0,
    "peak_in_flight": 0,
    "peak_at": None,
    "peak_paths": [],
    # Requests that began while the pool was already full. Non-zero
    # here is the whole question answered: it means real usage queues.
    "started_while_saturated": 0,
    "peak_threads_borrowed": 0,
    # Sampled in the middleware, which runs on the event loop. anyio's
    # limiter is loop-bound state and raises when read from a worker
    # thread, so a sync endpoint cannot read it directly — and the
    # diagnostic endpoint has to stay sync because the auth guard in
    # front of it blocks (it waits on session-ready and can fall
    # through to a network check_login).
    "thread_pool_size": 0,
    "threads_borrowed": 0,
}


def _thread_pool_size() -> int:
    """Total tokens on anyio's default thread limiter — the number of
    sync endpoints that can run at once. Read live rather than
    hardcoded to 40 so raising it doesn't silently invalidate this."""
    try:
        import anyio.to_thread

        return int(anyio.to_thread.current_default_thread_limiter().total_tokens)
    except Exception:
        # Only reachable if anyio changes this API; the diagnostic
        # degrades to "unknown ceiling" rather than breaking requests.
        return 0


def _threads_borrowed() -> int:
    try:
        import anyio.to_thread

        return int(anyio.to_thread.current_default_thread_limiter().borrowed_tokens)
    except Exception:
        return 0


@app.middleware("http")
async def _track_concurrency(request: Request, call_next):
    global _conc_next_id
    path = request.url.path
    pool = _thread_pool_size()
    with _conc_lock:
        _conc_next_id += 1
        rid = _conc_next_id
        _conc_active[rid] = (path, time.monotonic())
        in_flight = len(_conc_active)
        _conc_stats["requests"] += 1
        if pool and in_flight > pool:
            _conc_stats["started_while_saturated"] += 1
        if in_flight > _conc_stats["peak_in_flight"]:
            _conc_stats["peak_in_flight"] = in_flight
            _conc_stats["peak_at"] = datetime.now(timezone.utc).isoformat()
            # Snapshot what was actually in flight at the high-water
            # mark. Without it a peak of 60 says nothing about which
            # part of the app produced it.
            _conc_stats["peak_paths"] = sorted(
                p for p, _ in _conc_active.values()
            )
    borrowed = _threads_borrowed()
    # Plain assignments; a lost update here costs one sample and is not
    # worth taking the lock again for.
    _conc_stats["thread_pool_size"] = pool
    _conc_stats["threads_borrowed"] = borrowed
    if borrowed > _conc_stats["peak_threads_borrowed"]:
        _conc_stats["peak_threads_borrowed"] = borrowed
    try:
        return await call_next(request)
    finally:
        with _conc_lock:
            _conc_active.pop(rid, None)


# Per-domain routers extracted from the all-in-one server.py — see
# `app/routers/__init__.py` for the playbook + which domains have
# moved. New extractions add their `include_router` call here.
from app.routers.autostart import router as autostart_router
from app.routers.hotkey import hotkey_events
from app.routers.hotkey import router as hotkey_router
from app.routers.notify import router as notify_router

app.include_router(autostart_router)
app.include_router(hotkey_router)
app.include_router(notify_router)


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def item_to_dict(item: DownloadItem) -> dict:
    return {
        "id": item.item_id,
        "title": item.title,
        "artist": item.artist,
        "album": item.album,
        "track_num": item.track_num,
        "status": item.status.value,
        "progress": item.progress,
        "error": item.error,
        "file_path": item.file_path,
        # Realtime throughput in bytes/sec while the row is in
        # IN_PROGRESS, otherwise 0. Frontend formats as MB/s for
        # display in the Downloads panel; older clients that don't
        # know this key just ignore it.
        "speed_bps": getattr(item, "speed_bps", 0.0),
    }


def _first(fn):
    try:
        return fn()
    except Exception:
        return None


def _image_url(obj, size: int = 320) -> Optional[str]:
    for candidate in (size, 640, 320, 160, 750, 1080):
        try:
            url = obj.image(candidate)
            if url:
                return url
        except Exception:
            continue
    try:
        pic = getattr(obj, "picture", None)
        if pic:
            return f"https://resources.tidal.com/images/{pic.replace('-', '/')}/{size}x{size}.jpg"
    except Exception:
        pass
    return None


def _artists(obj) -> list[dict]:
    def _ref(a) -> dict:
        # Pull the picture UUID off the embedded artist when Tidal
        # ships one. Most track/album payloads include it for each
        # artist entry; the album-page pill and similar chrome read
        # this so they don't have to round-trip to /api/artist for
        # just an avatar.
        pic_uuid = getattr(a, "picture", None)
        picture = (
            _cover_url_from_uuid(pic_uuid, 160)
            if isinstance(pic_uuid, str) and pic_uuid
            else None
        )
        return {"id": str(a.id), "name": a.name, "picture": picture}

    out: list[dict] = []
    try:
        for a in obj.artists or []:
            out.append(_ref(a))
    except Exception:
        pass
    if not out:
        try:
            a = obj.artist
            if a is not None:
                out.append(_ref(a))
        except Exception:
            pass
    return out


def track_to_dict(t) -> dict:
    album = _first(lambda: t.album)
    # tidalapi populates `mixes` from the raw track payload — it's a
    # dict keyed by mix type ("TRACK_MIX" for the per-track radio).
    # Pass the id through so the frontend can navigate straight to
    # Tidal's proper mix page (with composite cover + metadata) from
    # any track menu, no extra API round-trip needed.
    mixes = _first(lambda: t.mixes) or {}
    track_mix_id = (
        mixes.get("TRACK_MIX") if isinstance(mixes, dict) else None
    )
    # media_metadata_tags — e.g. ['HIRES_LOSSLESS'] or ['LOSSLESS']. The
    # Library / search format filter + download-dropdown badge use this
    # to tell hi-res releases from CD-res. We don't surface audio_modes
    # (DOLBY_ATMOS / SONY_360RA) — Tidal won't serve those streams to
    # our client_id anyway.
    media_tags = _first(lambda: t.media_metadata_tags) or []
    return {
        "kind": "track",
        "id": str(t.id),
        "name": t.name,
        # Tidal keeps a remix or edit label ("Extended Mix", "Live")
        # apart from the title, so an album with several mixes of one
        # song has identical names. The frontend shows it next to the
        # name; without it those tracks can't be told apart.
        "version": _first(lambda: t.version) or None,
        "duration": _first(lambda: t.duration) or 0,
        "track_num": _first(lambda: t.track_num) or 0,
        "explicit": bool(_first(lambda: t.explicit)),
        "artists": _artists(t),
        "album": {
            "id": str(album.id),
            "name": album.name,
            "cover": _image_url(album, 320),
        } if album else None,
        "share_url": _first(lambda: t.share_url),
        "track_mix_id": track_mix_id,
        "media_tags": [m for m in media_tags if m] if media_tags else [],
        # International Standard Recording Code — universal track id
        # shared across Spotify / Tidal / Apple / etc. Used by the
        # Spotify-enrichment path to resolve a Tidal track to its
        # Spotify counterpart (and thus to global play counts).
        "isrc": _first(lambda: t.isrc),
        # Tidal's 100%-AI-generated flag (its July 2026 AI policy).
        # None when the payload didn't carry it (older cached objects
        # or endpoints that omit it); True/False otherwise. The
        # frontend can badge it; hide_ai_content filtering keys off it.
        "ai": _first(lambda: t.ai),
    }


def _album_is_streamable(a) -> bool:
    """Whether Tidal will actually let this album play.

    Tidal's catalog returns records it then refuses to stream
    (region-locked, delisted, not-yet-released). `streamReady` /
    `allowStreaming` are Tidal's own flags for that. Treat an album
    as dead only on an explicit False — when the flag is missing
    (some page modules omit it) assume playable so a sparse payload
    doesn't blank a whole shelf.
    """
    if _first(lambda: a.available) is False:
        return False
    if _first(lambda: a.allow_streaming) is False:
        return False
    return True


def album_to_dict(a) -> dict:
    release_date = _first(lambda: a.release_date)
    media_tags = _first(lambda: a.media_metadata_tags) or []
    return {
        "kind": "album",
        "id": str(a.id),
        "name": a.name,
        # Tidal's release classification, lower-cased; None when
        # omitted. In practice Tidal only ever sends ALBUM / EP /
        # SINGLE (never a compilation flag — that split comes from
        # the curated artist-page module instead), but it's accurate
        # metadata so it's surfaced for any UI that wants it.
        "album_type": (
            str(_first(lambda: a.type)).lower()
            if _first(lambda: a.type)
            else None
        ),
        "num_tracks": _first(lambda: a.num_tracks) or 0,
        "year": _first(lambda: a.year),
        "duration": _first(lambda: a.duration) or 0,
        "cover": _image_url(a, 640),
        "artists": _artists(a),
        "explicit": bool(_first(lambda: a.explicit)),
        # Tidal's own streamability verdict (streamReady /
        # allowStreaming). False = listed but not playable here.
        "available": _album_is_streamable(a),
        "share_url": _first(lambda: a.share_url),
        # Release date as an ISO date string (YYYY-MM-DD); the Tidal
        # object exposes it as a datetime.date. Frontend formats it.
        "release_date": str(release_date) if release_date else None,
        # Copyright line, usually "℗ 2024 <Label>" — we show it at the
        # bottom of the album page the way Tidal does.
        "copyright": _first(lambda: a.copyright) or None,
        # Format tags for the library / search filter chip row +
        # download-dropdown Max/Lossless annotation.
        "media_tags": [m for m in media_tags if m] if media_tags else [],
    }


def _norm_title(s: Optional[str]) -> str:
    """Normalise an album / track name for explicit-dupe matching. Drop
    anything after a final '(Clean)' / '(Explicit)' marker so we treat
    'Rodeo' and 'Rodeo (Clean)' as the same record."""
    if not s:
        return ""
    base = s.strip().lower()
    base = re.sub(r"\s*\((clean|explicit)\)\s*$", "", base)
    return base


def filter_explicit_dupes(items: list, preference: str, *, kind: str) -> list:
    """Collapse explicit / clean pairs of the same album or track.

    `preference` is whatever is stored in settings.explicit_content_preference:
    'explicit' (default), 'clean', or 'both'. 'both' returns the list
    unchanged; the other two drop the unwanted edition when a matching
    pair exists, and leave solo entries alone.

    Items are matched on (normalised_name, version, primary_artist_id)
    for albums and (normalised_name, normalised_album, primary_artist_id)
    for tracks, so a Deluxe re-release never merges into its original
    and the same song on two different albums stays distinct."""
    if preference not in ("explicit", "clean"):
        return list(items)

    def _primary_artist_id(item) -> str:
        try:
            artists = getattr(item, "artists", None) or []
            if artists:
                aid = getattr(artists[0], "id", None)
                if aid is not None:
                    return str(aid)
        except Exception:
            pass
        try:
            aid = getattr(getattr(item, "artist", None), "id", None)
            return str(aid) if aid is not None else ""
        except Exception:
            return ""

    def _key(item):
        primary = _primary_artist_id(item)
        name = _norm_title(getattr(item, "name", None))
        if kind == "album":
            version = (getattr(item, "version", "") or "").strip().lower()
            rd = getattr(item, "release_date", None) or getattr(
                item, "available_release_date", None
            )
            year = rd.year if rd is not None else None
            return ("album", name, version, primary, year)
        album_obj = getattr(item, "album", None)
        album_name = _norm_title(getattr(album_obj, "name", None)) if album_obj else ""
        return ("track", name, album_name, primary)

    # Group items by key preserving first-seen order. If more than one
    # edition exists under the same key, pick the preferred one.
    buckets: dict[tuple, list] = {}
    order: list[tuple] = []
    for it in items:
        key = _key(it)
        if key not in buckets:
            order.append(key)
            buckets[key] = []
        buckets[key].append(it)

    out: list = []
    want_explicit = preference == "explicit"
    for key in order:
        bucket = buckets[key]
        if len(bucket) == 1:
            out.append(bucket[0])
            continue
        # Prefer the requested edition; fall back to the first-seen when
        # the preferred one isn't present.
        preferred = next(
            (x for x in bucket if bool(getattr(x, "explicit", False)) == want_explicit),
            bucket[0],
        )
        out.append(preferred)
    return out


def filter_ai_tracks(items: list) -> list:
    """Drop tracks Tidal tagged as 100% AI-generated, honouring the
    hide_ai_content setting.

    `items` is a list of tidalapi Track objects (the `ai` attribute is
    populated by the parse patch in app/tidal_client.py). No-op when the
    setting is off, so browse lists are untouched for users who leave
    AI content enabled. A missing/None `ai` (older cached objects, or an
    endpoint that omitted the flag) is treated as not-AI: we only drop
    on an explicit True so a sparse payload never blanks a shelf. This
    mirrors Tidal's own client, which keeps the toggle local rather than
    on the account and removes flagged tracks from listings when it's
    on."""
    if not getattr(settings, "hide_ai_content", False):
        return list(items)
    return [it for it in items if getattr(it, "ai", None) is not True]


def artist_to_dict(a) -> dict:
    return {
        "kind": "artist",
        "id": str(a.id),
        "name": a.name,
        "picture": _image_url(a, 750),
    }


def playlist_to_dict(p) -> dict:
    creator_obj = _first(lambda: p.creator)
    creator_name = _first(lambda: creator_obj.name) if creator_obj else None
    # Pass creator_id through even when it's 0 so the frontend can
    # inspect it; the frontend filters out the 0-sentinel (Tidal
    # editorial accounts) before rendering a profile link. Kept raw
    # so future debugging can tell "no creator" from "editorial
    # creator".
    creator_id_raw = getattr(creator_obj, "id", None) if creator_obj else None
    creator_id = str(creator_id_raw) if creator_id_raw is not None else None
    return {
        "kind": "playlist",
        "id": str(p.id),
        "name": p.name,
        "description": _first(lambda: p.description) or "",
        "num_tracks": _first(lambda: p.num_tracks) or 0,
        "duration": _first(lambda: p.duration) or 0,
        "cover": _image_url(p, 750),
        "creator": creator_name,
        "creator_id": creator_id,
        "owned": tidal.owns_playlist(p),
        "share_url": _first(lambda: p.share_url),
    }


def _require_auth() -> None:
    if not _is_logged_in():
        raise HTTPException(status_code=401, detail="Not authenticated")


def _require_local_access() -> None:
    """Allow access when the user is logged in OR offline mode is on.

    Used for endpoints that only touch local state (on-disk library,
    cached playback, settings, stats, reveal). When offline_mode is set,
    a signed-out user can still browse and play what they've already
    downloaded — that's the whole point of the toggle.
    """
    if _is_logged_in():
        return
    if getattr(settings, "offline_mode", False):
        return
    raise HTTPException(status_code=401, detail="Not authenticated")


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


# Marker the desktop launcher uses to confirm a localhost port is occupied
# by *this* app rather than some unrelated server squatting on the port.
_HEALTH_MARKER = "tidal-downloader"

# Set by the desktop launcher so /api/_internal/focus can raise the window.
# The launcher registers a callable that runs on the pywebview thread; if
# nobody registered one (web-only dev run) the endpoint no-ops.
_focus_callback: Optional[Callable[[], None]] = None

# Set by the desktop launcher so /api/_internal/quit can tear the
# app down from the UI's Quit menu. The native red-X already does
# this directly via window.destroy(); the endpoint exists so a
# JS-side "Quit" affordance has the same effect.
_quit_callback: Optional[Callable[[], None]] = None

# Set by the desktop launcher so /api/_internal/mini_player can spawn
# a second pywebview window. No-op in plain-browser dev mode.
_mini_player_callback: Optional[Callable[[], None]] = None

# Set by the desktop launcher so /api/auth/login/inapp/start can
# open a pywebview child window pointed at Tidal's PKCE login URL
# and intercept the tidal:// redirect automatically, skipping the
# copy-the-Oops-URL paste step the dev-mode login still needs.
_inapp_login_callback: Optional[Callable[[str], None]] = None

# In-app login state surface. The frontend polls
# /api/auth/login/inapp/state alongside /api/auth/status so when
# the shell aborts a login early (SSO provider detected, timeout,
# user closed the window) the UI switches out of the spinner
# state immediately instead of hanging for 10 minutes.
_inapp_login_state: dict[str, object] = {"phase": "idle"}


def set_inapp_login_phase(phase: str) -> None:
    """Called by desktop.py to flag state transitions on the in-
    app login. Valid phases: idle, active, aborted_sso, closed,
    unauthorized."""
    _inapp_login_state["phase"] = phase


def register_focus_callback(fn: Callable[[], None]) -> None:
    global _focus_callback
    _focus_callback = fn


def register_quit_callback(fn: Callable[[], None]) -> None:
    global _quit_callback
    _quit_callback = fn


def register_mini_player_callback(fn: Callable[[], None]) -> None:
    global _mini_player_callback
    _mini_player_callback = fn


def register_inapp_login_callback(fn: Callable[[str], None]) -> None:
    global _inapp_login_callback
    _inapp_login_callback = fn


# Set by the desktop launcher: opens pywebview's native folder dialog
# and returns the chosen path, or None if the user cancelled. Unset in
# a plain-browser dev run, where there is no window to parent it to.
_folder_dialog_callback: Optional[Callable[[str], Optional[str]]] = None


def register_folder_dialog_callback(fn: Callable[[str], Optional[str]]) -> None:
    global _folder_dialog_callback
    _folder_dialog_callback = fn


# ---------------------------------------------------------------------------
# App version + update check
# ---------------------------------------------------------------------------

# Read from repo-root VERSION at startup. Same file the mac spec's
# Info.plist reads from, so everything agrees. When running frozen
# (packaged), _MEIPASS is the Resources root — VERSION lives at the
# bundle root via the spec's datas entry.
def _read_app_version() -> str:
    candidates = []
    if getattr(sys, "frozen", False):
        meipass = Path(getattr(sys, "_MEIPASS", ""))
        if meipass.is_dir():
            candidates.append(meipass / "VERSION")
    candidates.append(Path(__file__).resolve().parent / "VERSION")
    for p in candidates:
        try:
            if p.is_file():
                v = p.read_text().strip()
                if v:
                    return v
        except Exception:
            continue
    return "0.0.0"


APP_VERSION = _read_app_version()

# GitHub repo we check for the newest release. Public and
# unauthenticated, so the rate limit is 60 requests per hour per IP,
# which is plenty for a startup-time probe.
#
# Defaults to the upstream repo so packaged builds get update checks
# without any extra config. Forks and private builds can point the
# check at their own releases by setting TIDEWAY_UPDATE_REPO. Set it
# to an empty string to disable auto update entirely.
_UPDATE_REPO = os.environ.get("TIDEWAY_UPDATE_REPO", "J-M-PUNK/tideway")

# Cache the latest-release lookup so mashing F5 in the frontend doesn't
# burn the GitHub rate limit. 1 hour TTL — update checks don't need to
# be realtime.
_update_cache: dict = {}
_update_cache_lock = threading.Lock()
_UPDATE_CACHE_TTL_SEC = 3600.0


def _running_in_flatpak() -> bool:
    """True when this process is running inside a Flatpak sandbox.

    The Flatpak runtime drops `/.flatpak-info` into every sandboxed
    process's root and sets `$FLATPAK_ID`; either is enough on its
    own but checking both shields against odd hosts that mount one
    without the other. Used to redirect the in-app self-updater away
    from the AppImage download path — Flatpak users get their
    updates through `flatpak update`, not by re-running an installer.
    """
    if os.environ.get("FLATPAK_ID"):
        return True
    try:
        return Path("/.flatpak-info").is_file()
    except OSError:
        return False


def _parse_semver(v: str) -> tuple[int, ...]:
    """Parse 'v1.2.3' / '1.2.3' / '1.2.3-beta' → (1, 2, 3). Tags that
    don't parse get (0,) so they always compare as older than a real
    version — intentional; lets us ignore dev / pre-release tags."""
    s = v.strip().lstrip("vV")
    # Strip any pre-release / build-metadata suffix for the comparison.
    for sep in ("-", "+"):
        idx = s.find(sep)
        if idx >= 0:
            s = s[:idx]
    parts: list[int] = []
    for chunk in s.split("."):
        try:
            parts.append(int(chunk))
        except ValueError:
            return (0,)
    return tuple(parts) if parts else (0,)


@app.get("/api/version")
def app_version() -> dict:
    return {"version": APP_VERSION}


# Settings fields to redact when included in the activity report.
# Anything here gets replaced with a "<redacted>" sentinel before
# the report is written. Anchors against the credentials guarantee
# in the user-facing description of the activity-report feature:
# "settings (with credentials stripped)".
_DIAGNOSTICS_REDACT_KEYS = ("spotify_client_id",)


def _build_activity_report() -> dict:
    """Assemble the full diagnostic snapshot used by the Save Activity
    Report button. Everything here is best-effort — if any single
    section fails, it's recorded as an error string and the rest of
    the report is still produced. The whole point is to be useful
    even when the app is in a degraded state (e.g. user can't sign
    in and is reporting a bug)."""
    report: dict = {
        "schema": 1,
        "generated_at": datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
        "app": {
            "version": APP_VERSION,
            "frozen": bool(getattr(sys, "frozen", False)),
        },
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
            "python": platform.python_version(),
        },
        "auth": {
            # Just the boolean, not the token. Knowing whether the
            # user is signed in is part of "what state was the app in
            # when this happened"; the token is irrelevant to a bug
            # report and a credential.
            "logged_in": _is_logged_in(),
        },
    }

    # Settings (redacted). Build directly from the live `settings`
    # global — that way the report reflects what the running process
    # is actually using, not whatever's currently on disk.
    try:
        settings_dict = asdict(settings)
        for key in _DIAGNOSTICS_REDACT_KEYS:
            if key in settings_dict and settings_dict[key]:
                settings_dict[key] = "<redacted>"
        report["settings"] = settings_dict
    except Exception as exc:
        report["settings"] = {"error": f"{type(exc).__name__}: {exc}"}

    # Player snapshot — only if the player is already constructed.
    # Calling _native_player() here would lazily construct it just
    # to dump diagnostics, which would leave a side effect on a
    # process that previously never touched audio. Read the
    # singleton directly instead.
    try:
        if _pcm_player_singleton is not None:
            report["player"] = _snapshot_dict(_pcm_player_singleton.snapshot())
        else:
            report["player"] = {"state": "not_initialized"}
    except Exception as exc:
        report["player"] = {"error": f"{type(exc).__name__}: {exc}"}

    # Audio devices. Three pieces:
    #   - what the user picked in settings (the id),
    #   - what the player resolved that to (best-effort device name),
    #   - the full sounddevice enumeration (host APIs, channel counts,
    #     default sample rates) — this is where most "wrong device
    #     selected" bug reports actually get answered.
    audio: dict = {
        "configured_device_id": getattr(settings, "audio_output_device", "") or None,
    }
    try:
        if _pcm_player_singleton is not None:
            audio["player_devices"] = _pcm_player_singleton.list_output_devices()
        else:
            audio["player_devices"] = None
    except Exception as exc:
        audio["player_devices"] = {"error": f"{type(exc).__name__}: {exc}"}
    # Playback-health counters — cumulative under/overruns, queue
    # starvations, and callback jitter. This is the section that
    # answers "why does it stutter": each counter maps to a distinct
    # cause (driver vs our throughput vs GIL/CPU contention), so a
    # remote bug report becomes triageable from the report alone
    # instead of needing the audio.log the reporter usually can't reach.
    try:
        if _pcm_player_singleton is not None:
            audio["health"] = _pcm_player_singleton.audio_health()
        else:
            audio["health"] = None
    except Exception as exc:
        audio["health"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        import sounddevice as sd  # type: ignore

        # query_devices() returns a list of dicts plus host APIs
        # available via query_hostapis(). Capture both — the host
        # API id stored on each device only makes sense alongside
        # the host APIs list.
        devices = sd.query_devices()
        # `query_devices()` may return either a list of dicts or, in
        # some sounddevice versions, a DeviceList that's iterable but
        # not a plain list. Coerce to list[dict] for JSON.
        audio["sounddevice_devices"] = [dict(d) for d in devices]
        audio["sounddevice_hostapis"] = [
            dict(h) for h in sd.query_hostapis()
        ]
        defaults = sd.default.device
        audio["sounddevice_default_input_idx"] = (
            defaults[0] if isinstance(defaults, (list, tuple)) else None
        )
        audio["sounddevice_default_output_idx"] = (
            defaults[1] if isinstance(defaults, (list, tuple)) else None
        )
    except Exception as exc:
        audio["sounddevice_error"] = f"{type(exc).__name__}: {exc}"
    report["audio"] = audio

    return report


@app.post("/api/diagnostics/save-activity-report")
def save_activity_report() -> dict:
    """Write a diagnostic snapshot to ~/Downloads/tideway-activity-
    <timestamp>.json. Intentionally unauthenticated so users who
    can't sign in can still produce one when they file a bug.

    The path is OS-aware: ~/Downloads on macOS / Linux, the user's
    Downloads folder on Windows resolved through the shell's known-
    folder if available, otherwise the home directory as a fallback.
    """
    report = _build_activity_report()
    # Filename-safe ISO-ish timestamp with the colons swapped out so
    # Windows accepts it (NTFS won't allow `:`). Local time so users
    # filing reports recognize the time they hit the button.
    ts = datetime.now().strftime("%Y%m%dT%H%M%S")
    filename = f"tideway-activity-{ts}.json"

    # Resolve the Downloads folder. Path.home()/"Downloads" works on
    # all three platforms when the OS uses the standard locale and
    # the user hasn't moved the folder. If it doesn't exist (locale
    # difference, custom folder structure, server-style install),
    # fall through to $HOME so the report still lands somewhere
    # discoverable.
    downloads = Path.home() / "Downloads"
    target_dir = downloads if downloads.is_dir() else Path.home()
    target_path = target_dir / filename
    try:
        with open(target_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, default=str, sort_keys=True)
    except OSError as exc:
        # Out of disk, permission denied, weird path. Surface as a
        # 500 so the frontend can render an actionable error toast.
        raise HTTPException(
            status_code=500,
            detail=f"Couldn't write activity report: {exc}",
        )

    return {
        "path": str(target_path),
        "size_bytes": target_path.stat().st_size,
        "report_schema": report["schema"],
    }


def _match_release_asset(release_data: dict) -> Optional[str]:
    """Return the download URL of the current platform's installer in
    a GitHub /releases/latest response, or None if the release ships
    no matching asset.

    Naming convention (matches scripts/build_dmg.sh, the Inno Setup
    script, and scripts/build_appimage.sh):
      - macOS:           Tideway-<version>.dmg
      - Windows x64:     Tideway-setup-<version>.exe
      - Windows ARM64:   Tideway-setup-<version>-arm64.exe
      - Linux x86_64:    Tideway-<version>-x86_64.AppImage

    On Windows we pick the asset matching the host CPU rather than the
    process arch. platform.machine() reflects the underlying CPU even
    when we're running as an emulated x64 process on an ARM64 host
    (Prism exposes PROCESSOR_ARCHITEW6432=ARM64), so an ARM64 user who
    accidentally installed the x64 build will still be offered the
    correct ARM64 installer on the next update.

    Linux is currently x86_64-only — ARM Linux (Raspberry Pi etc.)
    isn't built and falls through to None until someone asks. Old
    releases that predate the AppImage job (≤v1.1.0) won't carry one
    either, so a Linux user pinned to a pre-AppImage release simply
    sees "no installer available" until a newer release lands.
    """
    want_arm64 = False
    if sys.platform == "darwin":
        suffix = ".dmg"
    elif sys.platform.startswith("win"):
        suffix = ".exe"
        want_arm64 = platform.machine().lower() in ("arm64", "aarch64")
    elif sys.platform.startswith("linux"):
        # Only x86_64 ships today. An aarch64 Linux host gets None
        # rather than a wrong-arch download — same defensive shape as
        # the Windows fallback below, just lacking a graceful
        # "any matching ext" branch because there's nothing to fall
        # back to (no aarch64 AppImage exists yet).
        if platform.machine().lower() not in ("x86_64", "amd64"):
            return None
        suffix = ".appimage"
    else:
        return None

    assets = release_data.get("assets") or []
    candidates: list[tuple[bool, str]] = []
    for a in assets:
        name = (a.get("name") or "").lower()
        if not (name.endswith(suffix) and name.startswith("tideway")):
            continue
        url = a.get("browser_download_url")
        if not url:
            continue
        is_arm64 = name.endswith("-arm64" + suffix)
        candidates.append((is_arm64, url))

    # Strict pass: only an asset with the matching arch suffix.
    for is_arm64, url in candidates:
        if is_arm64 == want_arm64:
            return url
    # Fallback: any matching extension. Lets older releases that
    # predate the ARM64 build still expose their single x64 asset to
    # ARM64 hosts (the install will fail at runtime, but that is the
    # pre-fix status quo and not a regression).
    if candidates:
        return candidates[0][1]
    return None


def _fetch_latest_release(timeout: float = 8.0) -> dict:
    """GET the latest GitHub release for the configured update repo,
    using `requests` so the call goes through certifi's CA bundle
    instead of urllib's system-resolved store.

    The bundled-Python urllib path was hitting cert verification
    failures on real installs (the symptom: /api/update-check
    returning `latest: null` with no logs). requests bundles its own
    CA file, so it works regardless of whether the OS-level cert path
    is plumbed through to the embedded interpreter.
    """
    import requests as _requests

    resp = _requests.get(
        f"https://api.github.com/repos/{_UPDATE_REPO}/releases/latest",
        headers={"Accept": "application/vnd.github+json"},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()


@app.get("/api/update-check")
def update_check() -> dict:
    """Compare the running app's version against the latest GitHub
    Release. Returns {available, latest, url, notes, error} for the
    UI banner. Cached so repeated frontend probes don't spam GitHub's
    API.

    `available` is gated on (newer-tag AND installer-for-this-platform-
    in-the-release). The platform check matters when a point release
    ships an installer for some OSes but not others — e.g. a Windows-
    only fix release. macOS / Linux users on the older version would
    otherwise see a banner that points at a release with no asset they
    can install.

    `error` is non-null when the GitHub fetch itself failed. We were
    silently swallowing those exceptions, which made cert / network
    failures invisible to the user — the banner just never appeared.
    """
    now = time.monotonic()
    with _update_cache_lock:
        cached = _update_cache.get("latest")
        if cached and now - cached[0] < _UPDATE_CACHE_TTL_SEC:
            return cached[1]

    # `kind` tells the frontend which install affordance to render.
    # Flatpak users update through `flatpak update`; the in-app
    # "Install now" button would download an AppImage they can't
    # execute. The banner reads this and switches to a hint pointing
    # at the package manager.
    in_flatpak = _running_in_flatpak()
    payload: dict = {
        "available": False,
        "current": APP_VERSION,
        "latest": None,
        "url": None,
        "notes": None,
        "kind": "flatpak" if in_flatpak else "installer",
        "error": None,
    }
    asset_url: Optional[str] = None
    # Auto update is off unless the fork sets TIDEWAY_UPDATE_REPO to
    # its own org/repo. Return the idle payload instead of hitting a
    # 404 on an empty repo path.
    if not _UPDATE_REPO:
        with _update_cache_lock:
            _update_cache["latest"] = (now, payload)
            _update_cache["asset_url"] = (now, asset_url)
        return payload
    try:
        data = _fetch_latest_release(timeout=4.0)
        latest_tag = (data.get("tag_name") or "").strip()
        latest_url = data.get("html_url") or None
        latest_notes = data.get("body") or None
        if latest_tag:
            payload["latest"] = latest_tag
            payload["url"] = latest_url
            payload["notes"] = latest_notes
            if _parse_semver(latest_tag) > _parse_semver(APP_VERSION):
                if in_flatpak:
                    # Inside Flatpak we don't need a per-platform
                    # asset URL to consider the update available —
                    # the user runs `flatpak update`, the bits come
                    # from the Flatpak remote, not GitHub. The
                    # release page link is still useful for notes.
                    payload["available"] = True
                else:
                    asset_url = _match_release_asset(data)
                    if asset_url is not None:
                        payload["available"] = True
    except Exception as exc:
        # Offline / rate-limited / cert verify failure / repo private.
        # Surface the reason on the response so support can see what's
        # actually wrong and log it server-side. Old behavior was to
        # silently report no update, which made the cert-verify
        # failure on bundled Python invisible.
        msg = f"{type(exc).__name__}: {exc}"
        payload["error"] = msg
        logger.warning("update_check failed: %s", msg)

    with _update_cache_lock:
        _update_cache["latest"] = (now, payload)
        _update_cache["asset_url"] = (now, asset_url)
    return payload


def _update_asset_url() -> Optional[str]:
    """Return the download URL for this platform's installer in the
    latest GitHub release, or None if there isn't one.

    Reuses the cache populated by /api/update-check when warm — the
    "Install now" click otherwise pays a second GitHub round trip
    against the same data update_check just fetched.
    """
    if not _UPDATE_REPO:
        return None
    now = time.monotonic()
    with _update_cache_lock:
        cached = _update_cache.get("asset_url")
        if cached and now - cached[0] < _UPDATE_CACHE_TTL_SEC:
            return cached[1]
    try:
        data = _fetch_latest_release(timeout=8.0)
    except Exception as exc:
        logger.warning("_update_asset_url fetch failed: %s", exc)
        return None
    asset_url = _match_release_asset(data)
    with _update_cache_lock:
        _update_cache["asset_url"] = (now, asset_url)
    return asset_url


@app.post("/api/update/install")
def update_install() -> dict:
    """Download the latest release's installer for the current OS,
    verify its minisign signature against this build's trusted keys,
    and open the installer so the user can run through the install
    prompt. Doesn't quit the app — the frontend does that after this
    returns so the old bundle is out of the way when the user drags
    or runs the new one.

    Signature check is mandatory and not bypassable. If the
    `.minisig` is missing, malformed, or doesn't verify under any
    of the keys in `app.release_keys.TRUSTED_RELEASE_PUBKEYS`, the
    download is deleted and the call returns 502. This is what
    protects users from a compromised GitHub publishing channel: an
    attacker who can upload a malicious installer can't sign it
    without the signing key, so verification refuses it before
    anything runs.

    Returns the filesystem path we staged the download to so the UI
    can tell the user where to look if something goes sideways.
    """
    _require_local_access()
    if _running_in_flatpak():
        # The Flatpak path is `flatpak update --user
        # com.tidaldownloader.Tideway`; downloading the AppImage
        # here would just confuse the user. Tell them how to get
        # the update instead of failing silently.
        raise HTTPException(
            status_code=409,
            detail=(
                "Tideway is installed via Flatpak. Updates come from "
                "the Flatpak remote — run `flatpak update --user "
                "com.tidaldownloader.Tideway` (or use your software "
                "centre / GNOME Software) to install the latest "
                "release."
            ),
        )
    url = _update_asset_url()
    if url is None:
        raise HTTPException(
            status_code=404,
            detail="No installer asset for this platform in the latest release.",
        )
    # Stage into ~/Downloads so the user sees it in their usual place
    # + can re-run it if they cancel the first attempt. Falls back to
    # a temp dir if Downloads doesn't exist / isn't writable.
    downloads = Path.home() / "Downloads"
    try:
        downloads.mkdir(parents=True, exist_ok=True)
        target_dir = downloads
    except OSError:
        target_dir = Path(tempfile.mkdtemp(prefix="tdl-update-"))
    filename = url.rsplit("/", 1)[-1] or "Tideway-update"
    target = target_dir / filename
    sig_target = target_dir / (filename + ".minisig")
    try:
        # Use requests so the download goes through certifi's CA
        # bundle — same reason as _fetch_latest_release. urllib's
        # cert path doesn't always resolve in the bundled Python.
        import requests as _requests

        with _requests.get(url, stream=True, timeout=60) as resp, open(
            target, "wb"
        ) as f:
            resp.raise_for_status()
            # 1 MB chunks keep memory flat on 100 MB+ installers.
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                f.write(chunk)
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Couldn't download installer: {exc}",
        )

    # Fetch the signature companion. The convention in our release
    # workflow is `<asset>.minisig` next to the asset itself, uploaded
    # as a sibling in the same GitHub release. A missing signature is
    # not a soft fallback — without it we can't tell whether the
    # binary on disk came from the publisher or from a compromised
    # release upload, and the whole point of this code path is to
    # refuse the latter.
    sig_url = url + ".minisig"
    try:
        sig_resp = _requests.get(sig_url, timeout=15)
        sig_resp.raise_for_status()
        signature_text = sig_resp.text
    except Exception as exc:
        # Clean up the binary so a confused user doesn't see a
        # half-downloaded installer in ~/Downloads and try to run it
        # by hand. The error message names the missing piece so a
        # support thread can land on "the publisher forgot to upload
        # the .minisig" rather than chasing the GitHub asset.
        target.unlink(missing_ok=True)
        raise HTTPException(
            status_code=502,
            detail=(
                "Update was downloaded but its signature file "
                f"({sig_url}) is missing or unreadable: {exc}. Refusing "
                "to install an unverified binary."
            ),
        )

    # Verify the signature against the trusted-keys list baked into
    # this build. On failure we delete BOTH the artifact and the sig
    # so a curious user pulling files out of ~/Downloads after an
    # error doesn't end up running an unverified installer manually.
    try:
        used_key = verify_artifact(
            target, signature_text, TRUSTED_RELEASE_PUBKEYS
        )
        print(
            f"[update] verified {filename} against trusted key "
            f"{used_key.label or '(unlabelled)'}",
            flush=True,
        )
    except SignatureError as exc:
        target.unlink(missing_ok=True)
        sig_target.unlink(missing_ok=True)
        raise HTTPException(
            status_code=502,
            detail=(
                f"Downloaded installer failed signature verification: {exc}. "
                "The download has been deleted. If this keeps happening, "
                "reinstall Tideway from the official source rather than "
                "trusting this update."
            ),
        )

    # Persist the verified signature alongside the binary so the user
    # (or a paranoid reviewer) can re-verify out of band with the
    # `minisign` CLI if they want to. Best-effort — a failure to write
    # the sig file isn't fatal because the in-process verification
    # already succeeded.
    try:
        sig_target.write_text(signature_text)
    except OSError:
        pass

    # Open the installer in whatever way the OS expects. Detached so
    # the subprocess doesn't linger as a zombie when the app quits
    # next.
    try:
        if sys.platform == "darwin":
            subprocess.Popen(
                ["open", str(target)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        elif sys.platform.startswith("win"):
            # os.startfile is the Windows idiom — it hands the file
            # to the shell the same way double-clicking would.
            os.startfile(str(target))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(
                ["xdg-open", str(target)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Downloaded but couldn't open: {exc}",
        )
    return {"ok": True, "downloaded_to": str(target)}


# ---------------------------------------------------------------------------
# Spotify import
# ---------------------------------------------------------------------------


def _spotify_redirect_uri() -> str:
    # Has to exactly match whatever the user registered in their
    # Spotify Developer dashboard. We use our single-instance port so
    # the auth code lands straight back into this process.
    return f"http://127.0.0.1:{int(os.environ.get('TIDAL_DL_PORT', '47823'))}/api/import/spotify/callback"


class _SpotifyConnectRequest(BaseModel):
    client_id: str


@app.get("/api/import/spotify/status")
def spotify_status() -> dict:
    _require_local_access()
    auth = spotify_import.load_session()
    connected = auth is not None
    username = None
    auth_error: Optional[str] = None
    if auth is not None:
        try:
            me = spotify_import.current_user(auth)
            username = me.get("display_name") or me.get("id")
        except Exception as exc:
            # Distinguish recoverable token problems from policy
            # rejections so the UI can show an actionable message.
            #
            # The most common policy rejection in 2024+ is Spotify
            # requiring the *owner* of the Developer app (the user
            # who registered it at developer.spotify.com) to have an
            # active Premium subscription. Token exchange succeeds
            # but every /me call comes back 403 with body containing
            # "Active premium subscription required for the owner of
            # the app." That's not something Tideway can fix; we
            # just need to tell the user clearly.
            connected = False
            body = ""
            resp = getattr(exc, "response", None)
            try:
                if resp is not None:
                    body = resp.text or ""
            except Exception:
                body = ""
            if "premium subscription required" in body.lower():
                auth_error = (
                    "Spotify rejected the API call: the owner of your "
                    "Spotify Developer app needs an active Spotify "
                    "Premium subscription for the app to work. Either "
                    "subscribe to Premium with the same account that "
                    "registered the app, or register a new Developer "
                    "app under a Premium account and paste its client "
                    "ID below."
                )
            else:
                auth_error = (
                    "Spotify rejected the saved token. Disconnect and "
                    "reconnect to retry the authorization flow."
                )
    return {
        "connected": connected,
        "username": username,
        "client_id_set": bool(settings.spotify_client_id),
        "redirect_uri": _spotify_redirect_uri(),
        "auth_error": auth_error,
    }


@app.post("/api/import/spotify/connect")
def spotify_connect(req: _SpotifyConnectRequest) -> dict:
    """Save the client_id + return the Spotify authorization URL.
    Frontend opens it in an external browser; the callback route
    below picks up the code and finalizes the session."""
    _require_local_access()
    client_id = (req.client_id or "").strip()
    if not client_id:
        raise HTTPException(status_code=400, detail="client_id is required")
    settings.spotify_client_id = client_id
    save_settings(settings)
    try:
        auth_url, _state = spotify_import.build_auth_url(
            client_id, _spotify_redirect_uri()
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"auth_url": auth_url}


@app.get("/api/import/spotify/callback")
def spotify_callback(code: Optional[str] = None, state: Optional[str] = None, error: Optional[str] = None):
    """Landing endpoint Spotify redirects the browser to after the
    user authorizes. Exchanges the code for a token, then returns a
    small HTML page telling the user to return to the app."""
    from fastapi.responses import HTMLResponse

    if error:
        return HTMLResponse(
            f"<h3>Spotify authorization failed: {error}</h3>"
            "<p>You can close this tab and try again in the app.</p>",
            status_code=400,
        )
    if not code or not state:
        return HTMLResponse(
            "<h3>Missing code / state in callback</h3>"
            "<p>Try connecting again from the app.</p>",
            status_code=400,
        )
    auth = spotify_import.exchange_code(code, state, _spotify_redirect_uri())
    if auth is None:
        return HTMLResponse(
            "<h3>Spotify token exchange failed</h3>"
            "<p>Close this tab and try connecting again.</p>",
            status_code=502,
        )
    return HTMLResponse(
        "<h3>Connected to Spotify 🎉</h3>"
        "<p>You can close this tab and return to the app.</p>",
    )


@app.post("/api/import/spotify/disconnect")
def spotify_disconnect() -> dict:
    _require_local_access()
    spotify_import.clear_session()
    return {"ok": True}


@app.get("/api/import/spotify/playlists")
def spotify_playlists() -> list[dict]:
    _require_local_access()
    auth = spotify_import.load_session()
    if auth is None:
        raise HTTPException(status_code=401, detail="Not connected to Spotify")
    try:
        return spotify_import.list_playlists(auth)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


class _SpotifyMatchRequest(BaseModel):
    playlist_id: str


@app.post("/api/import/spotify/match")
def spotify_match(req: _SpotifyMatchRequest) -> dict:
    """Fetch a Spotify playlist's tracks + resolve each to a Tidal
    track. Returns a preview payload so the frontend can let the user
    eyeball the matches before creating the playlist. Matching fans
    out across a bounded worker pool so a 100-track playlist lands in
    a few seconds instead of half a minute."""
    _require_auth()
    auth = spotify_import.load_session()
    if auth is None:
        raise HTTPException(status_code=401, detail="Not connected to Spotify")
    try:
        tracks = spotify_import.list_playlist_tracks(auth, req.playlist_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    rows = spotify_import.match_tracks(tidal.session, tracks)
    matched = sum(1 for r in rows if r["match"] is not None)
    return {
        "rows": rows,
        "total": len(rows),
        "matched": matched,
    }


class _CreatePlaylistRequest(BaseModel):
    name: str
    description: Optional[str] = ""
    track_ids: list[str]


class _TextImportRequest(BaseModel):
    text: str


def _parse_iso_date(value: Optional[str]) -> Optional[str]:
    """Validate a YYYY-MM-DD string and return it (or None on miss).
    The frontend's date pickers emit this format. Filtering is done
    by lexicographic compare against ISO-8601 added_at timestamps,
    which is correct because ISO-8601 sorts the same as chronological
    when the prefix is YYYY-MM-DD."""
    if not value:
        return None
    try:
        # Throws ValueError on bad input; we use the result purely to
        # validate and return the original normalized form.
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None
    return value


def _within_added_range(
    added_at: Optional[str], since: Optional[str], until: Optional[str]
) -> bool:
    """True if `added_at` falls within [since, until]. Either bound
    can be None for open-ended. Items with no `added_at` (rare —
    Spotify's API has historically always returned it) are kept; we
    don't filter aggressively when the data is missing."""
    if added_at is None:
        return True
    # added_at is "2024-03-15T18:23:09Z"; lexicographic prefix compare
    # is sufficient because both sides are ISO-8601 with the date
    # leading.
    if since and added_at[: len(since)] < since:
        return False
    if until and added_at[: len(until)] > until:
        return False
    return True


@app.post("/api/import/spotify/liked-tracks/match")
def spotify_match_liked_tracks(
    since: Optional[str] = None, until: Optional[str] = None
) -> dict:
    """Pull the user's Liked Songs + match each against Tidal. Same
    shape as the playlist matcher; frontend feeds rows into the
    bulk-favorite flow instead of creating a playlist.

    Optional `since` / `until` query params (YYYY-MM-DD) filter by
    Spotify's `added_at` timestamp before matching, so a request to
    re-import "everything I liked in the last six months" doesn't
    waste match budget on years of older tracks."""
    _require_auth()
    auth = spotify_import.load_session()
    if auth is None:
        raise HTTPException(status_code=401, detail="Not connected to Spotify")
    try:
        tracks = spotify_import.list_liked_tracks(auth)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    raw_total = len(tracks)
    s = _parse_iso_date(since)
    u = _parse_iso_date(until)
    if s or u:
        tracks = [
            t for t in tracks if _within_added_range(t.get("added_at"), s, u)
        ]
    rows = spotify_import.match_tracks(tidal.session, tracks)
    matched = sum(1 for r in rows if r["match"] is not None)
    return {
        "rows": rows,
        "total": len(rows),
        "matched": matched,
        # Surface the pre-filter count so the UI can show "Showing
        # 47 of 1,283 liked tracks" when filters are active.
        "raw_total": raw_total,
    }


@app.post("/api/import/spotify/saved-albums/match")
def spotify_match_saved_albums(
    since: Optional[str] = None,
    until: Optional[str] = None,
    album_type: Optional[str] = None,
) -> dict:
    """Match the user's Saved Albums against Tidal. Optional
    `since` / `until` (YYYY-MM-DD) filter on Spotify's `added_at`
    timestamp; optional `album_type` ("album" / "single" /
    "compilation") filters on Spotify's release classification."""
    _require_auth()
    auth = spotify_import.load_session()
    if auth is None:
        raise HTTPException(status_code=401, detail="Not connected to Spotify")
    try:
        albums = spotify_import.list_saved_albums(auth)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    raw_total = len(albums)
    s = _parse_iso_date(since)
    u = _parse_iso_date(until)
    if s or u:
        albums = [
            a for a in albums if _within_added_range(a.get("added_at"), s, u)
        ]
    if album_type and album_type in ("album", "single", "compilation"):
        albums = [a for a in albums if (a.get("album_type") or "album") == album_type]
    rows = spotify_import.match_albums(tidal.session, albums)
    matched = sum(1 for r in rows if r["match"] is not None)
    return {
        "rows": rows,
        "total": len(rows),
        "matched": matched,
        "raw_total": raw_total,
    }


@app.post("/api/import/spotify/followed-artists/match")
def spotify_match_followed_artists() -> dict:
    """Needs the user-follow-read scope; sessions that predate this
    feature will 403 from Spotify. Surface a clear re-auth prompt
    via the HTTP detail so the UI can suggest disconnecting +
    reconnecting."""
    _require_auth()
    auth = spotify_import.load_session()
    if auth is None:
        raise HTTPException(status_code=401, detail="Not connected to Spotify")
    try:
        artists = spotify_import.list_followed_artists(auth)
    except Exception as exc:
        msg = str(exc)
        if "403" in msg or "Insufficient" in msg:
            raise HTTPException(
                status_code=403,
                detail="Your Spotify session doesn't have permission to read followed artists. Disconnect and reconnect to re-grant.",
            )
        raise HTTPException(status_code=502, detail=msg)
    rows = spotify_import.match_artists(tidal.session, artists)
    matched = sum(1 for r in rows if r["match"] is not None)
    return {"rows": rows, "total": len(rows), "matched": matched}


class _BulkFavoriteImportRequest(BaseModel):
    kind: str  # "track" | "album" | "artist"
    ids: list[str]


@app.post("/api/import/favorite")
def import_favorite(req: _BulkFavoriteImportRequest) -> dict:
    """Bulk-favorite a list of Tidal ids. Wraps the existing
    /api/favorites/bulk handler — import review screens call this
    after the user confirms their selection. Sync (not fire-and-
    forget like the legacy bulk endpoint) so the UI can show the
    final count."""
    _require_auth()
    if req.kind not in FAVORITE_KINDS:
        raise HTTPException(status_code=400, detail=f"Unknown kind: {req.kind}")
    added = 0
    failed = 0
    for obj_id in req.ids:
        try:
            tidal.favorite(req.kind, obj_id, add=True)
            added += 1
        except Exception:
            failed += 1
    return {"kind": req.kind, "added": added, "failed": failed}


class _DeezerImportRequest(BaseModel):
    source: str  # playlist id OR full Deezer URL


@app.post("/api/import/deezer/match")
def deezer_match(req: _DeezerImportRequest) -> dict:
    """Fetch a public Deezer playlist by id / URL + match its tracks
    against Tidal. No OAuth — Deezer's public API serves any playlist
    that's marked public, which covers 95%+ of what users want to
    import without the friction of a registered dev app."""
    _require_auth()
    pid = deezer_import.parse_playlist_id(req.source)
    if not pid:
        raise HTTPException(
            status_code=400,
            detail="Couldn't find a Deezer playlist id in the input",
        )
    try:
        playlist = deezer_import.fetch_playlist(pid)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    rows = deezer_import.match_each(tidal.session, playlist["tracks"])
    matched = sum(1 for r in rows if r["match"] is not None)
    return {
        "rows": rows,
        "total": len(rows),
        "matched": matched,
        "playlist": {
            "name": playlist["name"],
            "description": playlist["description"],
        },
    }


@app.post("/api/import/text/parse")
def text_import_parse(req: _TextImportRequest) -> dict:
    """Parse an M3U / M3U8 / plain-text playlist blob + match each
    parsed row against Tidal. Returns the same {rows, total, matched}
    shape the Spotify matcher uses so the frontend's MatchReview UI
    can render both sources identically."""
    _require_auth()
    parsed = playlist_import.parse(req.text or "")
    rows = playlist_import.match_each(tidal.session, parsed)
    matched = sum(1 for r in rows if r["match"] is not None)
    return {"rows": rows, "total": len(rows), "matched": matched}


@app.post("/api/import/create")
@app.post("/api/import/spotify/create")
def import_create(req: _CreatePlaylistRequest) -> dict:
    """Create a Tidal playlist from a set of Tidal track ids — the
    ones the frontend kept after reviewing matches. Generic across
    every import source (Spotify OAuth, M3U, Deezer once it lands)
    since by this point we're just looking at Tidal track ids.

    Two routes point at this handler: /api/import/create is the new
    generic path, /api/import/spotify/create is the legacy alias.
    Keep both for now so older frontends that ship pointing at the
    original path don't 404."""
    _require_auth()
    name = (req.name or "").strip() or "Imported playlist"
    try:
        created = tidal.create_playlist(name, req.description or "")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Couldn't create playlist: {exc}")
    pid = getattr(created, "id", None) or getattr(created, "uuid", None)
    if not pid:
        raise HTTPException(status_code=502, detail="Created playlist has no id")

    # Tidal's playlist.add() takes a list of ints; batch so we don't
    # overshoot whatever their request-size ceiling is (undocumented
    # but 100 has been reliable across every client I've seen).
    added = 0
    failed = 0
    BATCH = 100
    for i in range(0, len(req.track_ids), BATCH):
        chunk = req.track_ids[i : i + BATCH]
        try:
            int_ids = [int(x) for x in chunk]
            created.add(int_ids)
            added += len(chunk)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "spotify import: add-batch failed (%s): %s", len(chunk), exc
            )
            failed += len(chunk)
    return {
        "playlist_id": str(pid),
        "added": added,
        "failed": failed,
        "name": name,
    }


@app.get("/api/health")
def health() -> dict:
    """Liveness probe AND single-instance detection marker.

    The desktop launcher probes this endpoint before binding its own
    port; an existing healthy response (with `app` == _HEALTH_MARKER)
    means another copy is already running and the second launch should
    exit instead of crashing on EADDRINUSE.

    Also reports whether the curl-cffi impersonated transport loaded.
    When False, the app is on the plain-requests fallback, which is
    more likely to be flagged by anti-abuse heuristics and is the
    transport that surfaces the cryptic
    `ConnectionError(PermissionError(13))` chain when a user's AV
    blocks the socket. Surface it here so support can ask the user
    to hit /api/health and read back one boolean.
    """
    try:
        from app.http import IMPERSONATED as _impersonated
    except Exception:
        _impersonated = False
    return {"ok": True, "app": _HEALTH_MARKER, "impersonated": _impersonated}


@app.post("/api/_internal/focus", include_in_schema=False)
def focus_window(request: Request) -> dict:
    """Ask the running pywebview window to raise/focus itself.

    Called by a second launch of the app after it detects the first is
    already running. Restricted to loopback because the only legitimate
    caller is a sibling process on the same machine.
    """
    client = request.client
    host = client.host if client else ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403)
    if _focus_callback is None:
        return {"ok": False, "reason": "no window"}
    try:
        _focus_callback()
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}


@app.post("/api/_internal/quit", include_in_schema=False)
def quit_app(request: Request) -> dict:
    """Force a real app shutdown from the UI's Quit menu.

    The native red-X already triggers a clean shutdown; this endpoint
    exists so the in-app menu's "Quit" affordance behaves identically.
    Restricted to loopback for the same reason as /focus — only
    legitimate caller is the local UI.
    """
    client = request.client
    host = client.host if client else ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403)
    if _quit_callback is None:
        return {"ok": False, "reason": "no launcher"}
    try:
        _quit_callback()
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}


class _WindowThemeRequest(BaseModel):
    theme: str


@app.post("/api/_internal/window-theme", include_in_schema=False)
def set_window_theme(request: Request, payload: _WindowThemeRequest) -> dict:
    """Push the React UI's active theme down to the OS so the title
    bar tints to match the app body. Loopback-only — only legitimate
    caller is our own UI shell, and the side effect (recoloring the
    OS-drawn window chrome) shouldn't be reachable from anywhere
    else. Unauthenticated by design: theme switches need to work
    even before the user signs in (login screen has the same chrome
    as the rest of the app).
    """
    client = request.client
    host = client.host if client else ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403)
    if payload.theme not in ("dark", "light"):
        raise HTTPException(status_code=400, detail="theme must be dark or light")
    try:
        from app import window_chrome
        window_chrome.set_theme(payload.theme)
        return {"ok": True, "theme": window_chrome.get_theme()}
    except Exception as exc:
        # Window chrome is decorative — never let a tint failure break
        # the user's theme switch in the React UI.
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


@app.post("/api/_internal/mini_player", include_in_schema=False)
def open_mini_player(request: Request) -> dict:
    """Spawn a second, always-on-top pywebview window with the compact
    player UI. Returns {ok: false} in plain-browser dev mode where
    there's no launcher to create windows — the UI should hide the
    menu entry in that case.
    """
    client = request.client
    host = client.host if client else ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403)
    if _mini_player_callback is None:
        return {"ok": False, "reason": "no launcher"}
    try:
        _mini_player_callback()
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}


# ---------------------------------------------------------------------------
# Window controls — minimize / maximize / close from the React titlebar.
# Only relevant on Windows where the main window is created with
# frameless=True and the OS no longer draws those buttons. macOS keeps
# the native traffic lights, so the React shell skips its own controls
# but still calls /info to learn the platform.
# ---------------------------------------------------------------------------


def _ensure_loopback(request: Request) -> None:
    """Reject anything that didn't come from this machine. Window
    controls are an internal UI hook; nothing on the LAN should be able
    to minimize or close someone's app."""
    client = request.client
    host = client.host if client else ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403)


@app.get("/api/_internal/window/info", include_in_schema=False)
def window_info(request: Request) -> dict:
    """Tell the React shell what kind of chrome to render: platform,
    whether the OS chrome was suppressed (frameless), and the current
    maximized state (so the middle button shows the right icon)."""
    _ensure_loopback(request)
    try:
        from app import window_controls
        return {"ok": True, **window_controls.info()}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


@app.post("/api/_internal/window/minimize", include_in_schema=False)
def window_minimize(request: Request) -> dict:
    _ensure_loopback(request)
    try:
        from app import window_controls
        ok = window_controls.minimize()
        return {"ok": ok}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


@app.post("/api/_internal/window/maximize", include_in_schema=False)
def window_maximize(request: Request) -> dict:
    """Toggle maximize/restore on Windows. Returns the new maximized
    state so the React side can flip its icon without re-polling."""
    _ensure_loopback(request)
    try:
        from app import window_controls
        maximized = window_controls.maximize_toggle()
        return {"ok": True, "maximized": maximized}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


@app.post("/api/_internal/window/close", include_in_schema=False)
def window_close(request: Request) -> dict:
    """Trigger the window's close path. Goes through pywebview's
    `closing` event, same as the native red-X."""
    _ensure_loopback(request)
    try:
        from app import window_controls
        ok = window_controls.close()
        return {"ok": ok}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


@app.post("/api/_internal/window/start_drag", include_in_schema=False)
def window_start_drag(request: Request) -> dict:
    """Hand the window over to the OS's native move loop. The React
    titlebar fires this on mousedown so the user can drag the window
    by its custom-drawn caption row — WebView2 doesn't honor
    `-webkit-app-region: drag` and the WebView2 child window
    swallows the mousedown that would otherwise reach a parent-
    window WM_NCHITTEST handler, so we route through this endpoint
    and let Win32 take over."""
    _ensure_loopback(request)
    try:
        from app import window_controls
        ok = window_controls.start_window_drag()
        return {"ok": ok}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


class _WindowResizeRequest(BaseModel):
    direction: str  # left | right | top | bottom | topleft | topright | bottomleft | bottomright


@app.post("/api/_internal/window/start_resize", include_in_schema=False)
def window_start_resize(req: _WindowResizeRequest, request: Request) -> dict:
    """Hand the window over to the OS's native resize loop in the
    given direction. The React shell adds invisible 6px-wide hit
    strips along each edge and a corner — mousedown on one of those
    fires this with the matching direction string, and Win32's
    DefWindowProc runs SC_SIZE from the cursor position the same
    way it would for a real OS-drawn resize border. WS_THICKFRAME
    is restored on the top-level window so the OS recognises us as
    resizable, but we still drive the start-of-drag from JS because
    the WebView2 child covers the would-be NC resize zones."""
    _ensure_loopback(request)
    try:
        from app import window_controls
        ok = window_controls.start_window_resize(req.direction)
        return {"ok": ok}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}



class _VideoDownloadRequest(BaseModel):
    quality: Optional[str] = None  # "HIGH" | "MEDIUM" | "LOW"


@app.post("/api/video/{video_id}/download")
def video_download_start(video_id: int, req: _VideoDownloadRequest) -> dict:
    """Kick off an HLS → MP4 remux of a Tidal music video.

    Separate from the track-downloader queue because video downloads
    are rare and bypass all the DASH / manifest / retry plumbing the
    audio path needs. We reuse the same output_dir but put files in a
    `Videos/` subdir so they don't intermix with album folders.
    """
    _require_auth()
    from app import video_downloader

    quality = (req.quality or "").upper() or None
    if quality and quality not in _VALID_VIDEO_QUALITIES:
        raise HTTPException(status_code=400, detail=f"Invalid quality: {quality}")
    # Resolve manifest URL the same way /api/video/{id}/stream does
    # (kept inline so a single failure point has one place to
    # diagnose rather than two).
    try:
        if quality:
            resp = tidal.session.request.request(
                "GET",
                f"videos/{video_id}/urlpostpaywall",
                params={
                    "urlusagemode": "STREAM",
                    "videoquality": quality,
                    "assetpresentation": "FULL",
                },
            )
            resp.raise_for_status()
            payload = resp.json()
            urls = payload.get("urls") if isinstance(payload, dict) else None
            manifest_url = urls[0] if isinstance(urls, list) and urls else None
        else:
            video = tidal.session.video(video_id)
            manifest_url = video.get_url()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    if not manifest_url:
        raise HTTPException(status_code=404, detail="No playback URL available")

    # Fetch metadata for filename + payload. Cheap — one HTTP call via
    # tidalapi, cached by the server session.
    try:
        video = tidal.session.video(video_id)
        title = getattr(video, "name", None) or f"Video {video_id}"
        artist = ""
        artists = getattr(video, "artists", None)
        if artists:
            artist = ", ".join(
                a.name for a in artists if getattr(a, "name", None)
            )
        duration = getattr(video, "duration", None)
    except Exception:
        title = f"Video {video_id}"
        artist = ""
        duration = None

    output_dir = Path(settings.videos_dir)
    job = video_downloader.start(
        video_id=video_id,
        manifest_url=manifest_url,
        title=title,
        artist=artist,
        output_dir=output_dir,
        duration_s=float(duration) if duration else None,
    )
    return video_downloader.status(video_id) or {
        "video_id": video_id,
        "state": job.state,
    }


@app.get("/api/video/{video_id}/download")
def video_download_status(video_id: int) -> dict:
    _require_local_access()
    from app import video_downloader

    s = video_downloader.status(video_id)
    if s is None:
        return {"video_id": video_id, "state": "idle"}
    return s


@app.get("/api/video/downloads")
def video_downloads_list() -> list[dict]:
    _require_local_access()
    from app import video_downloader

    return video_downloader.list_all()


# Autostart routes moved to `app/routers/autostart.py` — see that
# module + `app/routers/__init__.py` for the splitting playbook.


# /api/notify route moved to `app/routers/notify.py`.

@app.post("/api/auth/session/retry")
def auth_session_retry() -> dict:
    """Retry a session load that a dead network or a backoff window
    aborted at boot.

    The frontend pokes this when the browser reports connectivity back,
    so recovery follows the actual event instead of waiting out the
    watchdog's poll interval (up to a minute). The watchdog stays as the
    fallback for what `navigator.onLine` can't see — a captive portal
    clearing, or a Tidal-side outage ending while the LAN was fine
    throughout.

    Deliberately not behind `_require_auth`: the whole point is that it
    runs while the app is reporting itself signed-in-but-offline, and
    gating it on the auth check it exists to repair would deadlock the
    recovery. It starts a retry of a session already on disk and takes
    no input.
    """
    return {"started": tidal.retry_deferred_load_async()}


@app.get("/api/auth/status")
def auth_status() -> dict:
    logged_in = _is_logged_in()
    user_id: Optional[str] = None
    if logged_in:
        try:
            u = getattr(tidal.session, "user", None)
            if u is not None:
                raw = getattr(u, "id", None)
                # 0 is Tidal's sentinel for non-user creators; treat
                # as "unknown" so the profile link / self-compare
                # logic doesn't try to resolve it.
                if raw is not None and int(raw) > 0:
                    user_id = str(raw)
        except Exception:
            user_id = None
    return {
        "logged_in": logged_in,
        "username": tidal.get_user_info() if logged_in else None,
        "avatar": tidal.get_user_avatar_url() if logged_in else None,
        "user_id": user_id,
    }


@app.post("/api/auth/login/start")
def auth_login_start() -> dict:
    with _oauth_lock:
        existing = _oauth_state.get("future")
        if existing is not None and not existing.done():
            return {
                "url": _oauth_state["url"],
                "user_code": _oauth_state["user_code"],
            }
        url, user_code, future = tidal.start_oauth_login()
        _oauth_state.update(url=url, user_code=user_code, future=future)

    def _wait_and_save() -> None:
        try:
            ok = tidal.complete_login(future)
        except Exception:
            ok = False
        if ok:
            # If the user never polls, we still need to flush any stale
            # session-bound caches or the next preview/auth hit will use
            # data from the prior session.
            _invalidate_auth_cache()
            _invalidate_preview_cache()
            _invalidate_page_cache()
            _invalidate_detail_cache()

    threading.Thread(target=_wait_and_save, daemon=True).start()
    return {"url": url, "user_code": user_code}


@app.get("/api/auth/login/poll")
def auth_login_poll() -> dict:
    with _oauth_lock:
        future = _oauth_state.get("future")
    if future is None:
        return {"status": "idle"}
    if not future.done():
        return {"status": "pending"}
    try:
        logged_in = tidal.session.check_login()
    except Exception:
        logged_in = False
    with _oauth_lock:
        _oauth_state.update(url=None, user_code=None, future=None)
    _invalidate_auth_cache()
    if logged_in:
        # New login may be a different user / refreshed tokens; old signed
        # preview URLs, editorial pages, and previously cached library
        # detail pages are no longer trustworthy.
        _invalidate_preview_cache()
        _invalidate_page_cache()
        _invalidate_detail_cache()
        return {"status": "ok", "username": tidal.get_user_info()}
    return {"status": "failed"}


@app.get("/api/auth/pkce/url")
def auth_pkce_url() -> dict:
    """Return the browser URL for PKCE login.

    PKCE is the only login flow tidalapi supports that can stream hi-res
    (Max) audio — the device-code flow uses a `client_id` that Tidal
    caps at Lossless regardless of subscription. Tidal has no redirect
    handler for third-party apps, so after the user logs in they'll
    land on an 'Oops' page; they copy that URL back to us and we
    exchange the code in `/api/auth/pkce/complete`.
    """
    return {"url": tidal.pkce_login_url()}


@app.post("/api/auth/login/inapp/start")
def auth_login_inapp_start() -> dict:
    """Ask the desktop shell to open an in-app pywebview window pointed
    at Tidal's PKCE login URL. The shell watches for navigation to
    `tidal://login/auth?...`, captures that URL, and posts it back
    through /api/auth/pkce/complete — all without the user ever
    seeing the "Oops" page or having to paste anything.

    Only available when the packaged app is running. In `./run.sh`
    dev mode there's no pywebview shell to call back into, so we
    return `supported: false` and the frontend falls back to the
    classic open-browser-and-paste flow.
    """
    if _inapp_login_callback is None:
        return {"supported": False}
    _inapp_login_state["phase"] = "active"
    try:
        _inapp_login_callback(tidal.pkce_login_url())
    except Exception as exc:
        _inapp_login_state["phase"] = "idle"
        raise HTTPException(status_code=500, detail=str(exc))
    return {"supported": True}


@app.get("/api/auth/login/inapp/state")
def auth_login_inapp_state() -> dict:
    """Surface the in-app login window's state so the frontend can
    react when the shell aborts early. phases:
      - idle: no attempt in progress or shell not available
      - active: window is open, user is signing in
      - aborted_sso: shell closed the window because it detected
        a navigation into an SSO provider WKWebView can't render
        (Windows / Linux fallback path only)
      - closed: user or shell closed the window for another reason
      - unauthorized: macOS Safari-polling path only. User denied
        the Automation permission prompt, so we can't watch for the
        redirect and the frontend falls back to the paste flow."""
    return {"phase": _inapp_login_state.get("phase", "idle")}


_OPEN_EXTERNAL_HOSTS = {
    "tidal.com",
    "www.tidal.com",
    "listen.tidal.com",
    "login.tidal.com",
    "link.tidal.com",
    "auth.tidal.com",
    # Last.fm auth + API-account pages — users open these during the
    # scrobbling setup flow from inside Settings.
    "last.fm",
    "www.last.fm",
    # Spotify accounts host — users open this during the PKCE flow
    # for Spotify → Tidal playlist import. SPOTIFY_AUTH_URL in
    # app/spotify_import.py points at accounts.spotify.com/authorize.
    # Token exchange is server-to-server and doesn't go through this
    # endpoint, so only the accounts host needs to be allowlisted.
    "accounts.spotify.com",
    # Developer dashboard — surfaced from the import setup UI so the
    # user can register a Spotify Developer app, which is the prereq
    # for the PKCE flow above.
    "developer.spotify.com",
    # Spotify-to-Tidal workarounds for users without Spotify Premium
    # (which is required by Spotify for any Developer-app API call).
    # These services export a Spotify library to a text / M3U file
    # the user can paste into the File / Text import tab.
    "soundiiz.com",
    "www.soundiiz.com",
    "tunemymusic.com",
    "www.tunemymusic.com",
}


class OpenExternalRequest(BaseModel):
    url: str


@app.post("/api/open-external")
def open_external(req: OpenExternalRequest) -> dict:
    """Open a URL in the user's default system browser.

    Exists because pywebview's embedded WKWebView on macOS (and the
    equivalent WebView2 on Windows) silently drops `window.open(url,
    "_blank")` for navigations outside the app — the frontend can't
    break out to the real browser on its own. We do it from Python
    with `webbrowser.open()` which spawns the system default.

    Host-allowlisted to Tidal domains so a mischievous page on localhost
    can't weaponize this into a generic URL-opener.
    """
    parsed = urlparse(req.url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Only http/https URLs allowed")
    if parsed.hostname not in _OPEN_EXTERNAL_HOSTS:
        raise HTTPException(
            status_code=403,
            detail=f"Host not allowed: {parsed.hostname}",
        )
    try:
        ok = webbrowser.open(req.url, new=2)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    if not ok:
        raise HTTPException(status_code=500, detail="No browser available")
    return {"ok": True}


class PkceCompleteRequest(BaseModel):
    redirect_url: str


@app.post("/api/auth/pkce/complete")
def auth_pkce_complete(req: PkceCompleteRequest) -> dict:
    """Exchange the pasted 'Oops' redirect URL for hi-res-entitled
    tokens and persist the session."""
    if not req.redirect_url or "code=" not in req.redirect_url:
        raise HTTPException(
            status_code=400,
            detail="Paste the full URL from the Oops page (must contain a ?code=… query param).",
        )
    ok, reason = tidal.complete_pkce_login(req.redirect_url.strip())
    if not ok:
        base = (
            "PKCE login failed. Double-check that you pasted the URL "
            "from the Oops page immediately after logging in."
        )
        raise HTTPException(
            status_code=401,
            detail=f"{base} ({reason})" if reason else base,
        )
    _invalidate_auth_cache()
    _invalidate_preview_cache()
    _invalidate_page_cache()
    _invalidate_detail_cache()
    return {"status": "ok", "username": tidal.get_user_info()}


# ---------------------------------------------------------------------------
# Last.fm scrobbling — optional integration. Stores the user's own
# api_key/api_secret (registered at last.fm/api/account/create), runs the
# standard desktop auth flow, and exposes scrobble + now-playing calls
# the frontend player hits on each track.
# ---------------------------------------------------------------------------


@app.get("/api/lastfm/status")
def lastfm_status() -> dict:
    return lastfm.status()


class LastFmCredentialsRequest(BaseModel):
    api_key: str
    api_secret: str


@app.put("/api/lastfm/credentials")
def lastfm_set_credentials(req: LastFmCredentialsRequest) -> dict:
    _require_auth()
    if not req.api_key.strip() or not req.api_secret.strip():
        raise HTTPException(
            status_code=400,
            detail="Both API key and API secret are required.",
        )
    lastfm.set_credentials(req.api_key, req.api_secret)
    _invalidate_lastfm_cache()
    return lastfm.status()


@app.post("/api/lastfm/connect/start")
def lastfm_connect_start() -> dict:
    _require_auth()
    try:
        url, token = lastfm.get_auth_url()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"auth_url": url, "token": token}


class LastFmCompleteRequest(BaseModel):
    token: str


@app.post("/api/lastfm/connect/complete")
def lastfm_connect_complete(req: LastFmCompleteRequest) -> dict:
    _require_auth()
    try:
        username = lastfm.complete_auth(req.token.strip())
    except Exception as exc:
        # The most common failure mode is "Unauthorized Token" — user
        # clicked Continue before actually approving in the browser.
        raise HTTPException(status_code=400, detail=str(exc))
    _invalidate_lastfm_cache()
    return {"connected": True, "username": username}


@app.post("/api/lastfm/disconnect")
def lastfm_disconnect() -> dict:
    _require_auth()
    lastfm.disconnect()
    _invalidate_lastfm_cache()
    return lastfm.status()


@app.get("/api/lastfm/recent-tracks")
def lastfm_recent_tracks(limit: int = 100) -> list[dict]:
    """Proxy ``user.getRecentTracks`` so the frontend can render the
    user's cross-device listening history on the History page. Public
    Last.fm endpoint, only needs the username + api_key."""
    _require_auth()
    return lastfm.get_recent_tracks(limit=limit)


_VALID_LASTFM_PERIODS = {"overall", "7day", "1month", "3month", "6month", "12month"}


def _validate_period(period: str) -> str:
    if period not in _VALID_LASTFM_PERIODS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown period. Valid: {', '.join(sorted(_VALID_LASTFM_PERIODS))}",
        )
    return period


# Stats-page Last.fm fetches get coalesced behind a short TTL. Each
# StatsPage mount fires user-info + top-artists + top-tracks +
# top-albums + loved-tracks + three charts, and Last.fm's rate budget
# is tight enough that a user who revisits the page every minute can
# easily saturate the concurrency semaphore. Stats move slowly; five
# minutes is invisible and cuts the request volume by ~90% on
# typical browsing.
_lastfm_cache: dict[str, tuple[float, Any]] = {}
_lastfm_cache_lock = threading.Lock()
_LASTFM_CACHE_TTL_SEC = 300.0


def _lastfm_cached(
    key: str, fetch, ttl_sec: float = _LASTFM_CACHE_TTL_SEC,
    persistent: bool = False,
    cache_empty: bool = True,
):
    """Scope the cache to (username, endpoint, args). Username is part
    of the key so reconnecting to a different account doesn't serve
    the previous user's data, and disconnect clears the whole map.

    `ttl_sec` defaults to the shared 5-minute TTL but callers can
    override when the underlying data changes slowly enough that a
    longer cache is worthwhile (e.g. the resolved chart, whose cold
    load takes ~18 s).

    `persistent=True` adds a SQLite-backed second layer at
    `user_data_dir()/lastfm_disk_cache.db`. The in-memory hit stays
    the hot path (microseconds); on a miss we check disk before
    paying the upstream cost; on a successful upstream fetch we
    populate both. The motivating case is the resolved chart — its
    1-hour TTL was already long, but the in-memory dict died on
    every app restart so anyone who quit Tideway between visits paid
    the full 18 seconds again. With persistence, the cold load
    happens once per real cache miss instead of once per process
    lifetime.

    `cache_empty=False` skips both cache writes when the fetch
    returned a falsy value (empty list/dict/None). The Popular
    page's resolved chart was previously locking in transient
    "no Tidal resolved" failures for the full 1-hour TTL — every
    subsequent visit in that window served `[]` even though Tidal
    had recovered immediately. Caller opts in per endpoint;
    other endpoints keep the default behavior.
    """
    from app import lastfm_disk_cache

    username = lastfm.status().get("username") or ""
    full_key = f"{username}|{key}"
    now = time.monotonic()
    # 1. Memory hit — hot path.
    with _lastfm_cache_lock:
        cached = _lastfm_cache.get(full_key)
        if cached and (now - cached[0]) < ttl_sec:
            return cached[1]
    # 2. Disk hit (only if the caller opted in). Promote to memory
    #    so subsequent lookups in this process skip the disk read.
    if persistent:
        disk_value = lastfm_disk_cache.get(full_key, ttl_sec)
        if disk_value is not None:
            with _lastfm_cache_lock:
                _lastfm_cache[full_key] = (now, disk_value)
            return disk_value
    # 3. Real fetch.
    data = fetch()
    # Skip the cache write for empty results when the caller asked
    # us to. Otherwise treat the freshly-fetched value as canonical.
    if not cache_empty and not data:
        return data
    with _lastfm_cache_lock:
        _lastfm_cache[full_key] = (now, data)
    if persistent:
        lastfm_disk_cache.set(full_key, data)
    return data


def _invalidate_lastfm_cache() -> None:
    """Drop both cache layers. Called when the user disconnects from
    Last.fm (or reconnects under a different account); keeping the
    previous account's results around would be a privacy bug."""
    from app import lastfm_disk_cache

    with _lastfm_cache_lock:
        _lastfm_cache.clear()
    lastfm_disk_cache.clear()


@app.get("/api/lastfm/user-info")
def lastfm_user_info() -> Optional[dict]:
    """Header profile data for the Stats page — playcount, registered
    date, avatar. Returns null when Last.fm isn't connected or the
    configured username doesn't resolve (e.g. user renamed their
    Last.fm account); the frontend uses null to render a "couldn't
    load your profile" hint instead of crashing on undefined counts.
    Don't cache the empty case so a settings fix is reflected without
    a wait."""
    _require_auth()
    return _lastfm_cached("user-info", lastfm.get_user_info, cache_empty=False)


@app.get("/api/lastfm/top-artists")
def lastfm_top_artists(period: str = "overall", limit: int = 50) -> list[dict]:
    _require_auth()
    p = _validate_period(period)
    return _lastfm_cached(
        f"top-artists:{p}:{limit}",
        lambda: lastfm.get_top_artists(period=p, limit=limit),
    )


@app.get("/api/lastfm/top-tracks")
def lastfm_top_tracks(period: str = "overall", limit: int = 50) -> list[dict]:
    _require_auth()
    p = _validate_period(period)
    return _lastfm_cached(
        f"top-tracks:{p}:{limit}",
        lambda: lastfm.get_top_tracks(period=p, limit=limit),
    )


@app.get("/api/lastfm/top-albums")
def lastfm_top_albums(period: str = "overall", limit: int = 50) -> list[dict]:
    _require_auth()
    p = _validate_period(period)
    return _lastfm_cached(
        f"top-albums:{p}:{limit}",
        lambda: lastfm.get_top_albums(period=p, limit=limit),
    )


@app.get("/api/lastfm/loved-tracks")
def lastfm_loved_tracks(limit: int = 50) -> list[dict]:
    _require_auth()
    return _lastfm_cached(
        f"loved-tracks:{limit}",
        lambda: lastfm.get_loved_tracks(limit=limit),
    )


@app.get("/api/lastfm/artist-playcount")
def lastfm_artist_playcount(artist: str) -> dict:
    _require_auth()
    if not artist:
        raise HTTPException(status_code=400, detail="artist is required")
    return lastfm.get_artist_playcount(artist)


@app.get("/api/lastfm/album-playcount")
def lastfm_album_playcount(artist: str, album: str) -> dict:
    _require_auth()
    if not artist or not album:
        raise HTTPException(status_code=400, detail="artist and album are required")
    return lastfm.get_album_playcount(artist, album)


@app.get("/api/lastfm/track-playcount")
def lastfm_track_playcount(artist: str, track: str) -> dict:
    _require_auth()
    if not artist or not track:
        raise HTTPException(status_code=400, detail="artist and track are required")
    return lastfm.get_track_playcount(artist, track)


class _LastFmTrackPlaycountBatchItem(BaseModel):
    artist: str
    track: str


class _LastFmTrackPlaycountBatchRequest(BaseModel):
    items: list[_LastFmTrackPlaycountBatchItem]


@app.post("/api/lastfm/track-playcounts")
def lastfm_track_playcounts(req: _LastFmTrackPlaycountBatchRequest) -> dict:
    """Batched variant of /api/lastfm/track-playcount.

    The frontend's useLastfmTrackPlaycount hook coalesces any
    same-tick requests from a rendering track list into one POST to
    this endpoint, so a 50-row album hits Last.fm through a single
    HTTP call from the UI's perspective even though each row still
    maps to its own Last.fm API request on the backend. Rate limit
    pressure on Last.fm stays the same; what this avoids is the
    50-parallel-fetch storm the browser would otherwise open and
    the request-queue churn that comes with it.

    Response shape mirrors the per-row endpoint: a dict keyed by
    "artist|track" (lowercased) so the frontend can look entries up
    without having to rebuild the request key.
    """
    _require_auth()
    # Dedupe by key before hitting Last.fm; callers can submit the
    # same (artist, track) multiple times when a track appears on
    # several playlists rendered simultaneously.
    todo: dict[str, tuple[str, str]] = {}
    for item in req.items:
        if not item.artist or not item.track:
            continue
        key = f"{item.artist.lower()}|{item.track.lower()}"
        todo.setdefault(key, (item.artist, item.track))
    if not todo:
        return {"results": {}}

    def fetch(pair: tuple[str, str]) -> dict:
        try:
            return lastfm.get_track_playcount(*pair)
        except Exception:
            return {}

    # Fetched concurrently, up to the Last.fm client's own cap on
    # requests in flight. One at a time, a ten-track artist page took
    # ~4 s and held one of the browser's API slots for all of it.
    with ThreadPoolExecutor(
        max_workers=min(_LASTFM_CONCURRENCY, len(todo)),
        thread_name_prefix="lastfm-batch",
    ) as pool:
        values = list(pool.map(fetch, todo.values()))
    return {"results": dict(zip(todo, values))}


# ---------------------------------------------------------------------------
# Spotify public-data enrichment
#
# Complements Last.fm rather than replacing it. Last.fm remains the
# source for personal listening history (user scrobbles, per-user
# playcounts, stats page, history page). Spotify adds GLOBAL
# popularity signals Last.fm can't match — billion-scale track
# play counts and artist monthly-listener counts pulled directly
# from Spotify's own Web Player GraphQL (via spotapi).
#
# All access is ISRC-mediated: Tidal track → ISRC → Spotify track.
# See app/spotify_public.py for the caching + fallback story.
# ---------------------------------------------------------------------------


@app.get("/api/spotify/track-playcount")
def spotify_track_playcount(isrc: str) -> dict:
    """Global Spotify play count for the given ISRC. `{playcount: null}`
    when Spotify doesn't recognize the recording or when the public
    API is unreachable — callers should degrade silently rather than
    surface errors."""
    _require_auth()
    if not isrc:
        raise HTTPException(status_code=400, detail="isrc is required")
    try:
        from app import spotify_public
        return {"playcount": spotify_public.playcount_by_isrc(isrc)}
    except Exception as exc:
        logger.warning("spotify playcount fetch failed: %s", exc)
        return {"playcount": None}


class _TrackPlaycountItem(BaseModel):
    isrc: str
    title: Optional[str] = None
    artist: Optional[str] = None


class _TrackPlaycountsRequest(BaseModel):
    tracks: list[_TrackPlaycountItem]
    refresh: Optional[bool] = False


def _run_playcount_batch(
    codes: list[str],
    metadata: Optional[dict[str, tuple[str, str]]] = None,
    refresh: bool = False,
) -> dict[str, Optional[int]]:
    """Resolve a list of ISRCs to Spotify playcounts through a bounded
    thread pool. `metadata` supplies the optional title + artist per
    ISRC so the fuzzy-fallback path can activate when Spotify's ISRC
    search misses. `refresh=True` drops stale nulls/zeros first so
    Popular-style pages self-heal entries cached as 0 during a
    release-week lull. Shared between the POST and GET variants so
    their pool size, error envelope, and caching semantics stay in
    lockstep.
    """
    if not codes:
        return {}
    from app import spotify_public

    if refresh:
        try:
            spotify_public.purge_null_playcounts(codes)
        except Exception as exc:
            logger.warning("playcount null-cache flush failed: %s", exc)

    def _one(code: str) -> tuple[str, Optional[int]]:
        try:
            if metadata:
                title, artist = metadata.get(code, ("", ""))
                if title and artist:
                    return code, spotify_public.playcount_with_fallback(
                        code, title, artist
                    )
            return code, spotify_public.playcount_by_isrc(code)
        except Exception:
            return code, None

    try:
        with ThreadPoolExecutor(max_workers=min(5, len(codes))) as pool:
            return dict(pool.map(_one, codes))
    except Exception as exc:
        logger.warning("spotify track-playcounts batch failed: %s", exc)
        return {c: None for c in codes}


@app.post("/api/spotify/track-playcounts")
def spotify_track_playcounts_batch(body: _TrackPlaycountsRequest) -> dict:
    """Batched Spotify playcount lookup with fuzzy title+artist
    fallback when Spotify's ISRC search misses (covers
    feature-version ISRCs that haven't been indexed yet)."""
    _require_auth()
    codes: list[str] = []
    metadata: dict[str, tuple[str, str]] = {}
    for t in body.tracks or []:
        code = t.isrc.strip().upper()
        if not code:
            continue
        codes.append(code)
        metadata[code] = (t.title or "", t.artist or "")
    return {
        "playcounts": _run_playcount_batch(
            codes, metadata=metadata, refresh=bool(body.refresh)
        )
    }


@app.get("/api/spotify/track-playcounts")
def spotify_track_playcounts(isrcs: str, refresh: bool = False) -> dict:
    """Simpler GET variant without title/artist context — same
    pooling and caching as the POST form, no fuzzy fallback."""
    _require_auth()
    if not isrcs:
        raise HTTPException(status_code=400, detail="isrcs is required")
    codes = [c.strip().upper() for c in isrcs.split(",") if c.strip()]
    return {"playcounts": _run_playcount_batch(codes, refresh=refresh)}


@app.get("/api/spotify/album-total-plays")
def spotify_album_total_plays(isrcs: str) -> dict:
    """Sum Spotify's per-track play counts across an album.

    `isrcs` is a comma-separated list (e.g. `?isrcs=USUM7170...,USUM7170...`).
    Returns `{total_plays, resolved, total}` so the frontend can
    decide whether the number is complete or partial.

    First call is slow (~0.5s per un-cached track); subsequent calls
    hit the SQLite cache. Frontend should fire this once per album
    page and share the result.
    """
    _require_auth()
    if not isrcs:
        raise HTTPException(status_code=400, detail="isrcs is required")
    codes = [c for c in isrcs.split(",") if c.strip()]
    if not codes:
        return {"total_plays": 0, "resolved": 0, "total": 0}
    try:
        from app import spotify_public
        return spotify_public.album_total_plays(codes)
    except Exception as exc:
        logger.warning("spotify album-total-plays fetch failed: %s", exc)
        return {"total_plays": 0, "resolved": 0, "total": len(codes)}


@app.get("/api/spotify/artist-stats")
def spotify_artist_stats(
    tidal_artist_id: str,
    sample_isrc: str = "",
    sample_isrcs: str = "",
    tidal_artist_name: str = "",
) -> dict:
    """Spotify artist overview — monthly listeners, followers, world
    rank, top cities. `tidal_artist_id` keys the cache.

    The newer client passes `tidal_artist_name` plus a comma-separated
    `sample_isrcs` so the resolver can prefer the ISRC whose primary
    Spotify artist actually matches the Tidal artist's name. The
    older single-`sample_isrc` form is still accepted for back-compat
    and silently falls back to the legacy "first candidate from one
    ISRC" path, which gets the wrong artist when the chosen track is
    a feature credit.

    Returns an empty-ish dict (`{monthly_listeners: null, ...}`) when
    Spotify can't resolve the artist so the frontend can render the
    section as "not available" rather than throwing.
    """
    _require_auth()
    isrcs: list[str] = [
        c.strip().upper()
        for c in (sample_isrcs or "").split(",")
        if c.strip()
    ]
    if not isrcs and sample_isrc:
        isrcs = [sample_isrc.strip().upper()]
    if not tidal_artist_id or not isrcs:
        raise HTTPException(
            status_code=400,
            detail=(
                "tidal_artist_id is required, plus at least one of "
                "sample_isrc or sample_isrcs"
            ),
        )
    try:
        from app import spotify_public

        if tidal_artist_name:
            stats = spotify_public.artist_stats_v2(
                tidal_artist_id, tidal_artist_name, isrcs
            )
        else:
            # Legacy single-ISRC, no-name path — preserved for older
            # cached clients still on /api/spotify/artist-stats?sample_isrc=.
            # Known to mis-resolve when the sample track is a feature.
            stats = spotify_public.artist_stats(tidal_artist_id, isrcs[0])
    except Exception as exc:
        logger.warning("spotify artist-stats fetch failed: %s", exc)
        return {
            "monthly_listeners": None,
            "followers": None,
            "world_rank": None,
            "top_cities": [],
        }
    if stats is None:
        return {
            "monthly_listeners": None,
            "followers": None,
            "world_rank": None,
            "top_cities": [],
        }
    return stats.to_dict()


@app.get("/api/debug/playcount-trace")
def debug_playcount_trace(q: str = "", isrc: str = "") -> dict:
    """Diagnose a missing Spotify playcount for a specific track.

    Pass either `?q=<title artist>` (searches Tidal, picks the first
    track, reports its ISRC) or `?isrc=...` directly. The endpoint
    then walks the ISRC-to-playcount resolution WITHOUT touching the
    cache and also reports what's currently cached in the SQLite DB
    so you can tell cached-null from transient-failure.
    """
    _require_auth()
    report: dict = {"query": q, "requested_isrc": isrc}

    resolved_isrc: str = ""
    if isrc:
        resolved_isrc = isrc.strip().upper()
    elif q:
        try:
            results = tidal.search(q, limit=3)
            tracks = results.get("tracks", []) or []
            report["tidal_hits"] = [
                {
                    "id": getattr(t, "id", None),
                    "name": getattr(t, "name", ""),
                    "artists": [
                        getattr(a, "name", "")
                        for a in (getattr(t, "artists", None) or [])
                    ],
                    "isrc": (getattr(t, "isrc", "") or "").strip().upper() or None,
                }
                for t in tracks
            ]
            if tracks:
                resolved_isrc = (
                    (getattr(tracks[0], "isrc", "") or "").strip().upper()
                )
        except Exception as exc:
            report["tidal_search_error"] = f"{exc!r}"
    if not resolved_isrc:
        report["verdict"] = "no_isrc"
        return report

    report["isrc"] = resolved_isrc

    # Inspect the SQLite cache directly so we can distinguish "cached
    # null keeping the track dark" from "uncached miss". sqlite3.connect
    # creates an empty DB if the file doesn't exist; that's harmless
    # here and avoids a TOCTOU window.
    try:
        import sqlite3 as _sqlite3
        from app.paths import user_data_dir as _udir
        db_path = _udir() / "spotify_public_cache.db"
        conn = _sqlite3.connect(str(db_path), timeout=5.0)
        try:
            try:
                row = conn.execute(
                    "SELECT playcount, fetched_at FROM track_playcount WHERE isrc=?",
                    (resolved_isrc,),
                ).fetchone()
            except _sqlite3.OperationalError:
                # Table doesn't exist yet — the cache DB was just
                # created by our connect() call. Treat as "no entry".
                row = None
            if row is not None:
                report["cache"] = {
                    "playcount": row[0],
                    "fetched_at": row[1],
                    "age_seconds": (
                        int(time.time()) - int(row[1]) if row[1] else None
                    ),
                }
            else:
                report["cache"] = None
            try:
                row2 = conn.execute(
                    "SELECT spotify_track_id, fetched_at FROM isrc_to_spotify_track "
                    "WHERE isrc=?",
                    (resolved_isrc,),
                ).fetchone()
            except _sqlite3.OperationalError:
                row2 = None
            if row2 is not None:
                report["isrc_cache"] = {
                    "spotify_track_id": row2[0],
                    "fetched_at": row2[1],
                }
            else:
                report["isrc_cache"] = None
        finally:
            conn.close()
    except Exception as exc:
        report["cache_error"] = f"{exc!r}"

    # Live probe: search Spotify for this ISRC and walk each candidate.
    from app import spotify_public

    try:
        song, _ = spotify_public._ensure_client()
        res = song.query_songs(f"isrc:{resolved_isrc}", limit=5)
    except Exception as exc:
        report["spotify_search_error"] = f"{exc!r}"
        return report

    items = (
        (res.get("data") or {})
        .get("searchV2", {})
        .get("tracksV2", {})
        .get("items")
        or []
    )
    candidates: list[dict] = []
    for entry in items:
        item = (entry.get("item") or {}).get("data") or {}
        uri = item.get("uri") or ""
        if not uri.startswith("spotify:track:"):
            continue
        track_id = uri.split(":")[-1]
        info: dict = {
            "spotify_track_id": track_id,
            "name": item.get("name") or "",
            "playcount": None,
            "error": None,
        }
        try:
            payload = spotify_public._song_info(track_id)
            pc_raw = (payload.get("data") or {}).get("trackUnion", {}).get("playcount")
            try:
                info["playcount"] = int(pc_raw) if pc_raw is not None else None
            except (TypeError, ValueError):
                info["playcount"] = None
            info["playcount_raw"] = pc_raw
        except Exception as exc:
            info["error"] = f"{exc!r}"
        candidates.append(info)
    report["spotify_candidates"] = candidates

    if not candidates:
        report["verdict"] = "spotify_no_hits"
    elif all(c["playcount"] is None for c in candidates):
        report["verdict"] = "spotify_no_playcount_field"
    else:
        report["verdict"] = "ok"
    return report


@app.post("/api/debug/clear-artist-cache/{tidal_artist_id}")
def debug_clear_artist_cache(tidal_artist_id: str) -> dict:
    """Force-reset the cached Tidal→Spotify artist mapping for one
    artist. Use after the artist's stats line is showing as blank
    because of a stale null cache from before the null-TTL fix."""
    _require_auth()
    import sqlite3
    from app.paths import user_data_dir

    db_path = user_data_dir() / "spotify_public_cache.db"
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        try:
            cur = conn.execute(
                "DELETE FROM tidal_to_spotify_artist WHERE tidal_artist_id=?",
                (str(tidal_artist_id),),
            )
            deleted = cur.rowcount
            conn.commit()
        except sqlite3.OperationalError:
            # DB or table didn't exist — nothing cached to clear.
            return {"ok": False, "reason": "no cache db yet"}
    finally:
        conn.close()
    return {"ok": True, "rows_deleted": deleted}


@app.get("/api/tidal/backoff")
def tidal_backoff() -> dict:
    """Current Tidal-backoff state. The request gate in
    app/tidal_client.py trips this after HTTP 429 or an
    `abuse_detected` 403; every Tidal call raises TidalBackoffError
    while it's active, so the UI needs to know to stop firing
    non-essential fetches and surface a banner explaining why
    things look frozen."""
    return tidal_backoff_state()


@app.get("/api/debug/artist-resolve/{tidal_artist_id}")
def debug_artist_resolve(tidal_artist_id: str) -> dict:
    """Diagnose why an artist page's monthly-listeners or personal
    play-count line is blank.

    Walks the full resolution pipeline for the given Tidal artist id
    without hitting the Spotify cache, plus the Last.fm artist-play
    lookup, and returns a structured JSON report showing where each
    half of the hero stat line succeeded or fell over. Reachable at
    `http://127.0.0.1:47823/api/debug/artist-resolve/<id>`.
    """
    _require_auth()
    from app import spotify_public

    report: dict = {"tidal_artist_id": str(tidal_artist_id)}

    try:
        artist = tidal.session.artist(int(tidal_artist_id))
        artist_name = getattr(artist, "name", "") or ""
    except Exception as exc:
        return {
            **report,
            "error": f"Tidal session.artist failed: {exc!r}",
        }
    report["tidal_artist_name"] = artist_name

    # Path A: top tracks via the tidalapi method directly. Capture the
    # exception text instead of swallowing — that's the data we need
    # to know whether Tidal returned [] or threw.
    top_tracks: list = []
    try:
        top_tracks = list(artist.get_top_tracks(limit=10))
        report["top_tracks_source"] = "artist.get_top_tracks"
    except Exception as exc:
        report["top_tracks_error"] = f"artist.get_top_tracks: {exc!r}"

    # Path B fallback: walk the first few albums' tracks. Massive
    # artists sometimes have a flaky top_tracks endpoint but their
    # albums-list resolves fine.
    if not top_tracks:
        try:
            albums = list(tidal.get_artist_albums(artist))[:2]
            for alb in albums:
                try:
                    top_tracks.extend(list(alb.tracks())[:5])
                except Exception as exc:
                    report.setdefault("album_track_errors", []).append(
                        f"{getattr(alb, 'name', '')}: {exc!r}"
                    )
                if len(top_tracks) >= 10:
                    break
            if top_tracks:
                report["top_tracks_source"] = "fallback:album_tracks"
        except Exception as exc:
            report["album_walk_error"] = f"{exc!r}"

    sample_isrcs: list[str] = []
    top_tracks_preview: list[dict] = []
    for t in top_tracks[:10]:
        isrc = (getattr(t, "isrc", "") or "").strip().upper()
        track_artists = [
            getattr(a, "name", "") for a in (getattr(t, "artists", None) or [])
        ]
        top_tracks_preview.append(
            {
                "name": getattr(t, "name", ""),
                "artists": track_artists,
                "isrc": isrc or None,
            }
        )
        if isrc and isrc not in sample_isrcs:
            sample_isrcs.append(isrc)
    report["top_tracks"] = top_tracks_preview
    report["isrc_count"] = len(sample_isrcs)

    report["spotify"] = spotify_public.debug_resolve_artist(
        str(tidal_artist_id), artist_name, sample_isrcs
    )

    # Last.fm side — we query by artist name, so report exactly what
    # we sent and what came back.
    lastfm_info: dict = {"queried_name": artist_name, "enabled": False}
    try:
        status = lastfm.status()
        lastfm_info["enabled"] = bool(status.get("has_credentials"))
        lastfm_info["username"] = status.get("username")
    except Exception as exc:
        lastfm_info["status_error"] = f"{exc!r}"
    if lastfm_info["enabled"] and artist_name:
        try:
            pc = lastfm.get_artist_playcount(artist_name)
            lastfm_info["playcount_payload"] = pc
            lastfm_info["userplaycount"] = (
                pc.get("userplaycount") if isinstance(pc, dict) else None
            )
        except Exception as exc:
            lastfm_info["playcount_error"] = f"{exc!r}"
    report["lastfm"] = lastfm_info

    return report


@app.get("/api/lastfm/chart/top-artists")
def lastfm_chart_top_artists(limit: int = 50) -> list[dict]:
    _require_auth()
    return _lastfm_cached(
        f"chart-top-artists:{limit}",
        lambda: lastfm.get_chart_top_artists(limit=limit),
    )


@app.get("/api/lastfm/chart/top-tracks")
def lastfm_chart_top_tracks(limit: int = 50) -> list[dict]:
    _require_auth()
    return _lastfm_cached(
        f"chart-top-tracks:{limit}",
        lambda: lastfm.get_chart_top_tracks(limit=limit),
    )


@app.get("/api/lastfm/chart/top-tracks-resolved")
def lastfm_chart_top_tracks_resolved(offset: int = 0, limit: int = 18) -> dict:
    """One page of Last.fm's top tracks resolved to Tidal Tracks (#perf).

    The Popular > Tracks tab used to resolve all 50 chart entries up front
    — ~18s cold, past the request timeout, which is why it was the slowest
    page in the app. It now resolves only the requested ~18-track page (the
    chart scrape and the per-track resolutions are both cached) and the UI
    streams more on scroll. Returns {items, has_more}.
    """
    _require_auth()
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), 40))

    def _resolve_page() -> list[dict]:
        from app import lastfm_disk_cache

        entries = lastfm.get_chart_top_tracks(limit=100)

        pref = (settings.explicit_content_preference or "explicit").lower()
        username = lastfm.status().get("username") or ""

        # Per-track resolution cache.
        #
        # The 1-hour chart-level cache (further down) makes repeat
        # visits within an hour instant. But when it expires, the
        # whole 50-search fan-out runs again — even though most of
        # those 50 chart entries are typically the same songs as
        # before. Cache each (artist, title) → Tidal track dict for
        # a long TTL so a chart-cache miss only pays the resolve
        # cost for entries that *changed*.
        #
        # 30-day TTL is conservative enough that a Tidal track id
        # going stale (track removal, region change) refreshes on
        # its own, but long enough that the user only pays the
        # resolve cost for genuinely new chart entries between
        # visits.
        #
        # `pref` is in the key because filter_explicit_dupes is
        # settings-dependent — flipping the explicit-content
        # preference can change which dedupe survivor we pick.
        # Different `pref` → different cache lane.
        #
        # Failures (None) are *not* cached — a transient Tidal
        # hiccup shouldn't blank a popular song from the chart for
        # 30 days. Genuine "not on Tidal" cases will re-resolve
        # each time but that's still a single search, not 50.
        _PER_TRACK_TTL = 86400.0 * 30  # 30 days

        def _one(entry: dict) -> Optional[dict]:
            title = (entry.get("name") or "").strip()
            artist = (entry.get("artist") or "").strip()
            if not title or not artist:
                print(
                    f"[lastfm] chart entry missing title/artist: "
                    f"{entry!r}",
                    file=sys.stderr,
                    flush=True,
                )
                return None

            cache_key = (
                f"{username}|resolve-track:{pref}:"
                f"{artist.lower()}:{title.lower()}"
            )
            cached = lastfm_disk_cache.get(cache_key, _PER_TRACK_TTL)
            if cached is not None:
                return cached

            tidal_jitter_sleep()
            try:
                results = tidal.search(f"{artist} {title}", limit=5)
            except Exception as exc:  # noqa: BLE001
                # Don't bury exceptions silently — when every entry
                # fails this way, the user just sees a blank Popular
                # tab with no idea Tidal was the culprit.
                print(
                    f"[lastfm] chart resolve exception "
                    f"({artist} / {title}): {exc!r}",
                    file=sys.stderr,
                    flush=True,
                )
                return None
            tracks = filter_ai_tracks(
                filter_explicit_dupes(
                    results.get("tracks", []), pref, kind="track"
                )
            )
            if not tracks:
                print(
                    f"[lastfm] chart resolve: no Tidal match for "
                    f"{artist} / {title}",
                    file=sys.stderr,
                    flush=True,
                )
                return None
            # Exact title + artist first; fall back to Tidal's top hit.
            wt = title.lower()
            wa = artist.lower()
            exact = next(
                (
                    t for t in tracks
                    if getattr(t, "name", "").lower() == wt
                    and any(
                        getattr(a, "name", "").lower() == wa
                        for a in (getattr(t, "artists", None) or [])
                    )
                ),
                None,
            )
            resolved = track_to_dict(exact or tracks[0])
            # Only persist on success — see comment above.
            try:
                lastfm_disk_cache.set(cache_key, resolved)
            except Exception:
                # Disk write failed. Fall through with the resolved
                # value; persistence is a perf optimisation, not a
                # correctness requirement.
                pass
            return resolved

        # 3 workers. The whole-chart resolve was one of the heavier
        # bursts of Tidal traffic per user session — 50 searches in
        # ~7 s is exactly the kind of pattern that trips abuse
        # detection over time. The per-track cache above means a
        # chart-cache miss usually only fires a handful of fresh
        # searches (the entries that changed), so the wall-clock
        # bursts are typically much smaller in practice.
        page = entries[offset:offset + limit]
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(_one, page))

        resolved = [r for r in results if r is not None]
        # When Last.fm returned chart entries but we couldn't
        # resolve a single one to Tidal, something's wrong upstream
        # (rate limit, expired session, etc.). Log the chart-level
        # outcome; the cache_empty=False below ensures we don't
        # pin this empty result for an hour like we used to.
        if page and not resolved:
            print(
                f"[lastfm] chart resolve fully failed: {len(page)} "
                f"Last.fm entries, zero Tidal matches. Empty result "
                f"will NOT be cached; next visit retries.",
                file=sys.stderr,
                flush=True,
            )
        return resolved

    # 1-hour TTL with disk persistence. The Last.fm global chart
    # turns over slowly, and the cold-load cost (~18 s for 50 rows
    # against Tidal at 3 workers) is expensive enough that we don't
    # want to pay it again on every app restart. The in-memory
    # layer alone died with the process; the SQLite-backed layer
    # rides through restarts so the user only pays the resolve
    # once per hour even across launches.
    #
    # `cache_empty=False` so a transient Tidal failure that empties
    # the result doesn't lock the user out of Popular for the full
    # hour. Previous symptom was a recurring "Last.fm didn't return
    # any results" message that stuck until the cache expired even
    # after Tidal had recovered. Now an empty result re-fetches on
    # the next visit, costing ~18 s of resolve once Tidal is back.
    items = _lastfm_cached(
        f"chart-top-tracks-resolved:{offset}:{limit}",
        _resolve_page,
        ttl_sec=3600.0,
        persistent=True,
        cache_empty=False,
    )
    # `has_more` from the cheap, cached chart length — not the resolved
    # count (some entries never resolve to Tidal).
    total = len(lastfm.get_chart_top_tracks(limit=100))
    return {"items": items, "has_more": offset + limit < total}


@app.get("/api/lastfm/chart/top-artists-resolved")
def lastfm_chart_top_artists_resolved(offset: int = 0, limit: int = 18) -> dict:
    """One page of Last.fm's top artists resolved to Tidal (#perf).

    The Popular > Artists tab rendered all 50 chart cards at once, and
    each card fired its own Tidal search for the artist id *and* another
    for the artist image on mount — ~100 concurrent `/api/search` calls
    the instant the tab opened, which is exactly the burst that trips
    Tidal's abuse backoff (a 429 that pauses the whole session). This
    resolves the requested ~18-artist page server-side in a bounded pool
    instead, with the same per-entry disk cache the tracks tab uses, and
    the UI streams more on scroll. Each item is the Last.fm chart artist
    dict plus `tidal_id` / `tidal_picture` (null when unresolved). Returns
    {items, has_more}.
    """
    _require_auth()
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), 40))

    def _resolve_page() -> list[dict]:
        from app import lastfm_disk_cache

        entries = lastfm.get_chart_top_artists(limit=100)
        username = lastfm.status().get("username") or ""

        # Same 30-day per-entry cache rationale as the tracks tab: a
        # chart-cache miss then only pays the resolve cost for artists
        # that actually changed between visits. Failures (None id) are
        # not cached — a transient Tidal hiccup shouldn't blank a top
        # artist for 30 days.
        _PER_ARTIST_TTL = 86400.0 * 30  # 30 days

        def _one(entry: dict) -> Optional[dict]:
            name = (entry.get("name") or "").strip()
            if not name:
                return None

            cache_key = f"{username}|resolve-artist:{name.lower()}"
            cached = lastfm_disk_cache.get(cache_key, _PER_ARTIST_TTL)
            if cached is not None:
                return {**entry, **cached}

            tidal_jitter_sleep()
            try:
                results = tidal.search(name, limit=10)
            except Exception as exc:  # noqa: BLE001
                # Surface the cause — a fully-empty Artists tab otherwise
                # gives no hint that Tidal was the culprit.
                print(
                    f"[lastfm] chart artist resolve exception "
                    f"({name}): {exc!r}",
                    file=sys.stderr,
                    flush=True,
                )
                return {**entry, "tidal_id": None, "tidal_picture": None}

            artists = list(results.get("artists", []))
            wa = name.lower()
            match = next(
                (a for a in artists if getattr(a, "name", "").lower() == wa),
                None,
            ) or (artists[0] if artists else None)
            if match is None:
                # A genuine "not on Tidal" — resolvable to a stable
                # answer, so cache it (unlike a transient exception).
                resolved = {"tidal_id": None, "tidal_picture": None}
            else:
                resolved = {
                    "tidal_id": str(match.id),
                    "tidal_picture": _image_url(match, 750),
                }
            try:
                lastfm_disk_cache.set(cache_key, resolved)
            except Exception:
                # Persistence is a perf optimisation, not correctness —
                # fall through with the resolved value.
                pass
            return {**entry, **resolved}

        page = entries[offset:offset + limit]
        # 3 workers — the same bounded fan-out the tracks tab uses. The
        # point of this endpoint is that the burst is bounded and
        # server-side (3 searches in flight, jittered) instead of ~100
        # concurrent browser searches.
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(_one, page))
        return [r for r in results if r is not None]

    items = _lastfm_cached(
        f"chart-top-artists-resolved:{offset}:{limit}",
        _resolve_page,
        ttl_sec=3600.0,
        persistent=True,
        cache_empty=False,
    )
    total = len(lastfm.get_chart_top_artists(limit=100))
    return {"items": items, "has_more": offset + limit < total}


@app.get("/api/lastfm/chart/top-tags")
def lastfm_chart_top_tags(limit: int = 50) -> list[dict]:
    _require_auth()
    return _lastfm_cached(
        f"chart-top-tags:{limit}",
        lambda: lastfm.get_chart_top_tags(limit=limit),
    )


# --- AlbumOfTheYear charts -------------------------------------------------
#
# Two surfaces, both backed by `app.aoty` (HTML scraper, in-memory
# cached) + `app.aoty_resolver` (per-album Tidal resolution, disk
# cached). The endpoint itself is thin glue: it doesn't add another
# cache layer because the two underlying caches already handle cost
# correctly — a chart-listing hit + N disk-cache hits is milliseconds,
# and brand-new entries trigger one rate-limited Tidal search each.
#
# `year` defaults to the current year. Callers can pass a past year
# explicitly to browse historical charts (the AOTY URL works for any
# year).


# Fetch a generous slab of the (cheap, cached) AOTY listing so paging is
# just a cache hit; only the page's albums pay the Tidal-resolution cost.
_AOTY_LISTING_MAX = 100


def _aoty_listing_genres(listing: list[dict]) -> list[dict]:
    """Genre picker options from the full unresolved listing (no Tidal
    calls) — so the drill-down keeps its sub-genre options even though the
    grid itself is paginated."""
    seen: dict = {}
    for e in listing:
        for slug, name in zip(e.get("genre_slugs") or [], e.get("genres") or []):
            if slug and name and slug not in seen:
                seen[slug] = name
    return sorted(
        ({"slug": s, "name": n} for s, n in seen.items()),
        key=lambda g: g["name"].lower(),
    )


def _aoty_pending(items: list[dict]) -> bool:
    """True when a page came back empty only because a Cloudflare solve
    is still running. The Home rows read it to keep their loading state
    and fetch again once the solve finishes (see /api/aoty/status)."""
    return not items and aoty_clearance.is_solving()


def _aoty_page(listing: list[dict], offset: int, limit: int) -> tuple[list[dict], bool]:
    """Resolve ONE page of an AOTY listing to Tidal. The full listing is
    cheap and cached; resolving is the slow part, so we only resolve the
    slice actually being shown — the fix for pages that used to resolve all
    100 albums up front and take 25s+ (#315-adjacent perf report)."""
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), 40))
    page = listing[offset:offset + limit]
    resolved = aoty_resolver.resolve_listing(page)
    return resolved, offset + limit < len(listing)


@app.get("/api/aoty/top-of-year")
def aoty_top_of_year(
    year: int | None = None,
    offset: int = 0,
    limit: int = 18,
    genre: str | None = None,
) -> dict:
    """One page of AOTY's highest-rated albums for the year, each decorated
    with a Tidal album dict under `tidal_album`. `{items, has_more}` plus,
    on the first page, `genres` for the picker. With `genre` it pages that
    genre's chart instead of the global one."""
    _require_auth()
    y = year if year is not None else datetime.now().year
    if genre:
        listing = aoty_module.top_albums_of_year_by_genre(genre, y, limit=_AOTY_LISTING_MAX)
    else:
        listing = aoty_module.top_albums_of_year(y, limit=_AOTY_LISTING_MAX)
    items, has_more = _aoty_page(listing, offset, limit)
    out: dict = {"items": items, "has_more": has_more, "pending": _aoty_pending(items)}
    if offset == 0 and not genre:
        out["genres"] = _aoty_listing_genres(listing)
    return out


@app.get("/api/aoty/recent-releases")
def aoty_recent_releases(offset: int = 0, limit: int = 18) -> dict:
    """One page of AOTY's recent releases, each decorated with a Tidal
    album dict under `tidal_album`. Returns `{items, has_more, pending}`."""
    _require_auth()
    listing = aoty_module.recent_releases(limit=_AOTY_LISTING_MAX)
    items, has_more = _aoty_page(listing, offset, limit)
    return {"items": items, "has_more": has_more, "pending": _aoty_pending(items)}


@app.get("/api/aoty/genres")
def aoty_genres() -> list[dict]:
    """AOTY's genre list as `[{slug, name}, ...]` for the genre
    picker on the New-releases drill-down. No Tidal resolution —
    this is just the dropdown's options."""
    _require_auth()
    return aoty_module.genre_index()


@app.get("/api/aoty/genre-releases")
def aoty_genre_releases(genre: str, offset: int = 0, limit: int = 18) -> dict:
    """One page of recent albums for one AOTY genre (the "Recent {Genre}
    Albums" section of /genre/{slug}/), each decorated with a Tidal album
    dict under `tidal_album`. Returns `{items, has_more, pending}`."""
    _require_auth()
    listing = aoty_module.recent_releases_by_genre(genre, limit=_AOTY_LISTING_MAX)
    items, has_more = _aoty_page(listing, offset, limit)
    return {"items": items, "has_more": has_more, "pending": _aoty_pending(items)}


@app.get("/api/aoty/status")
def aoty_status() -> dict:
    """Scraper health for the AOTY Home rows.

    `blocked` flips to True when the scraper hits a Cloudflare
    challenge it could not clear, and stays True for ten minutes. The
    Home page reads this so the AOTY rows explain themselves instead
    of silently disappearing.

    `solving` is True while a clearance solve is running. `blocked` is
    never True at the same time: until the solve finishes, nothing is
    known to be blocked, and the rows wait for it instead.

    `can_solve` says whether a browser engine is available to clear
    the challenge at all. It separates the two very different reasons
    the rows can be empty: running outside the desktop shell (dev
    server or `--browser` mode), where there is no webview and this is
    simply expected, versus a real block worth reporting. The frontend
    picks its wording from this — telling a user to file an issue
    about a dev-mode limitation would just generate noise.
    """
    _require_auth()
    solving = aoty_clearance.is_solving()
    return {
        "blocked": not solving and (
            aoty_module.is_scraper_blocked() or aoty_clearance.solve_failed_recently()
        ),
        "solving": solving,
        "can_solve": aoty_clearance.solver_available(),
        "issues_url": aoty_module.ISSUE_TRACKER_URL,
    }


_weekly_scrobbles_cache: dict[str, tuple[float, list]] = {}
_weekly_scrobbles_lock = threading.Lock()
_WEEKLY_SCROBBLES_TTL_SEC = 900.0  # 15 minutes — cheap enough to refresh.


@app.get("/api/lastfm/weekly-scrobbles")
def lastfm_weekly_scrobbles(weeks: int = 52) -> list[dict]:
    """Scrobble counts per week for the last N weeks. Backs the
    listening-activity chart on the Stats page. Cached because a 52-week
    fetch is 52 Last.fm requests — we can't afford to re-run it on
    every page visit."""
    _require_auth()
    weeks = max(1, min(104, weeks))
    # Cache key: username + weeks count. Username because disconnecting
    # and reconnecting to a different account should invalidate; weeks
    # because the caller may request different ranges.
    status = lastfm.status()
    username = status.get("username") or ""
    key = f"{username}:{weeks}"
    now = time.monotonic()
    with _weekly_scrobbles_lock:
        cached = _weekly_scrobbles_cache.get(key)
        if cached and (now - cached[0]) < _WEEKLY_SCROBBLES_TTL_SEC:
            return cached[1]
    data = lastfm.get_weekly_scrobbles(weeks=weeks)
    with _weekly_scrobbles_lock:
        _weekly_scrobbles_cache[key] = (now, data)
    return data


class LastFmTrackRequest(BaseModel):
    artist: str
    track: str
    album: str = ""
    duration: int = 0
    timestamp: Optional[int] = None


@app.post("/api/lastfm/now-playing")
def lastfm_now_playing(req: LastFmTrackRequest) -> dict:
    _require_auth()
    try:
        lastfm.now_playing(
            artist=req.artist,
            track=req.track,
            album=req.album,
            duration=req.duration,
        )
    except RuntimeError:
        # Not connected or bad credentials — the frontend fires this
        # on every track start, so returning a clean 200 with ok=false
        # avoids spamming toasts / console when scrobbling is simply
        # disabled.
        return {"ok": False}
    return {"ok": True}


@app.post("/api/lastfm/scrobble")
def lastfm_scrobble(req: LastFmTrackRequest) -> dict:
    _require_auth()
    try:
        lastfm.scrobble(
            artist=req.artist,
            track=req.track,
            album=req.album,
            duration=req.duration,
            timestamp=req.timestamp,
        )
    except RuntimeError:
        return {"ok": False}
    return {"ok": True}


# ---------------------------------------------------------------------------
# Play reporting to Tidal's Event Producer
#
# Without this, plays through our client don't count for Tidal's Recently
# Played, recommendations, or royalty accounting. `tidalapi` doesn't wrap
# the event-producer endpoint, so `app/play_reporter.py` does it directly.
# Frontend calls /start at track-play time, /stop when the track ends or is
# skipped. A single `playback_session` event captures both actions.
# ---------------------------------------------------------------------------


class PlayReportStopRequest(BaseModel):
    session_id: str
    track_id: str
    quality: str
    source_type: Optional[str] = None
    source_id: Optional[str] = None
    start_ts_ms: int
    end_ts_ms: int
    start_position_s: float
    end_position_s: float


@app.post("/api/play-report/start")
def play_report_start(req: dict) -> dict:
    """Hand the caller a session_id for a new play. No network traffic.

    The real event is sent at /stop time so it contains both actions in
    one message — that's how Tidal's own SDKs structure `playback_session`.
    """
    _require_auth()
    return {"session_id": str(uuid.uuid4()), "ts_ms": int(time.time() * 1000)}


@app.post("/api/play-report/stop")
def play_report_stop(req: PlayReportStopRequest) -> dict:
    _require_auth()
    if is_local_id(req.track_id):
        # Tidal only counts plays of its own catalog; a local file has
        # no product ID to report, and the frontend doesn't send them.
        raise HTTPException(status_code=422, detail="Not a Tidal track")
    play_reporter.record(
        PlaySession(
            session_id=req.session_id,
            track_id=str(req.track_id),
            quality=req.quality,
            source_type=req.source_type,
            source_id=req.source_id,
            start_ts_ms=req.start_ts_ms,
            end_ts_ms=req.end_ts_ms,
            start_position_s=req.start_position_s,
            end_position_s=req.end_position_s,
        )
    )
    return {"ok": True}


@app.get("/api/play-report/log")
def play_report_log() -> dict:
    """Return the rolling buffer of recent play-report attempts.

    Used by the Settings "Diagnose play reporting" panel so users can
    see whether events are reaching Tidal without grepping stderr.
    Each entry has ts_ms, phase (sent/skipped), track_id, http_status,
    listened_s, and an optional note (error body or skip reason).
    """
    _require_local_access()
    return {"entries": play_report_recent_log()}


class _PlayReportDiagnoseRequest(BaseModel):
    """Optional track_id to synthesize a play for. Defaults to a known
    Tidal catalog track (Daft Punk — Get Lucky, track_id 77748546) so
    the diagnose button works even when the user hasn't played anything
    yet in this session."""
    track_id: Optional[int] = None


@app.post("/api/play-report/diagnose")
def play_report_diagnose(req: _PlayReportDiagnoseRequest) -> dict:
    """Fire a synthetic playback_session event NOW and wait briefly
    for the reporter to process it. Returns the resulting log entry
    so the UI can show status / note inline.

    Uses a 30-second fake listen (well above the 30s / 50% threshold
    Tidal applies before a play counts for Recently Played) and marks
    it as "user_trigger" source so it stands out from real plays.
    """
    _require_auth()
    track_id = str(req.track_id or 77748546)
    now_ms = int(time.time() * 1000)
    # sourceType must be one of Tidal's enum values (ALBUM, ARTIST,
    # MIX, PLAYLIST, TRACK, etc.) — "user_trigger" was not valid and
    # likely caused Tidal's aggregation pipeline to silently drop the
    # event from Recently Played even though HTTP returned 200. "TRACK"
    # with sourceId = the track itself is what real single-track taps
    # report, so it's the right fallback for a synthetic diagnose too.
    synthetic = PlaySession(
        session_id=str(uuid.uuid4()),
        track_id=track_id,
        quality="LOSSLESS",
        source_type="TRACK",
        source_id=track_id,
        start_ts_ms=now_ms - 30_000,
        end_ts_ms=now_ms,
        start_position_s=0.0,
        end_position_s=30.0,
    )
    before = len(play_report_recent_log())
    play_reporter.record(synthetic)
    # Poll the log for up to 5s for the new entry to land. Background
    # reporter thread typically processes within a few hundred ms.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        entries = play_report_recent_log()
        if len(entries) > before:
            return {"ok": True, "entry": entries[-1]}
        time.sleep(0.1)
    return {"ok": False, "reason": "reporter didn't process within 5s"}


@app.post("/api/auth/logout")
def auth_logout() -> dict:
    # Stop playback before the session goes away. Without this, an
    # already-buffered track keeps playing after logout — disorienting,
    # and the next track-end auto-advance fails (no session to resolve
    # the next stream URL).
    if _pcm_player_singleton is not None:
        try:
            _pcm_player_singleton.stop()
        except Exception:
            pass
    # Order matters: tear down the session, then invalidate every cache that
    # could still vend data tied to it.
    tidal.logout()
    _invalidate_auth_cache()
    _invalidate_preview_cache()
    _invalidate_page_cache()
    _invalidate_detail_cache()
    # Drop the persisted download queue too — it's keyed to the now-
    # logged-out account and a different user signing in next should
    # NOT inherit someone else's pending queue. The in-memory broker
    # state is separate; cancel_all_active handles that only when the
    # user explicitly requests it.
    from app.downloader import QUEUE_STATE_FILE as _QSF
    try:
        _QSF.unlink(missing_ok=True)
    except Exception:
        pass
    return {"ok": True}


# ---------------------------------------------------------------------------
# User profiles + follow graph
#
# tidalapi only wraps `session.get_user(id)` and the logged-in user's
# own playlists. The rest of the social surface (arbitrary-user
# playlists, follow/unfollow, followers/following) isn't in the
# library, so we hit Tidal's v2 REST directly. These endpoints are
# undocumented — we keep every call in a try/except and return empty
# lists on error so the UI can degrade gracefully.
# ---------------------------------------------------------------------------


def _user_image_url(user) -> Optional[str]:
    """Best-available profile picture URL for a tidalapi User. The
    `image()` helper requires one of a fixed set of sizes; pick the
    mid-large one and fall back to smaller if the larger 404s."""
    for size in (600, 210, 100):
        try:
            return user.image(size)
        except Exception:
            continue
    return None


def user_to_dict(u) -> dict:
    first = getattr(u, "first_name", None) or ""
    last = getattr(u, "last_name", None) or ""
    full = (first + " " + last).strip() or getattr(u, "username", None) or ""
    return {
        "id": str(u.id),
        "name": full,
        "first_name": first,
        "last_name": last,
        "picture": _user_image_url(u),
    }


@app.get("/api/user/{user_id}")
def user_profile(user_id: int) -> dict:
    """Fetch a user's profile. Tries multiple endpoints because
    Tidal's v1 `/users/{id}` 404s for users who've restricted their
    top-level profile visibility — even when their public playlists
    and follower graph are still exposed via separate endpoints.

    When every path fails, we still return a stub with the numeric
    id + empty fields so the frontend can render the profile page
    with its playlists / followers / following sections (which use
    their own endpoints and often succeed when the top-level one
    doesn't). Better UX than blanking the whole page.
    """
    _require_auth()
    # Path 1: tidalapi's v1 `/users/{id}` — works for most profiles.
    try:
        u = tidal.session.get_user(user_id)
        return user_to_dict(u)
    except Exception:
        pass
    # Path 2: v2 profile endpoint — some users only expose metadata
    # via the newer profile surface. Shape differs; parse defensively.
    try:
        resp = tidal.session.request.request(
            "GET",
            f"user-profiles/{user_id}",
            base_url=tidal.session.config.api_v2_location,
        )
        if resp.status_code < 400:
            data = resp.json()
            attrs = (
                data.get("data", {}).get("attributes")
                if isinstance(data, dict)
                else None
            ) or (data if isinstance(data, dict) else {})
            name = (
                attrs.get("name")
                or f"{attrs.get('firstName') or ''} {attrs.get('lastName') or ''}".strip()
            )
            picture = attrs.get("pictureUrl") or attrs.get("picture")
            if name or picture:
                return {
                    "id": str(user_id),
                    "name": name or f"User {user_id}",
                    "first_name": attrs.get("firstName") or "",
                    "last_name": attrs.get("lastName") or "",
                    "picture": picture,
                }
    except Exception:
        pass
    # Path 3: harvest profile info from the user's public playlists.
    # Tidal embeds the full creator object (firstName, lastName,
    # picture uuid) on every playlist in the public-playlists
    # response, so we can synthesize a profile even when both direct
    # user endpoints have refused us. Worst case (no playlists) we
    # fall through to a numeric-only stub.
    try:
        resp = tidal.session.request.request(
            "GET",
            f"user-playlists/{user_id}/public",
            params={"limit": 1, "offset": 0},
        )
        if resp.status_code < 400:
            payload = resp.json()
            items = payload.get("items") if isinstance(payload, dict) else None
            if isinstance(items, list) and items:
                first_item = items[0] if isinstance(items[0], dict) else {}
                pl = first_item.get("playlist") or first_item
                creator_data = pl.get("creator") if isinstance(pl, dict) else None
                if isinstance(creator_data, dict):
                    fn = creator_data.get("firstName") or ""
                    ln = creator_data.get("lastName") or ""
                    name = (f"{fn} {ln}").strip() or creator_data.get("name")
                    # Picture UUIDs follow the same pattern as every
                    # other Tidal image — hyphens → slashes, size
                    # suffix. tidalapi's User.image() helper uses
                    # 100/210/600 as valid sizes; 600 gives a clean
                    # avatar without being huge.
                    pic_uuid = creator_data.get("picture")
                    picture = (
                        f"https://resources.tidal.com/images/{pic_uuid.replace('-', '/')}/600x600.jpg"
                        if pic_uuid
                        else None
                    )
                    return {
                        "id": str(user_id),
                        "name": name or f"User {user_id}",
                        "first_name": fn,
                        "last_name": ln,
                        "picture": picture,
                    }
    except Exception:
        pass
    # Final fallback: numeric-only stub. Follower / following /
    # playlist sections still populate on the frontend.
    return {
        "id": str(user_id),
        "name": f"User {user_id}",
        "first_name": "",
        "last_name": "",
        "picture": None,
    }


@app.get("/api/user/{user_id}/playlists")
def user_playlists(user_id: int, limit: int = 50) -> list[dict]:
    """Public playlists created by a user. Works for both the logged-
    in user (goes via tidalapi) and arbitrary users (v2 REST). Returns
    an empty list rather than 4xx when the user has no public
    playlists so the UI doesn't have to special-case it."""
    _require_auth()
    try:
        me = getattr(tidal.session, "user", None)
        if me is not None and int(getattr(me, "id", 0) or 0) == int(user_id):
            # Logged-in user — use the tidalapi helper, which also
            # returns private playlists (fine for your own profile).
            playlists = me.public_playlists(limit=limit, offset=0)
            return [playlist_to_dict(p) for p in playlists or []]
    except Exception:
        pass
    # Arbitrary user — v2 REST.
    try:
        resp = tidal.session.request.request(
            "GET",
            f"user-playlists/{user_id}/public",
            params={"limit": limit, "offset": 0},
        )
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        payload = resp.json()
    except Exception:
        return []
    items = payload.get("items") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        # Tidal nests the playlist under `playlist` in some response
        # shapes and not others; try both.
        pl = row.get("playlist") if isinstance(row.get("playlist"), dict) else row
        if not isinstance(pl, dict):
            continue
        pid = pl.get("uuid") or pl.get("id")
        if not pid:
            continue
        # Parse inline — the response already carries everything we
        # display on a card (name, track count, duration, cover UUID,
        # creator). Avoids N network calls to `session.playlist(pid)`.
        creator_data = pl.get("creator") if isinstance(pl.get("creator"), dict) else None
        creator_name = None
        creator_id = None
        if creator_data:
            first = creator_data.get("firstName") or ""
            last = creator_data.get("lastName") or ""
            creator_name = (first + " " + last).strip() or creator_data.get("name")
            cid = creator_data.get("id")
            if cid is not None:
                creator_id = str(cid)
        cover_uuid = pl.get("squareImage") or pl.get("image")
        cover = (
            _cover_url_from_uuid(cover_uuid, 750)
            if isinstance(cover_uuid, str)
            else None
        )
        out.append(
            {
                "kind": "playlist",
                "id": str(pid),
                "name": pl.get("title") or pl.get("name") or "",
                "description": pl.get("description") or "",
                "num_tracks": pl.get("numberOfTracks") or pl.get("num_tracks") or 0,
                "duration": pl.get("duration") or 0,
                "cover": cover,
                "creator": creator_name,
                "creator_id": creator_id,
                "owned": False,
                "share_url": pl.get("url")
                or (
                    f"https://tidal.com/browse/playlist/{pid}"
                    if pid
                    else None
                ),
            }
        )
    return out


def _picture_url_from_uuid(uuid: Optional[str], size: int = 210) -> Optional[str]:
    """Turn a raw Tidal picture UUID into a CDN URL. Matches the
    format `tidalapi.User.image()` builds (hyphens → slashes, size
    suffix)."""
    if not uuid or not isinstance(uuid, str):
        return None
    return f"https://resources.tidal.com/images/{uuid.replace('-', '/')}/{size}x{size}.jpg"


def _follow_list_page(path: str, limit: int, offset: int = 0) -> list[dict]:
    """Parse one page of a followers/following response into
    user_to_dict rows.

    Critical perf fix: the v1/v2 response already embeds `firstName`,
    `lastName`, and `picture` UUID on every row, so we build the row
    directly instead of round-tripping `session.get_user(id)` for each
    one. For a popular profile the old path did ~200 serial Tidal
    calls just to render the list.
    """
    try:
        resp = tidal.session.request.request(
            "GET", path, params={"limit": limit, "offset": offset}
        )
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        payload = resp.json()
    except Exception:
        return []
    items = payload.get("items") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        user_data = row.get("profile") or row.get("user") or row
        if not isinstance(user_data, dict):
            continue
        user_id = user_data.get("userId") or user_data.get("id")
        if not user_id:
            continue
        first = user_data.get("firstName") or ""
        last = user_data.get("lastName") or ""
        name = (first + " " + last).strip()
        out.append(
            {
                "id": str(user_id),
                "name": name or f"User {user_id}",
                "first_name": first,
                "last_name": last,
                "picture": _picture_url_from_uuid(user_data.get("picture")),
            }
        )
    return out


def _follow_list(path: str, limit: int) -> list[dict]:
    """Back-compat wrapper for callers that only need the first page."""
    return _follow_list_page(path, limit=limit, offset=0)


@app.get("/api/user/{user_id}/counts")
def user_social_counts(user_id: int) -> dict:
    """Cheap two-count endpoint for profile headers — fetch the raw
    payloads in parallel threads and read `totalNumberOfItems` off
    each instead of materializing two full user lists just to call
    `.length` on them.
    """
    _require_auth()

    def _count(path: str) -> int:
        try:
            resp = tidal.session.request.request(
                "GET", path, params={"limit": 1, "offset": 0}
            )
            if resp.status_code >= 400:
                return 0
            data = resp.json()
            total = (
                data.get("totalNumberOfItems")
                if isinstance(data, dict)
                else None
            )
            if isinstance(total, int):
                return total
            items = data.get("items") if isinstance(data, dict) else None
            return len(items) if isinstance(items, list) else 0
        except Exception:
            return 0

    return {
        "followers": _count(f"users/{user_id}/followers"),
        "following": _count(f"users/{user_id}/following"),
    }


@app.get("/api/user/{user_id}/followers")
def user_followers(user_id: int, limit: int = 50) -> list[dict]:
    _require_auth()
    return _follow_list(f"users/{user_id}/followers", limit)


@app.get("/api/user/{user_id}/following")
def user_following(user_id: int, limit: int = 50) -> list[dict]:
    _require_auth()
    return _follow_list(f"users/{user_id}/following", limit)


@app.post("/api/user/{user_id}/follow")
def follow_user(user_id: int) -> dict:
    """Follow a user. Endpoint is undocumented — we try the pattern
    Tidal's own web client uses. Returns `{ok: bool, error?: str}`."""
    _require_auth()
    try:
        resp = tidal.session.request.request(
            "PUT", f"users/{user_id}/follow", params={}
        )
        if resp.status_code >= 400:
            # Try the POST form — some tenants use one, some the other.
            resp = tidal.session.request.request(
                "POST", f"users/{user_id}/follow", params={}
            )
        if resp.status_code >= 400:
            return {
                "ok": False,
                "error": f"Tidal returned HTTP {resp.status_code}",
            }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True}


@app.delete("/api/user/{user_id}/follow")
def unfollow_user(user_id: int) -> dict:
    _require_auth()
    try:
        resp = tidal.session.request.request(
            "DELETE", f"users/{user_id}/follow", params={}
        )
        if resp.status_code >= 400:
            return {
                "ok": False,
                "error": f"Tidal returned HTTP {resp.status_code}",
            }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True}


@app.get("/api/me/following/status/{user_id}")
def is_following(user_id: int) -> dict:
    """Whether the logged-in user is following `user_id`.

    Tidal has no direct "am-I-following" endpoint (probed every plausible
    shape — 404 on each), so we scan the logged-in user's `following`
    list. Page through in chunks of 200 with early-exit when we find a
    match; cap at 2000 entries (10 pages) to bound worst-case latency.
    False negative above that cap is acceptable — the follow button
    will just show "Follow" and clicking it silently no-ops the server
    side (already-following is idempotent on Tidal's end).
    """
    _require_auth()
    try:
        me = tidal.session.user
        my_id = int(getattr(me, "id", 0) or 0)
        if not my_id:
            return {"following": False}
        target = str(user_id)
        page_size = 200
        hard_cap_pages = 10
        for page in range(hard_cap_pages):
            offset = page * page_size
            rows = _follow_list_page(
                f"users/{my_id}/following", limit=page_size, offset=offset
            )
            if any(u.get("id") == target for u in rows):
                return {"following": True}
            if len(rows) < page_size:
                return {"following": False}
        return {"following": False}
    except Exception:
        return {"following": False}


# ---------------------------------------------------------------------------
# Native audio player (PyAV + sounddevice)
#
# Decodes DASH / local audio with PyAV and drives a sounddevice
# OutputStream at the track's native sample rate. Gapless
# transitions via the preload → inline-swap path in PCMPlayer. The
# frontend is a remote control: it POSTs commands and reads state
# via GET /api/player/state (one-shot) or subscribes to
# GET /api/player/events (SSE at ~4Hz during playback).
# ---------------------------------------------------------------------------


class _PlayerQueueContext(BaseModel):
    track_ids: list[int]
    order: list[int]
    index: int
    repeat: Literal["off", "all", "one"] = "off"
    token: str
    quality: str = "hi_res_lossless"
    stop_after_current: bool = False

    def context(self):
        from app.audio.tidal_connect_queue import QueueContext
        try:
            return QueueContext(tuple(self.track_ids), tuple(self.order), self.index, self.repeat, self.token, self.quality, self.stop_after_current)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc


class _PlayerLoadRequest(BaseModel):
    track_id: str
    quality: Optional[str] = None
    queue: Optional[_PlayerQueueContext] = None


class _PlayerSeekRequest(BaseModel):
    fraction: float  # 0..1


class _PlayerVolumeRequest(BaseModel):
    volume: int  # 0..100


class _PlayerMutedRequest(BaseModel):
    muted: bool


class _ParametricBandModel(BaseModel):
    # One manual parametric EQ band. `type` is PK / LSC / HSC.
    # Range validation (freq/gain/q bounds, type membership) happens
    # in the handler via `parametric_band_from_dict` so the error
    # message matches the engine's own bounds — one source of truth.
    type: str
    freq: float
    gain: float
    q: float
    enabled: bool = True


class _PlayerEqRequest(BaseModel):
    # Empty list disables EQ entirely.
    bands: list[_ParametricBandModel]
    preamp: Optional[float] = None


class _PlayerEqPresetRequest(BaseModel):
    preset: int


class _PlayerEqEnabledRequest(BaseModel):
    enabled: bool


class _EqManualProfileCreate(BaseModel):
    name: str
    bands: list[_ParametricBandModel]
    preamp: Optional[float] = None


class _EqManualProfileUpdate(BaseModel):
    # Any subset: a rename sends `name`; "overwrite with the current
    # curve" sends `bands` + `preamp`. `preamp` is tri-state, so the
    # handler checks which fields were actually sent rather than
    # treating None as "leave alone".
    name: Optional[str] = None
    bands: Optional[list[_ParametricBandModel]] = None
    preamp: Optional[float] = None


class _PlayerOutputDeviceRequest(BaseModel):
    # Empty string routes to the system default.
    device_id: str


_player_bootstrapped = False
_pcm_player_singleton: Optional[PCMPlayer] = None

# The most recent cross-device-pause cause, surfaced in the player
# snapshot so the frontend can render a banner explaining why
# playback stopped ("Paused — playing on iOS"). Set by the Pushkin
# listener's `on_other_device_started` callback when a
# PRIVILEGED_SESSION_NOTIFICATION arrives; cleared whenever the
# local player transitions back into the playing state, or
# explicitly via the dismiss endpoint. A simple module-level string
# is enough — only one device can hold the privileged session at a
# time, so there's no race to worry about.
_cross_device_pause_device: Optional[str] = None


def _local_path_for_track(track_id: str) -> Optional[str]:
    """Where the player finds a track on disk: a library file for a
    local ID, a download for a Tidal ID. None means stream from Tidal
    (and, for a local ID, that the file is gone)."""
    tid = str(track_id)
    path = local_library.path_for(tid) if is_local_id(tid) else local_index.get(tid)
    return str(path) if path is not None else None


def _native_player() -> PCMPlayer:
    """Return the PCMPlayer singleton. Lazily constructed on first
    call; subsequent calls reuse it for the lifetime of the process.
    """
    global _player_bootstrapped, _pcm_player_singleton

    if _pcm_player_singleton is None:
        try:
            import av  # noqa: F401
            import sounddevice  # noqa: F401
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=f"Audio engine unavailable: {exc}",
            )
        _pcm_player_singleton = PCMPlayer(
            lambda: tidal.session,
            local_lookup=_local_path_for_track,
            quality_clamp=tidal.clamp_quality_to_subscription,
            # Lets the playback resolve path recover from an expired
            # token (refresh + retry once) the same way the download
            # path does, instead of failing silently on "press play".
            force_refresh=tidal.force_refresh,
        )
        # Mirror state changes into macOS Now Playing so media keys
        # can find us. update_state() no-ops on non-macOS / when the
        # MediaPlayer framework isn't available, so unconditional
        # subscription is safe.
        _pcm_player_singleton.subscribe(macos_now_playing_bridge.update_state)
        # Same mirror for the Linux desktop via MPRIS. update_state()
        # caches everywhere and only emits when the D-Bus service is
        # actually up, so unconditional subscription is safe here too.
        _pcm_player_singleton.subscribe(mpris_bridge.update_state)
        # And for the Windows media session. Windows reads the play
        # state to decide whether the toggle key is a Play or a Pause.
        _pcm_player_singleton.subscribe(
            windows_media_session_bridge.update_state
        )

    # One-shot: re-apply persisted EQ + output device so users who
    # set a USB-DAC preference or an EQ preset keep it across restart.
    if not _player_bootstrapped:
        _player_bootstrapped = True
        try:
            # Rationalise eq_mode + eq_enabled. A hand-edited
            # settings.json could leave them inconsistent (e.g.
            # eq_mode="manual" with eq_enabled=False) which would
            # render as "Manual mode selected" in the UI but no
            # audible EQ — mode picker lying about reality. Force
            # eq_enabled to track eq_mode here so the picker and
            # the audio path agree.
            if settings.eq_mode == "off" and settings.eq_enabled:
                settings.eq_enabled = False
            elif settings.eq_mode in ("manual", "profile") and not settings.eq_enabled:
                # Don't auto-flip True — a False eq_enabled was the
                # legacy way to disable EQ entirely. Honour it but
                # also normalise the mode so the UI's mode picker
                # shows what's actually happening.
                settings.eq_mode = "off"
            # Restore EQ. Profile mode takes priority over the
            # legacy manual-bands path when both happen to be
            # set.
            if (
                settings.eq_enabled
                and settings.eq_mode == "profile"
                and settings.eq_active_profile_id
            ):
                try:
                    from app.audio.autoeq.index import INDEX
                    profile = INDEX.get(settings.eq_active_profile_id)
                    if profile is not None:
                        _pcm_player_singleton.apply_equalizer_profile(profile)
                except Exception:
                    log = logging.getLogger("autoeq.bootstrap")
                    log.exception("autoeq profile restore failed")
            elif settings.eq_enabled and settings.eq_parametric_bands:
                # Guarded like the profile restore above: a persisted
                # band that fails validation (hand-edited file, bounds
                # changed across versions) must degrade to a flat EQ,
                # not abort the bootstrap — the device / crossfeed /
                # ReplayGain restores below still have to run.
                try:
                    _pcm_player_singleton.apply_equalizer(
                        settings.eq_parametric_bands,
                        preamp=settings.eq_preamp,
                    )
                except ValueError:
                    log = logging.getLogger("eq.bootstrap")
                    log.exception("manual EQ restore failed")
            # Restore A/B bypass flag (Phase 4) — `apply_equalizer`
            # / `apply_equalizer_profile` above don't touch it, so
            # the persisted bypass value gets re-applied on top.
            if settings.eq_bypass:
                _pcm_player_singleton.set_equalizer_bypass(True)
            # Restore Phase 5 tilt. Setting it after the profile
            # restore means the cascade rebuild includes the tilt
            # shelves on the very first stream — user doesn't
            # have to nudge a slider to "wake it up."
            if (
                settings.eq_tilt_preamp_offset_db
                or settings.eq_tilt_bass_db
                or settings.eq_tilt_treble_db
            ):
                try:
                    from app.audio.autoeq.apply import TiltConfig
                    tilt = TiltConfig(
                        preamp_offset_db=settings.eq_tilt_preamp_offset_db,
                        bass_db=settings.eq_tilt_bass_db,
                        treble_db=settings.eq_tilt_treble_db,
                    )
                    _pcm_player_singleton.apply_equalizer_tilt(tilt)
                except Exception:
                    log = logging.getLogger("autoeq.bootstrap")
                    log.exception("autoeq tilt restore failed")
            if settings.audio_output_device:
                _pcm_player_singleton.set_output_device(
                    settings.audio_output_device
                )
            if getattr(settings, "exclusive_mode", False):
                _pcm_player_singleton.set_exclusive_mode(True)
            if getattr(settings, "force_volume", False):
                _pcm_player_singleton.set_force_volume(True)
            else:
                # Restore the last software volume so a restart
                # doesn't jump back to 100 %. Skipped under
                # force_volume, which pins volume at 100 by design.
                _pcm_player_singleton.set_volume(
                    int(getattr(settings, "volume", 100))
                )
            if getattr(settings, "crossfeed_amount", 0) > 0:
                _pcm_player_singleton.set_crossfeed_amount(
                    settings.crossfeed_amount
                )
            if getattr(settings, "crossfade_duration_s", 0) > 0:
                _pcm_player_singleton.set_crossfade(
                    settings.crossfade_duration_s
                )
            rg_mode = getattr(settings, "replaygain_mode", "off")
            if rg_mode != "off":
                _pcm_player_singleton.set_replaygain(
                    rg_mode,
                    getattr(settings, "replaygain_preamp_db", 0.0),
                    getattr(settings, "replaygain_prevent_clipping", True),
                )
        except Exception as exc:
            print(f"[player] bootstrap failed: {exc}", flush=True)
    return _pcm_player_singleton


# ---------------------------------------------------------------------
# Tidal Connect dispatch
# ---------------------------------------------------------------------
#
# When a Tidal Connect session is active, audio plays on the remote
# device, not through PCMPlayer's local sounddevice output. Player
# endpoints (play_track, pause, play, seek) divert to the
# TidalConnectManager's transport methods. The state these endpoints
# return is synthesized from the manager's polled state (track id,
# position, duration) so the frontend's now-playing UI shows
# something coherent — title plays on the device, scrubber roughly
# tracks position via the 1s polling cadence.
#
# This is the integration layer for Tidal Connect's experimental
# release. End-to-end audio handoff is a bet on hypothesis A from
# docs/cast-and-connect-scope.md (signed Tidal stream URLs accepted
# as DIDL-Lite <res> content). Verified-without-hardware up to the
# SOAP layer; real-device feedback is what unblocks a non-experimental
# release.


def _tc_active() -> bool:
    """True if a Tidal Connect session is currently open. Cheap probe
    for the divert checks in the player endpoints."""
    try:
        from app.audio.tidal_connect import get_manager
        return get_manager().status().get("control_plane_ready", False) is True
    except Exception:
        return False


def _tcr_active() -> bool:
    """Route controls to the selected receiver, including a failed session.

    A lost connection must report an error, not resume the local engine.
    Explicit disconnect clears the selection.
    """
    try:
        from app.audio.tidal_connect_real import get_manager
        mgr = get_manager()
        return mgr is not None and mgr.get_connection() is not None
    except Exception:
        return False


def _tcr_snapshot(track_id: Optional[str] = None) -> dict:
    """Player-snapshot-shaped dict from real-TC remote_state. Reads
    the device's last-reported notification state. The frontend doesn't
    branch on which engine is active, both produce the same shape."""
    from app.audio.tidal_connect_real import get_manager

    mgr = get_manager()
    if mgr is None:
        return {
            "state": "idle",
            "track_id": None,
            "position_ms": 0,
            "duration_ms": 0,
            "volume": 100,
            "muted": False,
            "error": None,
            "error_scope": None,
            "seq": 0,
            "stream_info": None,
            "force_volume": False,
        }
    rs = mgr.remote_state()
    error = rs.get("error") or {}
    media_id = str((rs.get("media_info") or {}).get("mediaId") or "") or None
    position_ms = int(rs.get("position_ms") or 0)
    duration_ms = int(rs.get("duration_ms") or 0)
    # WiiM parks at PAUSED with progress at/past duration when its
    # single-item cloud queue finishes. Report that receiver-confirmed
    # boundary as ended so the frontend advances its album queue.
    # Neither an ordinary pause nor an idle/lost session implies EOF.
    ps = rs.get("player_state", "IDLE")
    state = {"PLAYING": "playing", "PAUSED": "paused"}.get(ps, "idle")
    if (ps == "PAUSED" and media_id and duration_ms > 0 and position_ms >= duration_ms
            and not rs.get("queue_has_next", False)):
        state = "ended"
    error_message = None
    if error:
        if error.get("command") == "connectionLost":
            error_message = "Connection to the Tidal Connect receiver was lost"
        else:
            error_message = f"Tidal Connect {error['command']} failed"
            if error.get("code") is not None:
                error_message += f" (code {error['code']})"
    return {
        "state": "error" if error else state,
        "track_id": track_id or media_id,
        "output_id": rs.get("device_id") or "tidal-connect",
        "position_ms": position_ms,
        "duration_ms": duration_ms,
        "volume": int(rs.get("volume", 100)),
        "muted": bool(rs.get("muted")),
        "error": error_message,
        # Session/socket failures describe the receiver connection, not
        # an unplayable track. Don't let Continue Playing skip the queue.
        "error_scope": (
            "track" if error.get("command") in
            ("notifyPlaybackError", "notifyContentServerError") else
            "session" if error else None
        ),
        "seq": int(rs.get("seq") or 0),
        "stream_info": None,
        "force_volume": False,
        "queue_owner": rs.get("queue_owner"),
        "queue_token": rs.get("queue_token"),
        "queue_index": rs.get("queue_index"),
    }


def _tcr_track_queue(track_id: int, quality: Optional[str] = None) -> dict:
    from app.audio.tidal_connect_queue import create_track_queue

    effective = tidal.clamp_quality_to_subscription(quality or "hi_res_lossless")
    wire_quality = {
        "hi_res_lossless": "HI_RES_LOSSLESS", "high_lossless": "LOSSLESS",
        "low_320k": "HIGH", "low_96k": "LOW",
    }.get(effective, "LOSSLESS")
    return create_track_queue(tidal.session, track_id, wire_quality)


def _tcr_play_or_resume() -> None:
    """Resume playback, rebuilding the queue if the receiver lost it."""
    from app.audio.tidal_connect_real import get_manager

    mgr = get_manager()
    if mgr is None:
        raise RuntimeError("Tidal Connect manager is unavailable")
    persisted = now_playing_state.read_state() or {}
    track_id = persisted.get("trackId")
    if track_id is None:
        track = persisted.get("track")
        track_id = track.get("id") if isinstance(track, dict) else None
    try:
        track_id = int(track_id)
    except (TypeError, ValueError):
        track_id = None
    mgr.resume(track_id)


def _current_player_snapshot(snap=None) -> dict:
    """Report the selected receiver, rather than the muted local engine."""
    if _tcr_active():
        return _tcr_snapshot()
    return _snapshot_dict(snap if snap is not None else _native_player().snapshot())


def _dlna_active() -> bool:
    """True if a DLNA session is currently open. The diversion in
    `player_play` / `player_pause` / `player_resume` / `player_stop`
    uses this to send AVTransport.Pause / Play to the device in
    parallel with the local engine's pause / resume. Without that
    diversion, the device keeps draining its buffered audio for ~8
    seconds after the user clicks pause (because the local pause
    just stops feeding the encoder, and the device's pull doesn't
    know to stop). Sending Pause makes the WiiM react instantly.
    """
    try:
        from app.audio.upnp import upnp_manager
        return upnp_manager.is_active()
    except Exception:
        return False


def _tc_snapshot(track_id: Optional[str] = None) -> dict:
    """Synthesize a player-snapshot-shaped dict from Tidal Connect
    state. Same fields the local PCMPlayer's snapshot produces, so
    the frontend's now-playing UI reads them identically without
    branching on which engine is active."""
    from app.audio.tidal_connect import get_manager

    mgr = get_manager()
    status = mgr.status()
    with mgr._session_lock:  # noqa: SLF001 — internal access for state read
        session = mgr._session
    if session is None:
        return {
            "state": "idle",
            "track_id": None,
            "position_ms": 0,
            "duration_ms": 0,
            "volume": 100,
            "muted": False,
            "error": None,
            "seq": 0,
            "stream_info": None,
            "force_volume": False,
        }
    return {
        "state": "playing" if session.current_track_id else "idle",
        "track_id": track_id,
        "position_ms": session.position_s * 1000,
        "duration_ms": session.duration_s * 1000,
        "volume": session.volume_percent,
        "muted": session.muted,
        "error": None,
        "seq": int(status.get("device_count", 0)),  # bumped on poll
        "stream_info": None,
        "force_volume": False,
    }


def _snapshot_dict(snap) -> dict:
    """Serialize a PlayerSnapshot into a JSON-friendly dict."""
    stream_info = None
    if snap.stream_info is not None:
        si = snap.stream_info
        stream_info = {
            "source": si.source,
            "codec": si.codec,
            "bit_depth": si.bit_depth,
            "sample_rate_hz": si.sample_rate_hz,
            "audio_quality": si.audio_quality,
            "audio_mode": si.audio_mode,
        }
    return {
        "state": snap.state,
        "track_id": snap.track_id,
        "position_ms": snap.position_ms,
        "duration_ms": snap.duration_ms,
        "volume": snap.volume,
        "muted": snap.muted,
        "error": snap.error,
        "seq": snap.seq,
        "stream_info": stream_info,
        "force_volume": getattr(snap, "force_volume", False),
        # Set by the Pushkin listener when another device on the
        # same Tidal account starts playing; cleared on next local
        # play. Frontend renders a banner above the play bar with
        # this device name while it's set.
        "paused_by_device": _cross_device_pause_device,
    }


@app.get("/api/player/available")
def player_available() -> dict:
    """Feature-probe endpoint. True iff PyAV + sounddevice are
    importable — i.e., the audio engine can run."""
    pcm_available = False
    try:
        import av  # noqa: F401
        import sounddevice  # noqa: F401
        pcm_available = True
    except Exception:
        pass
    return {"available": pcm_available}


@app.get("/api/player/state")
def player_state() -> dict:
    # Local-access gate (not _require_auth) so offline users can
    # play their downloaded tracks. The load() path inside the
    # player checks local_index first and only falls through to
    # Tidal when a track isn't on disk.
    _require_local_access()
    return _current_player_snapshot()


@app.get("/api/now-playing/state")
def now_playing_state_get() -> dict:
    """Backend backstop for the persisted now-playing snapshot.

    Pywebview's WKWebView on macOS doesn't always preserve
    localStorage between launches the way a regular browser tab
    does, so the frontend's "restore on quit" path can come up
    empty even when the user expects their track back. The
    frontend POSTs the same JSON it writes to localStorage to
    `/api/now-playing/state` (see below) on every persist tick;
    the server keeps the latest copy in `user_data_dir`. On
    startup the frontend reads it back via this GET and prefers
    it when localStorage is missing.

    Returns `{"state": null}` when nothing has been persisted yet.
    """
    _require_local_access()
    return {"state": now_playing_state.read_state()}


@app.put("/api/now-playing/state")
async def now_playing_state_put(request: Request) -> dict:
    """Push the frontend's persisted snapshot to disk. Server doesn't
    interpret the contents — it just round-trips the JSON. The
    frontend is the only consumer; durability across launches is
    the only contract we care about here.

    Accepts an empty body / null payload to mean "clear" — used
    when the user explicitly stops playback so a relaunch doesn't
    restore something they just dismissed.
    """
    _require_local_access()
    try:
        body = await request.json()
    except Exception:
        body = None
    if body is None or body == {} or not isinstance(body, dict):
        now_playing_state.clear_state()
        return {"ok": True, "cleared": True}
    now_playing_state.write_state(body)
    return {"ok": True}


class _NowPlayingMetadata(BaseModel):
    title: str = ""
    artist: str = ""
    album: str = ""
    duration_ms: int = 0
    artwork_url: str = ""


@app.post("/api/now-playing")
def now_playing_update(payload: _NowPlayingMetadata) -> dict:
    """Push the current track's display metadata into macOS Now
    Playing. Frontend hits this on track change so Control Center,
    the menu-bar widget, and the lock screen show the song title /
    artist / album / duration alongside the play state.

    No-ops on non-macOS or when the MediaPlayer framework isn't
    available; the bridge handles the platform check internally.
    Returns `{"ok": true}` either way so the frontend doesn't have
    to branch on platform.
    """
    _require_local_access()
    macos_now_playing_bridge.update_metadata(
        title=payload.title,
        artist=payload.artist,
        album=payload.album,
        duration_ms=payload.duration_ms,
        artwork_url=payload.artwork_url,
    )
    # Mirror the same metadata into MPRIS so Linux desktop widgets
    # show title / artist / album / artwork. No-op off Linux.
    mpris_bridge.update_metadata(
        title=payload.title,
        artist=payload.artist,
        album=payload.album,
        duration_ms=payload.duration_ms,
        artwork_url=payload.artwork_url,
    )
    # And into the Windows media session (volume flyout, lock
    # screen). No-op off Windows.
    windows_media_session_bridge.update_metadata(
        title=payload.title,
        artist=payload.artist,
        album=payload.album,
        duration_ms=payload.duration_ms,
        artwork_url=payload.artwork_url,
    )
    # Keep a Chromecast session's now-playing card in sync with the
    # track. No-op when nothing is casting; dedup'd internally so the
    # frequent same-track calls don't trigger a receiver reload.
    try:
        from app.audio.cast import cast_manager as _cast_manager

        _cast_manager.set_now_playing(
            title=payload.title,
            artist=payload.artist,
            album=payload.album,
            art_url=payload.artwork_url,
        )
    except Exception:
        pass
    return {"ok": True}


def _refuse_local_track_on_tidal_connect(track_id: str) -> None:
    """A Tidal Connect device fetches audio from Tidal by catalog ID,
    so a file from the local library has nothing for it to fetch."""
    if is_local_id(str(track_id)) and (_tcr_active() or _tc_active()):
        raise HTTPException(
            status_code=409,
            detail="Local files can't play on a Tidal Connect device. "
            "Switch the output to this computer or a DLNA device.",
        )


@app.post("/api/player/load")
def player_load(req: _PlayerLoadRequest) -> dict:
    _require_local_access()
    _refuse_local_track_on_tidal_connect(req.track_id)
    if _tcr_active():
        from app.audio.tidal_connect_real import get_manager
        try:
            if req.queue is not None:
                get_manager().load_queue(_tcr_queue_context(req))
            else:
                get_manager().load_track(
                    int(req.track_id), quality=req.quality, autoplay=False
                )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Tidal Connect: {exc}") from exc
        return _tcr_snapshot(track_id=req.track_id)
    snap = _native_player().load(req.track_id, quality=req.quality)
    return _snapshot_dict(snap)


def _tcr_queue_context(req: _PlayerLoadRequest):
    context = req.queue.context()
    if str(context.track_ids[context.index]) != str(req.track_id):
        raise HTTPException(status_code=422, detail="Queue position does not match requested track")
    return context


@app.post("/api/player/queue")
def player_queue(req: _PlayerQueueContext) -> dict:
    """Edits synchronize only an already-owned Connect queue; never start playback."""
    _require_local_access()
    if not _tcr_active():
        return {"updated": False}
    from app.audio.tidal_connect_real import get_manager
    context = req.context()
    try:
        return get_manager().update_queue(context)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Tidal Connect: {exc}") from exc


@app.post("/api/player/play_track")
def player_play_track(req: _PlayerLoadRequest) -> dict:
    """Atomic load + play. Used by the auto-advance path so we
    don't pay two HTTP round-trips + two sequential awaits at
    track-end. Shorter code path = smaller perceptible gap.

    When a Tidal Connect session is active, this diverts to
    `tidal_connect_manager.load_track(track_id)`. The device fetches
    the audio from Tidal directly, PCMPlayer stays idle. Returns a
    synthesized snapshot in the same shape the local engine produces
    so the frontend reads it identically.

    DLNA is different from TC: the local engine still plays, the
    encoder still produces FLAC, and the device keeps pulling.
    Track-change is invisible to the device. The only thing we
    have to handle is the case where the device was previously
    paused (via AVTransport.Pause from a player_pause / player_stop)
    and the user is now clicking a track to play. Send Play so the
    device resumes pulling instead of letting new FLAC frames pile
    up in the ring buffer behind a still-paused renderer."""
    _require_local_access()
    _refuse_local_track_on_tidal_connect(req.track_id)
    if _tcr_active():
        from app.audio.tidal_connect_real import get_manager as _tcr_get
        try:
            if req.queue is not None:
                _tcr_get().play_queue(_tcr_queue_context(req))
            else:
                _tcr_get().load_track(int(req.track_id), quality=req.quality)
                _tcr_get().play()
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Tidal Connect: {exc}"
            ) from exc
        return _tcr_snapshot(track_id=str(req.track_id))
    if _tc_active():
        from app.audio.tidal_connect import get_manager
        try:
            get_manager().load_track(int(req.track_id))
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Tidal Connect: {exc}"
            ) from exc
        return _tc_snapshot(track_id=str(req.track_id))
    if _dlna_active():
        _dlna_send("play")
    snap = _native_player().play_track(req.track_id, quality=req.quality)
    return _snapshot_dict(snap)


@app.post("/api/player/preload")
def player_preload(req: _PlayerLoadRequest) -> dict:
    """Pre-resolve the next track's manifest so auto-advance can
    skip the network fetch. Frontend fires this ~15s before the
    current track ends. Synchronous on the manifest fetch but
    called well in advance, so it doesn't race track-end.
    """
    _require_local_access()
    if _tcr_active():
        return {"ok": True, "cached": False}
    return _native_player().preload(req.track_id, quality=req.quality)


class _PlayerPrefetchRequest(BaseModel):
    track_ids: list[str]
    quality: Optional[str] = None
    # Whether to also pre-download the init + first media segment
    # for each track. On by default since the whole point of this
    # endpoint is to make the next click instant. Set false for
    # large background sweeps where network / memory cost matters
    # more than the snappiness gain.
    warm_bytes: bool = True


@app.get("/api/player/signal-path")
def player_signal_path() -> dict:
    """Snapshot of the audio DSP chain for the now-playing pill's
    "Signal path" panel. Each entry tells the user (a) what stage
    is in the path, (b) whether it's actually doing anything to the
    samples, and (c) any relevant configuration. The top-level
    `bit_perfect` flag is true only when every stage is bypassed —
    audiophile users want one definite "bits straight to DAC" indicator.
    """
    _require_local_access()
    player = _native_player()
    info = player.snapshot()
    stream = getattr(info, "stream_info", None)
    output_state = player.output_stream_state()
    track_loaded = info.state not in ("idle", "error") and info.track_id is not None

    rg_state = player.replaygain_state()
    eq_active = False
    eq_mode = settings.eq_mode
    eq_bypass = settings.eq_bypass
    eq_profile = settings.eq_active_profile_id or None
    if (
        eq_mode == "manual"
        and settings.eq_enabled
        and manual_eq_alters_audio(
            settings.eq_parametric_bands, settings.eq_preamp
        )
    ):
        eq_active = not eq_bypass
    elif eq_mode == "profile" and eq_profile:
        eq_active = not eq_bypass

    crossfeed_amount = settings.crossfeed_amount
    rg_active = rg_state.get("mode") != "off" and bool(
        rg_state.get("applied_db", 0.0)
    )
    cf_active = crossfeed_amount > 0
    external_active = bool(output_state.get("external_output_active"))

    # "Bit-perfect" requires three conditions: no DSP stage touching
    # the buffer, exclusive output (so the OS mixer can't resample
    # underneath us), AND a track actually loaded. The badge is
    # informational about the *active* path, so claiming bit-perfect
    # while idle would mislead — there's no path to be perfect about.
    # External output (Tidal Connect / DLNA receiver) routes through
    # a different pipeline entirely; we can't make any claim about
    # what the remote device is doing to the bits.
    bit_perfect = (
        track_loaded
        and not external_active
        and not eq_active
        and not cf_active
        and not rg_active
        and bool(settings.exclusive_mode)
    )

    # Map sounddevice dtype to a user-readable bit-depth label. PortAudio
    # packs 24-bit samples into int32 containers, so int32 reads as
    # "32-bit" in the readout — accurate to what's leaving the
    # OutputStream, even though the DAC may consume only 24 of those.
    sd_dtype = output_state.get("sd_dtype")
    output_bit_depth: Optional[int]
    if sd_dtype == "int16":
        output_bit_depth = 16
    elif sd_dtype == "int32" or sd_dtype == "float32":
        output_bit_depth = 32
    else:
        output_bit_depth = None

    return {
        "bit_perfect": bit_perfect,
        "track_loaded": track_loaded,
        "source": {
            "codec": getattr(stream, "codec", None) if stream else None,
            "sample_rate_hz": getattr(stream, "sample_rate_hz", None)
            if stream
            else None,
            "bit_depth": getattr(stream, "bit_depth", None) if stream else None,
            "audio_quality": getattr(stream, "audio_quality", None)
            if stream
            else None,
        },
        "replaygain": {
            "mode": rg_state.get("mode", "off"),
            "applied_db": rg_state.get("applied_db", 0.0),
            "preamp_db": rg_state.get("preamp_db", 0.0),
            "prevent_clipping": rg_state.get("prevent_clipping", True),
            "tags_present": rg_state.get("track_gain_db") is not None
            or rg_state.get("album_gain_db") is not None,
            "active": rg_active,
        },
        "eq": {
            "mode": eq_mode,
            "bypass": eq_bypass,
            "profile_id": eq_profile,
            "manual_enabled": settings.eq_enabled,
            "active": eq_active,
        },
        "crossfeed": {
            "amount": crossfeed_amount,
            "active": cf_active,
        },
        "output": {
            "exclusive_mode": bool(settings.exclusive_mode),
            "force_volume": bool(settings.force_volume),
            "device_name": output_state.get("device_name"),
            "sample_rate_hz": output_state.get("sample_rate_hz"),
            "bit_depth": output_bit_depth,
            "channels": output_state.get("channels"),
            "sd_dtype": sd_dtype,
            "external_output_active": external_active,
        },
    }


@app.get("/api/player/cache-stats")
def player_cache_stats() -> dict:
    """Inspect the stream-manifest cache. Useful while testing the
    prefetch path — compare hits/misses across cold/warm clicks, and
    confirm album-mount prefetch is actually landing in the cache."""
    _require_local_access()
    player = _native_player()
    stats = getattr(player, "cache_stats", None)
    if stats is None:
        return {"hits": 0, "misses": 0, "size": 0, "entries": []}
    return stats()


@app.post("/api/player/prefetch")
def player_prefetch(req: _PlayerPrefetchRequest) -> dict:
    """Warm the stream-manifest cache for a list of tracks so the
    next play-click skips the track→stream→manifest round-trips to
    Tidal. Called by the frontend on hover (single id) and on
    album / playlist mount (batched).

    Runs the resolves in parallel with a small worker pool. Each
    track's prefetch fires three sequential Tidal API calls (track,
    get_stream, get_stream_manifest), so the request fan-out from
    one album mount is workers * 3. We cap at 2 workers and let
    `player.prefetch` jitter its first request per worker, which
    keeps the 12-track-album burst inside Tidal's tolerance even at
    a cold cache. Errors are swallowed per-track. Prefetch is
    fire-and-forget.

    No-ops when offline mode is on — the user has explicitly opted
    out of network activity for browsing, and prefetch is pure
    speculative network."""
    _require_local_access()
    if settings.offline_mode:
        return {"prefetched": 0, "total": len(req.track_ids), "skipped": "offline"}
    ids = [tid for tid in req.track_ids if tid]
    if not ids:
        return {"prefetched": 0, "total": 0}
    player = _native_player()
    prefetch = getattr(player, "prefetch", None)
    if prefetch is None:
        return {"prefetched": 0, "total": len(ids)}
    with ThreadPoolExecutor(
        max_workers=min(2, len(ids)), thread_name_prefix="prefetch"
    ) as pool:
        results = list(
            pool.map(
                lambda tid: prefetch(tid, req.quality, warm_bytes=req.warm_bytes),
                ids,
            )
        )
    return {"prefetched": sum(1 for r in results if r), "total": len(ids)}


@app.post("/api/player/preload/clear")
def player_preload_clear() -> dict:
    """Drop the preload cache. Used by the frontend on quality
    changes so a cached-for-old-quality MPD doesn't get consumed
    by a subsequent load().
    """
    _require_local_access()
    _native_player()._drop_preload()
    return {"ok": True}


def _dlna_send(action: str) -> None:
    """Best-effort AVTransport passthrough for the player endpoints.

    `action` is one of "play" or "pause". The local engine handles
    the visible state change either way; sending the corresponding
    SOAP command lets the device react instantly instead of waiting
    out the buffered FLAC bytes still in flight from before the
    pause. Errors are intentionally swallowed: a transient network
    glitch shouldn't turn a successful local pause into an HTTP
    502 the user has to retry.
    """
    try:
        from app.audio.upnp import upnp_manager
        if action == "play":
            upnp_manager.play()
        elif action == "pause":
            upnp_manager.pause()
    except Exception as exc:  # noqa: BLE001 see docstring
        log.debug("dlna %s passthrough failed: %r", action, exc)


@app.post("/api/player/dismiss-pause-reason")
def player_dismiss_pause_reason() -> dict:
    """Clear the `paused_by_device` field on the player snapshot.

    The banner's X button calls this so the user can stop seeing
    the "Paused — playing on iOS" message without having to resume
    playback to clear it. Returns the fresh snapshot so the
    frontend can react in-place rather than waiting for the next
    SSE tick.
    """
    _require_local_access()
    global _cross_device_pause_device
    _cross_device_pause_device = None
    return _snapshot_dict(_native_player().snapshot())


@app.post("/api/player/play")
def player_play() -> dict:
    _require_local_access()
    if _tcr_active():
        try:
            _tcr_play_or_resume()
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Tidal Connect: {exc}"
            ) from exc
        return _tcr_snapshot()
    if _tc_active():
        from app.audio.tidal_connect import get_manager
        try:
            get_manager().play()
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Tidal Connect: {exc}"
            ) from exc
        return _tc_snapshot()
    if _dlna_active():
        _dlna_send("play")
    return _snapshot_dict(_native_player().play())


@app.post("/api/player/pause")
def player_pause() -> dict:
    _require_local_access()
    if _tcr_active():
        from app.audio.tidal_connect_real import get_manager as _tcr_get
        try:
            _tcr_get().pause()  # type: ignore[union-attr]
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Tidal Connect: {exc}"
            ) from exc
        return _tcr_snapshot()
    if _tc_active():
        from app.audio.tidal_connect import get_manager
        try:
            get_manager().pause()
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Tidal Connect: {exc}"
            ) from exc
        return _tc_snapshot()
    if _dlna_active():
        _dlna_send("pause")
    return _snapshot_dict(_native_player().pause())


@app.post("/api/player/resume")
def player_resume() -> dict:
    _require_local_access()
    if _tcr_active():
        try:
            _tcr_play_or_resume()
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Tidal Connect: {exc}"
            ) from exc
        return _tcr_snapshot()
    if _tc_active():
        from app.audio.tidal_connect import get_manager
        try:
            get_manager().play()
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Tidal Connect: {exc}"
            ) from exc
        return _tc_snapshot()
    if _dlna_active():
        _dlna_send("play")
    return _snapshot_dict(_native_player().resume())


@app.post("/api/player/stop")
def player_stop() -> dict:
    _require_local_access()
    if _tcr_active():
        # Real-TC: pause the device. Same logic as the OpenHome
        # branch. Stop is a per-track action, not a session
        # teardown. Disconnect is what the picker does for full
        # teardown.
        from app.audio.tidal_connect_real import get_manager as _tcr_get
        try:
            _tcr_get().pause()  # type: ignore[union-attr]
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Tidal Connect: {exc}"
            ) from exc
        return _tcr_snapshot()
    if _tc_active():
        # Stop on Tidal Connect just clears the queue + pauses the
        # device. Disconnecting is a separate user action through
        # the picker. Stopping a track shouldn't tear down the
        # whole session.
        from app.audio.tidal_connect import get_manager
        try:
            get_manager().pause()
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Tidal Connect: {exc}"
            ) from exc
        return _tc_snapshot()
    if _dlna_active():
        # Same logic as TC: stop pauses the device, leaves the
        # session intact for a subsequent play. Pause the local
        # pipeline too — a full stop/teardown would drop the muted
        # local decoder and invalidate the staged next, so Stop→Play
        # would resume the renderer while the backend sat idle (and
        # the renderer could auto-advance into a deleted file).
        # Disconnect is what the picker does to fully tear down.
        _dlna_send("pause")
        return _snapshot_dict(_native_player().pause())
    return _snapshot_dict(_native_player().stop())


@app.post("/api/player/seek")
def player_seek(req: _PlayerSeekRequest) -> dict:
    _require_local_access()
    if _tcr_active():
        from app.audio.tidal_connect_real import get_manager as _tcr_get
        # Real-TC takes seek in MILLISECONDS (not seconds like the
        # OpenHome path). Resolve the fractional position from the
        # last device-reported duration.
        mgr = _tcr_get()
        rs = mgr.remote_state() if mgr is not None else {}
        duration_ms = int(rs.get("duration_ms") or 0)
        position_ms = int(max(0.0, min(req.fraction, 1.0)) * duration_ms)
        try:
            mgr.seek(position_ms)  # type: ignore[union-attr]
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Tidal Connect: {exc}"
            ) from exc
        return _tcr_snapshot()
    if _tc_active():
        from app.audio.tidal_connect import get_manager
        # Resolve the fractional position into seconds using the
        # last polled duration. SeekSecond is integer-only on the
        # device side, so float-second precision is lost — fine for
        # a UI scrubber.
        mgr = get_manager()
        with mgr._session_lock:  # noqa: SLF001
            session = mgr._session
        duration_s = session.duration_s if session else 0
        position_s = int(max(0.0, min(req.fraction, 1.0)) * duration_s)
        try:
            mgr.seek(position_s)
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Tidal Connect: {exc}"
            ) from exc
        return _tc_snapshot()
    return _snapshot_dict(_native_player().seek(req.fraction))


@app.post("/api/player/volume")
def player_volume(req: _PlayerVolumeRequest) -> dict:
    _require_local_access()
    if _tcr_active():
        from app.audio.tidal_connect_real import get_manager
        try:
            get_manager().set_volume(req.volume)
        except (RuntimeError, OSError, TimeoutError) as exc:
            raise HTTPException(status_code=502, detail=f"Tidal Connect: {exc}") from exc
        return _tcr_snapshot()
    snap = _native_player().set_volume(req.volume)
    # Persist the *applied* volume (set_volume clamps, and pins to
    # 100 under force_volume) so it survives a restart. Guarded so a
    # slider drag doesn't rewrite settings.json on every tick.
    applied = int(getattr(snap, "volume", req.volume))
    if applied != int(getattr(settings, "volume", 100)):
        settings.volume = applied
        save_settings(settings)
    return _snapshot_dict(snap)


@app.post("/api/player/muted")
def player_muted(req: _PlayerMutedRequest) -> dict:
    _require_local_access()
    if _tcr_active():
        from app.audio.tidal_connect_real import get_manager
        try:
            get_manager().set_mute(req.muted)
        except (RuntimeError, OSError, TimeoutError) as exc:
            raise HTTPException(status_code=502, detail=f"Tidal Connect: {exc}") from exc
        return _tcr_snapshot()
    return _snapshot_dict(_native_player().set_muted(req.muted))


@app.get("/api/player/eq")
def player_eq_state() -> dict:
    """Current manual parametric EQ: persisted bands + preamp +
    enabled flag, the editable bounds / allowed filter types so the
    UI clamps to the same ranges the server validates, and the
    parametric presets for the preset row."""
    _require_local_access()
    return {
        "enabled": settings.eq_enabled,
        "bands": list(settings.eq_parametric_bands),
        "preamp": settings.eq_preamp,
        "config": manual_eq_config(),
        # Starting layout the editor seeds when the user has no saved
        # bands yet — grabbable flat nodes instead of an empty graph.
        "default_bands": [b.to_dict() for b in default_parametric_bands()],
        "presets": parametric_presets(),
        "manual_profiles": list(settings.eq_manual_profiles),
        # Served so the editor disables "Save" at the same cap the
        # create endpoint enforces, instead of hardcoding it.
        "manual_profiles_max": _EQ_MANUAL_PROFILES_MAX,
    }


def _validated_eq_request(req: _PlayerEqRequest) -> list:
    """Coerce + range-validate the request's bands and preamp against
    the engine's own bounds, returning ParametricBand objects. Raises
    HTTP 400 (not 500) on a bad value so the client gets a useful
    message instead of a stack trace."""
    # `not <=` instead of `>`: NaN compares False both ways, so the
    # `>` form would accept a NaN preamp (json/Pydantic both pass the
    # bare literal through) and 10**(nan/20) would silence the audio.
    if req.preamp is not None and not (
        abs(req.preamp) <= MANUAL_GAIN_ABS_MAX_DB
    ):
        raise HTTPException(
            status_code=400,
            detail=f"preamp {req.preamp} dB exceeds ±{MANUAL_GAIN_ABS_MAX_DB} dB",
        )
    try:
        return parse_parametric_bands([b.model_dump() for b in req.bands])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/player/eq")
def player_eq_set(req: _PlayerEqRequest) -> dict:
    """Persist new parametric bands. Only pushes them to the audio
    engine when the EQ is enabled — if disabled, the editor still
    updates (user previewing a curve) but playback stays flat until
    they toggle on.

    Save-then-apply order: if the engine ever throws, persisted
    state still matches what the UI shows. The reverse ordering
    could leave a crash-time mismatch between audible filter and
    the stored setting on next launch.
    """
    _require_local_access()
    player = _native_player()
    bands = _validated_eq_request(req)
    settings.eq_parametric_bands = [b.to_dict() for b in bands]
    settings.eq_preamp = req.preamp
    save_settings(settings)
    if settings.eq_enabled:
        # Pass the already-validated ParametricBand objects — the
        # player skips re-parsing for those.
        player.apply_equalizer(bands, preamp=req.preamp)
    return {
        "ok": True,
        "enabled": settings.eq_enabled,
        "bands": settings.eq_parametric_bands,
        "preamp": settings.eq_preamp,
    }


@app.post("/api/player/eq/preset")
def player_eq_preset(req: _PlayerEqPresetRequest) -> dict:
    """Apply a named preset. Returns the resolved parametric bands so
    the frontend's editor can snap to the preset curve. Persists the
    bands so a relaunch keeps the same sound. Only pushes to the
    engine when the EQ is enabled.

    `apply_equalizer_preset` has the side effect of pushing the
    curve into the engine immediately. Sequence here:
      1. Resolve + apply preset (engine now has the curve applied).
      2. Mirror the bands into `settings` and persist.
      3. If EQ is disabled, call apply_equalizer([]) to null out
         the filter so playback is flat even though we saved the
         preset bands.
    Persist BEFORE the conditional override so a crash between the
    save and the null-out can't leave an audible filter with
    disabled settings on next launch.
    """
    _require_local_access()
    player = _native_player()
    bands = player.apply_equalizer_preset(req.preset)
    settings.eq_parametric_bands = bands
    settings.eq_preamp = None
    save_settings(settings)
    if not settings.eq_enabled:
        player.apply_equalizer([])
    return {"ok": True, "enabled": settings.eq_enabled, "bands": bands}


@app.post("/api/player/eq/enabled")
def player_eq_enabled(req: _PlayerEqEnabledRequest) -> dict:
    """Master EQ on/off switch. Turning off bypasses the filter
    entirely; turning back on re-applies the stored bands so the
    user's curve survives the off → on → off cycle.

    Apply-then-persist order (same rationale as the /api/eq/mode
    handler): if the engine throws — e.g. persisted bands fail
    validation — settings.eq_enabled is untouched in memory and on
    disk, instead of the two diverging."""
    _require_local_access()
    player = _native_player()
    new_enabled = bool(req.enabled)
    if new_enabled and settings.eq_parametric_bands:
        player.apply_equalizer(
            settings.eq_parametric_bands, preamp=settings.eq_preamp
        )
    else:
        player.apply_equalizer([])
    settings.eq_enabled = new_enabled
    save_settings(settings)
    return {"ok": True, "enabled": settings.eq_enabled}


# --- Manual EQ profiles ----------------------------------------------------
# Named, user-saved manual curves. Storage only: loading a profile is
# the client posting its bands/preamp to POST /api/player/eq, so the
# audible path stays the one validated handler above and there is no
# second way to put a curve in the engine. Distinct from the AutoEQ
# headphone profiles further down.

_EQ_MANUAL_PROFILES_MAX = 50
_EQ_MANUAL_PROFILE_NAME_MAX = 60


def _clean_eq_profile_name(raw: str) -> str:
    """Collapse whitespace and enforce a non-empty, bounded name."""
    name = " ".join((raw or "").split())
    if not name:
        raise HTTPException(status_code=400, detail="Profile name can't be empty")
    if len(name) > _EQ_MANUAL_PROFILE_NAME_MAX:
        raise HTTPException(
            status_code=400,
            detail=f"Profile name is longer than {_EQ_MANUAL_PROFILE_NAME_MAX} characters",
        )
    return name


def _validated_eq_curve(
    bands: list, preamp: Optional[float]
) -> list[dict]:
    """Run bands/preamp through the same validator POST /api/player/eq
    uses, so a saved profile can never hold a curve that handler would
    reject on load. Returns the bands as normalised dicts."""
    parsed = _validated_eq_request(_PlayerEqRequest(bands=bands, preamp=preamp))
    return [b.to_dict() for b in parsed]


def _reject_taken_eq_profile_name(
    profiles: list[dict], name: str, except_id: Optional[str] = None
) -> None:
    # Case-insensitive: "Bass" and "bass" side by side in the picker
    # would be indistinguishable in practice. The message names the
    # existing profile as saved, since that's what the user can see.
    folded = name.casefold()
    for p in profiles:
        existing = str(p.get("name", ""))
        if p.get("id") != except_id and existing.casefold() == folded:
            raise HTTPException(
                status_code=409, detail=f'A profile named "{existing}" already exists'
            )


@app.post("/api/player/eq/manual-profiles")
def eq_manual_profile_create(req: _EqManualProfileCreate) -> dict:
    """Save a curve under a new name. Does not change what's playing —
    the curve being saved is normally the one already applied."""
    _require_local_access()
    name = _clean_eq_profile_name(req.name)
    bands = _validated_eq_curve(req.bands, req.preamp)
    # Read-modify-write on a settings list, so take the same lock as
    # PUT /api/settings, which rebuilds the whole Settings object and
    # would otherwise race a concurrent save.
    with _settings_lock:
        profiles = list(settings.eq_manual_profiles)
        if len(profiles) >= _EQ_MANUAL_PROFILES_MAX:
            raise HTTPException(
                status_code=400,
                detail=f"You can save up to {_EQ_MANUAL_PROFILES_MAX} EQ profiles",
            )
        _reject_taken_eq_profile_name(profiles, name)
        profile = {
            "id": uuid.uuid4().hex,
            "name": name,
            "bands": bands,
            "preamp": req.preamp,
        }
        profiles.append(profile)
        settings.eq_manual_profiles = profiles
        save_settings(settings)
    return {"profile": profile, "profiles": profiles}


@app.put("/api/player/eq/manual-profiles/{profile_id}")
def eq_manual_profile_update(profile_id: str, req: _EqManualProfileUpdate) -> dict:
    """Rename a profile and/or overwrite its curve.

    Fields are applied only when sent, because `preamp: null` is a
    real value (no preamp) rather than "leave it alone"."""
    _require_local_access()
    sent = req.model_fields_set
    if not sent & {"name", "bands", "preamp"}:
        raise HTTPException(status_code=400, detail="Nothing to update")
    name = _clean_eq_profile_name(req.name or "") if "name" in sent else None
    bands = None
    if "bands" in sent:
        if req.bands is None:
            raise HTTPException(status_code=400, detail="bands can't be null")
        bands = _validated_eq_curve(req.bands, None)
    if "preamp" in sent:
        _validated_eq_curve([], req.preamp)  # bounds check only
    with _settings_lock:
        profiles = [dict(p) for p in settings.eq_manual_profiles]
        target = next((p for p in profiles if p.get("id") == profile_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail="EQ profile not found")
        if name is not None:
            _reject_taken_eq_profile_name(profiles, name, except_id=profile_id)
            target["name"] = name
        if bands is not None:
            target["bands"] = bands
        if "preamp" in sent:
            target["preamp"] = req.preamp
        settings.eq_manual_profiles = profiles
        save_settings(settings)
    return {"profile": target, "profiles": profiles}


@app.delete("/api/player/eq/manual-profiles/{profile_id}")
def eq_manual_profile_delete(profile_id: str) -> dict:
    """Remove a saved profile. The curve currently applied is left
    alone even if it came from this profile — deleting a saved copy
    shouldn't change what you're hearing."""
    _require_local_access()
    with _settings_lock:
        profiles = list(settings.eq_manual_profiles)
        kept = [p for p in profiles if p.get("id") != profile_id]
        if len(kept) == len(profiles):
            raise HTTPException(status_code=404, detail="EQ profile not found")
        settings.eq_manual_profiles = kept
        save_settings(settings)
    return {"profiles": kept}


# --- AutoEQ headphone profiles ---------------------------------------------
# See docs/autoeq-headphone-profiles-scope.md. Phase 2 endpoints:
# search/list profiles, fetch one, get current state, switch mode,
# load a profile. Phase 3 (per-device mapping) and 4-6 (A/B,
# graphs, tilt) are separate PRs.


def _profile_summary_dict(profile) -> dict:
    """Lightweight profile shape for list endpoints — no bands."""
    return {
        "id": profile.profile_id,
        "brand": profile.brand,
        "model": profile.model,
        "source": profile.source,
        "preamp_db": profile.preamp_db,
        "band_count": len(profile.bands),
    }


def _profile_detail_dict(profile) -> dict:
    """Full profile shape with band details."""
    return {
        **_profile_summary_dict(profile),
        "bands": [
            {
                "filter_type": b.filter_type,
                "freq_hz": b.freq_hz,
                "gain_db": b.gain_db,
                "q": b.q,
            }
            for b in profile.bands
        ],
    }


@app.get("/api/eq/profiles")
def autoeq_profiles_list(q: str = "", limit: int = 50) -> dict:
    """Search the bundled AutoEQ catalog. Empty query returns
    the first `limit` profiles alphabetically — useful for the
    picker's first paint before the user types anything."""
    _require_local_access()
    from app.audio.autoeq.index import INDEX

    limit = max(1, min(int(limit), 200))
    matches = INDEX.search(q, limit=limit)
    return {
        "total": INDEX.count(),
        "profiles": [_profile_summary_dict(p) for p in matches],
    }


@app.get("/api/eq/profiles/{profile_id:path}")
def autoeq_profile_detail(profile_id: str) -> dict:
    """Full profile details including band list. `:path` so IDs
    with embedded slashes ("oratory1990/Sennheiser HD 600") round-
    trip without manual URL escaping."""
    _require_local_access()
    from app.audio.autoeq.index import INDEX

    profile = INDEX.get(profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail=f"profile not found: {profile_id}")
    return _profile_detail_dict(profile)


@app.get("/api/eq/state")
def autoeq_state() -> dict:
    """Current EQ state — what mode the user is in, what profile
    (if any) is active, and the current manual bands. Frontend
    reads this on mount + on every settings update so the EQ
    panel reflects reality."""
    _require_local_access()
    from app.audio.autoeq.index import INDEX

    active_profile = None
    if settings.eq_active_profile_id:
        p = INDEX.get(settings.eq_active_profile_id)
        if p is not None:
            active_profile = _profile_summary_dict(p)
    return {
        "mode": settings.eq_mode,
        "enabled": settings.eq_enabled,
        "bypass": settings.eq_bypass,
        "active_profile_id": settings.eq_active_profile_id,
        "active_profile": active_profile,
        "manual_bands": list(settings.eq_parametric_bands),
        "manual_preamp_db": settings.eq_preamp,
        "profile_catalog_size": INDEX.count(),
        "tilt": {
            "preamp_offset_db": settings.eq_tilt_preamp_offset_db,
            "bass_db": settings.eq_tilt_bass_db,
            "treble_db": settings.eq_tilt_treble_db,
        },
    }


# --- Phase 7 catalog updates -------------------------------------------------
#
# Update state (manifest cache + download progress) lives in
# `app.audio.autoeq.updater` under one lock — server.py is a thin
# adapter from HTTP to those module-level helpers. The earlier
# duplicated-state setup made progress + manifest cache separate
# locks, which was a race waiting to happen; the consolidation
# fix is part of the deploy PR's pre-release cleanup.


def _autoeq_data_dir_path():
    """Bundled-data root. Imported lazily to keep the autoeq
    package off server.py's startup import path."""
    from app.audio.autoeq.index import default_data_dir
    return default_data_dir()





class _AutoEqImportRequest(BaseModel):
    headphone_name: str  # used for both the directory name and the display name
    content: str  # raw text of a `<headphone> ParametricEQ.txt` file
    overwrite: bool = False  # opt-in replacement of an existing same-named import


# Local-only namespace under which user-imported profiles live in the
# cache dir. Mirrors AutoEQ's `<source>/<headphone>/` layout so the
# index walker doesn't need a special case — the only thing it doesn't
# match is anything in the upstream manifest, which is what makes
# imports show up in the picker as a distinct group.
_USER_IMPORTED_SOURCE = "User imported"


class _AutoEqDeleteRequest(BaseModel):
    profile_id: str


@app.post("/api/eq/delete-profile")
def autoeq_delete_profile(req: _AutoEqDeleteRequest) -> dict:
    """Delete a user-imported profile from the cache. Refuses to
    delete bundled profiles (the ones shipped under
    `app/audio/autoeq/data/results/...`) — those live alongside
    the source code and aren't user-removable through the UI; they
    come back on next install anyway.

    If the deleted profile was the active one, clears the active
    selection and stops applying it. Caller's UI should refresh
    the EQ state after this returns.
    """
    _require_local_access()
    from app.audio.autoeq import updater
    from app.audio.autoeq.index import INDEX, default_data_dir

    pid = req.profile_id
    if not pid.startswith(_USER_IMPORTED_SOURCE + "/"):
        raise HTTPException(
            status_code=400,
            detail=(
                "Only user-imported profiles can be deleted. Bundled "
                "profiles ship with the app."
            ),
        )

    parts = pid.split("/", 1)
    if len(parts) != 2 or not parts[1]:
        raise HTTPException(
            status_code=400,
            detail=f"profile_id has unexpected shape: {pid!r}",
        )
    headphone = parts[1]

    profile_dir = updater.cache_dir() / _USER_IMPORTED_SOURCE / headphone
    if not profile_dir.exists():
        raise HTTPException(
            status_code=404,
            detail=f"profile {pid!r} not found on disk",
        )

    # Best-effort recursive remove. If something else (Finder,
    # Spotlight) has a file open we may get an error — surface it
    # rather than leaving a partial-delete state hidden.
    import shutil
    try:
        shutil.rmtree(profile_dir)
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"couldn't remove {profile_dir}: {exc}",
        )

    # If we just deleted the active profile, clear the active
    # selection so the player doesn't keep referencing a stale id.
    cleared_active = False
    if settings.eq_active_profile_id == pid:
        settings.eq_active_profile_id = ""
        save_settings(settings)
        try:
            _native_player().apply_equalizer([])
        except Exception:
            log = logging.getLogger("autoeq.delete")
            log.exception("apply_equalizer([]) after delete failed")
        cleared_active = True

    # Reload the index so the deleted profile drops out of the
    # listing immediately (otherwise it'd stay until a separate
    # action triggered the next reload).
    try:
        INDEX.load_directories([default_data_dir(), updater.cache_dir()])
    except Exception:
        log = logging.getLogger("autoeq.delete")
        log.exception("post-delete index reload failed")

    return {"ok": True, "profile_id": pid, "cleared_active": cleared_active}


@app.post("/api/eq/import-profile")
def autoeq_import_profile(req: _AutoEqImportRequest) -> dict:
    """Import a PEQ.txt file from the user's filesystem (or generated
    on autoeq.app with a non-default target curve) as a custom
    profile. Lives under `User imported/<headphone>/...` in the
    cache dir; AutoEQ's catalog manifest never produces that source
    name so user imports stay distinct.

    Validates by running the same parser the bundled / downloaded
    profiles go through. If the file isn't a valid AutoEQ
    ParametricEQ.txt, we surface the parse error verbatim so the
    user knows which line is wrong rather than seeing a generic
    "couldn't import" toast.
    """
    _require_local_access()
    from app.audio.autoeq import updater
    from app.audio.autoeq.index import INDEX, default_data_dir
    from app.audio.autoeq.profiles import AutoEqParseError, parse_profile_text

    name = req.headphone_name.strip()
    if not name:
        raise HTTPException(
            status_code=400,
            detail="headphone_name is required (e.g. 'Sennheiser HD 600 (custom Harman 2017)')",
        )
    # Reject path-traversal-ish characters so the filename can't
    # break out of the user_imported/ dir.
    if any(c in name for c in ("/", "\\", "..", "\x00")):
        raise HTTPException(
            status_code=400,
            detail="headphone_name can't contain slashes, '..', or null bytes",
        )

    # Sanity cap on PEQ.txt size. Real AutoEQ files are 1-3 KB; we
    # accept up to ~256 KB to leave headroom for hand-edited mega-
    # curves and BOM / CRLF noise. Without a cap a misuse / DoS
    # POST could push hundreds of MB through the parser before
    # rejection.
    _PEQ_MAX_BYTES = 256 * 1024
    if len(req.content.encode("utf-8")) > _PEQ_MAX_BYTES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"PEQ file is larger than {_PEQ_MAX_BYTES // 1024} KB. "
                f"Real AutoEQ profiles are a few kilobytes — this is "
                f"almost certainly the wrong file."
            ),
        )

    try:
        parse_profile_text(req.content)
    except AutoEqParseError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"PEQ file isn't a valid AutoEQ ParametricEQ.txt: {exc}",
        )

    target_dir = updater.cache_dir() / _USER_IMPORTED_SOURCE / name
    target_file = target_dir / f"{name} ParametricEQ.txt"

    if target_file.exists() and not req.overwrite:
        raise HTTPException(
            status_code=409,
            detail=(
                f"A profile named {name!r} already exists. Pass overwrite=true "
                f"to replace it."
            ),
        )

    target_dir.mkdir(parents=True, exist_ok=True)
    # Atomic write so a crash mid-import doesn't leave half a file
    # the parser would later choke on. The .part file gets a uuid
    # suffix so concurrent imports of the same name don't fight
    # over a shared tempfile path. Cleanup-on-failure keeps stale
    # .part files from accumulating in the cache dir.
    import uuid as _uuid
    tmp = target_dir / f".{_uuid.uuid4().hex}.part"
    try:
        tmp.write_text(req.content)
        tmp.replace(target_file)
    except OSError as exc:
        # Best-effort cleanup. If unlink also fails the user has
        # bigger problems (disk full, permissions, etc.) and the
        # error message will reflect the original write failure.
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise HTTPException(
            status_code=500,
            detail=f"couldn't write profile to disk: {exc}",
        )

    # Reload the in-memory index so the new profile is selectable
    # immediately.
    try:
        INDEX.load_directories([default_data_dir(), updater.cache_dir()])
    except Exception:
        log = logging.getLogger("autoeq.import")
        log.exception("post-import index reload failed")

    return {
        "ok": True,
        "profile_id": f"{_USER_IMPORTED_SOURCE}/{name}",
        "headphone": name,
    }


@app.get("/api/eq/response")
def autoeq_response(points: int = 512) -> dict:
    """Frequency-response curves for the Phase 6 graph.

    Returns four parallel arrays at log-spaced frequencies from
    20 Hz to 20 kHz: raw measured, target curve, and post-EQ
    predicted (raw + active cascade). The frontend overlays
    these so the user can see what their EQ is doing — Roon-tier
    visualisation.

    `points` clamps to [64, 2048]; the default 512 is plenty for
    smooth lines without being a payload-size concern.

    Computed against the **player's current sample rate**, not a
    hard-coded one — the cascade response near the high end
    differs slightly between 44.1 kHz and 96 kHz playback. The
    graph reflects the audio path the user is actually hearing.
    """
    _require_local_access()
    points = max(64, min(int(points), 2048))

    from app.audio.autoeq.apply import TiltConfig
    from app.audio.autoeq.index import INDEX, default_data_dir
    from app.audio.autoeq.response import compute_response

    profile = (
        INDEX.get(settings.eq_active_profile_id)
        if settings.eq_active_profile_id
        else None
    )
    tilt = TiltConfig(
        preamp_offset_db=settings.eq_tilt_preamp_offset_db,
        bass_db=settings.eq_tilt_bass_db,
        treble_db=settings.eq_tilt_treble_db,
    )
    # Player's current rate, falling back to 48 kHz when nothing's
    # loaded yet — cascade coefficients are mildly rate-dependent
    # but the difference is sub-perceptual at the graph's resolution.
    sample_rate = 48_000
    try:
        player = _native_player()
        rate = getattr(player, "_stream_sample_rate", None)
        if isinstance(rate, int) and rate > 0:
            sample_rate = rate
    except Exception:
        pass

    response = compute_response(
        profile=profile,
        tilt=tilt,
        sample_rate=sample_rate,
        data_root=default_data_dir(),
        points=points,
    )
    return {
        "frequencies_hz": response.frequencies_hz,
        "raw_db": response.raw_db,
        "target_db": response.target_db,
        "post_eq_db": response.post_eq_db,
        "sample_rate_hz": sample_rate,
        "has_measurement": response.raw_db is not None,
    }


class _AutoEqTiltRequest(BaseModel):
    preamp_offset_db: Optional[float] = None
    bass_db: Optional[float] = None
    treble_db: Optional[float] = None


_TILT_RANGE_DB = 12.0  # ±12 dB matches the slider in the UI.


@app.post("/api/eq/tilt")
def autoeq_set_tilt(req: _AutoEqTiltRequest) -> dict:
    """Update one or more tilt parameters. Each is optional —
    omitting a field leaves its current setting unchanged, so
    the slider's onChange handler can ship a single field at a
    time without round-tripping the others.

    Values are clamped to ±12 dB. Tilt only audibly affects
    playback when in profile mode with a profile loaded; in
    manual / off mode the values still persist (so they're
    there when the user switches back to profile mode) but the
    audio path doesn't run them."""
    _require_local_access()

    def _clamp(v: float) -> float:
        # Pydantic's `Optional[float]` accepts NaN and Infinity by
        # default — which would propagate into the biquad math as
        # NaN audio samples or DC scale-by-infinity. Reject them
        # before clamping rather than silently mapping inf to ±12.
        import math
        if not math.isfinite(v):
            raise HTTPException(
                status_code=400,
                detail=f"tilt value {v!r} must be a finite number",
            )
        return max(-_TILT_RANGE_DB, min(_TILT_RANGE_DB, float(v)))

    if req.preamp_offset_db is not None:
        settings.eq_tilt_preamp_offset_db = _clamp(req.preamp_offset_db)
    if req.bass_db is not None:
        settings.eq_tilt_bass_db = _clamp(req.bass_db)
    if req.treble_db is not None:
        settings.eq_tilt_treble_db = _clamp(req.treble_db)
    save_settings(settings)

    # Rebuild the active cascade so the tilt change is audible
    # immediately. No-op when not in profile mode (player does
    # the gate internally).
    try:
        from app.audio.autoeq.apply import TiltConfig

        tilt = TiltConfig(
            preamp_offset_db=settings.eq_tilt_preamp_offset_db,
            bass_db=settings.eq_tilt_bass_db,
            treble_db=settings.eq_tilt_treble_db,
        )
        _native_player().apply_equalizer_tilt(tilt)
    except Exception:
        log = logging.getLogger("autoeq.tilt")
        log.exception("apply_equalizer_tilt failed")

    return {
        "ok": True,
        "tilt": {
            "preamp_offset_db": settings.eq_tilt_preamp_offset_db,
            "bass_db": settings.eq_tilt_bass_db,
            "treble_db": settings.eq_tilt_treble_db,
        },
    }


class _AutoEqBypassRequest(BaseModel):
    bypass: bool


@app.post("/api/eq/bypass")
def autoeq_set_bypass(req: _AutoEqBypassRequest) -> dict:
    """A/B bypass toggle. Disables the EQ stage without touching
    the active configuration — toggling back is instant. The
    state persists across restarts (so a user listening through
    a baseline can leave it bypassed and have that survive a
    relaunch)."""
    _require_local_access()
    settings.eq_bypass = bool(req.bypass)
    save_settings(settings)
    try:
        _native_player().set_equalizer_bypass(settings.eq_bypass)
    except Exception:
        log = logging.getLogger("autoeq.bypass")
        log.exception("set_equalizer_bypass failed")
    return {"ok": True, "bypass": settings.eq_bypass}


class _AutoEqLoadProfileRequest(BaseModel):
    profile_id: str


@app.post("/api/eq/load-profile")
def autoeq_load_profile(req: _AutoEqLoadProfileRequest) -> dict:
    """Switch to profile mode and apply the named profile. The
    profile compiles to an SOS at the player's current sample
    rate; on stream reopen the same profile is recompiled at
    the new rate so the curve survives cross-rate transitions.
    Persists `eq_mode = "profile"` and `eq_active_profile_id` so
    the choice survives restart."""
    _require_local_access()
    from app.audio.autoeq.index import INDEX

    profile = INDEX.get(req.profile_id)
    if profile is None:
        raise HTTPException(
            status_code=404,
            detail=f"profile not found: {req.profile_id}",
        )

    settings.eq_mode = "profile"
    settings.eq_active_profile_id = req.profile_id
    settings.eq_enabled = True
    save_settings(settings)

    player = _native_player()
    try:
        player.apply_equalizer_profile(profile)
    except Exception as exc:
        # Don't roll back the persisted settings — the profile is
        # valid (we just parsed it from the index), so a transient
        # apply failure is the player's problem, not the user's.
        # Surface as a 500 so the UI knows the visual state hasn't
        # changed even though settings did.
        raise HTTPException(
            status_code=500, detail=f"failed to apply profile: {exc}"
        )

    return {
        "ok": True,
        "mode": settings.eq_mode,
        "active_profile_id": settings.eq_active_profile_id,
        "active_profile": _profile_detail_dict(profile),
    }


class _AutoEqDeviceMappingRequest(BaseModel):
    fingerprint: str
    profile_id: Optional[str] = None  # None = "no EQ for this device"


class _AutoEqForgetDeviceRequest(BaseModel):
    fingerprint: str


@app.get("/api/eq/devices")
def autoeq_devices() -> dict:
    """Seen output devices + their currently-mapped profiles.
    Powers the per-device profile picker in Settings → Playback.

    Includes a `current_fingerprint` field so the picker can
    highlight / pin the active device. The fingerprint is
    derived the same way the resolver does it — by looking up
    the active device's name in the live device list."""
    _require_local_access()
    from app.audio.autoeq.seen_devices import STORE as _SEEN_STORE

    seen = _SEEN_STORE.list()
    # Decorate each seen device with its current mapping (if any)
    # so the picker can render checkboxes / dropdowns inline.
    for entry in seen:
        fp = entry.get("fingerprint", "")
        if fp in settings.eq_device_mappings:
            entry["mapped_profile_id"] = settings.eq_device_mappings[fp]
        else:
            entry["mapped_profile_id"] = None
            entry["unmapped"] = True

    # Active fingerprint — what's currently driving playback.
    current_fingerprint = ""
    try:
        device_list = _native_player().list_output_devices()
        for entry in device_list:
            if entry.get("id") == settings.audio_output_device:
                current_fingerprint = entry.get("name") or ""
                break
    except Exception:
        pass

    return {
        "devices": seen,
        "current_fingerprint": current_fingerprint,
        "fallback_when_unmapped": settings.eq_fallback_when_unmapped,
    }


@app.post("/api/eq/device-mappings")
def autoeq_set_device_mapping(req: _AutoEqDeviceMappingRequest) -> dict:
    """Set (or clear) the AutoEQ profile mapped to a specific
    output device. `profile_id=null` explicitly mutes the EQ for
    this device. To remove the mapping entirely (so the device
    falls back to `eq_fallback_when_unmapped`), use the
    `/api/eq/device-mappings/clear` endpoint."""
    _require_local_access()
    from app.audio.autoeq.index import INDEX

    # Empty fingerprint would silently become a fallback-for-
    # unknown-device entry: `autoeq_devices` reports
    # `current_fingerprint=""` for any device the live OS list
    # didn't expose, and a "" key would then masquerade as the
    # mapping for those phantom devices. Reject before write.
    if not req.fingerprint.strip():
        raise HTTPException(
            status_code=400,
            detail="fingerprint must be non-empty",
        )
    if req.profile_id is not None and INDEX.get(req.profile_id) is None:
        raise HTTPException(
            status_code=404, detail=f"profile not found: {req.profile_id}"
        )

    settings.eq_device_mappings[req.fingerprint] = req.profile_id

    # If this is the currently-active device and we're in profile
    # mode, apply the new mapping immediately so the user hears
    # the result without having to switch away and back.
    try:
        player = _native_player()
        device_list = player.list_output_devices()
        active_fp = ""
        for entry in device_list:
            if entry.get("id") == settings.audio_output_device:
                active_fp = entry.get("name") or ""
                break
        if active_fp == req.fingerprint and settings.eq_mode == "profile":
            if req.profile_id is None:
                player.apply_equalizer([])
                settings.eq_active_profile_id = ""
            else:
                profile = INDEX.get(req.profile_id)
                if profile is not None:
                    player.apply_equalizer_profile(profile)
                    settings.eq_active_profile_id = req.profile_id
    except Exception:
        log = logging.getLogger("autoeq.resolver")
        log.exception("autoeq apply-on-set failed")

    save_settings(settings)
    return {
        "ok": True,
        "fingerprint": req.fingerprint,
        "profile_id": req.profile_id,
    }


@app.post("/api/eq/forget-device")
def autoeq_forget_device(req: _AutoEqForgetDeviceRequest) -> dict:
    """Remove a device from the seen-list and drop any mapping
    it had. Doesn't affect the active device or the active
    profile — just cleans up clutter in the picker."""
    _require_local_access()
    from app.audio.autoeq.seen_devices import STORE as _SEEN_STORE

    removed = _SEEN_STORE.forget(req.fingerprint)
    settings.eq_device_mappings.pop(req.fingerprint, None)
    save_settings(settings)
    return {"ok": True, "removed": removed}


class _AutoEqModeRequest(BaseModel):
    mode: str  # "off" | "manual" | "profile"


@app.post("/api/eq/mode")
def autoeq_set_mode(req: _AutoEqModeRequest) -> dict:
    """Switch the EQ mode. Doesn't destroy the other mode's
    state — switching profile → manual → profile lands the user
    back at the same profile they had before."""
    _require_local_access()
    valid = {"off", "manual", "profile"}
    if req.mode not in valid:
        raise HTTPException(
            status_code=400,
            detail=f"mode must be one of {sorted(valid)}",
        )

    # Apply to the player FIRST, then write settings only if the
    # apply succeeded. Old order set settings.eq_mode then called
    # apply_equalizer, which would leave settings half-written if
    # the player threw — disk would have the old mode but in-
    # memory settings would have the new one, and the next request
    # would see inconsistent state.
    player = _native_player()
    new_enabled: bool
    try:
        if req.mode == "off":
            new_enabled = False
            player.apply_equalizer([])
        elif req.mode == "manual":
            new_enabled = True
            if settings.eq_parametric_bands:
                player.apply_equalizer(
                    settings.eq_parametric_bands, preamp=settings.eq_preamp
                )
            else:
                player.apply_equalizer([])
        elif req.mode == "profile":
            from app.audio.autoeq.index import INDEX

            new_enabled = True
            if settings.eq_active_profile_id:
                p = INDEX.get(settings.eq_active_profile_id)
                if p is not None:
                    player.apply_equalizer_profile(p)
                else:
                    # Profile previously selected was removed/renamed.
                    # Bypass rather than crash; user picks a new one.
                    player.apply_equalizer([])
            else:
                player.apply_equalizer([])
        else:
            # Belt-and-suspenders; we already validated `req.mode`
            # against the {off, manual, profile} set at the top.
            raise HTTPException(
                status_code=400, detail=f"unhandled mode: {req.mode!r}"
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"player.apply_equalizer failed for mode {req.mode!r}: {exc}",
        )

    settings.eq_mode = req.mode
    settings.eq_enabled = new_enabled
    save_settings(settings)
    return {
        "ok": True,
        "mode": settings.eq_mode,
        "enabled": settings.eq_enabled,
    }


@app.get("/api/player/output-devices")
def player_output_devices() -> dict:
    _require_local_access()
    devices = _native_player().list_output_devices()
    return {
        "devices": devices,
        "current": settings.audio_output_device,
    }


@app.post("/api/player/output-device")
def player_set_output_device(req: _PlayerOutputDeviceRequest) -> dict:
    _require_local_access()
    player = _native_player()
    player.set_output_device(req.device_id)
    settings.audio_output_device = req.device_id

    # Track this device in the seen-list so the user can map a
    # profile to it later, and run the AutoEQ resolver to apply
    # the matching profile (or fallback) if the user is in
    # profile mode. No-op when in manual / off mode.
    _autoeq_on_device_change(req.device_id)

    save_settings(settings)
    return {"ok": True, "device_id": settings.audio_output_device}


def _autoeq_on_device_change(device_id: str) -> None:
    """Bridge between an output-device change and the AutoEQ
    per-device resolver. Resolves the device's fingerprint from
    the active device list, upserts it into the seen-devices
    store, then applies the resolver's decision to the player and
    persists `eq_active_profile_id` if the resolver picked or
    cleared a profile.

    Failures here are logged + swallowed — a bug in the resolver
    must not prevent the audio device switch from completing.
    """
    if settings.eq_mode != "profile":
        return

    try:
        from app.audio.autoeq.index import INDEX
        from app.audio.autoeq.resolver import resolve_for_device
        from app.audio.autoeq.seen_devices import STORE as _SEEN_STORE

        # Look up the human-readable device name (the fingerprint)
        # from the active device list. The empty id == "system
        # default" — we still upsert it so users with one device
        # can map it.
        player = _native_player()
        device_list = player.list_output_devices()
        fingerprint = ""
        for entry in device_list:
            if entry.get("id") == device_id:
                fingerprint = entry.get("name") or ""
                break
        if not fingerprint:
            return

        _SEEN_STORE.upsert(fingerprint)

        decision = resolve_for_device(
            fingerprint,
            device_mappings=dict(settings.eq_device_mappings),
            fallback=settings.eq_fallback_when_unmapped,
            current_active_profile_id=settings.eq_active_profile_id,
            index=INDEX,
        )

        settings.eq_active_profile_id = decision.active_profile_id
        if decision.profile is not None:
            player.apply_equalizer_profile(decision.profile)
        else:
            player.apply_equalizer([])
    except Exception:
        log = logging.getLogger("autoeq.resolver")
        log.exception("autoeq device-change resolver failed")


@app.get("/api/diagnostics/concurrency")
def concurrency_diagnostics() -> dict:
    """What this process has actually done to the request threadpool.

    227 of this file's 230 endpoints are sync `def`, so each one holds
    an anyio worker thread for its whole duration, blocking Tidal I/O
    included. The pool defaults to 40. Past that, requests queue.

    Read this after a session where the UI felt slow. The number that
    answers the question is `started_while_saturated`: zero means real
    usage never fills the pool and threadpool contention is not the
    explanation for the lag reports, whatever else is. Non-zero means
    it does, and `peak_paths` names what was in flight when it did.

    `threads_borrowed` is anyio's own count of checked-out workers,
    sampled as THIS request entered the middleware rather than read
    now — the limiter is event-loop state and this handler runs on a
    worker thread. `in_flight` counts accepted requests including any
    waiting for a thread, so in_flight above threads_borrowed is the
    queue.

    Counters are process-lifetime and reset on restart.
    """
    _require_local_access()
    with _conc_lock:
        in_flight = len(_conc_active)
        stats = dict(_conc_stats)
        oldest = min(
            (started for _, started in _conc_active.values()), default=None
        )
    pool = stats["thread_pool_size"]
    return {
        "thread_pool_size": pool,
        "in_flight": in_flight,
        "threads_borrowed": stats["threads_borrowed"],
        "longest_in_flight_seconds": (
            round(time.monotonic() - oldest, 3) if oldest is not None else 0.0
        ),
        "requests_total": stats["requests"],
        "peak_in_flight": stats["peak_in_flight"],
        "peak_at": stats["peak_at"],
        "peak_paths": stats["peak_paths"],
        "started_while_saturated": stats["started_while_saturated"],
        "peak_threads_borrowed": stats["peak_threads_borrowed"],
        "saturated": bool(pool and in_flight > pool),
    }


@app.get("/api/realtime/status")
def realtime_status() -> dict:
    """Diagnostic snapshot of the Tidal realtime listener.

    Surfaces phase / last_error / reconnect_count / events_received
    so a user reporting "cross-device pause didn't work" can paste
    the response into a bug report and we can see whether the
    listener was even connected. Loopback-only because there's no
    reason for an external caller to read this and the listener's
    internals leak protocol details we don't want to advertise.
    """
    _require_local_access()
    listener = tidal_realtime.get_listener()
    if listener is None:
        return {
            "phase": "idle",
            "last_error": None,
            "reconnect_count": 0,
            "events_received": 0,
            "protocol_known": False,
        }
    s = listener.status()
    return {
        "phase": s.phase,
        "last_error": s.last_error,
        "reconnect_count": s.reconnect_count,
        "events_received": s.events_received,
        "protocol_known": listener.is_protocol_known,
    }



@app.get("/api/cast/devices")
def cast_devices() -> dict:
    """Snapshot of Chromecast devices currently visible on the LAN.

    Discovery runs continuously in the background (started by the
    lifespan hook above), so this endpoint just reads the current
    cache and translates it for the frontend. It does not block on
    a fresh mDNS scan — devices come and go from the cache as
    pychromecast's CastBrowser callbacks fire.
    """
    _require_local_access()
    from app.audio.cast import cast_manager  # noqa: WPS433 — lazy

    devices = cast_manager.list_devices()
    return {
        "status": cast_manager.status(),
        "devices": [
            {
                "id": d.id,
                "friendly_name": d.friendly_name,
                "model_name": d.model_name,
                "manufacturer": d.manufacturer,
                "cast_type": d.cast_type,
            }
            for d in devices
        ],
    }


class _CastConnectRequest(BaseModel):
    device_id: str


@app.post("/api/cast/connect")
def cast_connect(req: _CastConnectRequest) -> dict:
    """Open a Cast session against the given device. Tears down any
    existing session first. Blocks for the duration of the Cast
    handshake — typically under a second on the LAN, capped at 10s
    by the manager. Returns the connected device summary on
    success; 404 if the device id isn't currently in discovery,
    502 for handshake failure.
    """
    _require_local_access()
    from app.audio.cast import cast_manager  # noqa: WPS433

    try:
        device = cast_manager.connect(req.device_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "ok": True,
        "device": {
            "id": device.id,
            "friendly_name": device.friendly_name,
            "model_name": device.model_name,
            "cast_type": device.cast_type,
        },
    }


@app.post("/api/cast/disconnect")
def cast_disconnect() -> dict:
    """Tear down the active Cast session, returning audio to the
    local output. No-op if nothing is connected; idempotent."""
    _require_local_access()
    from app.audio.cast import cast_manager  # noqa: WPS433

    cast_manager.disconnect()
    return {"ok": True}


# ---------------------------------------------------------------------
# DLNA / UPnP MediaRenderer
#
# Discovery is on-demand. The picker triggers `/api/dlna/refresh`
# when its dropdown opens. SSDP is more network-noisy than mDNS so
# we don't run a continuous browser like Cast does. The cached
# device list survives between refresh calls so the picker has
# something to render before the next scan finishes.
# ---------------------------------------------------------------------


@app.get("/api/dlna/devices")
def dlna_devices() -> dict:
    """Snapshot of DLNA renderers currently visible on the LAN.

    Reads the manager's last-known cache without triggering a fresh
    SSDP scan. The frontend can call /api/dlna/refresh first if it
    wants up-to-the-second results (slower, blocks for the SSDP
    timeout). Returns an empty list when async-upnp-client isn't
    installed. The picker hides the section in that case rather
    than showing an error.
    """
    _require_local_access()
    from app.audio.upnp import upnp_manager  # noqa: WPS433

    devices = upnp_manager.list_devices()
    return {
        "status": upnp_manager.status(),
        "devices": [
            {
                "id": d.id,
                "name": d.name,
                "manufacturer": d.manufacturer,
                "model": d.model,
                "has_avtransport": d.has_avtransport,
            }
            for d in devices
        ],
    }


class _DlnaRefreshRequest(BaseModel):
    # We don't use Pydantic `ge` / `le` constraints because
    # FastAPI's default validation error handler tries to serialize
    # the offending input back into the 422 body, and `json.dumps(NaN)`
    # raises ValueError. Result: the user gets a 500 with a stack
    # trace instead of a clean rejection. Validate in the handler
    # instead. Pydantic still rejects "abc" and other non-floats
    # for free, we just do the range / NaN / inf check ourselves.
    timeout_s: float = 5.0


@app.post("/api/dlna/refresh")
def dlna_refresh(req: Optional[_DlnaRefreshRequest] = None) -> dict:
    """Trigger a fresh SSDP scan and return the new device list.

    Blocks the caller for at most `timeout_s` (default 5s, capped
    at 15s). The frontend should call this when the picker opens
    so the dropdown has up-to-date devices, then poll
    /api/dlna/devices if it wants to re-render without re-scanning.
    """
    _require_local_access()
    import math
    from app.audio.upnp import upnp_manager  # noqa: WPS433

    raw_timeout = req.timeout_s if req is not None else 5.0
    if math.isnan(raw_timeout) or math.isinf(raw_timeout):
        raise HTTPException(
            status_code=400,
            detail="timeout_s must be a finite number, not NaN or Infinity",
        )
    timeout = max(1.0, min(15.0, float(raw_timeout)))
    devices = upnp_manager.refresh(timeout)
    return {
        "status": upnp_manager.status(),
        "devices": [
            {
                "id": d.id,
                "name": d.name,
                "manufacturer": d.manufacturer,
                "model": d.model,
                "has_avtransport": d.has_avtransport,
            }
            for d in devices
        ],
    }


class _DlnaConnectRequest(BaseModel):
    device_id: str
    # Opt into gapless album playback: bounded per-track serving with
    # SetNextAVTransportURI pre-staging so the renderer advances at the
    # natural track boundary instead of a gapped re-set.
    gapless: bool = False


@app.post("/api/dlna/connect")
def dlna_connect(req: _DlnaConnectRequest) -> dict:
    """Open a DLNA session against the given device. Tears down
    any existing session first. Blocks for the SOAP handshake
    (typically a few hundred ms on the LAN). 404 if the id isn't
    in discovery, 502 if the handshake fails (descriptor fetch,
    SetAVTransportURI rejection, HTTP server bind failure)."""
    _require_local_access()
    from app.audio.upnp import upnp_manager  # noqa: WPS433

    try:
        device = upnp_manager.connect(req.device_id, gapless=req.gapless)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    # The connect handshake issues SetAVTransportURI + Play, so the
    # renderer is now the active output and playing. Mirror that on the
    # local player when a track is loaded: in bounded-DLNA mode the muted
    # local stream may be closed at EOF, and without a 'playing' state the
    # player emits no periodic position snapshots — leaving the UI clock
    # frozen while the renderer plays.
    try:
        player = _native_player()
        if player.snapshot().track_id is not None:
            player.play()
    except Exception:
        pass
    return {
        "ok": True,
        "device": {
            "id": device.id,
            "name": device.name,
            "manufacturer": device.manufacturer,
            "model": device.model,
        },
    }


@app.post("/api/dlna/disconnect")
def dlna_disconnect() -> dict:
    """Tear down the active DLNA session, returning audio to the
    local output. Sends AVTransport.Stop to the device so it
    drops its pull. Idempotent: safe to call with no session."""
    _require_local_access()
    from app.audio.upnp import upnp_manager  # noqa: WPS433

    upnp_manager.disconnect()
    return {"ok": True}


@app.get("/api/tidal-connect/devices")
def tidal_connect_devices() -> dict:
    """Snapshot of Tidal Connect-capable devices on the LAN.

    SSDP-scans for OpenHome MediaRenderer devices each call. We
    don't keep a continuous browser running like Cast does because
    SSDP is more network-noisy than mDNS, and Tidal Connect
    devices are a smaller set the user typically already knows
    about — on-demand refresh is enough.
    """
    _require_local_access()
    from app.audio.tidal_connect import get_manager  # noqa: WPS433

    mgr = get_manager()
    if not mgr.is_available():
        return {
            "status": {"available": False, "device_count": 0},
            "devices": [],
        }
    devices = mgr.refresh(timeout=5.0)
    return {
        "status": mgr.status(),
        "devices": [
            {
                "id": d.id,
                "friendly_name": d.friendly_name,
                "manufacturer": d.manufacturer,
                "model": d.model,
                "is_openhome": d.is_openhome,
                "has_credentials_service": d.has_credentials_service,
            }
            for d in devices
        ],
    }


class _TidalConnectConnectRequest(BaseModel):
    device_id: str


@app.post("/api/tidal-connect/connect")
def tidal_connect_connect(req: _TidalConnectConnectRequest) -> dict:
    """Open a Tidal Connect session against the given device.

    Fetches the OpenHome description, builds the service controllers,
    and clears the device's queue so we start from a known state.
    Audio handoff (loading a Tidal track on the device) is a
    separate `load_track` flow — connect just opens the control
    channel.

    Status codes:
      200  session opened
      404  device id isn't in the discovery cache
      502  descriptor fetch failed, or the device doesn't expose
           the OpenHome services we need
    """
    _require_local_access()
    from app.audio.tidal_connect import get_manager  # noqa: WPS433

    mgr = get_manager()
    try:
        device = mgr.connect(req.device_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "ok": True,
        "device": {
            "id": device.id,
            "friendly_name": device.friendly_name,
            "manufacturer": device.manufacturer,
            "model": device.model,
        },
    }


@app.post("/api/tidal-connect/disconnect")
def tidal_connect_disconnect() -> dict:
    """Tear down the active Tidal Connect session. Idempotent."""
    _require_local_access()
    from app.audio.tidal_connect import get_manager  # noqa: WPS433

    get_manager().disconnect()
    return {"ok": True}


# --- Real Tidal Connect ----------------------------------------------------
# Parallel to the OpenHome /api/tidal-connect/* surface above. These talk
# the actual Tidal Connect WSS protocol via app/audio/tidal_connect_real.py
# (which uses the captured `sessionCredential = user_id` finding). Once the
# real path is verified against hardware, the migration plan calls for the
# picker to merge both device lists with real-TC winning conflicts; until
# then they're separate endpoints so the OpenHome path keeps working
# untouched. See private/features/tidal-connect-real-spec.md.


@app.get("/api/tidal-connect-real/devices")
def tidal_connect_real_devices() -> dict:
    """Snapshot of devices visible on `_tidalconnect._tcp.local`.

    Discovery runs continuously in the background via mDNS (started in
    the lifespan), so this returns the cached set immediately. No active
    refresh. The mDNS browser is already pushing updates."""
    _require_local_access()
    from app.audio.tidal_connect_real import get_manager  # noqa: WPS433

    mgr = get_manager()
    if mgr is None:
        return {"devices": [], "active_device_id": None}
    conn = mgr.get_connection()
    active_id = conn.device.id if conn is not None else None
    return {
        "devices": [
            {
                "id": d.id,
                "name": d.name,
                "address": d.address,
                "port": d.port,
            }
            for d in mgr.list_devices()
        ],
        "active_device_id": active_id,
    }


class _TidalConnectRealConnectRequest(BaseModel):
    device_id: str


@app.post("/api/tidal-connect-real/connect")
def tidal_connect_real_connect(req: _TidalConnectRealConnectRequest) -> dict:
    """Open a session to a real Tidal Connect device.

    Status codes:
      200  session opened
      404  device id isn't in the discovery cache
      503  manager not running (lifespan didn't start it)
      502  WSS handshake failed or the device rejected `startSession`
    """
    _require_local_access()
    from app.audio.tidal_connect_real import get_manager  # noqa: WPS433

    mgr = get_manager()
    if mgr is None:
        raise HTTPException(status_code=503, detail="manager not running")
    try:
        mgr.connect(req.device_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (RuntimeError, OSError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    conn = mgr.get_connection()
    if conn is None:
        raise HTTPException(
            status_code=502, detail="connect returned but no active connection"
        )
    return {
        "ok": True,
        "device": {
            "id": conn.device.id,
            "name": conn.device.name,
            "address": conn.device.address,
            "port": conn.device.port,
        },
    }


@app.post("/api/tidal-connect-real/disconnect")
def tidal_connect_real_disconnect() -> dict:
    """Tear down the active real-TC session. Idempotent."""
    _require_local_access()
    from app.audio.tidal_connect_real import get_manager  # noqa: WPS433

    mgr = get_manager()
    if mgr is not None:
        mgr.disconnect()
    return {"ok": True}


# Hotkey bus + routes moved to `app/routers/hotkey.py`. The
# lifespan call below binds the bus to the running event loop on
# startup so the pynput listener thread can fan events out.


def _snapshot_needs_client_action(state: Optional[str]) -> bool:
    """Player states the client must *respond* to, not merely display.

    `ended` -> the client advances the queue to the next track;
    `error` -> the client skips the dead track (when continue-playing
    is on). The player parks in these states and emits the transition
    exactly once. Auto-advance therefore hinges on the client catching
    that single edge — and if it's missed (a frame coalesced away under
    backpressure, a dropped SSE message, a reconnect gap) the player
    strands at end-of-track with no recovery, which is the "song ended
    and didn't advance" hang.

    So these states are re-advertised on every poll instead of deduped.
    The client's monotonic `seq` guard makes the repeat a no-op for a
    client that already acted, while a client that missed the edge
    finally sees it and advances.
    """
    return state in ("ended", "error")


def _should_forward_snapshot(
    seq,
    last_seq,
    state: Optional[str],
    position_ms: Optional[int] = None,
    last_position: Optional[int] = None,
    output_id: Optional[str] = None,
    last_output_id: Optional[str] = None,
) -> bool:
    """Whether a polled snapshot should be sent, given what we already
    put on the wire.

    A new seq always goes out. A repeat seq is normally deduped to keep
    idle keepalive ticks off the wire — except when the *position*
    moved, or the state is one the client must respond to
    (`ended`/`error`). Position matters because seq is bumped from the
    audio callback, which does not run in DLNA renderer-clock mode once
    the muted local stream has ended: seq freezes while the renderer's
    position keeps advancing, and a seq-only dedup would starve the
    frontend clock. The client's own monotonic seq guard makes repeat
    frames a no-op where they are not needed.
    """
    if output_id != last_output_id or seq != last_seq:
        return True
    if position_ms is not None and position_ms != last_position:
        return True
    return _snapshot_needs_client_action(state)


def _put_latest(queue: "asyncio.Queue", payload) -> None:
    """Enqueue `payload`, dropping the OLDEST buffered snapshot when the
    queue is full.

    Snapshots are a last-writer-wins stream: losing an intermediate
    position tick under backpressure is harmless, but the *newest*
    snapshot must never be dropped — it is sometimes the one `ended`
    edge that drives auto-advance. The previous code did the opposite:
    `put_nowait` raised `QueueFull` on the newest and the surrounding
    `except: pass` swallowed it, so a busy event loop at a track
    boundary could silently strand playback.
    """
    while True:
        try:
            queue.put_nowait(payload)
            return
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                return


async def _player_events() -> AsyncIterator[str]:
    """Player snapshots for one subscriber, as JSON strings, for the
    `player` events on GET /api/events.

    State-change notifications are pushed immediately via the
    player's subscribe() listener; between those we poll at 4Hz so
    the frontend gets smooth position updates during playback, and
    at 1Hz when paused/idle.
    """
    player = _native_player()
    queue: asyncio.Queue = asyncio.Queue(maxsize=32)
    loop = asyncio.get_running_loop()

    def _on_snapshot(snap) -> None:
        try:
            loop.call_soon_threadsafe(_put_latest, queue, snap)
        except RuntimeError:
            # Event loop already closed: the SSE connection is tearing
            # down and unsubscribe() is about to detach us. Nothing to
            # deliver. (Narrow catch — we do NOT want to swallow a
            # QueueFull here; _put_latest handles backpressure itself.)
            pass

    unsubscribe = player.subscribe(_on_snapshot)
    try:
        # Send the current state immediately so the client has a
        # snapshot without waiting for the first change event.
        payload = _current_player_snapshot()
        yield json.dumps(payload)
        last_seq = -1
        last_position: Optional[int] = None
        last_output_id: Optional[str] = None
        while True:
            active = payload["state"] == "playing"
            timeout = 0.25 if active else 1.0
            try:
                snap = await asyncio.wait_for(queue.get(), timeout=timeout)
                if snap is None:
                    return
            except asyncio.TimeoutError:
                snap = None
            payload = _current_player_snapshot(snap)
            seq = payload.get("seq", 0)
            position_ms = payload.get("position_ms")
            if not _should_forward_snapshot(
                seq,
                last_seq,
                payload.get("state"),
                position_ms,
                last_position,
                payload.get("output_id"),
                last_output_id,
            ):
                # Dedupe keepalive ticks while nothing actionable is
                # pending. States the client must respond to
                # (`ended`/`error`) keep flowing so a client that
                # missed the transition can still act.
                continue
            last_seq = seq
            last_position = position_ms
            last_output_id = payload.get("output_id")
            yield json.dumps(payload)
    finally:
        unsubscribe()


async def _download_events() -> AsyncIterator[str]:
    """Download queue events for one subscriber, as JSON strings, for
    the `download` events on GET /api/events. The first is a `reset`
    snapshot of the whole queue (see DownloadBroker.subscribe).

    Ends when the broker gives up on this subscriber: it marks the
    queue `__desync__` when it couldn't fit a state-changing event.
    The stream then closes, the browser reconnects, and the new
    subscription starts over from a fresh reset snapshot."""
    q = await broker.subscribe()
    try:
        while True:
            payload = await q.get()
            if isinstance(payload, dict) and payload.get("type") == "__desync__":
                return
            yield json.dumps(payload)
    finally:
        broker.unsubscribe(q)


# How long the event stream may sit silent before it sends an SSE
# comment, so idle connections aren't dropped as dead.
_EVENT_STREAM_KEEPALIVE_S = 15.0


@app.get("/api/events")
async def events(request: Request):
    """Everything the UI listens to, on one SSE connection: player
    snapshots, download queue events and global hotkey actions, as the
    named events `player`, `download` and `hotkey`.

    This used to be three EventSources (/api/player/events,
    /api/downloads/stream, /api/hotkey/events), each holding one of the
    six HTTP/1.1 connections Chromium allows per host for as long as
    the app was open. The frontend's own request cap (4) assumes six
    are available, so with three permanently taken, any three API calls
    in flight left nothing for cover images or route chunks: on an
    artist page the covers queued 3.7-3.9 s in the browser behind
    enrichment requests while the server answered each in under 250 ms.

    Each source keeps its own semantics; they're merged here. When any
    source ends (the downloads broker desyncs a slow subscriber), the
    stream closes and the browser reconnects, and every source starts
    over from a full snapshot.
    """
    _require_local_access()
    sources = {
        "player": _player_events(),
        "download": _download_events(),
        "hotkey": hotkey_events(),
    }
    # Bounded so a client that stops reading pushes back into each
    # source's own overflow policy (the player keeps the newest
    # snapshot, the broker desyncs) instead of growing without limit.
    merged: asyncio.Queue[tuple[str, Optional[str]]] = asyncio.Queue(maxsize=64)

    async def _pump(name: str, source: AsyncIterator[str]) -> None:
        try:
            async for data in source:
                await merged.put((name, data))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A failed source would otherwise go quiet while the stream
            # stays up. End the stream instead, so the client reconnects
            # and every source resubscribes.
            print(f"[events] {name} source failed: {exc!r}", flush=True)
        await merged.put((name, None))

    tasks = [asyncio.create_task(_pump(n, s)) for n, s in sources.items()]

    async def _gen():
        try:

            # Reconnect promptly if a source or the server closes the stream.
            yield "retry: 1000\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    name, data = await asyncio.wait_for(
                        merged.get(), timeout=_EVENT_STREAM_KEEPALIVE_S
                    )
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"

                    continue
                if data is None:
                    break
                yield f"event: {name}\ndata: {data}\n\n"
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # A pump cancelled while waiting on `merged` leaves its
            # source suspended at a yield; close it so the source's own
            # finally runs and it unsubscribes now rather than at GC.
            for s in sources.values():
                await s.aclose()

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


# Tidal's own ceiling on a search: `limit` is per type and the API
# stops serving past 300 of anything, so this is as much as the
# endpoint can ever return and there is nothing past it to paginate
# to. Measured on a warm session, asking for the ceiling instead of a
# handful costs about 120ms on a ~300ms request.
MAX_SEARCH_RESULTS = 300


@app.get("/api/search")
def search(q: str, limit: int = 25) -> dict:
    _require_auth()
    if not q.strip():
        return {"top_hit": None, "tracks": [], "albums": [], "artists": [], "playlists": []}
    display = max(1, min(limit, MAX_SEARCH_RESULTS))
    # Ask Tidal for a wider pool than we'll show. Its ranking is
    # popularity-skewed, so a good exact match for a short query can
    # sit past position 25; rescoring can't surface what was never
    # fetched. One call, just a bigger page — no extra round-trips.
    pool = min(MAX_SEARCH_RESULTS, max(display, 50))
    try:
        results = tidal.search(q, limit=pool)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Search failed: {exc}")
    pref = (settings.explicit_content_preference or "explicit").lower()
    taste = _search_taste()
    raw_tracks = list(results.get("tracks", []))
    raw_albums = list(results.get("albums", []))
    artists = _rerank_artists(q, list(results.get("artists", [])), taste)
    tidal_top = results.get("top_hit")
    # When the query points at a specific artist, splice that artist's
    # top tracks into the results. Tidal's raw `tracks` array ranks by
    # title-match relevance, so a query like "oliv" returns random
    # songs whose names contain "oliv" rather than Olivia Rodrigo's
    # catalog. Has to run before explicit-dedupe so the spliced-in
    # tracks participate in the explicit/clean collapse.
    tracks = _rerank_tracks(q, tidal_top, artists, raw_tracks, taste)
    tracks = filter_explicit_dupes(tracks, pref, kind="track")
    tracks = filter_ai_tracks(tracks)
    albums = filter_explicit_dupes(
        _rerank_albums(q, raw_albums, taste), pref, kind="album"
    )

    # Recompute the hero. Take the strongest exact/prefix match across
    # the top of each type, preferring artist then album then track on
    # a class tie. Only override Tidal's pick when there's a real
    # match — for a fuzzy / typo query keep whatever Tidal nominated
    # (or nothing) rather than inventing a confident hero.
    top_hit = tidal_top
    best: Optional[tuple] = None
    for entity, type_rank in (
        (artists[0] if artists else None, 0),
        (albums[0] if albums else None, 1),
        (tracks[0] if tracks else None, 2),
    ):
        if entity is None:
            continue
        cls = search_ranking.best_class(q, getattr(entity, "name", "") or "")
        if cls < search_ranking.CLASS_PREFIX:
            continue
        cand = (cls, -type_rank)
        if best is None or cand > best[0]:
            best = (cand, entity)
    if best is not None:
        top_hit = best[1]

    # The hero can still be Tidal's nominated top_hit when we didn't
    # override it — drop it if that's an AI track and the filter is on,
    # so a hidden track can't sneak back in as the hero card.
    if (
        getattr(settings, "hide_ai_content", False)
        and type(top_hit).__name__ == "Track"
        and getattr(top_hit, "ai", None) is True
    ):
        top_hit = None

    # Pool was widened for ranking; trim back to the requested size.
    return {
        "top_hit": _top_hit_to_dict(top_hit),
        "tracks": [track_to_dict(t) for t in tracks[:display]],
        "albums": [album_to_dict(a) for a in albums[:display]],
        "artists": [artist_to_dict(a) for a in artists[:display]],
        "playlists": [
            playlist_to_dict(p)
            for p in list(results.get("playlists", []))[:display]
        ],
    }


def _top_hit_to_dict(top_hit) -> Optional[dict]:
    """Serialize Tidal's `top_hit` — the single most-relevant result it
    nominates — to one of the standard *_to_dict shapes. Returns None
    when Tidal didn't pick one (uncommon for popular queries, common
    for typos) or when the hit is a type we don't render (Video).

    We deliberately don't dedupe against the per-type sections: the
    Spotify-style hero card and its row representation co-exist."""
    if top_hit is None:
        return None
    if isinstance(top_hit, tidalapi.Track):
        return track_to_dict(top_hit)
    if isinstance(top_hit, tidalapi.Album):
        return album_to_dict(top_hit)
    if isinstance(top_hit, tidalapi.Artist):
        return artist_to_dict(top_hit)
    if isinstance(top_hit, tidalapi.Playlist):
        return playlist_to_dict(top_hit)
    return None


def _collect_taste_names() -> list[str]:
    """Raw artist names the user actually listens to: Tidal
    favourites + Last.fm top artists. Each source is best-effort —
    a not-connected Last.fm or a favourites page hiccup just
    contributes nothing. Runs on search_ranking's background thread,
    never the request path."""
    names: list[str] = []
    try:
        for a in tidal.get_favorite_artists() or []:
            n = getattr(a, "name", "")
            if n:
                names.append(n)
    except Exception:
        pass
    try:
        for d in lastfm.get_top_artists(limit=100) or []:
            n = d.get("name") if isinstance(d, dict) else None
            if n:
                names.append(n)
    except Exception:
        pass
    return names


def _search_taste() -> frozenset:
    return search_ranking.get_taste(_collect_taste_names)


def _rerank_artists(query: str, artists: list, taste: frozenset) -> list:
    """Score every result so an exact name match wins regardless of
    popularity (the "ear" vs "Earth, Wind & Fire" case), with the
    user's taste and popularity ordering ties. When the new top
    result is an exact-name match, splice its "Fans also like"
    neighbours in behind it, the way Tidal's own search feels.

    Best-effort: the score sort always runs; the similar fan-out is
    skipped on any lookup failure."""
    if not artists:
        return artists

    artists = search_ranking.rerank(
        query,
        artists,
        get_name=lambda a: getattr(a, "name", "") or "",
        get_popularity=lambda a: getattr(a, "popularity", 0),
        taste=taste,
    )

    norm_query = search_ranking.normalize(query)
    if not norm_query:
        return artists

    # Scoring already floated an exact-name match to the front; find
    # it for the fan-out. No exact match -> the scored order stands.
    exact_idx: Optional[int] = None
    for i, a in enumerate(artists):
        if search_ranking.normalize(getattr(a, "name", "")) == norm_query:
            exact_idx = i
            break
    if exact_idx is None:
        return artists

    top_hit = artists[exact_idx]
    rest = [a for j, a in enumerate(artists) if j != exact_idx]

    # Fetch related / "fans also like" for the top hit. Capped so we
    # don't drown out the raw fuzzy matches below.
    similar: list = []
    try:
        raw = top_hit.get_similar() or []
        seen = {str(getattr(top_hit, "id", ""))}
        for a in raw:
            aid = str(getattr(a, "id", "") or "")
            if not aid or aid in seen:
                continue
            seen.add(aid)
            similar.append(a)
            if len(similar) >= 6:
                break
    except Exception:
        similar = []

    # De-dupe similars against the rest of the raw search results so
    # the same artist doesn't render twice when Tidal already surfaced
    # them as a fuzzy match.
    rest_ids = {str(getattr(a, "id", "") or "") for a in rest}
    similar = [a for a in similar if str(getattr(a, "id", "") or "") not in rest_ids]

    return [top_hit, *similar, *rest]


def _detect_target_artist(query: str, top_hit, artists: list):
    """Decide whether the query is reaching for a specific artist's
    catalog, and if so return that artist (a tidalapi.Artist).

    Three signals, in order of confidence:
      1. Tidal's `top_hit` is itself an artist.
      2. Tidal's `top_hit` is an album or track; use its primary artist.
      3. The first reranked artist's normalised name starts with the
         normalised query — covers partial typing ("oliv" → Olivia
         Rodrigo) where top_hit might be ambiguous or missing.

    Returns None when no clear target — caller should leave Tidal's
    raw track ordering alone."""
    if isinstance(top_hit, tidalapi.Artist):
        return top_hit
    if isinstance(top_hit, (tidalapi.Album, tidalapi.Track)):
        primary = next(iter(getattr(top_hit, "artists", None) or []), None)
        if primary is not None:
            return primary
    if artists:
        norm_query = _norm_title(query)
        if norm_query:
            first = artists[0]
            first_norm = _norm_title(getattr(first, "name", ""))
            if first_norm and first_norm.startswith(norm_query):
                return first
    return None


def _rerank_albums(query: str, albums: list, taste: frozenset) -> list:
    """Score albums by title match with taste + popularity ties,
    same tiered model as artists/tracks."""
    if not albums:
        return albums
    return search_ranking.rerank(
        query,
        albums,
        get_name=lambda a: getattr(a, "name", "") or "",
        get_popularity=lambda a: getattr(a, "popularity", 0),
        get_artist_names=lambda a: [
            getattr(ar, "name", "") for ar in (getattr(a, "artists", None) or [])
        ],
        taste=taste,
    )


def _rerank_tracks(
    query: str, top_hit, artists: list, tracks: list, taste: frozenset
) -> list:
    """Make the Songs row useful for artist-shaped queries.

    Tidal's `/search` endpoint ranks the `tracks` array by literal
    title-match relevance, which collapses for partial artist names:
    searching "oliv" returns tracks whose titles contain "oliv"
    (random songs by random artists) and never includes Olivia
    Rodrigo's catalog because none of her track titles match.

    When we can confidently identify an artist behind the query, we
    fetch that artist's top tracks and put them in front of Tidal's
    title-matched list. The original ordering is preserved as a
    fallback tail so unrelated-but-relevant matches aren't lost.

    Best-effort. If detection fails or the top-tracks call errors out
    (network blip, missing artist, rate-limit), the function returns
    Tidal's tracks unchanged."""
    def _title(t) -> str:
        return getattr(t, "name", "") or ""

    def _track_artist_names(t):
        return [getattr(a, "name", "") for a in (getattr(t, "artists", None) or [])]

    def _scored(items: list) -> list:
        return search_ranking.rerank(
            query,
            items,
            get_name=_title,
            get_popularity=lambda t: getattr(t, "popularity", 0),
            get_artist_names=_track_artist_names,
            taste=taste,
        )

    if not tracks and not top_hit:
        return tracks
    target = _detect_target_artist(query, top_hit, artists)
    if target is None:
        # Title-shaped query (a song name): exact/prefix title match
        # wins, taste + popularity break ties.
        return _scored(tracks)

    try:
        artist_top = list(target.get_top_tracks(limit=10) or [])
    except Exception:
        return _scored(tracks)
    if not artist_top:
        return _scored(tracks)

    # Artist-shaped query: lead with that artist's catalogue (its own
    # top-tracks order), then the remaining Tidal matches rescored.
    seen_ids: set[str] = set()
    out: list = []
    for t in artist_top:
        tid = str(getattr(t, "id", "") or "")
        if not tid or tid in seen_ids:
            continue
        seen_ids.add(tid)
        out.append(t)
    tail = [
        t
        for t in tracks
        if str(getattr(t, "id", "") or "") not in seen_ids
        and str(getattr(t, "id", "") or "")
    ]
    out.extend(_scored(tail))
    return out


# ---------------------------------------------------------------------------
# Library
# ---------------------------------------------------------------------------


@app.get("/api/library/tracks")
def library_tracks() -> list[dict]:
    _require_auth()
    return [track_to_dict(t) for t in tidal.get_favorite_tracks()]


@app.get("/api/library/albums")
def library_albums() -> list[dict]:
    _require_auth()
    return [album_to_dict(a) for a in tidal.get_favorite_albums()]


@app.get("/api/library/artists")
def library_artists() -> list[dict]:
    _require_auth()
    return [artist_to_dict(a) for a in tidal.get_favorite_artists()]


def _owned_and_favorited_playlists() -> list:
    """Union of the user's own playlists and their favorited playlists,
    deduped by id (own-playlist entries win on conflict).

    `tidal.get_user_playlists()` wraps tidalapi's legacy, non-paginated
    `users/{id}/playlists` endpoint — the only playlist call site in the
    codebase that doesn't go through `_fetch_all_pages`'s ordered /
    paginated fetch strategies, since that endpoint accepts no query
    params at all and falls straight to the bare-call fallback. Tidal
    has been inconsistent about which playlists this legacy endpoint
    surfaces for a given account. `get_favorite_playlists()` hits the
    modern, reliably-paginated v2 collection endpoint and lists every
    playlist (owned or not) the account has favorited, which in
    practice includes the account's own playlists too — unioning the
    two here means a gap in the legacy listing doesn't silently drop
    an owned playlist from view.
    """
    faves = tidal.get_favorite_playlists()
    mine = tidal.get_user_playlists()
    seen: set[str] = set()
    out: list = []
    for p in list(mine) + list(faves):
        pid = str(getattr(p, "id", "") or "")
        if pid and pid not in seen:
            seen.add(pid)
            out.append(p)
    return out


@app.get("/api/library/playlists")
def library_playlists() -> list[dict]:
    _require_auth()
    return [playlist_to_dict(p) for p in _owned_and_favorited_playlists()]


# ---------------------------------------------------------------------------
# Playlist folders
#
# `tidalapi` exposes folder support via `session.user.playlist_folders()`,
# `session.user.create_folder()`, and the Folder class (rename, remove,
# move_items_to_folder). Folder IDs are UUIDs; the special ID "root" is
# the top-level container. Playlist IDs become `trn:playlist:<id>` when
# used in move calls — we handle the prefixing here so the frontend can
# work with plain IDs.
# ---------------------------------------------------------------------------


def folder_to_dict(f) -> dict:
    return {
        "id": str(getattr(f, "id", "") or ""),
        "name": getattr(f, "name", "") or "",
        "parent_id": getattr(f, "parent_folder_id", "root") or "root",
        "num_items": int(getattr(f, "total_number_of_items", 0) or 0),
    }


def _ensure_playlist_trns(ids: list[str]) -> list[str]:
    """Tidal's folder-move endpoint wants `trn:playlist:<id>` TRNs. The
    frontend sends bare IDs, so prefix them here when missing."""
    out: list[str] = []
    for pid in ids:
        if not pid:
            continue
        out.append(pid if pid.startswith("trn:playlist:") else f"trn:playlist:{pid}")
    return out


@app.get("/api/library/folders")
def list_folders(parent_id: str = "root") -> list[dict]:
    _require_auth()
    try:
        folders = tidal.session.user.playlist_folders(
            limit=50, parent_folder_id=parent_id
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return [folder_to_dict(f) for f in folders]


@app.get("/api/library/folders/{folder_id}/playlists")
def list_folder_playlists(folder_id: str) -> list[dict]:
    _require_auth()
    try:
        folder = _get_folder(folder_id)
        items = folder.items(offset=0, limit=50)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return [playlist_to_dict(p) for p in items]


class CreateFolderRequest(BaseModel):
    name: str
    parent_id: str = "root"


@app.post("/api/library/folders")
def create_folder(req: CreateFolderRequest) -> dict:
    _require_auth()
    if not req.name.strip():
        raise HTTPException(status_code=400, detail="Folder name is required")
    try:
        folder = tidal.session.user.create_folder(
            title=req.name.strip(), parent_id=req.parent_id or "root"
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return folder_to_dict(folder)


class RenameFolderRequest(BaseModel):
    name: str


@app.patch("/api/library/folders/{folder_id}")
def rename_folder(folder_id: str, req: RenameFolderRequest) -> dict:
    _require_auth()
    if not req.name.strip():
        raise HTTPException(status_code=400, detail="Folder name is required")
    try:
        folder = _get_folder(folder_id)
        folder.rename(req.name.strip())
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"ok": True}


@app.delete("/api/library/folders/{folder_id}")
def delete_folder(folder_id: str) -> dict:
    _require_auth()
    try:
        folder = _get_folder(folder_id)
        folder.remove()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"ok": True}


class MovePlaylistsRequest(BaseModel):
    playlist_ids: list[str]


@app.post("/api/library/folders/{folder_id}/playlists")
def add_playlists_to_folder(folder_id: str, req: MovePlaylistsRequest) -> dict:
    """Move one or more playlists into `folder_id`. Use "root" to move
    them out of any folder back to the top level."""
    _require_auth()
    trns = _ensure_playlist_trns(req.playlist_ids)
    if not trns:
        return {"ok": True}
    try:
        # `tidalapi.Folder.move_items_to_folder` needs an instance, but
        # we only need one to call the method — "root" has no real
        # instance to load, so we find any existing folder and call
        # from there. If none exist, create a throwaway instance.
        any_folder = _first_folder_or_throwaway()
        any_folder.move_items_to_folder(trns, folder=folder_id or "root")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"ok": True}


def _get_folder(folder_id: str):
    """Load a Folder instance by ID. tidalapi doesn't expose a direct
    getter, so we list the user's folders and find the match."""
    import tidalapi

    if folder_id == "root":
        raise HTTPException(status_code=400, detail="'root' is not a real folder")
    for f in tidal.session.user.playlist_folders(limit=50, parent_folder_id="root"):
        if str(getattr(f, "id", "")) == folder_id:
            return f
    # Nested — fall back to instantiating directly. tidalapi's Folder
    # constructor triggers a fetch that populates the rest of the fields.
    return tidalapi.Folder(session=tidal.session, folder_id=folder_id)


def _first_folder_or_throwaway():
    """Return any Folder instance we can call move/rename methods on.
    We don't actually care which — the instance is just the receiver
    for the REST call; the target folder is passed as an argument."""
    import tidalapi

    existing = tidal.session.user.playlist_folders(limit=1, parent_folder_id="root")
    if existing:
        return existing[0]
    # No user folders yet. Construct a bare instance pointing at "root"
    # so the method resolves — tidalapi's Folder methods post to fixed
    # endpoints and only use `self.trn` for a couple of operations, not
    # move_items_to_folder.
    return tidalapi.Folder(session=tidal.session, folder_id="root")


# ---------------------------------------------------------------------------
# Local album collections (#243). User-defined groups of favorite albums,
# stored on disk with no Tidal round-trip — Tidal has no album-folder API.
# See app/album_collections.py.
# ---------------------------------------------------------------------------


@app.get("/api/collections")
def list_album_collections() -> list[dict]:
    _require_local_access()
    return album_collections.list_collections()


class CreateCollectionRequest(BaseModel):
    name: str


@app.post("/api/collections")
def create_album_collection(req: CreateCollectionRequest) -> dict:
    _require_local_access()
    if not req.name.strip():
        raise HTTPException(status_code=400, detail="Collection name is required")
    return album_collections.create_collection(req.name)


@app.get("/api/collections/{collection_id}")
def get_album_collection(collection_id: str) -> dict:
    _require_local_access()
    c = album_collections.get_collection(collection_id)
    if c is None:
        raise HTTPException(status_code=404, detail="Collection not found")
    return c


class RenameCollectionRequest(BaseModel):
    name: str


@app.patch("/api/collections/{collection_id}")
def rename_album_collection(
    collection_id: str, req: RenameCollectionRequest
) -> dict:
    _require_local_access()
    if not req.name.strip():
        raise HTTPException(status_code=400, detail="Collection name is required")
    if not album_collections.rename_collection(collection_id, req.name):
        raise HTTPException(status_code=404, detail="Collection not found")
    return {"ok": True}


@app.delete("/api/collections/{collection_id}")
def delete_album_collection(collection_id: str) -> dict:
    _require_local_access()
    if not album_collections.delete_collection(collection_id):
        raise HTTPException(status_code=404, detail="Collection not found")
    return {"ok": True}


class AddAlbumToCollectionRequest(BaseModel):
    album: dict


@app.post("/api/collections/{collection_id}/albums")
def add_album_to_collection(
    collection_id: str, req: AddAlbumToCollectionRequest
) -> dict:
    _require_local_access()
    result = album_collections.add_album(collection_id, req.album)
    if result is None:
        # Either the collection is missing or the album payload had no
        # usable id. Distinguish so the UI can show the right message.
        if album_collections.get_collection(collection_id) is None:
            raise HTTPException(status_code=404, detail="Collection not found")
        raise HTTPException(status_code=400, detail="Album id is required")
    # result is True on add, False when it was already there — both are
    # a success from the caller's point of view (idempotent add).
    return {"ok": True, "added": result}


@app.delete("/api/collections/{collection_id}/albums/{album_id}")
def remove_album_from_collection(collection_id: str, album_id: str) -> dict:
    _require_local_access()
    if not album_collections.remove_album(collection_id, album_id):
        raise HTTPException(
            status_code=404, detail="Album not in collection"
        )
    return {"ok": True}


_VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mov", ".webm", ".mkv"}


def _scan_local_videos(root: Path) -> list[dict]:
    """Enumerate video files under `root`. Metadata comes from the
    filename pattern `<Artist> - <Title>.mp4` that video_downloader
    writes; no MP4 tag reading since the remux doesn't author tags.
    """
    import os as _os

    if not root.is_dir():
        return []
    out: list[dict] = []
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with _os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        ext = _os.path.splitext(entry.name)[1].lower()
                        if ext not in _VIDEO_EXTENSIONS:
                            continue
                        st = entry.stat()
                        stem = _os.path.splitext(entry.name)[0]
                        # "<Artist> - <Title>" is how video_downloader
                        # names files. Split on the first " - " so
                        # track titles containing dashes still work.
                        if " - " in stem:
                            artist, title = stem.split(" - ", 1)
                        else:
                            artist, title = "", stem
                        path = Path(entry.path)
                        try:
                            rel = str(path.relative_to(root))
                        except ValueError:
                            rel = entry.name
                        out.append({
                            "path": str(path),
                            "relative_path": rel,
                            "title": title.strip(),
                            "artist": artist.strip(),
                            "size_bytes": st.st_size,
                            "ext": ext,
                            "mtime": st.st_mtime,
                        })
                    except OSError:
                        continue
        except OSError:
            continue
    out.sort(key=lambda v: (v["artist"].lower(), v["title"].lower()))
    return out


@app.get("/api/library/local")
def library_local() -> dict:
    """The local library (app/local_library.py): audio files in the
    output folder and the music folders added in Settings, plus the
    downloaded videos. The audio list is whatever the last scan found,
    so this returns at once even for a large share; `scan` says whether
    a scan is still running and which folders were unavailable.
    """
    _require_local_access()
    videos_root = Path(settings.videos_dir).expanduser()
    files = [t.to_dict() for t in local_library.tracks()]
    # artist -> album -> disc -> track_num -> title, which is the order
    # the page renders in without re-sorting on every tab switch.
    files.sort(key=lambda f: (
        f["artist"].lower(),
        (f["album"] or "").lower(),
        f["disc_num"],
        f["track_num"],
        f["title"].lower(),
    ))
    return {
        "output_dir": str(Path(settings.output_dir).expanduser()),
        "videos_dir": str(videos_root),
        "files": files,
        "videos": _scan_local_videos(videos_root),
        # In the Flatpak a typed folder outside ~/Music reads as
        # missing even when it is mounted; the page says to pick it
        # with "Choose folder…" instead.
        "scan": {**local_library.status(), "sandboxed": _running_in_flatpak()},
    }


_FOLDER_PICKER_TITLE = "Choose a music folder"


@app.get("/api/library/folder-picker")
def library_folder_picker_available() -> dict:
    """Whether "Choose folder…" can open a dialog. Inside the Flatpak
    it is the file-chooser portal (app/folder_picker.py), the only way
    the sandbox gets to read a folder outside ~/Music; in the desktop
    app elsewhere it is pywebview's native dialog."""
    _require_local_access()
    return {
        "available": _running_in_flatpak() or _folder_dialog_callback is not None,
        "sandboxed": _running_in_flatpak(),
    }


@app.post("/api/library/folder-picker")
async def library_folder_picker(request: Request) -> dict:
    """Open the folder dialog and return the chosen path (null when
    cancelled). The caller adds it to local_library_folders through
    the normal settings PUT. Loopback only: it opens a window on this
    machine's desktop."""
    _require_local_access()
    client = request.client
    if (client.host if client else "") not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403)
    if _running_in_flatpak():
        from app.folder_picker import FolderPickerError, pick_folder_via_portal

        try:
            path = await pick_folder_via_portal(_FOLDER_PICKER_TITLE)
        except FolderPickerError as exc:
            print(f"[folder-picker] portal failed: {exc}", flush=True)
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"path": path}
    dialog = _folder_dialog_callback
    if dialog is None:
        raise HTTPException(status_code=501, detail="No folder dialog in this window")
    # pywebview's dialog blocks until closed; keep it off the event loop.
    path = await run_in_threadpool(dialog, _FOLDER_PICKER_TITLE)
    return {"path": path}


@app.post("/api/library/local/rescan")
def library_local_rescan() -> dict:
    _require_local_access()
    local_library.rescan()
    return local_library.status()


@app.get("/api/library/local/cover/{local_id}")
def library_local_cover(local_id: str) -> Response:
    """Artwork for a local track: its embedded cover, else a cover
    image in its folder."""
    _require_local_access()
    path = local_library.path_for(local_id)
    if path is None:
        raise HTTPException(status_code=404, detail="Unknown local track")
    found = _local_cover_for(path)
    if found is None:
        raise HTTPException(status_code=404, detail="No artwork")
    data, mime = found
    # The ID is derived from the path, not the content, so a re-tagged
    # file keeps its URL: revalidate rather than cache forever.
    return Response(content=data, media_type=mime, headers={"Cache-Control": "no-cache"})


# ---------------------------------------------------------------------------
# Detail
# ---------------------------------------------------------------------------


# Strips the parenthetical / bracketed variant tags Tidal hangs off
# album names so that "Hurry Up Tomorrow", "Hurry Up Tomorrow
# (Deluxe)", "Hurry Up Tomorrow [Explicit]", and "Hurry Up Tomorrow
# - Deluxe Edition" all reduce to the same key. Used by the More By
# row to keep the same album from filling six slots when Tidal
# carries it under multiple variant IDs (explicit / clean / region /
# deluxe / standard / re-release). Conservative on purpose: we only
# strip text inside () or [] and a trailing " - <something> Edition"
# tail, so an album whose actual title contains a parenthetical
# (rare but it happens — "Some Album (2024 Remaster)" is genuinely
# distinct from "Some Album") still reduces to a different key from
# the un-remastered version once we carry the variant tag through.
_VARIANT_SUFFIX_RE = re.compile(
    r"\s*[\(\[][^)\]]*[\)\]]\s*$"  # trailing parenthetical / bracketed tag
    r"|\s*-\s*[A-Za-z0-9 ]*?(edition|version|remaster|mix)\s*$",
    re.IGNORECASE,
)


def _normalize_album_title(title: str) -> str:
    """Reduce an album title to a comparison key. Lowercased, with
    trailing variant tags stripped, whitespace collapsed. Returns
    empty string if the title is empty / falsy."""
    if not title:
        return ""
    s = title.strip()
    # Strip variant suffixes one at a time in case Tidal stacks them
    # (e.g. "Album (Deluxe) [Explicit]"). Bounded loop so a malformed
    # title can't cause infinite work.
    for _ in range(4):
        new = _VARIANT_SUFFIX_RE.sub("", s).strip()
        if new == s:
            break
        s = new
    return " ".join(s.lower().split())


@app.get("/api/album/{album_id}")
def album_detail(album_id: int) -> dict:
    _require_auth()
    cache_key = f"album:{album_id}"
    cached = _lookup_detail_cache(cache_key)
    if cached is not None:
        return cached
    try:
        album = tidal.session.album(album_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    primary = _first(lambda: album.artist) or (
        album.artists[0] if getattr(album, "artists", None) else None
    )

    # Everything below is a separate Tidal round-trip; running them
    # in parallel turns the album page into a one-slow-call load
    # instead of six-sequential-calls. Each helper is wrapped so a
    # failure just yields the empty default without blowing up the
    # whole response — similar / review / more-by-artist /
    # related-artists all 404 on non-editorial content, and we'd
    # rather render a page with holes than return a 500.
    def _safe(fn, default):
        try:
            return fn()
        except Exception:
            return default

    def _more_by() -> list[dict]:
        if primary is None:
            return []
        full = _safe(lambda: list(tidal.get_artist_albums(primary)) or [], [])
        eps = _safe(lambda: list(primary.get_ep_singles(limit=20)) or [], [])
        out: list[dict] = []
        current_id = str(album.id)
        # Tidal's catalog regularly carries the same release under
        # multiple album IDs — explicit / clean variants, region-locked
        # editions, deluxe / standard pairs, label re-issues. An ID-
        # only dedupe lets all of those slip through and the user sees
        # what looks like the same album twice. Dedupe by a normalized
        # title key as well, so a title that already appeared (or that
        # matches the album we're currently viewing) gets dropped.
        # `_normalize_album_title` lowercases, strips parenthetical
        # variant tags, and collapses whitespace.
        current_title_key = _normalize_album_title(getattr(album, "name", "") or "")
        seen_ids: set[str] = set()
        seen_titles: set[str] = {current_title_key} if current_title_key else set()
        for a in full + eps:
            aid = str(getattr(a, "id", "") or "")
            if not aid or aid == current_id or aid in seen_ids:
                continue
            title_key = _normalize_album_title(getattr(a, "name", "") or "")
            if title_key and title_key in seen_titles:
                continue
            seen_ids.add(aid)
            if title_key:
                seen_titles.add(title_key)
            out.append(album_to_dict(a))
            if len(out) >= 12:
                break
        return out

    def _related_artists() -> list[dict]:
        if primary is None:
            return []
        return _safe(
            lambda: [artist_to_dict(x) for x in primary.get_similar()][:12],
            [],
        )

    # 2 workers on album page — slower than 5 but the difference is
    # barely perceptible (the slowest single call is the bottleneck)
    # and we avoid firing five concurrent Tidal requests per album
    # click.
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_tracks = pool.submit(
            _safe,
            lambda: [
                track_to_dict(t)
                for t in filter_ai_tracks(tidal.get_album_tracks(album))
            ],
            [],
        )
        f_similar = pool.submit(
            _safe,
            lambda: [album_to_dict(a) for a in album.similar()][:12],
            [],
        )
        f_review = pool.submit(_safe, lambda: album.review() or None, None)
        f_more_by = pool.submit(_more_by)
        f_related = pool.submit(_related_artists)

    result = {
        **album_to_dict(album),
        "tracks": f_tracks.result(),
        "similar": f_similar.result(),
        "review": f_review.result(),
        "more_by_artist": f_more_by.result(),
        "related_artists": f_related.result(),
    }
    _store_detail_cache(cache_key, result)
    return result


_artist_detail_cache: dict[str, tuple[float, dict]] = {}
_artist_detail_cache_lock = threading.Lock()
_ARTIST_DETAIL_CACHE_TTL_SEC = 300.0


def _invalidate_artist_detail_cache() -> None:
    """Drop every artist page. Used when a content filter changes,
    since the cached payload was filtered under the old setting."""
    with _artist_detail_cache_lock:
        _artist_detail_cache.clear()


@app.get("/api/artist/{artist_id}")
def artist_detail(artist_id: int) -> dict:
    _require_auth()
    cache_key = str(artist_id)
    now = time.monotonic()
    with _artist_detail_cache_lock:
        cached = _artist_detail_cache.get(cache_key)
    if cached and (now - cached[0]) < _ARTIST_DETAIL_CACHE_TTL_SEC:
        return cached[1]
    try:
        artist = tidal.session.artist(artist_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    # Ten Tidal calls feed the artist page: bio, similar artists,
    # top tracks, albums, EPs/singles, "other" (compilations only,
    # per tidalapi's COMPILATIONS filter), the Tidal-curated artist
    # page (for the real "Appears on" entries), the Artist Radio
    # mix id, videos, and credits. Each hits tidal.com over HTTPS
    # with a typical round-trip of 150-400ms.
    def _safe(fn, default):
        try:
            return fn()
        except Exception:
            return default

    # 5 workers — the page load is dominated by perceived wait when
    # the user clicks "Artist" from an album, and the previous 3
    # workers stretched it to ~1.5s. Five concurrent fetches still
    # don't look like a scrape to Tidal's abuse layer (a real client
    # opening an artist page does similar volume), and the wall-clock
    # drops to roughly two waves of the slowest single call.
    # Per-task wall-time instrumentation. Cold artist load is ~1.6s
    # and widening this pool did NOT help (measured: same at 5 and 10
    # workers), so a single task dominates rather than fan-out
    # queueing. _safe_t records each task's own duration; the
    # [perf] artist line below names the long pole.
    _t0 = time.monotonic()
    _tt: dict[str, float] = {}

    def _safe_t(name, fn, default):
        _s = time.monotonic()
        try:
            return fn()
        except Exception:
            return default
        finally:
            _tt[name] = (time.monotonic() - _s) * 1000.0

    # One worker per remaining task. With the two heavy poles
    # (page, mix) moved to /extras, the eight that stay are
    # uniformly fast (~100-400ms) except for occasional Tidal-side
    # spikes on a single call. Sizing the pool to the fan-out means
    # a spiky call always starts immediately instead of queueing
    # behind five workers, so total ~= the slowest single call.
    with ThreadPoolExecutor(max_workers=8) as pool:
        # Bio used to be jittered to spread the burst, but that was
        # premature: bio is a small text fetch, not a stream-manifest
        # request, and the 50-200ms sleep added directly to the
        # critical path with no observable behavior benefit.
        f_bio = pool.submit(_safe_t, "bio", artist.get_bio, None)
        f_similar = pool.submit(
            _safe_t,
            "similar",
            lambda: [artist_to_dict(a) for a in artist.get_similar()][:12],
            [],
        )
        f_top_tracks = pool.submit(
            _safe_t,
            "top_tracks",
            lambda: [
                track_to_dict(t)
                for t in filter_ai_tracks(tidal.get_artist_top_tracks(artist))
            ],
            [],
        )
        f_albums_raw = pool.submit(
            _safe_t,
            "albums",
            lambda: list(tidal.get_artist_albums(artist)) or [],
            [],
        )
        # `limit=None` is tidalapi's "everything", and Tidal answers
        # these in a single response: 234 EPs and singles for Taylor
        # Swift, 1000 compilation credits for Drake, ~200-350ms each.
        # The previous `limit=40` was an arbitrary cap and was the
        # whole reason prolific artists showed a fraction of their
        # catalogue. Don't reintroduce a number here, and don't page
        # by offset either — Tidal's paged view of these endpoints is
        # not a partition of the unlimited one, so walking it both
        # costs more round trips and drops releases at the seams.
        f_eps = pool.submit(
            _safe_t,
            "eps",
            lambda: list(artist.get_ep_singles(limit=None)) or [],
            [],
        )
        f_compilations = pool.submit(
            _safe_t,
            "comps",
            lambda: list(artist.get_other(limit=None)) or [],
            [],
        )
        # Credits and videos used to be separate endpoints the
        # frontend fetched in parallel after the main artist
        # payload arrived. Folding them into the same response
        # saves two HTTP round-trips on every artist page load.
        f_videos = pool.submit(
            _safe_t,
            "videos",
            # No limit: Tidal returns the artist's whole video list in
            # one response and charges nothing for the extra (59 vs 50
            # for Drake, same ~160ms). The old cap of 50 silently cut
            # the tail off any artist with more.
            lambda: [
                video_to_dict(v) for v in artist.get_videos(limit=None) or []
            ],
            [],
        )
        f_credits = pool.submit(
            _safe_t, "credits", lambda: _artist_credits_list(artist_id, 20), []
        )

    bio = f_bio.result()
    similar = f_similar.result()
    top_tracks = f_top_tracks.result()
    raw_albums = f_albums_raw.result()
    raw_eps = f_eps.result()
    raw_appears = list(f_compilations.result())
    # artist.page() (~1.5-3s) and get_radio_mix() (~0.35-3.2s) are the
    # two measured latency poles and feed only secondary content (the
    # "Appears On / Compilations" rows and the radio id). They're
    # deferred to GET /api/artist/{id}/extras so first paint isn't
    # blocked on them. Response keys stay present for compatibility:
    # appears_on falls back to the fast get_other() set, compilations
    # is empty, and artist_mix_id is null until /extras lands.
    artist_page = None
    artist_mix_id = None
    videos = f_videos.result()
    credits = f_credits.result()

    _perf = (
        f"[perf] artist id={artist_id} "
        f"total={(time.monotonic() - _t0) * 1000.0:.0f}ms "
        + " ".join(
            f"{k}={v:.0f}ms"
            for k, v in sorted(
                _tt.items(), key=lambda kv: kv[1], reverse=True
            )
        )
    )
    print(_perf, file=sys.stderr, flush=True)
    try:
        from app.audio.player import audio_log as _audio_log

        _audio_log.info(_perf)
    except Exception:
        pass

    # Pull two modules off Tidal's curated artist page:
    #
    #  - "Appears on" / "Featured": tidalapi's `get_other()`
    #    (filter=COMPILATIONS) misses the common guest-performance
    #    case, and the page module carries those entries.
    #  - "Compilations": Tidal does NOT expose a compilation flag on
    #    the album object — `album.type` is ALWAYS ALBUM/EP/SINGLE,
    #    even for greatest-hits sets — so `get_albums()` returns the
    #    artist's retrospectives mixed in with studio albums. The
    #    curated page is the only place Tidal itself separates them,
    #    via a dedicated "Compilations" module. Same mechanism as the
    #    "Appears on" pull right next to it, not a title heuristic on
    #    the albums list.
    raw_compilations: list = []
    if artist_page is not None:
        try:
            from tidalapi.album import Album as _TidalAlbum

            for cat in getattr(artist_page, "categories", []) or []:
                cat_title = (getattr(cat, "title", "") or "").strip().lower()
                is_appears = "appear" in cat_title or "featured" in cat_title
                is_comp = "compilation" in cat_title
                if not is_appears and not is_comp:
                    continue
                for item in getattr(cat, "items", []) or []:
                    if isinstance(item, _TidalAlbum):
                        (raw_compilations if is_comp else raw_appears).append(
                            item
                        )
        except Exception:
            pass

    # Dedupe across all three discography sections. Sources of dupes:
    #  1. tidalapi's `get_albums()` can page internally and surface the
    #     same record twice.
    #  2. Tidal sometimes tags the same release as both an album and
    #     an EP, so `get_albums()` and `get_ep_singles()` overlap.
    #  3. An artist's own album can bleed into `get_other()` (appears-
    #     on) when the featured-artist metadata is ambiguous.
    #  4. Tidal's catalog regularly carries the SAME logical release
    #     under multiple distinct ids — separate regional listings,
    #     re-uploads, distributor changes. ID-based dedup misses these.
    #
    # Key on (normalized_title, version, primary_artist_id, explicit)
    # so different editions (deluxe / anniversary), different
    # artists with same title, and explicit-vs-clean variants all stay
    # separate — but duplicate uploads of the same release collapse.
    # Precedence: compilations win over albums, albums over EPs, EPs
    # over appears-on. The first list a key appears in is where it
    # stays — so a retrospective that also shows up in get_albums()
    # is claimed by the Compilations shelf and dropped from Albums.

    def _album_key(a) -> Optional[tuple]:
        name = (getattr(a, "name", "") or "").strip().lower()
        if not name:
            return None
        version = (getattr(a, "version", "") or "").strip().lower()
        try:
            artist_id = str(getattr(a.artist, "id", "") or "")
        except Exception:
            artist_id = ""
        explicit = bool(getattr(a, "explicit", False))
        rd = getattr(a, "release_date", None) or getattr(
            a, "available_release_date", None
        )
        year: Optional[int] = rd.year if rd is not None else None
        return (name, version, artist_id, explicit, year)

    seen_keys: set[tuple] = set()
    seen_ids: set[str] = set()

    def _dedupe(items: list) -> list:
        out = []
        for a in items:
            aid = str(getattr(a, "id", "") or "")
            if aid and aid in seen_ids:
                continue
            key = _album_key(a)
            if key is not None:
                if key in seen_keys:
                    continue
                seen_keys.add(key)
            if aid:
                seen_ids.add(aid)
            out.append(a)
        return out

    # Compilations dedupe FIRST so the shared seen-sets give them
    # precedence: a retrospective that also comes back from
    # get_albums() is claimed by the Compilations shelf and skipped
    # when albums dedupe runs, instead of showing in both.
    compilations_objs = _dedupe(raw_compilations)
    albums_objs = _dedupe(raw_albums)
    ep_singles_objs = _dedupe(raw_eps)
    appears_on_objs = _dedupe(raw_appears)

    # Collapse explicit / clean editions of the same album per the
    # user's content-filter setting. Keeps the discography looking like
    # Tidal's own client where duplicates rarely sit side by side.
    pref = (settings.explicit_content_preference or "explicit").lower()
    compilations_objs = filter_explicit_dupes(compilations_objs, pref, kind="album")
    albums_objs = filter_explicit_dupes(albums_objs, pref, kind="album")
    ep_singles_objs = filter_explicit_dupes(ep_singles_objs, pref, kind="album")
    appears_on_objs = filter_explicit_dupes(appears_on_objs, pref, kind="album")

    # "Latest releases" row: mixed-format (albums + EPs + singles),
    # newest first. Skip appears_on (someone else's records) and
    # compilations (retrospectives, not new output). Cap at 12 —
    # more than any frontend breakpoint shows in a single row.
    def _release_sort_key(a) -> tuple[int, float]:
        rd = getattr(a, "release_date", None) or getattr(
            a, "available_release_date", None
        )
        if rd is None:
            # Undated records sort last rather than jumping the row.
            return (0, 0.0)
        try:
            if getattr(rd, "tzinfo", None) is None:
                rd = rd.replace(tzinfo=timezone.utc)
            return (1, rd.timestamp())
        except Exception:
            return (0, 0.0)

    latest_objs = sorted(
        [*albums_objs, *ep_singles_objs],
        key=_release_sort_key,
        reverse=True,
    )[:12]

    result = {
        **artist_to_dict(artist),
        "top_tracks": top_tracks,
        "latest_releases": [album_to_dict(a) for a in latest_objs],
        "albums": [album_to_dict(a) for a in albums_objs],
        "ep_singles": [album_to_dict(a) for a in ep_singles_objs],
        "compilations": [album_to_dict(a) for a in compilations_objs],
        "appears_on": [album_to_dict(a) for a in appears_on_objs],
        "bio": bio,
        "similar": similar,
        "artist_mix_id": artist_mix_id,
        "videos": videos,
        "credits": credits,
        # Stable share URL for the copy/open-in-Tidal actions in the UI.
        "share_url": getattr(artist, "share_url", None)
        or f"https://tidal.com/browse/artist/{artist.id}",
    }
    with _artist_detail_cache_lock:
        _artist_detail_cache[cache_key] = (time.monotonic(), result)
    return result


@app.get("/api/artist/{artist_id}/radio")
def artist_radio(artist_id: int) -> list[dict]:
    """Tidal's 'Artist Radio' mix — a long list of tracks similar to the
    artist, mixed across their catalog. Used by the Artist page's radio
    button to seed a listening session."""
    _require_auth()
    try:
        artist = tidal.session.artist(artist_id)
        tracks = artist.get_radio(limit=100)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return [track_to_dict(t) for t in filter_ai_tracks(tracks)]


_artist_extras_cache: dict[str, tuple[float, dict]] = {}
_artist_extras_cache_lock = threading.Lock()


@app.get("/api/artist/{artist_id}/extras")
def artist_extras(artist_id: int) -> dict:
    """Secondary artist-page content split off the main payload
    because it is the slow part. Two measured latency poles live
    here: Tidal's curated `artist.page()` (~1.5-3s, the only source
    of the "Compilations" module and the full "Appears On" set) and
    `get_radio_mix()` (~0.35-3.2s, just the radio mix id). The main
    /api/artist/{id} no longer blocks on these; the frontend fetches
    this after first paint and fills the rows in. Cached for the same
    TTL as the detail payload so back-navigation is free."""
    _require_auth()
    cache_key = str(artist_id)
    now = time.monotonic()
    with _artist_extras_cache_lock:
        c = _artist_extras_cache.get(cache_key)
    if c and (now - c[0]) < _ARTIST_DETAIL_CACHE_TTL_SEC:
        return c[1]
    try:
        artist = tidal.session.artist(artist_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    def _safe(fn, default):
        try:
            return fn()
        except Exception:
            return default

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_page = pool.submit(_safe, artist.page, None)
        f_mix = pool.submit(
            _safe, lambda: str(artist.get_radio_mix().id), None
        )
    page = f_page.result()
    mix_id = f_mix.result()

    raw_appears: list = []
    raw_comps: list = []
    # Playlists an artist appears on ("This Is …", genre sets, radio
    # spin-offs) exist only as modules on Tidal's curated page — there
    # is no artists/{id}/playlists endpoint in the API or in tidalapi.
    # The loop below already walks those modules for albums; the
    # Playlist items in them used to be dropped on the floor, which is
    # why the artist page had no playlists at all.
    raw_playlists: list = []
    if page is not None:
        try:
            from tidalapi.album import Album as _TidalAlbum
            from tidalapi.playlist import Playlist as _TidalPlaylist

            for cat in getattr(page, "categories", []) or []:
                t = (getattr(cat, "title", "") or "").strip().lower()
                is_app = "appear" in t or "featured" in t
                is_comp = "compilation" in t
                for item in getattr(cat, "items", []) or []:
                    # Playlists are collected from every module, not
                    # just the appears-on/compilation ones, because
                    # Tidal spreads them across several differently
                    # titled shelves and the titles are localized.
                    if isinstance(item, _TidalPlaylist):
                        raw_playlists.append(item)
                    elif isinstance(item, _TidalAlbum) and (is_app or is_comp):
                        (raw_comps if is_comp else raw_appears).append(item)
        except Exception:
            pass

    def _byid(items: list) -> list:
        seen: set = set()
        out: list = []
        for a in items:
            # Playlists are keyed by uuid rather than id in tidalapi.
            aid = getattr(a, "id", None) or getattr(a, "uuid", None)
            if aid is None or aid in seen:
                continue
            seen.add(aid)
            out.append(a)
        return out

    result = {
        "appears_on": [album_to_dict(a) for a in _byid(raw_appears)],
        "compilations": [album_to_dict(a) for a in _byid(raw_comps)],
        "playlists": [playlist_to_dict(p) for p in _byid(raw_playlists)],
        "artist_mix_id": mix_id,
    }
    with _artist_extras_cache_lock:
        _artist_extras_cache[cache_key] = (time.monotonic(), result)
    return result


# ---------------------------------------------------------------------------
# Videos — music videos on an artist page, played via HLS in a modal.
#
# tidalapi exposes Video metadata + `Video.get_url()` which returns an HLS
# `.m3u8` manifest URL (not a JSON envelope, not a direct MP4). We pass
# that URL straight through to the frontend; WKWebView plays HLS
# natively on macOS, and hls.js can pick up the slack on other hosts.
# ---------------------------------------------------------------------------


def _video_image_url(video, size: tuple[int, int] = (750, 500)) -> Optional[str]:
    """Build a cover URL for a Video. tidalapi's `.image(w,h)` helper
    requires one of the supported dims; we pick the sensible
    medium-large default and let any errors collapse to None."""
    try:
        return video.image(size[0], size[1])
    except Exception:
        return None


def video_to_dict(v) -> dict:
    """Serializer mirroring track_to_dict / album_to_dict shapes so the
    frontend can render videos in the same card grids as other media."""
    artist = _first(lambda: v.artist)
    return {
        "kind": "video",
        "id": str(v.id),
        "name": getattr(v, "title", None) or getattr(v, "name", "") or "",
        "duration": _first(lambda: v.duration) or 0,
        "cover": _video_image_url(v, (750, 500)) or _video_image_url(v, (480, 320)),
        "artist": (
            {"id": str(artist.id), "name": artist.name} if artist else None
        ),
        "release_date": _first(lambda: str(v.release_date) if v.release_date else None),
        "explicit": bool(_first(lambda: v.explicit)),
        "quality": _first(lambda: getattr(v, "video_quality", None)) or "",
        "share_url": _first(lambda: v.share_url),
    }


@app.get("/api/artist/{artist_id}/videos")
def artist_videos(artist_id: int, limit: int = 50) -> list[dict]:
    """Music videos an artist has released. Returns an empty list if
    the artist has no videos rather than 404'ing — keeps the UI
    simple (the Videos section just hides itself)."""
    _require_auth()
    try:
        artist = tidal.session.artist(artist_id)
        videos = artist.get_videos(limit=limit)
    except Exception:
        return []
    return [video_to_dict(v) for v in videos or []]


@app.get("/api/video/{video_id}")
def video_detail(video_id: int) -> dict:
    _require_auth()
    try:
        video = tidal.session.video(video_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return video_to_dict(video)


@app.get("/api/video/{video_id}/credits")
def video_credits(video_id: int) -> list[dict]:
    """Credits for a music video. Tries Tidal's private REST endpoint;
    falls back to empty on 404 / error so the UI hides the section."""
    _require_auth()
    try:
        resp = tidal.session.request.request(
            "GET", f"videos/{video_id}/credits", params={"limit": 50}
        )
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return []
    out: list[dict] = []
    for row in data if isinstance(data, list) else []:
        if not isinstance(row, dict):
            continue
        contributors = row.get("contributors") or []
        role = row.get("type") or ""
        if not role:
            continue
        out.append(
            {
                "role": role,
                "contributors": [
                    {
                        "name": c.get("name") or "",
                        "id": str(c["id"]) if c.get("id") is not None else None,
                    }
                    for c in contributors
                    if isinstance(c, dict) and c.get("name")
                ],
            }
        )
    return out


@app.get("/api/video/{video_id}/similar")
def video_similar(video_id: int, limit: int = 20) -> list[dict]:
    """Videos similar to a given one. Prefers Tidal's undocumented
    `videos/{id}/recommendations` endpoint; when that's unavailable we
    fall back to the artist's other videos (minus the current one) so
    the "Similar videos" panel is never empty for a valid video."""
    _require_auth()
    try:
        resp = tidal.session.request.request(
            "GET",
            f"videos/{video_id}/recommendations",
            params={"limit": limit, "offset": 0},
        )
        if resp.status_code != 404:
            resp.raise_for_status()
            data = resp.json()
            items = data.get("items") if isinstance(data, dict) else data
            if isinstance(items, list) and items:
                out: list[dict] = []
                for row in items:
                    if not isinstance(row, dict):
                        continue
                    vid = row.get("id") or (row.get("item") or {}).get("id")
                    if not vid:
                        continue
                    try:
                        v = tidal.session.video(vid)
                        out.append(video_to_dict(v))
                    except Exception:
                        continue
                if out:
                    return out
    except Exception:
        pass

    # Fallback: other videos from the same artist.
    try:
        video = tidal.session.video(video_id)
        artist = getattr(video, "artist", None)
        if artist is None:
            return []
        siblings = tidal.session.artist(artist.id).get_videos(limit=limit + 5)
    except Exception:
        return []
    current_id = str(video_id)
    return [video_to_dict(v) for v in (siblings or []) if str(v.id) != current_id][:limit]


_VALID_VIDEO_QUALITIES = {"HIGH", "MEDIUM", "LOW", "AUDIO_ONLY"}


@app.get("/api/video/{video_id}/stream")
def video_stream(video_id: int, quality: Optional[str] = None) -> dict:
    """Return an HLS manifest URL for a video, routed through our
    server-side proxy.

    Browsers (Chrome, Firefox, WebView2 on Windows) enforce CORS on
    hls.js's XHR fetches, and Tidal's CDN doesn't send
    Access-Control-Allow-Origin. So we hand the frontend a loopback
    URL to our /api/video-proxy endpoint — which fetches from Tidal
    server-side and streams bytes through from the same origin as
    the page. WKWebView (packaged macOS .app) decodes HLS natively
    without XHR and would work with the direct URL too, but sending
    it through the proxy costs one extra localhost hop per segment —
    negligible, and keeps the frontend code uniform.

    When `quality` is omitted we use the session default (what
    tidalapi's `video.get_url()` returns). When passed, we hit
    `/videos/{id}/urlpostpaywall` directly so the quality-picker
    can swap streams without mutating session state.
    """
    _require_auth()
    if quality and quality.upper() not in _VALID_VIDEO_QUALITIES:
        raise HTTPException(status_code=400, detail=f"Invalid quality: {quality}")
    try:
        if quality:
            resp = tidal.session.request.request(
                "GET",
                f"videos/{video_id}/urlpostpaywall",
                params={
                    "urlusagemode": "STREAM",
                    "videoquality": quality.upper(),
                    "assetpresentation": "FULL",
                },
            )
            resp.raise_for_status()
            payload = resp.json()
            urls = payload.get("urls") if isinstance(payload, dict) else None
            url = urls[0] if isinstance(urls, list) and urls else None
        else:
            video = tidal.session.video(video_id)
            url = video.get_url()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    if not url:
        raise HTTPException(status_code=404, detail="No playback URL available")
    return {"url": f"/api/video-proxy?u={quote(url, safe='')}"}


def _is_tidal_video_host(netloc: str) -> bool:
    """Tidal serves HLS from multiple CDN hostnames; match on a
    suffix so `im-cf.manifest.tidal.com`, `vmz-ad-cf.video.tidal.com`,
    etc. all pass without needing an exhaustive allowlist. Guards
    /api/video-proxy against being used as an open proxy for
    arbitrary URLs.
    """
    n = netloc.lower().split(":", 1)[0]
    return n.endswith(".tidal.com") or n == "tidal.com"


def _rewrite_m3u8(text: str, base_url: str) -> str:
    """Rewrite every URI in an HLS manifest to loop back through
    our /api/video-proxy endpoint.

    Handles:
      - Segment lines (non-#, resolved against the manifest URL).
      - Variant playlists (same shape; hls.js will re-enter this
        endpoint for each one).
      - URI attribute inside #EXT-X-KEY / #EXT-X-MAP / etc.

    URIs that don't resolve to a Tidal host are passed through
    untouched — the browser will fail on those with a CORS error
    that we'd see in the console.
    """
    import re

    def rewrite_uri(uri: str) -> str:
        abs_url = urljoin(base_url, uri)
        if not _is_tidal_video_host(urlparse(abs_url).netloc):
            return uri
        return f"/api/video-proxy?u={quote(abs_url, safe='')}"

    out: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            # Tag line: rewrite any embedded URI="..." attribute.
            if 'URI="' in s:
                line = re.sub(
                    r'URI="([^"]+)"',
                    lambda m: f'URI="{rewrite_uri(m.group(1))}"',
                    line,
                )
            out.append(line)
            continue
        out.append(rewrite_uri(s))
    return "\n".join(out)


@app.get("/api/video-proxy")
def video_proxy(u: str):
    """Server-side fetch + stream for Tidal HLS manifests + media
    segments. Called by hls.js from the browser via same-origin
    URLs rewritten into manifests by `_rewrite_m3u8`.

    Manifest responses (content-type includes `mpegurl`) are
    parsed and URL-rewritten recursively — a master playlist's
    variant URLs point back through the proxy, so when hls.js
    fetches them it stays in-origin.

    Segment responses (`.ts` / `.m4s` / `.mp4`) are streamed through
    unmodified with their original content-type.
    """
    _require_auth()
    try:
        parsed = urlparse(u)
    except ValueError:
        raise HTTPException(status_code=400, detail="Malformed URL")
    if not _is_tidal_video_host(parsed.netloc):
        raise HTTPException(
            status_code=400, detail="Proxy target must be a Tidal host"
        )
    # Decide upfront whether this is a manifest or a media segment.
    # Manifests need the full body in memory so we can parse + rewrite
    # URLs; segments are big and stream through chunk-by-chunk. The
    # signal lives in the URL (`.m3u8` extension) since the upstream
    # Content-Type isn't reliable until after we've made the request.
    likely_manifest = ".m3u8" in parsed.path.lower()
    try:
        # Manifests open WITHOUT stream=True so the full body lands in
        # `r.text` / `r.content` synchronously. curl-cffi's stream=True
        # path was returning empty bodies for some Tidal HLS manifests
        # (200 OK, correct Content-Type, len=0) — verified via the
        # video-proxy diagnostic log. The audio downloader gets away
        # with stream=True because it reads via iter_content(); the
        # text path on the same Response object is the broken one.
        r = SESSION.get(u, stream=not likely_manifest, timeout=30)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    if r.status_code >= 400:
        r.close()
        raise HTTPException(
            status_code=r.status_code,
            detail=f"Upstream returned {r.status_code}",
        )

    content_type = (r.headers.get("Content-Type") or "").lower()
    is_manifest = (
        "mpegurl" in content_type
        or ".m3u8" in parsed.path.lower()
    )
    if is_manifest:
        try:
            text = r.text
            content_type_header = r.headers.get("Content-Type")
            # Use the FINAL URL after any redirects, not the URL the
            # caller asked for. Tidal sometimes serves manifests via
            # a redirect chain (signed CloudFront → CDN edge), and
            # relative URIs inside the manifest resolve against the
            # last redirect, not the first request. Falling back to
            # `u` when the response object doesn't expose `.url`
            # (older curl-cffi versions) keeps the existing behavior.
            base_for_rewrite = getattr(r, "url", None) or u
        finally:
            r.close()
        # Permanent diagnostic — same shape as `[audio] stream open`
        # in the audio engine. One print per manifest fetch (~1 per
        # variant per video; segments don't log) carrying the URL
        # prefix, upstream Content-Type, body length, and first 200
        # chars (line-escaped). Cheap to log; gives a future
        # "videos don't play" report enough signal to identify
        # whether Tidal has changed the manifest format, the proxy
        # is fetching empty bodies again, or something downstream
        # in hls.js is the cause.
        head = text[:200].replace("\n", "\\n").replace("\r", "\\r")
        print(
            f"[video-proxy] manifest u={u[:100]!r} "
            f"content_type={content_type_header!r} "
            f"len={len(text)} head={head!r}",
            file=sys.stderr,
            flush=True,
        )
        rewritten = _rewrite_m3u8(text, base_for_rewrite)
        return Response(
            rewritten, media_type="application/vnd.apple.mpegurl"
        )

    def _chunks():
        try:
            for chunk in r.iter_content(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
        finally:
            r.close()

    return StreamingResponse(
        _chunks(), media_type=content_type or "application/octet-stream"
    )


@app.get("/api/track/{track_id}")
def get_track(track_id: int) -> dict:
    """Return a single track by id.

    Used by the frontend to rehydrate the now-playing bar after a
    page reload. The SSE snapshot only carries the track id, so a
    fresh load with no prior queue state needs a way to fetch the
    full metadata the bar renders from. Uses the same track dict
    shape as search and library results so the frontend can reuse
    its existing `Track` type without mapping.
    """
    _require_auth()
    try:
        track = tidal.session.track(track_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return track_to_dict(track)


@app.get("/api/track/{track_id}/credits")
def track_credits(track_id: int) -> list[dict]:
    """List songwriter / producer / engineer / etc. credits for a track.

    tidalapi doesn't expose credits directly, but the underlying REST API
    has a /tracks/{id}/credits endpoint that returns a list of role groups.
    Each group has a `type` (e.g. "Producer") and `contributors` (list of
    {name, id?}). We pass through that shape — it's already clean JSON.
    """
    _require_auth()
    try:
        resp = tidal.session.request.request(
            "GET", f"tracks/{track_id}/credits", params={"limit": 50}
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    # Normalize to a small shape the frontend can render without guessing.
    result: list[dict] = []
    for row in data if isinstance(data, list) else []:
        contributors = row.get("contributors") or []
        result.append(
            {
                "role": row.get("type") or "",
                "contributors": [
                    {
                        "name": c.get("name") or "",
                        "id": str(c["id"]) if c.get("id") is not None else None,
                    }
                    for c in contributors
                ],
            }
        )
    return result


@app.get("/api/album/{album_id}/credits")
def album_credits(album_id: int) -> list[dict]:
    """Per-track credits for every track on an album — the shape
    Tidal's own Album Credits view uses (a card per track, each card
    listing roles + contributors). We page through
    `/albums/{id}/items/credits?includeContributors=true` and return
    one entry per track:

        [{track_id, track_num, title, artists:[{id,name}],
          credits:[{role, contributors:[{name,id}]}]}]

    Graceful fallback: 404 / unexpected shape → `[]`, the UI hides
    the Credits button entirely.
    """
    _require_auth()
    out: list[dict] = []
    try:
        offset = 0
        limit = 100
        while True:
            resp = tidal.session.request.request(
                "GET",
                f"albums/{album_id}/items/credits",
                params={
                    "offset": offset,
                    "limit": limit,
                    "includeContributors": "true",
                    "replace": "true",
                },
            )
            if resp.status_code == 404:
                return []
            resp.raise_for_status()
            payload = resp.json()
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list) or len(items) == 0:
                break
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                inner = entry.get("item") if isinstance(entry.get("item"), dict) else {}
                track_id = inner.get("id") or entry.get("id")
                if not track_id:
                    continue
                title = inner.get("title") or entry.get("title") or ""
                track_num = inner.get("trackNumber") or entry.get("trackNumber") or 0
                artists_raw = inner.get("artists") or entry.get("artists") or []
                artists = [
                    {
                        "id": str(a.get("id")) if a.get("id") is not None else None,
                        "name": a.get("name") or "",
                    }
                    for a in artists_raw
                    if isinstance(a, dict)
                ]
                credits_raw = entry.get("credits") or inner.get("credits") or []
                credits: list[dict] = []
                for row in credits_raw:
                    if not isinstance(row, dict):
                        continue
                    role = row.get("type") or ""
                    if not role:
                        continue
                    contributors = [
                        {
                            "name": c.get("name") or "",
                            "id": str(c["id"]) if c.get("id") is not None else None,
                        }
                        for c in (row.get("contributors") or [])
                        if isinstance(c, dict) and c.get("name")
                    ]
                    if contributors:
                        credits.append({"role": role, "contributors": contributors})
                out.append(
                    {
                        "track_id": str(track_id),
                        "track_num": int(track_num or 0),
                        "title": title,
                        "artists": artists,
                        "credits": credits,
                    }
                )
            total = payload.get("totalNumberOfItems") if isinstance(payload, dict) else None
            offset += limit
            if isinstance(total, int) and offset >= total:
                break
            if offset >= 2000:  # safety cap
                break
    except Exception:
        return []

    # Preserve track order — Tidal returns items in album order already,
    # but a client could reasonably expect trackNumber-sorted output.
    out.sort(key=lambda x: x.get("track_num") or 0)
    return out


def _artist_credits_list(artist_id: int, limit: int) -> list[dict]:
    """Shared helper that powers both the /api/artist/{id}/credits
    endpoint and the `credits` field in the main artist response.

    Tidal's `/artists/{id}/credits` endpoint is undocumented. If it
    404s or the response is unexpected, return an empty list and let
    the frontend hide the section. Never raises.
    """
    try:
        resp = tidal.session.request.request(
            "GET", f"artists/{artist_id}/credits", params={"limit": limit, "offset": 0}
        )
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return []

    raw_items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(raw_items, list):
        return []
    out: list[dict] = []
    for row in raw_items:
        if not isinstance(row, dict):
            continue
        role = row.get("role") or row.get("type") or ""
        track_data = row.get("track") or row.get("item") or {}
        track_id = track_data.get("id") if isinstance(track_data, dict) else None
        if not track_id:
            continue
        try:
            track = tidal.session.track(track_id)
        except Exception:
            continue
        if not filter_ai_tracks([track]):
            continue
        out.append({**track_to_dict(track), "role": role})
    return out


@app.get("/api/artist/{artist_id}/credits")
def artist_credits(artist_id: int, limit: int = 20) -> list[dict]:
    """List tracks where this artist is credited in any role — the
    equivalent of Tidal's artist-page "Credits" section (writer,
    producer, engineer, featured, etc.). Returns serialized Track rows
    with their role annotated so the frontend can group by role.

    The main /api/artist/{id} response already includes a `credits`
    field with this same data, so the frontend no longer hits this
    route on the normal artist page load. Kept around for any code
    path that wants a larger `limit` than the bundled default (20)
    without refetching the whole artist payload.
    """
    _require_auth()
    return _artist_credits_list(artist_id, limit)


@app.get("/api/track/{track_id}/lyrics")
def track_lyrics(track_id: int) -> dict:
    """Return lyrics for a track if Tidal has them.

    Shape: {
      "synced": [{"time": 12.3, "text": "..."}]?,  // if time-coded available
      "text": "..."?,                              // plain text fallback
    }
    """
    _require_auth()
    try:
        track = tidal.session.track(track_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    try:
        lyrics = track.lyrics()
    except Exception:
        return {"synced": None, "text": None}

    text = getattr(lyrics, "text", None) or None
    subtitles = getattr(lyrics, "subtitles", None)
    synced: Optional[list[dict]] = None
    if subtitles:
        # tidalapi exposes subtitles as an LRC-like string with [mm:ss.xx] cues.
        synced = _parse_lrc(subtitles)
    return {"synced": synced, "text": text}


def _parse_lrc(raw: str) -> list[dict]:
    import re

    out: list[dict] = []
    for line in raw.splitlines():
        m = re.match(r"\[(\d+):(\d+(?:\.\d+)?)\](.*)", line)
        if not m:
            continue
        minutes, seconds, text = m.groups()
        secs = float(seconds)
        # Reject malformed cues. A well-formed LRC line has seconds in
        # [0, 60); anything else is either a metadata tag ([ar:…]) that
        # didn't match our regex, or a corrupted line — silently skipping
        # is safer than mis-seeking the user five minutes into a track.
        if secs >= 60:
            continue
        t = int(minutes) * 60 + secs
        stripped = text.strip()
        if stripped:
            out.append({"time": t, "text": stripped})
    return out


@app.get("/api/track/{track_id}/radio")
def track_radio(track_id: int) -> list[dict]:
    """Tracks similar to this one — Tidal's 'Track Radio' seed expansion."""
    _require_auth()
    try:
        track = tidal.session.track(track_id)
        radio = track.get_track_radio()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return [track_to_dict(t) for t in filter_ai_tracks(radio)]


@app.get("/api/mixes")
def my_mixes() -> list[dict]:
    """The user's personalized mixes (Daily Mix 1/2/3, Discovery Mix, etc.).

    `session.mixes()` returns a Page object whose categories each contain
    a list of Mix items. We flatten into a single list so the Home row
    doesn't have to care about Tidal's category grouping.
    """
    _require_auth()
    try:
        page = tidal.session.mixes()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    out: list[dict] = []
    seen: set[str] = set()
    for category in getattr(page, "categories", []) or []:
        items = getattr(category, "items", None) or []
        for item in items:
            serialized = _serialize_page_item(item)
            if not serialized or serialized.get("kind") != "mix":
                continue
            mix_id = serialized.get("id") or ""
            if not mix_id or mix_id in seen:
                continue
            seen.add(mix_id)
            out.append(serialized)
    return out


@app.get("/api/mix/{mix_id}")
def mix_detail(mix_id: str) -> dict:
    """Return a Tidal mix (playlist-like collection) with its tracks."""
    _require_auth()
    cache_key = f"mix:{mix_id}"
    cached = _lookup_detail_cache(cache_key)
    if cached is not None:
        return cached
    try:
        mix = tidal.session.mix(mix_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    tracks = [track_to_dict(t) for t in filter_ai_tracks(_mix_tracks(mix_id, mix))]
    result = {
        "kind": "mix",
        "id": mix_id,
        "name": _mix_display_name(
            getattr(mix, "title", None), getattr(mix, "description", None)
        ),
        "subtitle": getattr(mix, "sub_title", None) or "",
        "cover": _first(lambda: mix.image(640)) or _first(lambda: mix.image(480)),
        "tracks": tracks,
    }
    _store_detail_cache(cache_key, result)
    return result


def _mix_tracks(mix_id: str, mix) -> list:
    """A mix's tracks, in order, with their ISRCs.

    tidalapi builds a Mix from Tidal's `pages/mix`, whose track entries
    leave out `isrc`, so every mix track came back with none and the
    page had nothing to look Spotify playcounts up by. Tidal's
    `mixes/{id}/items` returns the same tracks with full metadata, ISRC
    included, so the tracks come from there; the mix's title and cover
    still come from `mix`.

    Falls back to `mix.items()` when the raw fetch fails (auth expired,
    rate limit, network drop): the tracks are complete apart from ISRCs,
    so the page still loads and plays, just without playcounts.
    """
    out: list = []
    page_size = 100
    offset = 0
    while True:
        try:
            resp = tidal.session.request.request(
                "GET",
                f"mixes/{mix_id}/items",
                params={"limit": page_size, "offset": offset},
            )
            payload = resp.json()
        except Exception as exc:
            print(
                f"[mix] items fetch failed for {mix_id}: {exc!r}; "
                "using the page's tracks, which have no ISRCs",
                flush=True,
            )
            try:
                items = list(mix.items())
            except Exception:
                items = []
            return [it for it in items if type(it).__name__ == "Track"]

        items = payload.get("items") or []
        if not items:
            break
        for entry in items:
            if (entry or {}).get("type") != "track":
                continue
            raw = entry.get("item")
            if not raw:
                continue
            try:
                out.append(tidal.session.parse_track(raw))
            except Exception as exc:  # noqa: BLE001 — skip one bad row, keep the mix
                print(f"[mix] skipped an unparseable track in {mix_id}: {exc!r}", flush=True)
        offset += len(items)
        total = payload.get("totalNumberOfItems")
        if total is None or offset >= int(total):
            break
    return out


def _fetch_playlist_items_with_added_at(
    playlist_id: str, playlist
) -> list[dict]:
    """Walk Tidal's playlist /items endpoint and merge each track's
    `created` timestamp (when the user added it to the playlist) into
    the track dict.

    tidalapi's `Playlist.tracks()` parses the raw response into Track
    objects and drops the per-item wrapper, so `dateAdded` is
    inaccessible through the regular path. We make the same request
    by hand here so the playlist-detail page can offer "Recently
    added" as a sort option (matching what we already have for liked
    albums / tracks). Pages 100 items at a time — same limit
    tidalapi uses internally.

    `playlist` is the already-fetched tidalapi Playlist object. We
    take it as a parameter (instead of looking it up) so the caller's
    one `tidal.session.playlist(id)` call stays the only one — the
    detail endpoint's cache + tests expect a single lookup per call.

    Returns a list of `track_to_dict` shapes with an extra `added_at`
    field (ISO timestamp string, null when Tidal didn't return one).
    Falls back to `playlist.tracks()` when the raw fetch fails so the
    page still renders.
    """
    out: list[dict] = []
    page_size = 100
    offset = 0
    while True:
        try:
            resp = tidal.session.request.request(
                "GET",
                f"playlists/{playlist_id}/items",
                params={"limit": page_size, "offset": offset},
            )
            payload = resp.json()
        except Exception:
            # Raw endpoint failed (auth expired / rate limit /
            # network drop). Fall back to the plain tracks() path so
            # the page still loads without added_at.
            try:
                tracks = list(playlist.tracks())
            except Exception:
                tracks = []
            return [
                {**track_to_dict(t), "added_at": None}
                for t in filter_ai_tracks(tracks)
            ]

        items = payload.get("items") or []
        if not items:
            break
        for entry in items:
            raw = (entry or {}).get("item")
            if not raw:
                continue
            try:
                # tidalapi's parser converts a raw track dict into a
                # Track. We reuse it here so track_to_dict stays the
                # single source of truth for the response shape.
                track_obj = tidal.session.parse_track(raw)
            except Exception:
                continue
            if not filter_ai_tracks([track_obj]):
                continue
            track_dict = track_to_dict(track_obj)
            created = (entry or {}).get("created")
            track_dict["added_at"] = str(created) if created else None
            out.append(track_dict)
        if len(items) < page_size:
            break
        offset += page_size
    return out


@app.get("/api/playlist/{playlist_id}")
def playlist_detail(playlist_id: str) -> dict:
    _require_auth()
    cache_key = f"playlist:{playlist_id}"
    cached = _lookup_detail_cache(cache_key)
    if cached is not None:
        return cached
    try:
        playlist = tidal.session.playlist(playlist_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    try:
        tracks = _fetch_playlist_items_with_added_at(playlist_id, playlist)
    except Exception:
        # Top-level safety net: any unexpected failure in the
        # raw-items path falls back to an empty list so the page
        # still renders the header and the user can retry.
        tracks = []
    result = {
        **playlist_to_dict(playlist),
        "tracks": tracks,
    }
    _store_detail_cache(cache_key, result)
    return result


# ---------------------------------------------------------------------------
# Downloads
# ---------------------------------------------------------------------------


class DownloadRequest(BaseModel):
    kind: str  # track | album | playlist
    id: str
    quality: Optional[str] = None  # tidalapi Quality enum name, e.g. "high_lossless"


class UrlDownloadRequest(BaseModel):
    url: str
    quality: Optional[str] = None


@app.post("/api/downloads/url")
def enqueue_from_url(req: UrlDownloadRequest) -> dict:
    _require_auth()
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL is empty")
    try:
        tidal.parse_url(url)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    downloader.submit(url, quality=req.quality)
    return {"ok": True}


class RevealRequest(BaseModel):
    path: str


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


@app.post("/api/reveal")
def reveal_in_finder(req: RevealRequest) -> dict:
    _require_local_access()
    try:
        target = Path(req.path).expanduser().resolve(strict=True)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="File not found")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Confine reveals to the configured output directories. Prevents
    # the endpoint from being abused to poke around the user's whole
    # filesystem. Both the audio output_dir and the video videos_dir
    # are allowed — the latter is often a different path (~/Movies
    # vs. ~/Music) so we have to include it or video reveals would
    # 403.
    allowed_roots: list[Path] = []
    for _d in (settings.output_dir, settings.videos_dir):
        try:
            allowed_roots.append(Path(_d).expanduser().resolve())
        except (FileNotFoundError, RuntimeError, OSError):
            continue
    if not any(_is_within(target, root) for root in allowed_roots):
        raise HTTPException(status_code=403, detail="Path is outside the downloads folder")

    # Detach the reveal process so it doesn't leave zombies each time a
    # user clicks "Show in Finder". `open`/`xdg-open`/`explorer` all return
    # near-instantly, and without start_new_session + DEVNULL the parent
    # keeps defunct children around until it reaps SIGCHLD. Redirecting
    # stdio also keeps GUI error spam out of the server log.
    _popen_kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "start_new_session": True,
    }
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(target)], **_popen_kwargs)
        elif sys.platform.startswith("linux"):
            subprocess.Popen(["xdg-open", str(target.parent)], **_popen_kwargs)
        elif sys.platform.startswith("win"):
            subprocess.Popen(["explorer", "/select,", str(target)], **_popen_kwargs)
        else:
            raise HTTPException(status_code=501, detail=f"Unsupported platform: {sys.platform}")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"ok": True}


_STREAMABLE_QUALITIES = {"low_96k", "low_320k", "high_lossless", "hi_res_lossless"}


def _resolve_stream_sources(
    track_id: int, quality: str
) -> tuple[list[str], Optional[str]]:
    """Return (urls, ext_hint) for a track.

    * Device-code sessions return a single progressive URL.
    * PKCE sessions return a manifest whose `urls` list is either one
      progressive URL (BTS) or many per-segment URLs (DASH). DASH
      segments are byte-concatenable — the downloader already relies on
      this — so the caller can either redirect (1 URL) or stream the
      concatenated bytes back (multi-segment).
    """
    key = (track_id, quality)
    now = time.monotonic()
    with _manifest_cache_lock:
        cached = _manifest_cache.get(key)
        if cached and (now - cached[0]) < _MANIFEST_CACHE_TTL:
            return (list(cached[1]), cached[2])

    try:
        track = tidal.session.track(track_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"{type(exc).__name__}: {exc}")

    def _fetch_once() -> tuple[list[str], Optional[str]]:
        if getattr(tidal.session, "is_pkce", False):
            stream = track.get_stream()
            manifest = stream.get_stream_manifest()
            if getattr(manifest, "is_encrypted", False):
                # Encrypted streams would need per-segment decryption
                # keys we don't have — refuse rather than stream noise.
                raise HTTPException(
                    status_code=415,
                    detail="Encrypted stream — not playable in the browser.",
                )
            urls = [u for u in list(manifest.urls or []) if u]
            ext = getattr(manifest, "file_extension", None)
            return (urls, ext)
        url = track.get_url()
        return ([url] if url else [], None)

    with downloader.quality_lock:
        original = tidal.session.config.quality
        try:
            tidal.session.config.quality = tidalapi.Quality[quality]
            try:
                urls, ext = _fetch_once()
            except HTTPException:
                raise
            except Exception as exc:
                # Tidal occasionally 5xxs or times out under load — one
                # retry turns a lot of transient 502s into successes
                # without masking real failures for long.
                logger.warning(
                    "stream resolve retry for track_id=%s quality=%s: %s: %s",
                    track_id, quality, type(exc).__name__, exc,
                )
                try:
                    urls, ext = _fetch_once()
                except HTTPException:
                    raise
                except Exception as exc2:
                    logger.error(
                        "stream resolve failed for track_id=%s quality=%s\n%s",
                        track_id, quality, traceback.format_exc(),
                    )
                    raise HTTPException(
                        status_code=502,
                        detail=f"{type(exc2).__name__}: {exc2}",
                    )
            with _manifest_cache_lock:
                _manifest_cache[key] = (time.monotonic(), list(urls), ext)
            return (urls, ext)
        finally:
            tidal.session.config.quality = original


def _resolve_stream_url(track_id: int, quality: str) -> str:
    """Single-URL variant for endpoints that redirect (e.g. /api/preview).
    Errors 415 on multi-segment manifests — callers that need to handle
    DASH should use `_resolve_stream_sources` directly."""
    import time

    key = (track_id, quality)
    now = time.monotonic()
    with _preview_cache_lock:
        cached = _preview_cache.get(key)
        if cached and (now - cached[0]) < _PREVIEW_CACHE_TTL:
            return cached[1]

    urls, _ext = _resolve_stream_sources(track_id, quality)
    if len(urls) == 0:
        raise HTTPException(status_code=502, detail="Tidal returned no stream URL")
    if len(urls) > 1:
        raise HTTPException(
            status_code=415,
            detail=(
                "This quality isn't streamable via redirect. "
                "Use /api/play which concats segments server-side."
            ),
        )
    url = urls[0]
    if not url:
        raise HTTPException(status_code=502, detail="Tidal returned no stream URL")
    with _preview_cache_lock:
        _preview_cache[key] = (now, url)
    return url


# Maps the manifest's file_extension hint to the Content-Type the browser
# needs to dispatch the concatenated bytes to the right decoder. Lossless
# via PKCE usually comes back as "flac"; m4a covers AAC in MP4.
_EXT_TO_MIME = {
    "flac": "audio/flac",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "mp3": "audio/mpeg",
    "aac": "audio/aac",
}


def _mime_for_stream(ext: Optional[str], quality: str) -> str:
    """Pick the right Content-Type for a multi-segment stream. Falls back
    to the quality tier when the manifest doesn't return a usable
    extension hint — Lossless/Max are always FLAC, Low is AAC. Serving
    the wrong MIME makes `<audio>` treat FLAC as MP3 and the scrub bar
    falls apart."""
    if ext:
        norm = ext.lower().lstrip(".")
        if norm in _EXT_TO_MIME:
            return _EXT_TO_MIME[norm]
    if quality in ("high_lossless", "hi_res_lossless"):
        return "audio/flac"
    return "audio/mp4"


def _fetch_segment(url: str) -> bytes:
    """Download a single DASH segment to memory. Segments are small
    (typically 200-800 KB) so in-memory is fine, and keeping each one
    whole lets us run the fetches in parallel and then write them to
    disk in the right order."""
    with SESSION.get(url, stream=True, timeout=30) as resp:
        resp.raise_for_status()
        chunks: list[bytes] = []
        for chunk in resp.iter_content(chunk_size=65536):
            if chunk:
                chunks.append(chunk)
        return b"".join(chunks)


# Bounded so we don't open a hundred parallel sockets to Tidal's CDN on a
# long track — 16 keeps the pipe saturated without being abusive.
_STREAM_FETCH_WORKERS = 16


def _probe_segment_size(url: str) -> int:
    """Probe a single segment's byte length via HEAD. Tidal's CDN
    honors HEAD on signed segment URLs and returns Content-Length, so
    this is much cheaper than a full GET — the response has no body."""
    resp = SESSION.head(url, timeout=10, allow_redirects=True)
    resp.raise_for_status()
    cl = resp.headers.get("Content-Length")
    if cl and cl.isdigit():
        return int(cl)
    # Some CDNs strip Content-Length on HEAD. Fall back to a 1-byte
    # Range GET: the Content-Range header carries the total size.
    with SESSION.get(
        url, headers={"Range": "bytes=0-0"}, stream=True, timeout=10
    ) as r:
        r.raise_for_status()
        cr = r.headers.get("Content-Range") or ""
        if "/" in cr:
            total = cr.rsplit("/", 1)[1].strip()
            if total.isdigit():
                return int(total)
        cl2 = r.headers.get("Content-Length")
        if cl2 and cl2.isdigit():
            return int(cl2)
    raise RuntimeError("no size header from segment probe")


def _probe_total_bytes(urls: list[str]) -> Optional[int]:
    """Sum segment byte sizes via parallel HEAD probes so we can set
    Content-Length on the streaming response — without it, browsers
    see duration=Infinity and the scrub bar goes dead. Runs with a
    larger pool than the fetcher because probes are tiny; the whole
    phase typically finishes in one round-trip's worth of time.

    Returns None on any probe failure; caller streams without
    Content-Length and accepts the scrub-bar degradation rather than
    failing the play outright.
    """
    if not urls:
        return None
    workers = min(_STREAM_FETCH_WORKERS * 2, max(1, len(urls)))
    try:
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="stream-probe"
        ) as pool:
            sizes = list(pool.map(_probe_segment_size, urls))
        return sum(sizes)
    except Exception as exc:
        logger.warning(
            "segment size probe failed, streaming without Content-Length: %s: %s",
            type(exc).__name__, exc,
        )
        return None


def _multisegment_suffix(ext: Optional[str], quality: str) -> str:
    if ext:
        norm = ext.lower().lstrip(".")
        if norm:
            return "." + norm
    return ".flac" if quality in ("high_lossless", "hi_res_lossless") else ".m4a"


def _build_streaming_response(
    track_id: int, quality: str, urls: list[str], ext: Optional[str]
) -> StreamingResponse:
    """Stream a multi-segment DASH track to the client in order *as*
    segments are fetched — first byte goes out after ~one segment's
    worth of latency instead of waiting for the entire track to buffer.
    Writes the full track to a temp file in parallel, then installs it
    in the stream cache on successful completion so subsequent plays
    (which hit the cache) get FileResponse with Range/seek.

    Tidal's DASH FLAC segments are byte-joinable — the first segment
    carries STREAMINFO — so a plain concat produces a valid FLAC that
    `<audio>` can decode progressively.
    """
    import tempfile

    key = (track_id, quality)
    mime = _mime_for_stream(ext, quality)
    suffix = _multisegment_suffix(ext, quality)

    tmp = tempfile.NamedTemporaryFile(
        delete=False, suffix=suffix, prefix="tidal-stream-"
    )
    tmp_path = Path(tmp.name)
    tmp.close()

    # Probe segment sizes in parallel BEFORE starting full fetches so
    # we can advertise Content-Length on the response. HEAD probes are
    # tiny — the whole phase typically adds one HTTP round-trip of
    # latency before first byte (say 100-250 ms) but gives the browser
    # a finite duration so the scrub bar displays correctly.
    total_bytes = _probe_total_bytes(urls)

    workers = min(_STREAM_FETCH_WORKERS, max(1, len(urls)))
    pool = ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="stream-fetch"
    )
    # Submit all fetches up front. The pool processes 16 at a time, so
    # by the time the client reads segment N the next 15 are already
    # downloaded or in flight — yielding each .result() in order is
    # near-instant once the first segment lands.
    futures = [pool.submit(_fetch_segment, u) for u in urls]

    def gen():
        completed = False
        try:
            with open(tmp_path, "wb") as f:
                for fut in futures:
                    chunk = fut.result()
                    f.write(chunk)
                    yield chunk
            completed = True
        except Exception:
            logger.error(
                "stream segment fetch failed for track_id=%s quality=%s\n%s",
                track_id, quality, traceback.format_exc(),
            )
            raise
        finally:
            for fut in futures:
                fut.cancel()
            pool.shutdown(wait=False)
            if completed:
                _install_stream_cache(key, tmp_path, mime)
            else:
                # Client disconnected mid-stream, or a segment fetch
                # errored — discard the partial tempfile.
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass

    headers = {"Cache-Control": "no-store, private"}
    if total_bytes is not None:
        # Preserves a finite `<audio>.duration` and drives the scrub
        # bar on first play. We don't set Accept-Ranges: bytes — this
        # response can't honor Range, so advertising range support
        # would let the browser issue seeks we can't serve; the scrub
        # bar still displays, seek just restarts from 0 until the
        # cache warms (subsequent plays go through FileResponse).
        headers["Content-Length"] = str(total_bytes)
    return StreamingResponse(
        gen(),
        media_type=mime,
        headers=headers,
    )


def _pick_stream_quality(requested: Optional[str]) -> str:
    """Resolve the effective streaming quality. All four PKCE-reachable
    tiers (low_96k / low_320k / high_lossless / hi_res_lossless) are
    streamable in-browser via the DASH segment-concat path. Anything
    else (legacy/unknown token) falls back to high_lossless. None falls
    back to AAC 320 which every browser can play without question and
    is the cheapest bandwidth default."""
    if not requested:
        return "low_320k"
    q = requested.lower()
    if q not in _STREAMABLE_QUALITIES:
        return "high_lossless"
    return q


@app.get("/api/preview/{track_id}")
def preview_stream(track_id: int, quality: Optional[str] = None) -> RedirectResponse:
    """Redirect to a Tidal stream URL at the requested quality. Defaults
    to AAC 320 if no quality is supplied (every browser plays it). The
    URL is signed and short-lived, so we send no-store to keep proxies
    from caching the redirect past the signed URL's TTL."""
    _require_auth()
    q = _pick_stream_quality(quality)
    return RedirectResponse(
        _resolve_stream_url(track_id, q),
        status_code=307,
        headers={"Cache-Control": "no-store, private"},
    )


@app.get("/api/play/{track_id}")
def play_track(track_id: int, quality: Optional[str] = None):
    """Unified playback endpoint: serves the local file at full quality if
    we have one for this Tidal track, otherwise falls back to the Tidal
    stream. FileResponse emits Range-capable headers so the browser can
    seek without buffering the whole file. Accepts an optional `quality`
    for the streaming path.

    For PKCE sessions, Lossless can come back as a multi-segment DASH
    manifest. Rather than rejecting it (which would strand the user at
    320k AAC), we concatenate the segments on the fly — Tidal's FLAC
    DASH segments are byte-joinable into a valid single file, same
    trick the downloader uses. Seek is unavailable while buffering
    since we're streaming, not serving a known-length file.
    """
    # Local files are playable without auth when offline mode is on;
    # streaming still requires a live Tidal session.
    _require_local_access()
    local = local_index.get(str(track_id))
    if local is not None:
        return FileResponse(str(local))
    if not _is_logged_in():
        raise HTTPException(status_code=401, detail="Not authenticated")
    q = _pick_stream_quality(quality)

    # Fast path: if a recent play already buffered this track+quality,
    # serve the cached file with FileResponse — Content-Length and
    # Range/seek work, and we skip both the manifest fetch and the
    # segment downloads entirely. Browsers fire lots of Range requests
    # (every scrub-seek, every pause/resume), so this is the hot path
    # after a track's been played once.
    cache_hit = _lookup_stream_cache((track_id, q))
    if cache_hit is not None:
        path, mime = cache_hit
        return FileResponse(
            str(path),
            media_type=mime,
            headers={"Cache-Control": "no-store, private"},
        )

    urls, ext = _resolve_stream_sources(track_id, q)
    if not urls:
        raise HTTPException(status_code=502, detail="Tidal returned no stream URL")
    if len(urls) == 1:
        # Single URL — redirect so the browser gets Range/seek straight
        # from the Tidal CDN. Also warm the preview cache so a repeat
        # request within the TTL skips the session lock.
        with _preview_cache_lock:
            _preview_cache[(track_id, q)] = (time.monotonic(), urls[0])
        return RedirectResponse(
            urls[0],
            status_code=307,
            headers={"Cache-Control": "no-store, private"},
        )
    # Multi-segment, first play — stream segments to the client as they
    # arrive (fast first-byte), and tee to a temp file that we install
    # in the cache on successful completion so the NEXT play hits the
    # seekable FileResponse path above.
    return _build_streaming_response(track_id, q, urls, ext)


@app.get("/api/downloaded")
def downloaded_ids() -> dict:
    """Return the set of Tidal track IDs the local index knows about.

    Frontend calls this once on boot and then updates live via the
    `downloaded` SSE event type.
    """
    _require_local_access()
    return {"ids": sorted(local_index.ids())}


_QUALITY_ORDER_SERVER = [
    "low_96k",
    "low_320k",
    "high_lossless",
    "hi_res_lossless",
]


def _clamp_quality_to_subscription(requested: Optional[str]) -> Optional[str]:
    """Downgrade `requested` to the highest tier the account actually
    supports. Without this, a user whose UI offers 'Max' (e.g. a stale
    cached list from before the subscription filter shipped) would hit
    an inevitable 401 from Tidal's /urlpostpaywall endpoint. Silent
    downgrade is much better than a cryptic auth error the user can't
    do anything about.
    """
    if not requested:
        return requested
    max_quality = tidal.get_max_quality()
    if not max_quality:
        return requested
    try:
        req_idx = _QUALITY_ORDER_SERVER.index(requested)
        max_idx = _QUALITY_ORDER_SERVER.index(max_quality)
    except ValueError:
        return requested
    if req_idx <= max_idx:
        return requested
    print(
        f"[quality] clamping {requested!r} -> {max_quality!r} "
        "(subscription ceiling)",
        file=sys.stderr,
        flush=True,
    )
    return max_quality


def _resolve_quality(req_quality: Optional[str]) -> Optional[str]:
    """Resolve the effective per-item quality.

    Explicit request wins (clamped to subscription). Otherwise use the
    highest tier the subscription allows — the UI forces an explicit
    pick on every download now, so this fallback only fires for
    callers that genuinely want "just give me the best" (bulk flows
    like Download-All, folder-level download actions).
    """
    if req_quality:
        return _clamp_quality_to_subscription(req_quality)
    return _clamp_quality_to_subscription("hi_res_lossless")


def _looks_like_401(exc: Exception) -> bool:
    """Best-effort detection of a Tidal auth error. tidalapi wraps these
    as requests.HTTPError with .response.status_code == 401, or sometimes
    surfaces them as RuntimeError whose str() contains '401'."""
    resp = getattr(exc, "response", None)
    if resp is not None and getattr(resp, "status_code", None) in (401, 403):
        return True
    msg = str(exc)
    return "401" in msg or "Unauthorized" in msg


def _fetch_tidal_object(kind: str, obj_id: str):
    """Fetch a track/album/playlist, retrying once on auth failure.

    tidalapi only auto-refreshes when the 401 body contains the exact
    string 'The token has expired.' — Tidal's real responses don't
    always match, so a stale access token surfaces as a raw 401 to the
    user. We explicitly force a refresh and retry once before giving up.
    """
    def _call():
        if kind == "track":
            return tidal.session.track(int(obj_id))
        if kind == "album":
            return tidal.session.album(int(obj_id))
        if kind == "playlist":
            return tidal.session.playlist(obj_id)
        raise HTTPException(status_code=400, detail=f"Unsupported kind: {kind}")

    try:
        return _call()
    except HTTPException:
        raise
    except Exception as exc:
        print(
            f"[download] {kind}/{obj_id} initial fetch failed: {exc!r}",
            file=sys.stderr,
            flush=True,
        )
        if _looks_like_401(exc):
            if tidal.force_refresh():
                _invalidate_auth_cache()
                return _call()
            # Refresh didn't work — the refresh token itself is dead.
            # Invalidate the cached auth state so the next /auth/status
            # call returns logged_in=false and the frontend bounces to
            # the Login screen automatically.
            _invalidate_auth_cache()
            raise HTTPException(
                status_code=401,
                detail="Tidal session expired. Please log out and log back in.",
            )
        raise


@app.post("/api/downloads")
def enqueue_download(req: DownloadRequest) -> dict:
    _require_auth()
    resolved_quality = _resolve_quality(req.quality)
    print(
        f"[api/downloads] enqueue kind={req.kind} id={req.id} "
        f"req_quality={req.quality!r} resolved={resolved_quality!r}",
        file=sys.stderr,
        flush=True,
    )
    try:
        obj = _fetch_tidal_object(req.kind, req.id)
    except HTTPException:
        raise
    except Exception as exc:
        print(
            f"[api/downloads] _fetch_tidal_object FAILED kind={req.kind} "
            f"id={req.id} exc={exc!r}",
            file=sys.stderr,
            flush=True,
        )
        raise HTTPException(status_code=404, detail=str(exc))
    downloader.submit_object(obj, req.kind, quality=resolved_quality)
    return {"ok": True}


class BulkDownloadItem(BaseModel):
    kind: str  # track | album | playlist
    id: str


class BulkDownloadRequest(BaseModel):
    items: list[BulkDownloadItem]
    quality: Optional[str] = None


@app.post("/api/downloads/bulk")
def enqueue_bulk(req: BulkDownloadRequest) -> dict:
    """Enqueue many items without blocking the request thread.

    Each item requires a Tidal lookup (e.g. `session.track(id)`), which is
    a synchronous HTTP round-trip. For a 1000-track "download all liked
    songs" batch, doing those lookups serially in the request handler
    would hold the HTTP connection open for minutes and pin a FastAPI
    worker thread. Instead we hand the list to a background thread that
    submits items as each lookup completes; the downloader is already
    async-friendly via the SSE broker so the UI sees items appear live.
    """
    _require_auth()
    if not req.items:
        return {"submitted": 0}
    quality = _resolve_quality(req.quality)
    items_snapshot = list(req.items)  # copy before leaving the request scope

    def _enqueue_batch() -> None:
        for item in items_snapshot:
            try:
                obj = _fetch_tidal_object(item.kind, item.id)
                downloader.submit_object(obj, item.kind, quality=quality)
            except Exception:
                # Individual failures don't abort the batch. The download
                # never materializes, so the user simply sees fewer items
                # in the queue than they asked for.
                continue

    _BULK_EXECUTOR.submit(_enqueue_batch)
    return {"submitted": len(items_snapshot)}


@app.get("/api/downloads")
def list_downloads() -> list[dict]:
    _require_local_access()
    return [item_to_dict(i) for i in broker.snapshot()]


class RetryRequest(BaseModel):
    quality: Optional[str] = None


@app.post("/api/downloads/{item_id}/retry")
def retry_download(
    item_id: str,
    req: RetryRequest = Body(default_factory=RetryRequest),
) -> dict:
    """Retry a failed item. `quality` in the body optionally overrides the
    original item's quality — useful when a hi-res download failed because
    of a subscription tier and the user wants to step down. Body itself is
    optional: `Body(default_factory=...)` accepts an empty POST as well as
    `{"quality": "high_lossless"}`."""
    _require_auth()
    item = broker.get(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    downloader.retry(item, quality=_resolve_quality(req.quality))
    return {"ok": True}


@app.delete("/api/downloads/completed")
def clear_completed() -> dict:
    _require_local_access()
    broker.clear_completed()
    return {"ok": True}


@app.delete("/api/downloads/active")
def cancel_all_active() -> dict:
    """Cancel every non-terminal item in one shot. Used by the 'Cancel
    all' button on the Downloads page when the user wants to abandon a
    large queue without clicking each row individually."""
    _require_local_access()
    from app.downloader import DownloadStatus as _DS

    terminal = {_DS.COMPLETE, _DS.FAILED}
    targets = [i.item_id for i in broker.snapshot() if i.status not in terminal]
    for iid in targets:
        downloader.cancel(iid)
    return {"cancelled": len(targets)}


@app.delete("/api/downloads/{item_id}")
def cancel_download(item_id: str) -> dict:
    """Cancel a single in-flight or pending download. No-op (still 200)
    if the item is already terminal or unknown — the UI can fire this
    optimistically without pre-checking."""
    _require_local_access()
    downloader.cancel(item_id)
    return {"ok": True}


@app.get("/api/downloads/state")
def download_state() -> dict:
    _require_local_access()
    return {"paused": downloader.paused}


@app.post("/api/downloads/pause")
def pause_downloads() -> dict:
    _require_auth()
    downloader.pause()
    return {"paused": True}


@app.post("/api/downloads/resume")
def resume_downloads() -> dict:
    _require_auth()
    downloader.resume()
    return {"paused": False}


@app.get("/api/downloads/stats")
def download_stats() -> dict:
    """Aggregate size + file count of audio files under the configured
    output directory. Used by the Downloads page to show a "4.2 GB,
    312 files" header so the user can see at a glance how much they've
    pulled down.

    Walks the tree lazily with ``os.scandir`` (faster than rglob for
    large libraries) and only counts files with audio extensions to
    avoid inflating totals with stray cover art or .part files."""
    _require_local_access()
    import os

    root = Path(settings.output_dir).expanduser()
    total_bytes = 0
    file_count = 0
    if root.is_dir():
        # Iterative DFS — recursion would blow the stack on deep trees
        # and rglob() is ~4x slower on Windows in practice.
        stack: list[Path] = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                ext = os.path.splitext(entry.name)[1].lower()
                                if ext in _AUDIO_EXTENSIONS:
                                    total_bytes += entry.stat().st_size
                                    file_count += 1
                        except OSError:
                            continue
            except OSError:
                continue
    return {
        "output_dir": str(root),
        "total_bytes": total_bytes,
        "file_count": file_count,
    }


# ---------------------------------------------------------------------------
# Quality catalog — canonical list with bitrate/codec labels for the UI
# ---------------------------------------------------------------------------


QUALITIES = [
    {
        "value": "low_96k",
        "label": "Low",
        "codec": "AAC",
        "bitrate": "96 kbps",
        "description": "Data-saver streaming.",
    },
    {
        "value": "low_320k",
        "label": "Medium",
        "codec": "AAC",
        "bitrate": "320 kbps",
        "description": "Standard streaming.",
    },
    {
        "value": "high_lossless",
        "label": "High",
        "codec": "FLAC",
        "bitrate": "1411 kbps",
        "description": "Lossless (16-bit, 44.1 kHz).",
    },
    {
        "value": "hi_res_lossless",
        "label": "Max",
        "codec": "FLAC",
        "bitrate": "up to 9216 kbps",
        "description": "Up to 24-bit, 192 kHz.",
    },
]


@app.get("/api/subscription")
def subscription_status() -> dict:
    """The user's Tidal subscription tier in the form the UI needs to
    decide whether to enable the Download buttons.

    `tier` is one of:
      - "max"      — HiFi Plus / Max, hi-res FLAC available
      - "lossless" — HiFi, 16-bit FLAC available
      - "lossy"    — Free / ad-supported, only 96k or 320k AAC
      - "unknown"  — subscription endpoint failed; assume capable so
                     we don't lock the user out on a transient error

    `can_download` is True for "lossless" and "max" (and the
    optimistic "unknown") because Tideway is built around lossless+
    downloads. Lossy-only accounts still get a "look, but no
    download" experience with an explanatory tooltip.
    """
    _require_local_access()
    if not _is_logged_in():
        return {
            "tier": "unknown",
            "can_download": False,
            "reason": "Sign in to Tidal to check subscription status.",
        }
    max_quality = tidal.get_max_quality()
    if max_quality is None:
        return {
            "tier": "unknown",
            "can_download": True,
            "reason": None,
        }
    if max_quality == "hi_res_lossless":
        return {"tier": "max", "can_download": True, "reason": None}
    if max_quality == "high_lossless":
        return {"tier": "lossless", "can_download": True, "reason": None}
    return {
        "tier": "lossy",
        "can_download": False,
        "reason": (
            "Tideway downloads need a Tidal HiFi or HiFi Plus subscription. "
            "Your current tier streams lossy audio only."
        ),
    }


@app.get("/api/qualities")
def list_qualities() -> list[dict]:
    _require_local_access()
    # Filter to the qualities the account can actually stream. Without
    # this, the UI offers e.g. "Max (hi-res)" to HiFi-tier users and
    # every download at that quality 401s. If the subscription lookup
    # fails (network, stale token), fall back to the full list rather
    # than hide options the user might actually have.
    max_quality = tidal.get_max_quality()
    if not max_quality:
        print(
            "[api/qualities] max_quality unknown — returning full list",
            file=sys.stderr,
            flush=True,
        )
        return QUALITIES
    try:
        ceiling = _QUALITY_ORDER_SERVER.index(max_quality)
    except ValueError:
        print(
            f"[api/qualities] unrecognized max_quality {max_quality!r} — "
            "returning full list",
            file=sys.stderr,
            flush=True,
        )
        return QUALITIES
    allowed = set(_QUALITY_ORDER_SERVER[: ceiling + 1])
    filtered = [q for q in QUALITIES if q["value"] in allowed]
    print(
        f"[api/qualities] max={max_quality} allowed={sorted(allowed)} "
        f"returned={[q['value'] for q in filtered]}",
        file=sys.stderr,
        flush=True,
    )
    return filtered


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


class SettingsPayload(BaseModel):
    output_dir: Optional[str] = None
    videos_dir: Optional[str] = None
    local_library_folders: Optional[list[str]] = None
    filename_template: Optional[str] = None
    create_album_folders: Optional[bool] = None
    album_folder_includes_artist: Optional[bool] = None
    skip_existing: Optional[bool] = None
    concurrent_downloads: Optional[int] = None
    offline_mode: Optional[bool] = None
    notify_on_complete: Optional[bool] = None
    notify_on_track_change: Optional[bool] = None
    exclusive_mode: Optional[bool] = None
    force_volume: Optional[bool] = None
    continue_playing_after_queue_ends: Optional[bool] = None
    pause_on_other_device: Optional[bool] = None
    explicit_content_preference: Optional[str] = None
    hide_ai_content: Optional[bool] = None
    ai_filter_notice_ack: Optional[bool] = None
    album_recommendations_enabled: Optional[bool] = None
    download_rate_limit_mbps: Optional[int] = None
    eq_mode: Optional[str] = None
    eq_active_profile_id: Optional[str] = None
    eq_bypass: Optional[bool] = None
    # `dict[str, Optional[str]]` matches the Settings field
    # exactly: device fingerprint (string) → profile id (string)
    # or `None` to mute the EQ for that device. The previous
    # `Optional[dict]` would accept arbitrary nested structures
    # via PUT /api/settings.
    eq_device_mappings: Optional[dict[str, Optional[str]]] = None
    eq_fallback_when_unmapped: Optional[str] = None
    eq_tilt_preamp_offset_db: Optional[float] = None
    eq_tilt_bass_db: Optional[float] = None
    eq_tilt_treble_db: Optional[float] = None
    crossfeed_amount: Optional[int] = None
    crossfade_duration_s: Optional[int] = None
    replaygain_mode: Optional[str] = None
    replaygain_preamp_db: Optional[float] = None
    replaygain_prevent_clipping: Optional[bool] = None
    volume: Optional[int] = None
    volume_scroll_step_pct: Optional[int] = None
    create_playlist_folders: Optional[bool] = None
    downconvert_hires_downloads: Optional[bool] = None
    cover_art_resolution: Optional[str] = None
    download_lyrics: Optional[bool] = None
    window_x: Optional[int] = None
    window_y: Optional[int] = None
    window_width: Optional[int] = None
    window_height: Optional[int] = None


@app.get("/api/settings")
def get_settings() -> dict:
    _require_local_access()
    return asdict(settings)


# Settings that decide which tracks a payload contains. Several endpoints
# apply them before caching, so the cached payload is only valid for the
# value it was built under.
_CONTENT_FILTER_SETTINGS = ("hide_ai_content", "explicit_content_preference")


def _invalidate_content_filter_caches() -> None:
    """Drop every cache holding output filtered by a content setting.

    `hide_ai_content` is applied before the album, mix and playlist
    detail payloads (`_detail_cache`), artist pages
    (`_artist_detail_cache`), Home and the other editorial pages
    (`_page_cache`) and the release feed (`_feed_cache`) are stored;
    `explicit_content_preference` before artist pages. Without this,
    flipping either setting looked like it did nothing: downloads honoured
    the new value at once, but a page already opened kept showing the old
    filtering for its full TTL — up to fifteen minutes for the feed. That
    is how #439 read the AI toggle as missing.

    Clearing everything is deliberate rather than keying each cache on
    the setting: these are rare user actions, and a missed cache under a
    keyed scheme would fail silently in exactly the way this fixes.
    """
    _invalidate_detail_cache()
    _invalidate_artist_detail_cache()
    _invalidate_page_cache()
    _invalidate_feed_cache()


@app.put("/api/settings")
def update_settings(payload: SettingsPayload) -> dict:
    _require_local_access()
    global settings
    patch = payload.model_dump(exclude_unset=True)

    # ReplayGain bounds: keep the API honest about what the audio
    # engine can actually do with these values. The UI slider clamps
    # preamp to ±10 dB, but a direct PUT with an out-of-range or
    # non-finite value would propagate through `compute_gain_db` and,
    # with clipping prevention off, blow up the audio buffer at
    # multiply time. Reject those rather than silently coerce.
    if "replaygain_mode" in patch:
        mode = patch["replaygain_mode"]
        if mode not in ("off", "track", "album"):
            raise HTTPException(
                status_code=400,
                detail="replaygain_mode must be one of 'off', 'track', 'album'",
            )
    if "replaygain_preamp_db" in patch:
        raw = patch["replaygain_preamp_db"]
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400, detail="replaygain_preamp_db must be a number"
            )
        if value != value or value in (float("inf"), float("-inf")):
            raise HTTPException(
                status_code=400, detail="replaygain_preamp_db must be finite"
            )
        if value < -10.0 or value > 10.0:
            raise HTTPException(
                status_code=400,
                detail="replaygain_preamp_db must be in [-10, 10]",
            )
        patch["replaygain_preamp_db"] = value

    if "volume_scroll_step_pct" in patch:
        step = patch["volume_scroll_step_pct"]
        if not isinstance(step, int) or not (1 <= step <= 25):
            raise HTTPException(
                status_code=400,
                detail="volume_scroll_step_pct must be an integer in [1, 25]",
            )

    if "cover_art_resolution" in patch:
        if patch["cover_art_resolution"] not in ("640", "1280", "origin"):
            raise HTTPException(
                status_code=400,
                detail="cover_art_resolution must be one of '640', '1280', 'origin'",
            )

    # Validate output_dir: must be an existing writable directory. Without
    # this, a PUT with `{"output_dir": "/"}` would quietly persist and all
    # future downloads would either fail or escape the intended sandbox.
    if "output_dir" in patch:
        raw = patch["output_dir"]
        if not isinstance(raw, str) or not raw.strip():
            raise HTTPException(status_code=400, detail="output_dir must be a non-empty string")
        resolved = Path(raw).expanduser()
        try:
            resolved = resolved.resolve(strict=True)
        except (FileNotFoundError, RuntimeError):
            raise HTTPException(status_code=400, detail=f"output_dir does not exist: {raw}")
        if not resolved.is_dir():
            raise HTTPException(status_code=400, detail=f"output_dir is not a directory: {raw}")
        # Guard against obviously-dangerous paths. Writing album folders
        # into root or system bin dirs is never what the user wants.
        forbidden = {Path("/"), Path("/etc"), Path("/bin"), Path("/usr"), Path("/sbin"), Path("/var")}
        if resolved in forbidden:
            raise HTTPException(status_code=400, detail=f"output_dir not allowed: {resolved}")
        # Writability check. A read-only path would silently persist and
        # every future download would fail with an ambiguous OS error —
        # better to reject at Save time.
        import os as _os
        if not _os.access(str(resolved), _os.W_OK):
            raise HTTPException(
                status_code=400, detail=f"output_dir is not writable: {resolved}"
            )
        patch["output_dir"] = str(resolved)
    # videos_dir — same validation as output_dir. The directory need
    # not exist yet; if it doesn't, we create it on first download
    # rather than reject the save.
    if "videos_dir" in patch:
        raw = patch["videos_dir"]
        if not isinstance(raw, str) or not raw.strip():
            raise HTTPException(status_code=400, detail="videos_dir must be a non-empty string")
        resolved = Path(raw).expanduser()
        # Reject obviously-dangerous targets even if the path doesn't
        # yet exist — we create parents on first download.
        absolute_parent = resolved.parent.resolve()
        forbidden = {Path("/"), Path("/etc"), Path("/bin"), Path("/usr"), Path("/sbin"), Path("/var")}
        if resolved.resolve() in forbidden or absolute_parent in forbidden:
            raise HTTPException(status_code=400, detail=f"videos_dir not allowed: {resolved}")
        patch["videos_dir"] = str(resolved)
    # Library folders are only read, so unlike output_dir they need not
    # be writable, and need not exist right now either: a NAS share that
    # isn't mounted yet is a valid folder to add. Paths are normalised
    # and de-duplicated so the scan and the list in Settings agree.
    if "local_library_folders" in patch:
        raw_folders = patch["local_library_folders"]
        if not isinstance(raw_folders, list):
            raise HTTPException(status_code=400, detail="local_library_folders must be a list")
        folders: list[str] = []
        for raw in raw_folders:
            if not isinstance(raw, str) or not raw.strip():
                raise HTTPException(
                    status_code=400, detail="local_library_folders entries must be non-empty strings"
                )
            folder = Path(raw.strip()).expanduser()
            if not folder.is_absolute():
                raise HTTPException(
                    status_code=400, detail=f"Library folder must be an absolute path: {raw}"
                )
            normalised = str(Path(os.path.abspath(str(folder))))
            if normalised not in folders:
                folders.append(normalised)
        patch["local_library_folders"] = folders
    # Clamp concurrent_downloads to [1, MAX_WORKER_THREADS] so the UI
    # can't push past the worker-pool ceiling.
    if "concurrent_downloads" in patch:
        try:
            n = int(patch["concurrent_downloads"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="concurrent_downloads must be an integer")
        from app.downloader import MAX_WORKER_THREADS as _MAX
        if n < 1 or n > _MAX:
            raise HTTPException(
                status_code=400,
                detail=f"concurrent_downloads must be between 1 and {_MAX}",
            )
        patch["concurrent_downloads"] = n

    with _settings_lock:
        data = asdict(settings)
        prev_exclusive = bool(data.get("exclusive_mode", False))
        prev_force_volume = bool(data.get("force_volume", False))
        prev_filters = {k: data.get(k) for k in _CONTENT_FILTER_SETTINGS}
        prev_library_roots = _local_library_roots(settings)
        data.update(patch)
        new_settings = Settings(**data)
        save_settings(new_settings)
        settings = new_settings
        downloader.settings = new_settings
    downloader.gate.set_limit(new_settings.concurrent_downloads)
    if _local_library_roots(new_settings) != prev_library_roots:
        local_library.set_roots(_local_library_roots(new_settings))
    if any(
        getattr(new_settings, k) != prev_filters[k] for k in _CONTENT_FILTER_SETTINGS
    ):
        _invalidate_content_filter_caches()
    if "exclusive_mode" in patch and bool(new_settings.exclusive_mode) != prev_exclusive:
        try:
            _native_player().set_exclusive_mode(new_settings.exclusive_mode)
        except Exception as exc:
            logger.warning("exclusive-mode toggle failed: %s", exc)
    if "force_volume" in patch and bool(new_settings.force_volume) != prev_force_volume:
        try:
            _native_player().set_force_volume(new_settings.force_volume)
        except Exception as exc:
            logger.warning("force-volume toggle failed: %s", exc)
    if "crossfeed_amount" in patch:
        try:
            _native_player().set_crossfeed_amount(
                new_settings.crossfeed_amount
            )
        except Exception as exc:
            logger.warning("crossfeed amount toggle failed: %s", exc)
    if "crossfade_duration_s" in patch:
        try:
            _native_player().set_crossfade(
                new_settings.crossfade_duration_s
            )
        except Exception as exc:
            logger.warning("crossfade duration toggle failed: %s", exc)
    if (
        "replaygain_mode" in patch
        or "replaygain_preamp_db" in patch
        or "replaygain_prevent_clipping" in patch
    ):
        try:
            _native_player().set_replaygain(
                new_settings.replaygain_mode,
                new_settings.replaygain_preamp_db,
                new_settings.replaygain_prevent_clipping,
            )
        except Exception as exc:
            logger.warning("replaygain toggle failed: %s", exc)
    if "volume" in patch:
        try:
            _native_player().set_volume(int(new_settings.volume))
        except Exception as exc:
            logger.warning("volume apply failed: %s", exc)
    return asdict(new_settings)


# ---------------------------------------------------------------------------
# Editorial pages (home, explore, genres, moods, drill-downs)
#
# Tidal's apps fetch these same pages from the API that tidalapi wraps. Each
# Page contains a flat list of "categories" (rows), each of which has a type
# (horizontal list, track list, shortcut list, page links, etc.) and items.
# ---------------------------------------------------------------------------


def _serialize_page_item(item) -> Optional[dict]:
    """Turn one item in a page row into a JSON-friendly dict.

    Returns None for types we can't render (videos, text blocks, etc.) so
    the caller can filter them out.
    """
    import tidalapi

    if isinstance(item, tidalapi.Track):
        # Editorial rows are recommendations; drop AI-flagged tracks
        # when the filter is on, the way Tidal strips them from its own
        # home/explore surfaces. Returning None lets the caller omit it.
        if not filter_ai_tracks([item]):
            return None
        return track_to_dict(item)
    if isinstance(item, tidalapi.Album):
        # Drop albums Tidal lists but won't stream (region lock,
        # delisted, unreleased). They surface in editorial rows like
        # "New releases" / "Top releases" and only reveal themselves
        # as dead when the user clicks play.
        if not _album_is_streamable(item):
            return None
        return album_to_dict(item)
    if isinstance(item, tidalapi.Artist):
        return artist_to_dict(item)
    if isinstance(item, tidalapi.Playlist):
        return playlist_to_dict(item)
    # Mix — tidalapi ships these under several class names
    # (Mix, MixV2, MixV2Full, …). Any class whose name starts with
    # "Mix" is a mix record from our perspective.
    name = type(item).__name__
    if name.startswith("Mix"):
        try:
            return {
                "kind": "mix",
                "id": str(getattr(item, "id", "") or ""),
                "name": _mix_display_name(
                    getattr(item, "title", None) or getattr(item, "name", "") or "",
                    getattr(item, "description", None),
                ),
                "subtitle": getattr(item, "sub_title", None) or "",
                "cover": _first(lambda: item.image(640)) or _first(lambda: item.image(480)),
            }
        except Exception:
            return None
    # PageLink — clickable category (genre, mood)
    if name == "PageLink":
        return {
            "kind": "pagelink",
            "title": getattr(item, "title", "") or "",
            "path": getattr(item, "api_path", "") or "",
            "icon": getattr(item, "icon", None) or "",
        }
    return None


_CONTEXT_KIND_MAP = {
    "ALBUM": "album",
    "TRACK": "track",
    "PLAYLIST": "playlist",
    "MIX": "mix",
    "ARTIST": "artist",
}


def _cover_url_from_uuid(uuid: Optional[str], size: int = 160) -> Optional[str]:
    """Build an image URL from a bare Tidal UUID (as shipped in header.data.cover)."""
    if not uuid or not isinstance(uuid, str):
        return None
    return f"https://resources.tidal.com/images/{uuid.replace('-', '/')}/{size}x{size}.jpg"


def _header_context(header: dict) -> Optional[dict]:
    """Turn a V2 category header dict into a clickable entity ref so the UI
    can render an album/artist/playlist thumbnail next to "Because you liked"."""
    data = header.get("data") or {}
    htype = (header.get("type") or "").upper()
    kind = _CONTEXT_KIND_MAP.get(htype)
    if not kind:
        return None
    ent_id = data.get("id") or data.get("uuid")
    if ent_id is None:
        return None
    if kind == "artist":
        title = data.get("name") or ""
        cover = _cover_url_from_uuid(data.get("picture"))
    else:
        title = data.get("title") or ""
        cover = _cover_url_from_uuid(data.get("cover") or data.get("image"))
    return {"kind": kind, "id": str(ent_id), "title": title, "cover": cover}


def _fetch_v2_view_all(path: str) -> dict:
    """Fetch a V2 "view-all" path (e.g.
    ``home/pages/NEW_ALBUM_SUGGESTIONS/view-all``) and serialize it as
    a single-category Page so the frontend can render it with PageView.

    Tidal emits several response shapes for view-alls:
      1. Flat items with type wrappers: {"items": [{"type": "MIX", "data": {...}}, ...]}
      2. Flat items as bare objects: {"items": [{...mix fields...}, ...]}
      3. Module-nested: {"modules": [{"pagedList": {"items": [...]}}]} or
         {"rows": [{"modules": [...]}]}
    tidalapi's Page parser expects category-typed rows, so we map items
    ourselves using session.parse_* helpers and emit one synthetic
    "HorizontalList" row.

    Also: tidalapi's basic_request auto-injects ``sessionId`` and
    ``limit=1000`` — that combination trips a 400 (subStatus 1002) on
    these endpoints, so we drive ``request_session`` directly with just
    the query params Tidal's web client sends."""
    from urllib.parse import urljoin

    session = tidal.session
    url = urljoin(session.config.api_v2_location, path)
    headers = {
        "x-tidal-client-version": session.request.client_version,
        "User-Agent": session.request.user_agent,
        "Authorization": f"{session.token_type} {session.access_token}",
    }
    params = {
        "countryCode": session.country_code,
        "deviceType": "BROWSER",
        "locale": session.locale,
        "platform": "WEB",
    }
    resp = session.request_session.request("GET", url, params=params, headers=headers)
    resp.raise_for_status()
    body = resp.json()

    title = body.get("title") or ""
    raw_items = _collect_v2_items(body)
    out: list[dict] = []
    dropped_types: list[str] = []
    for entry in raw_items:
        serialized: Optional[dict] = None
        # First try tidalapi's parsers + our existing serializer. They
        # cover the common shape where Tidal includes every field the
        # parser expects.
        obj = _parse_v2_item(session, entry)
        if obj is not None:
            serialized = _serialize_page_item(obj)
        # Fallback: map the raw JSON straight to our wire shape. tidalapi's
        # parse methods insist on fields like numberOfVideos /
        # promotedArtists that Tidal drops from V2 view-all payloads,
        # so a playlist that renders fine on Home disappears here unless
        # we can bypass the strict parser.
        if serialized is None or _is_empty_shell(serialized):
            serialized = _raw_entry_to_item(entry) or serialized
        if serialized and not _is_empty_shell(serialized):
            out.append(serialized)
        else:
            dropped_types.append(
                (entry.get("type") if isinstance(entry, dict) else None) or "?"
            )
            if isinstance(entry, dict):
                try:
                    preview = json.dumps(entry)[:600]
                except Exception:
                    preview = repr(entry)[:600]
                print(
                    f"[page/resolve] could not build an item for "
                    f"type={entry.get('type')!r}; entry keys={list(entry.keys())}; "
                    f"sample={preview}",
                    file=sys.stderr,
                    flush=True,
                )

    if dropped_types:
        print(
            f"[page/resolve] view-all dropped {len(dropped_types)} item(s) for "
            f"path={path!r}; types={sorted(set(dropped_types))}",
            file=sys.stderr,
            flush=True,
        )

    if not out:
        preview = json.dumps(body)[:800] if isinstance(body, (dict, list)) else str(body)[:800]
        print(
            f"[page/resolve] view-all produced zero items for path={path!r}; "
            f"body preview: {preview}",
            file=sys.stderr,
            flush=True,
        )

    return {
        "title": title,
        "categories": [
            {"type": "HorizontalList", "title": "", "items": out},
        ],
    }


def _raw_entry_to_item(entry: Any) -> Optional[dict]:
    """Map a raw Tidal V2 item entry straight onto our PageItem shape.

    This is the fallback for when tidalapi's strict parsers reject a
    payload that is missing a field. The UI only needs id, name, a cover
    image, and enough metadata to render the card, so we can build that
    from whichever fields Tidal did include without demanding the full
    set tidalapi wants."""
    if not isinstance(entry, dict):
        return None
    item_type = (entry.get("type") or "").upper()
    data = _resolve_entry_payload(entry, item_type)

    def _cover(uuid: Optional[str]) -> Optional[str]:
        return _cover_url_from_uuid(uuid, size=640) if uuid else None

    def _artist_names(xs) -> list[dict]:
        out: list[dict] = []
        if not isinstance(xs, list):
            return out
        for a in xs:
            if not isinstance(a, dict):
                continue
            name = a.get("name") or ""
            aid = a.get("id")
            if name or aid is not None:
                out.append({"id": str(aid or ""), "name": name, "picture": a.get("picture")})
        return out

    try:
        if item_type == "PLAYLIST":
            return {
                "kind": "playlist",
                "id": str(data.get("uuid") or data.get("id") or ""),
                "name": data.get("title") or "",
                "description": data.get("description") or "",
                "num_tracks": int(data.get("numberOfTracks") or 0),
                "duration": int(data.get("duration") or 0),
                "cover": _cover(data.get("squareImage") or data.get("image")),
                "creator": (data.get("creator") or {}).get("name"),
                "creator_id": str((data.get("creator") or {}).get("id") or "") or None,
                "owned": False,
                "share_url": None,
            }
        if item_type == "ALBUM":
            # Same streamability gate as the parsed path
            # (_album_is_streamable / _serialize_page_item): drop
            # albums Tidal lists but won't play, only on an explicit
            # False so a sparse V2 payload doesn't blank the row.
            if (
                data.get("streamReady") is False
                or data.get("allowStreaming") is False
            ):
                return None
            return {
                "kind": "album",
                "id": str(data.get("id") or ""),
                "name": data.get("title") or "",
                "num_tracks": int(data.get("numberOfTracks") or 0),
                "year": _release_year(data.get("releaseDate") or data.get("streamStartDate")),
                "duration": int(data.get("duration") or 0),
                "cover": _cover(data.get("cover")),
                "artists": _artist_names(data.get("artists")),
                "explicit": bool(data.get("explicit")),
                # Reached only when streamable (non-streamable
                # returned None above); keep the key for shape parity
                # with album_to_dict.
                "available": True,
                "share_url": None,
                "release_date": data.get("releaseDate"),
                "copyright": data.get("copyright"),
                "media_tags": data.get("mediaMetadata", {}).get("tags") or [],
            }
        if item_type == "ARTIST":
            return {
                "kind": "artist",
                "id": str(data.get("id") or ""),
                "name": data.get("name") or "",
                "picture": _cover(data.get("picture")),
            }
        if item_type == "TRACK":
            album = data.get("album") or {}
            return {
                "kind": "track",
                "id": str(data.get("id") or ""),
                "name": data.get("title") or "",
                "version": data.get("version") or None,
                "duration": int(data.get("duration") or 0),
                "track_num": int(data.get("trackNumber") or 0),
                "explicit": bool(data.get("explicit")),
                "artists": _artist_names(data.get("artists")),
                "album": {
                    "id": str(album.get("id") or ""),
                    "name": album.get("title") or "",
                    "cover": _cover(album.get("cover")),
                } if album.get("id") else None,
                "share_url": None,
                "media_tags": data.get("mediaMetadata", {}).get("tags") or [],
                "isrc": data.get("isrc"),
            }
        if item_type == "MIX":
            return _raw_mix_to_item(data)
    except Exception:
        return None
    return None


_MIX_TYPE_LABELS = {
    "DAILY_MIX": "Daily Mix",
    "DISCOVERY_MIX": "Discovery Mix",
    "NEW_ARRIVALS_MIX": "New Arrivals",
    "HISTORY_ALLTIME_MIX": "My All-Time Mix",
    "HISTORY_RECENT_MIX": "Recent History",
    "ARTIST_MIX": "Artist Mix",
    "TRACK_MIX": "Track Radio",
    "ALBUM_MIX": "Album Radio",
    "GENRE_MIX": "Genre Mix",
    "DECADE_MIX": "Decade Mix",
}


def _raw_mix_to_item(data: dict) -> Optional[dict]:
    """Map a raw V2 mix payload to our wire shape.

    Tidal's V2 mix payloads come in two flavors depending on endpoint.
    Some ship the full home-feed shape with `title` / `subTitle` and an
    `images` dict keyed by SQUARE/MEDIUM/LARGE, others ship a stripped
    pages shape with `titleTextInfo.text` / `subtitleTextInfo.text` and
    a flat `mixImages` array of {size, url} objects. Handle both."""
    if not isinstance(data, dict):
        return None
    mix_id = str(data.get("id") or "").strip()
    if not mix_id:
        return None
    # Title: home-feed shipping uses `title`, pages shipping uses
    # `titleTextInfo.text`. Fall back to a human label derived from the
    # inner mix type constant so a missing text info never leaves the
    # card blank.
    title_info = data.get("titleTextInfo") if isinstance(data.get("titleTextInfo"), dict) else {}
    subtitle_info = data.get("subtitleTextInfo") if isinstance(data.get("subtitleTextInfo"), dict) else {}
    inner_type = (data.get("type") or "").upper()
    name = _mix_display_name(
        data.get("title")
        or title_info.get("text")
        or _MIX_TYPE_LABELS.get(inner_type)
        or "Mix",
        _mix_description_text(data.get("description")),
    )
    subtitle = (
        data.get("subTitle")
        or data.get("subtitle")
        or subtitle_info.get("text")
        or ""
    )
    # Cover: home-feed shape first, then the pages-shape array.
    images = data.get("images") if isinstance(data.get("images"), dict) else {}
    cover = None
    for bucket in ("SQUARE", "MEDIUM", "LARGE", "SMALL"):
        img = images.get(bucket) if isinstance(images, dict) else None
        if isinstance(img, dict) and img.get("url"):
            cover = img["url"]
            break
    if not cover:
        mix_images = data.get("mixImages")
        if isinstance(mix_images, list) and mix_images:
            # Prefer MEDIUM; fall back to whichever we have.
            best = next(
                (m for m in mix_images if isinstance(m, dict) and m.get("size") == "MEDIUM"),
                None,
            ) or next(
                (m for m in mix_images if isinstance(m, dict) and m.get("url")),
                None,
            )
            if best:
                cover = best.get("url")
    return {
        "kind": "mix",
        "id": mix_id,
        "name": name,
        "subtitle": subtitle,
        "cover": cover,
    }


def _release_year(date_str: Optional[str]) -> Optional[int]:
    if not date_str:
        return None
    try:
        return int(str(date_str)[:4])
    except Exception:
        return None


def _is_empty_shell(item: dict) -> bool:
    """True when an item dict has no id and no name — the card would
    render as a blank placeholder with a music icon. Better to drop it
    than to paint emptiness on the page."""
    if not isinstance(item, dict):
        return True
    has_id = bool(str(item.get("id") or "").strip())
    has_name = bool((item.get("name") or "").strip())
    return not (has_id and has_name)


def _resolve_entry_payload(entry: dict, item_type: str) -> dict:
    """Find the inner object inside a V2 view-all entry. Tidal puts the
    real payload in different slots depending on endpoint: some ship
    `data`, others ship `item`, others stash a type-specific key like
    `playlist`/`album`, and a few dump the fields straight onto the
    entry. Try each candidate in turn."""
    type_key = item_type.lower() if item_type else ""
    candidate_keys = ("data", "item", type_key) if type_key else ("data", "item")
    for key in candidate_keys:
        if not key:
            continue
        candidate = entry.get(key)
        if isinstance(candidate, dict) and candidate:
            return candidate
    # Fall through: treat the entry itself as the payload.
    return entry


def _collect_v2_items(body: Any) -> list:
    """Walk a Tidal V2 view-all response and collect everything that
    looks like an item. Handles a few shapes Tidal uses for different
    content types without requiring per-row special-casing."""
    if not isinstance(body, dict):
        return []
    # Shape 1 / 2: top-level items array.
    items = body.get("items")
    if isinstance(items, list) and items:
        return items
    # Shape 3: modules / rows wrapper — flatten one level.
    out: list = []
    for container_key in ("modules", "rows"):
        container = body.get(container_key)
        if not isinstance(container, list):
            continue
        for module in container:
            if not isinstance(module, dict):
                continue
            for inner_key in ("items", "pagedList"):
                inner = module.get(inner_key)
                if isinstance(inner, dict):
                    inner = inner.get("items")
                if isinstance(inner, list):
                    out.extend(inner)
    return out


def _parse_v2_item(session, entry: Any):
    """Turn a single V2 item dict into a tidalapi object, tolerating
    both the {type, data} wrapper and bare-object shapes. Returns None
    when the entry is something we don't render."""
    if not isinstance(entry, dict):
        return None
    item_type = (entry.get("type") or "").upper()
    data = entry.get("data") if isinstance(entry.get("data"), dict) else entry

    # Type wrapper present — dispatch by the declared type.
    if item_type:
        try:
            if item_type == "TRACK":
                return session.parse_track(data)
            if item_type == "ALBUM":
                return session.parse_album(data)
            if item_type == "ARTIST":
                return session.parse_artist(data)
            if item_type == "PLAYLIST":
                return session.parse_playlist(data)
            if item_type == "MIX":
                # parse_v2_mix covers the V2 home/pages mix shape
                # (mixImages / titleTextInfo); parse_mix is the V1
                # legacy parser that expects a flat title field.
                parser = getattr(session, "parse_v2_mix", None) or session.parse_mix
                return parser(data)
        except Exception:
            return None
        return None

    # No type wrapper — sniff the shape. Mixes carry a `mixType` or a
    # string id that starts with a known prefix; albums/tracks/playlists
    # carry numeric / uuid ids with distinguishing fields.
    try:
        if "mixType" in data or "mixNumber" in data:
            return session.parse_mix(data)
        if "numberOfTracks" in data and "artists" in data:
            return session.parse_album(data)
        if "numberOfTracks" in data and "creator" in data:
            return session.parse_playlist(data)
        if "album" in data and "duration" in data:
            return session.parse_track(data)
        if "picture" in data and "name" in data and "popularity" in data:
            return session.parse_artist(data)
    except Exception:
        return None
    return None


def _category_view_all_path(cat) -> Optional[str]:
    """Return the api_path for this category's "View more" page, if any.

    tidalapi's `More.parse` already handles both the `viewAll`
    (bare-path) and `showMore` (dict with apiPath) shapes; we just read
    the parsed attribute off the category. V1 categories use `.more`
    instead of `._more`, so fall back."""
    more = getattr(cat, "_more", None) or getattr(cat, "more", None)
    if not more:
        return None
    api_path = getattr(more, "api_path", None)
    if isinstance(api_path, str) and api_path:
        return api_path
    return None


def _serialize_page(page) -> dict:
    categories: list[dict] = []
    for cat in getattr(page, "categories", []) or []:
        cat_type = type(cat).__name__
        if cat_type == "TextBlock":
            # Editorial copy — not useful to render in our UI.
            continue
        title = getattr(cat, "title", None) or ""
        # Tidal attaches the related entity name ("Daft Punk - Get Lucky"
        # for "Because you liked", an artist name for "Because you
        # listened to", etc.) in either `subtitle` (V2 categories) or
        # `description` (some V1 categories). tidalapi's V2 _parse_base
        # defaults description to title, so only keep it when it's
        # distinct and non-empty — otherwise the UI would show the same
        # string twice.
        subtitle_raw = getattr(cat, "subtitle", None) or ""
        description_raw = getattr(cat, "description", None) or ""
        subtitle = ""
        for candidate in (subtitle_raw, description_raw):
            if candidate and candidate != title:
                subtitle = candidate
                break
        raw_items = list(getattr(cat, "items", []) or [])
        serialized_pairs = [(i, _serialize_page_item(i)) for i in raw_items]
        items = [d for _, d in serialized_pairs if d]
        if len(items) < len(raw_items):
            # Log which tidalapi classes we dropped so a short row like
            # "Recently played shows 13 instead of 15" surfaces the
            # concrete types we still need to handle.
            dropped = sorted({
                "None" if raw is None else type(raw).__name__
                for raw, d in serialized_pairs if d is None
            })
            if dropped:
                print(
                    f"[page] {cat_type} {title!r} served "
                    f"{len(items)}/{len(raw_items)} items; dropped classes={dropped}",
                    file=sys.stderr,
                    flush=True,
                )
        if not items:
            continue
        entry: dict = {"type": cat_type, "title": title, "items": items}
        if subtitle:
            entry["subtitle"] = subtitle
        raw_header = getattr(cat, "_raw_header", None)
        if isinstance(raw_header, dict):
            ctx = _header_context(raw_header)
            if ctx:
                entry["context"] = ctx
        view_all_path = _category_view_all_path(cat)
        if view_all_path:
            entry["viewAllPath"] = view_all_path
        categories.append(entry)
    return {"title": getattr(page, "title", "") or "", "categories": categories}


# Well-known page names the frontend can request directly.
_KNOWN_PAGES = {
    "home": lambda: tidal.session.home(),
    "explore": lambda: tidal.session.explore(),
    "genres": lambda: tidal.session.genres(),
    "moods": lambda: tidal.session.moods(),
    "hires": lambda: tidal.session.hires_page(),
}


@app.get("/api/page/{name}")
def editorial_page(name: str) -> dict:
    _require_auth()
    loader = _KNOWN_PAGES.get(name)
    if loader is None:
        raise HTTPException(status_code=404, detail=f"Unknown page: {name}")
    cache_key = f"name:{name}"
    cached = _lookup_page_cache(cache_key)
    if cached is not None:
        return cached
    try:
        page = loader()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    result = _serialize_page(page)
    _store_page_cache(cache_key, result)
    return result


class PagePathRequest(BaseModel):
    path: str


@app.post("/api/page/resolve")
def resolve_page(req: PagePathRequest) -> dict:
    """Drill into any api_path returned by Tidal.

    Tidal emits two shapes of "view more" paths:
      - V1 pages (``pages/genre_hip_hop``, ``pages/home``) — live under
        ``api.tidal.com/v1/`` and parse into the classic row-based
        Page shape. tidalapi's ``page.get`` handles these.
      - V2 view-alls (``home/pages/NEW_ALBUM_SUGGESTIONS/view-all``,
        ``home/feed/static``) — live under ``api.tidal.com/v2/`` and
        return the items-array V2 shape. tidalapi has no helper for
        arbitrary V2 paths, so we do the request ourselves and hand
        the JSON to the same Page parser.

    We distinguish by prefix: ``pages/…`` → V1; everything else → V2.
    POST (not GET) so path slashes don't need URL encoding."""
    _require_auth()
    path = req.path.strip().lstrip("/")
    if not path:
        raise HTTPException(status_code=400, detail="path is required")
    if "://" in path:
        raise HTTPException(status_code=400, detail="path must be a relative api_path")
    cache_key = f"path:{path}"
    cached = _lookup_page_cache(cache_key)
    if cached is not None:
        return cached
    try:
        if path.startswith("pages/"):
            page = tidal.session.page.get(path)
        else:
            # V2 view-all path — returns a JSON dict directly, no Page
            # object to serialize.
            result = _fetch_v2_view_all(path)
            _store_page_cache(cache_key, result)
            return result
    except Exception as exc:  # noqa: BLE001 — need a catch-all to log body
        body = ""
        try:
            resp = tidal.session.request.latest_err_response
            if resp is not None:
                body = (resp.text or "")[:500]
        except Exception:
            pass
        print(
            f"[page/resolve] failed path={path!r}: {exc} | body={body!r}",
            flush=True,
        )
        raise HTTPException(status_code=502, detail=f"{path}: {exc} | {body}")
    result = _serialize_page(page)
    if not result.get("categories"):
        # V1 page returned but every row was filtered out during
        # serialization — usually because tidalapi handed back a class
        # name _serialize_page_item doesn't recognise. Log a preview so
        # we can see which types went missing. Don't cache the empty
        # result — caching it would mask transient parser regressions
        # for the full TTL window.
        preview = []
        for cat in getattr(page, "categories", []) or []:
            raw_items = list(getattr(cat, "items", []) or [])
            preview.append({
                "category": type(cat).__name__,
                "title": getattr(cat, "title", "") or "",
                "item_types": sorted({type(x).__name__ for x in raw_items}),
                "count": len(raw_items),
            })
        print(
            f"[page/resolve] V1 page had zero renderable categories "
            f"for path={path!r}; raw rows: {preview}",
            flush=True,
        )
        return result
    _store_page_cache(cache_key, result)
    return result


# ---------------------------------------------------------------------------
# Favorites (like / follow)
# ---------------------------------------------------------------------------


FAVORITE_KINDS = {"track", "album", "artist", "playlist", "mix"}


@app.get("/api/favorites")
def favorites_snapshot() -> dict:
    _require_auth()
    return tidal.favorites_snapshot()


@app.post("/api/favorites/{kind}/{obj_id}")
def favorite_add(kind: str, obj_id: str) -> dict:
    _require_auth()
    if kind not in FAVORITE_KINDS:
        raise HTTPException(status_code=400, detail=f"Unknown kind: {kind}")
    try:
        tidal.favorite(kind, obj_id, add=True)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"ok": True}


@app.delete("/api/favorites/{kind}/{obj_id}")
def favorite_remove(kind: str, obj_id: str) -> dict:
    _require_auth()
    if kind not in FAVORITE_KINDS:
        raise HTTPException(status_code=400, detail=f"Unknown kind: {kind}")
    try:
        tidal.favorite(kind, obj_id, add=False)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"ok": True}


class BulkFavoriteRequest(BaseModel):
    kind: str
    ids: list[str]
    add: bool = True


@app.post("/api/favorites/bulk")
def favorites_bulk(req: BulkFavoriteRequest) -> dict:
    """Add or remove many favorites in one call.

    Runs sequentially on a background thread so the client isn't blocked
    AND we don't fan out N parallel requests to Tidal (rate-limit risk).
    Returns immediately with the submitted count — success/failure is
    best-effort for the batch.
    """
    _require_auth()
    if req.kind not in FAVORITE_KINDS:
        raise HTTPException(status_code=400, detail=f"Unknown kind: {req.kind}")
    ids = list(req.ids)

    def _run() -> None:
        for obj_id in ids:
            try:
                tidal.favorite(req.kind, obj_id, add=req.add)
            except Exception:
                continue

    _BULK_EXECUTOR.submit(_run)
    return {"submitted": len(ids)}


# ---------------------------------------------------------------------------
# Playlist CRUD (owner-only for mutations)
# ---------------------------------------------------------------------------


class CreatePlaylistRequest(BaseModel):
    title: str
    description: str = ""


class AddTracksRequest(BaseModel):
    track_ids: list[str]


@app.get("/api/playlists/mine")
def my_playlists() -> list[dict]:
    """Just the user's own (mutable) playlists — used for the
    Add-to-Playlist menu.

    Sources from the same owned+favorited union `/api/library/playlists`
    uses (see `_owned_and_favorited_playlists`) rather than
    `tidal.get_user_playlists()` alone — that legacy endpoint has been
    observed to under-report an account's own playlists, which made
    this menu come up empty for playlists the sidebar's Playlist tab
    (backed by the union) showed just fine. Filtering the union to
    `owned` keeps the menu's contract intact: every entry here is one
    `POST /api/playlists/{id}/tracks` will actually accept, since that
    endpoint 403s on anything `owns_playlist` doesn't confirm.
    """
    _require_auth()
    return [
        playlist_to_dict(p)
        for p in _owned_and_favorited_playlists()
        if tidal.owns_playlist(p)
    ]


@app.post("/api/playlists")
def create_playlist(req: CreatePlaylistRequest) -> dict:
    _require_auth()
    title = req.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title required")
    try:
        playlist = tidal.create_playlist(title, req.description or "")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return playlist_to_dict(playlist)


def _get_owned_playlist(playlist_id: str):
    try:
        playlist = tidal.session.playlist(playlist_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if not tidal.owns_playlist(playlist):
        raise HTTPException(status_code=403, detail="You can only modify your own playlists")
    return playlist


@app.delete("/api/playlists/{playlist_id}")
def delete_playlist(playlist_id: str) -> dict:
    _require_auth()
    playlist = _get_owned_playlist(playlist_id)
    try:
        playlist.delete()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    _invalidate_detail_cache_entry(f"playlist:{playlist_id}")
    return {"ok": True}


class EditPlaylistRequest(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None


@app.put("/api/playlists/{playlist_id}")
def edit_playlist(playlist_id: str, req: EditPlaylistRequest) -> dict:
    _require_auth()
    playlist = _get_owned_playlist(playlist_id)
    title = (req.title or "").strip()
    description = req.description
    if not title and description is None:
        raise HTTPException(status_code=400, detail="Nothing to update")
    try:
        # tidalapi's edit requires both args; fall back to existing values.
        playlist.edit(
            title=title or playlist.name,
            description=description if description is not None else (playlist.description or ""),
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    _invalidate_detail_cache_entry(f"playlist:{playlist_id}")
    # Re-fetch so the response carries the persisted values.
    try:
        fresh = tidal.session.playlist(playlist_id)
        return playlist_to_dict(fresh)
    except Exception:
        return {"ok": True}


@app.post("/api/playlists/{playlist_id}/tracks")
def add_tracks_to_playlist(playlist_id: str, req: AddTracksRequest) -> dict:
    _require_auth()
    playlist = _get_owned_playlist(playlist_id)
    try:
        ids = [int(t) for t in req.track_ids]
    except ValueError:
        raise HTTPException(status_code=400, detail="track_ids must be numeric")
    try:
        playlist.add(ids)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    _invalidate_detail_cache_entry(f"playlist:{playlist_id}")
    return {"ok": True, "added": len(ids)}


@app.delete("/api/playlists/{playlist_id}/tracks/{index}")
def remove_track_from_playlist(playlist_id: str, index: int) -> dict:
    _require_auth()
    playlist = _get_owned_playlist(playlist_id)
    try:
        playlist.remove_by_index(index)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    _invalidate_detail_cache_entry(f"playlist:{playlist_id}")
    return {"ok": True}


class MoveTrackRequest(BaseModel):
    media_id: str
    position: int


# ---------------------------------------------------------------------------
# Feed — aggregated new releases from the user's favorite artists, combined
# with Tidal's editorial For You page. The goal is to mirror the useful
# subset of Tidal's feed surface for a download-focused client.
# ---------------------------------------------------------------------------


_FEED_WINDOW_DAYS = 90
_FEED_TTL_SEC = 900.0  # 15 minutes — releases don't come out that often.
_FEED_MAX_ITEMS = 300
_feed_cache: dict[str, Any] = {"at": 0.0, "value": None}
_feed_lock = threading.Lock()


def _invalidate_feed_cache() -> None:
    """Drop the cached feed. Used when a content filter changes, since
    the cached payload was filtered under the old setting."""
    with _feed_lock:
        _feed_cache["at"] = 0.0
        _feed_cache["value"] = None


def _album_release_at(album) -> Optional[datetime]:
    """Return the most meaningful release timestamp for an album —
    `streamStartDate` takes precedence over the original `releaseDate`
    so that a late-added catalog release surfaces in the feed when it
    actually landed on Tidal."""
    for attr in ("tidal_release_date", "release_date"):
        value = getattr(album, attr, None)
        if value is not None:
            return value
    return None


def _build_feed() -> list[dict]:
    """Fan-out to every favorite + watched artist, collect recent albums,
    dedupe, and return newest-first. Runs on a short-lived thread pool
    so a 50-favorite library doesn't serialize 50 network calls."""
    cutoff = datetime.now() - timedelta(days=_FEED_WINDOW_DAYS)

    artist_ids: set[str] = set()
    try:
        for a in tidal.get_favorite_artists():
            aid = getattr(a, "id", None)
            if aid:
                artist_ids.add(str(aid))
    except Exception:
        pass
    if not artist_ids:
        return []

    def _fetch(aid: str) -> list:
        tidal_jitter_sleep()
        try:
            artist = tidal.session.artist(int(aid))
            # get_artist_releases includes albums + EPs + singles. The
            # full Tidal client shows all three on its new-releases
            # surface; using get_albums alone silently drops singles.
            return tidal.get_artist_releases(artist, limit=30)
        except Exception:
            return []

    # Cap fan-out aggressively — this path walks every followed artist
    # for fresh releases, which can be dozens of requests per refresh.
    # Three workers is slower but keeps the pattern from tripping
    # Tidal's abuse detection on users with large follow lists.
    seen_album_ids: set[str] = set()
    items: list[dict] = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for albums in pool.map(_fetch, artist_ids):
            for album in albums:
                aid = str(getattr(album, "id", "") or "")
                if not aid or aid in seen_album_ids:
                    continue
                seen_album_ids.add(aid)
                released = _album_release_at(album)
                if released is None:
                    continue
                # Normalize to naive for comparison with our naive cutoff.
                released_cmp = released.replace(tzinfo=None) if released.tzinfo else released
                if released_cmp < cutoff:
                    continue
                entry = {
                    **album_to_dict(album),
                    "released_at": released_cmp.isoformat(),
                }
                items.append(entry)

    items.sort(key=lambda it: it.get("released_at") or "", reverse=True)
    return items[:_FEED_MAX_ITEMS]


def _build_feed_editorial() -> Optional[dict]:
    """Fetch Tidal's personalized 'For You' page and serialize it.

    The real Tidal client's feed surface is a mix of (a) new releases from
    artists you follow (our curated items above) and (b) Tidal's editorial
    recommendations. Exposing the For You page here lets the UI render
    Tidal's own sections below the curated ones so the user sees the
    same content they'd see in the official app.
    """
    try:
        page = tidal.session.for_you()
        return _serialize_page(page)
    except Exception as exc:
        print(
            f"[feed] for_you fetch failed: {exc!r}",
            file=sys.stderr,
            flush=True,
        )
        return None


@app.get("/api/feed")
def feed() -> dict:
    """Recent releases from the user's favorite + watched artists, plus
    Tidal's editorial For You page below."""
    _require_auth()
    with _feed_lock:
        cached = _feed_cache["value"]
        if cached is not None and (time.monotonic() - _feed_cache["at"]) < _FEED_TTL_SEC:
            return cached
    items = _build_feed()
    editorial = _build_feed_editorial()
    payload = {"items": items, "editorial": editorial}
    with _feed_lock:
        _feed_cache["at"] = time.monotonic()
        _feed_cache["value"] = payload
    return payload


# ---------------------------------------------------------------------------
# Album recommendations (#307) — the "For You" surface.
#
# A transparent, taste-based album feed built by composing similarity
# primitives already in the app: Tidal's `album.similar()`, Last.fm's
# `artist.getSimilar` collaborative-filtering graph, and AOTY's ratings.
# Every candidate carries a human "Because you ..." reason, albums the
# user already owns are filtered out, and no single artist dominates.
# Each row is built and cached by its own section builder below.
# ---------------------------------------------------------------------------

_RECS_CACHE_TTL_SEC = 15 * 60.0
_recs_cache: dict[str, tuple[float, dict]] = {}
_recs_cache_lock = threading.Lock()

# The taste profile is ~26 Last.fm calls, and every recs surface — the
# main page, each of its per-section endpoints, and every genre
# drill-down — needs the same one. Memoise it so a page assembled from
# several parallel section requests pays that cost once instead of once
# per section. It gets its own lock so a cold profile build (seconds of
# network) serialises concurrent cold requests behind a single compute
# without blocking section-cache reads on _recs_cache_lock.
_taste_cache: dict[str, tuple[float, dict]] = {}
_taste_cache_lock = threading.Lock()


def _taste_profile_cached() -> dict:
    """`_taste_profile()` memoised for the recs TTL (see above)."""
    now = time.monotonic()
    with _taste_cache_lock:
        c = _taste_cache.get("profile")
        if c and (now - c[0]) < _RECS_CACHE_TTL_SEC:
            return c[1]
        profile = _taste_profile()
        _taste_cache["profile"] = (time.monotonic(), profile)
        return profile


# Keys whose section cache is being rebuilt in the background right now
# (stale-while-revalidate), so a burst of page loads triggers exactly one
# rebuild per key rather than one per request.
_recs_revalidating: set[str] = set()


def _recs_serve_swr(key: str, build) -> dict:
    """Stale-while-revalidate a recs cache entry.

    Fresh hit → return it. Stale hit → return the stale value at once and
    kick a single background rebuild. Miss → build synchronously. This is
    what makes the page feel instant after the first visit: an expired
    entry refreshes *behind* a served-stale page instead of in front of a
    spinner, so only the very first cold build ever blocks a request.
    """
    now = time.monotonic()
    with _recs_cache_lock:
        c = _recs_cache.get(key)
        if c and (now - c[0]) < _RECS_CACHE_TTL_SEC:
            return c[1]
        stale = c[1] if c else None
    if stale is not None:
        _recs_revalidate_bg(key, build)
        return stale
    payload = build()
    with _recs_cache_lock:
        _recs_cache[key] = (time.monotonic(), payload)
    return payload


def _recs_revalidate_bg(key: str, build) -> None:
    """Rebuild one recs cache entry off-thread; at most one per key."""
    with _recs_cache_lock:
        if key in _recs_revalidating:
            return
        _recs_revalidating.add(key)

    def _run() -> None:
        try:
            payload = build()
            with _recs_cache_lock:
                _recs_cache[key] = (time.monotonic(), payload)
        except Exception:
            logging.getLogger(__name__).exception(
                "recs background revalidate failed for %s", key
            )
        finally:
            with _recs_cache_lock:
                _recs_revalidating.discard(key)

    threading.Thread(
        target=_run, name=f"recs-swr-{key}", daemon=True
    ).start()

# At most this many albums by one artist in a single row.
_RECS_PER_ARTIST_CAP = 2


def _album_primary_artist_key(album) -> str:
    """Lower-cased primary-artist name, used both for the per-artist cap
    and to tell artists already in the library apart from new ones.
    Empty string when it can't be read."""
    try:
        artists = getattr(album, "artists", None) or []
        if artists:
            return (getattr(artists[0], "name", "") or "").strip().lower()
        art = getattr(album, "artist", None)
        return (getattr(art, "name", "") or "").strip().lower()
    except Exception:
        return ""


# How many albums each section shows.
_SECTION_SIZE = 18
# How many AOTY rows to resolve to Tidal per section. Resolving hits a
# Tidal search per album, so we rank the (cheap) AOTY listing first and
# only resolve the top slice — not the whole 60-row scrape.
#
# Sized at twice the shelf because a chart the listener actually likes is
# a chart they already own a lot of: on a real library half of the year's
# top albums were already saved, and whether an entry is saved isn't
# knowable until it has been resolved to a Tidal id. At 24 the row came
# back with 9 of 18; 36 fills it, and 48 measured no better — so this is
# the smallest pool that fills the shelf, not a guess.
_SECTION_RESOLVE_POOL = 36
# Genres blended into each genre-scoped row. AOTY lists only a handful of
# albums per genre section, so one genre can't fill a shelf; five covers
# the shelf while still reflecting the listener's actual spread.
# Genres blended into each genre-scoped row on the main page. Kept small
# because every genre here costs AOTY fetches and Tidal resolutions on
# every page build.
_GENRE_BLEND_SEEDS = 6

# Genres the taste profile ranks. Costs nothing beyond tag arithmetic —
# no fetches — so it runs deep and lets each surface take the slice it can
# afford. A real profile ranks around fifty, far past what any row shows.
_TASTE_GENRE_MAX = 20

# Genre rows on the drill-down. More than the main page because that's the
# point of drilling in, but still bounded: each row is an AOTY page plus a
# Tidal search per album it resolves.
_GENRE_HUB_MAX = 12

# A genre row below this on the drill-down is dropped rather than shown.
# The other rows already refuse to render a stub; the drill-down didn't,
# so a throttled AOTY or Tidal fetch produced one-album shelves that read
# as broken rather than as temporarily unavailable.
_GENRE_HUB_MIN_ALBUMS = 4

# Listing rows pulled per genre on the drill-down. One AOTY page, sized so
# the weekly rotation has room to move a shelf-sized window around.
_GENRE_PAGE_POOL = 25

# How often the rotating rows advance through their candidate pool. A
# chart that only moves annually still leaves the page looking frozen
# between updates, so the rows walk deeper into it over time instead of
# always showing the same head. Bucketed rather than random so a row is
# stable across a session and a refresh — it changes on a schedule, not
# under the cursor.
_ROTATION_PERIOD_SEC = 7 * 86400.0
# Candidates skipped per rotation. Smaller than a shelf so consecutive
# weeks overlap rather than swapping the row out wholesale.
_ROTATION_STRIDE = 6
# Candidates taken per genre before interleaving. Enough that five genres
# more than fill a shelf, so the rotation has slack to work with.
_GENRE_ROTATION_WINDOW = 12
# Genres advance more gently than the single-source rows. Each genre only
# contributes a couple of albums to the finished shelf, so a stride near
# the window size compounds across five of them and swaps the row out
# wholesale — which reads as a different row each week rather than the
# same row moving.
_GENRE_ROTATION_STRIDE = 2
# Rotation happens inside this many of the best-ranked candidates rather
# than across the whole listing. Ranking then rotating over everything
# put the row's best matches at the front and immediately walked past
# them — the shelf varied, but by trading fit for novelty every week.
# Bounding it keeps every week's slice drawn from the strongest picks.
_GENRE_RANK_POOL = 24


def _rotation_offset(pool_size: int, stride: int = _ROTATION_STRIDE) -> int:
    """Where in a ranked pool this week's slice starts.

    Wraps so a pool smaller than the stride still rotates rather than
    pinning to zero, and returns 0 for pools too small to slice.
    """
    if pool_size <= 0:
        return 0
    bucket = int(time.time() // _ROTATION_PERIOD_SEC)
    return (bucket * stride) % pool_size


def _rotate(items: list, window: int, stride: int = _ROTATION_STRIDE) -> list:
    """Take this week's `window` items from a ranked pool, wrapping.

    Wrapping matters: without it the tail of the pool would only ever be
    reachable in the weeks the offset happened to land there, and the
    last few entries never at all.
    """
    if not items or window <= 0:
        return []
    if len(items) <= window:
        return items
    start = _rotation_offset(len(items), stride)
    doubled = items + items
    return doubled[start:start + window]
# Similar artists to resolve for "Fans Also Like". Each costs a Tidal
# search plus an album fetch, and yields up to 2 albums, so this sits
# comfortably above _SECTION_SIZE to survive unavailable albums and the
# per-artist cap without over-fetching.
_FANS_CANDIDATES = 12


def _rec_safe(fn, default):
    try:
        return fn()
    except Exception:
        return default


def _album_dict_artist_key(d) -> str:
    arts = d.get("artists") or []
    return (arts[0].get("name", "") if arts else "").strip().lower()


def _owned_album_ids() -> set:
    """Tidal ids of the listener's saved albums.

    Every recommendation row excludes these — offering someone an album
    they already saved is wrong everywhere, and it's account-level state
    so it holds across their devices.
    """
    return {
        str(getattr(a, "id", "") or "")
        for a in _rec_safe(lambda: list(tidal.get_favorite_albums() or []), [])
    }


def _dedupe_cap_albums(albums: list, limit: int, exclude: Optional[set] = None) -> list[dict]:
    """Collapse reissues (title, artist), drop excluded ids, cap per
    artist, and truncate — the shared tail every section runs its
    candidates through.

    `exclude` is normally the listener's saved albums. It belongs here,
    ahead of the truncation, rather than as a pass over the finished
    row: filtering afterwards spends the row's slots on albums that are
    then thrown away, which on a real library left "Popular in Your
    Orbit" showing 7 of 18 because the other 11 were already saved.
    """
    exclude = exclude or set()
    out: list[dict] = []
    seen: set = set()
    per_artist: dict[str, int] = {}
    for d in albums:
        if not d:
            continue
        if str(d.get("id") or "") in exclude:
            continue
        key = _album_dict_artist_key(d)
        sig = ((d.get("name") or "").strip().lower(), key)
        if sig in seen:
            continue
        if key and per_artist.get(key, 0) >= _RECS_PER_ARTIST_CAP:
            continue
        out.append(d)
        seen.add(sig)
        if key:
            per_artist[key] = per_artist.get(key, 0) + 1
        if len(out) >= limit:
            break
    return out


_GENRE_MAP_TTL_SEC = 24 * 3600.0
# Disk key for the same map. User-independent, so one row serves every
# account on the machine.
_GENRE_MAP_DISK_KEY = "aoty|genre-slug-map"
_genre_map_cache: dict = {"at": 0.0, "map": None}
_genre_map_lock = threading.Lock()


def _aoty_genre_slug_map() -> dict:
    """name (lower) -> (slug, display_name) covering AOTY's *full* genre
    taxonomy, not just the ~48 on /genre.php.

    AOTY's genre index page lists only top-level and a few sub-genres, so
    matching a listener's tags against it drops the specific ones
    (shoegaze, slowcore, art pop, IDM …) and the "by genre" rows fall
    through to broad parents. AOTY tags every *album* with the full
    ~360-genre set, though, and those tags carry the real slugs
    ("26-shoegaze"). Harvesting name->slug from a couple of years of
    top-rated albums builds the complete map, so "Best of Shoegaze"
    becomes a real row. Cached ~a day — the taxonomy barely moves."""
    from app import lastfm_disk_cache

    now = time.monotonic()
    with _genre_map_lock:
        c = _genre_map_cache
        if c["map"] is not None and now - c["at"] < _GENRE_MAP_TTL_SEC:
            return c["map"]
    # The day-long TTL above only ever applied within one run — the
    # dict dies with the process, so every launch re-harvested the
    # taxonomy. Measured at 1297 ms of a 4515 ms cold taste profile,
    # paid again on every start. Nothing here is per-user and the
    # taxonomy barely moves, which is what the disk layer is for.
    # JSON has no tuples, so the (slug, display) pairs come back as
    # lists and are restored.
    _cached = lastfm_disk_cache.get(_GENRE_MAP_DISK_KEY, _GENRE_MAP_TTL_SEC)
    if isinstance(_cached, dict) and _cached:
        restored = {
            k: (v[0], v[1])
            for k, v in _cached.items()
            if isinstance(v, (list, tuple)) and len(v) == 2
        }
        if restored:
            with _genre_map_lock:
                _genre_map_cache["map"] = restored
                _genre_map_cache["at"] = time.monotonic()
            return restored
    mapping: dict = {}
    # Curated index first so its canonical display names win.
    for g in _rec_safe(lambda: aoty_module.genre_index(), []) or []:
        n = (g.get("name") or "").strip()
        s = g.get("slug")
        if n and s:
            mapping.setdefault(n.lower(), (s, n))
    # Harvest the long tail from album genre tags across recent years.
    yr = datetime.now().year
    for y in (yr, yr - 1):
        for it in _rec_safe(lambda yy=y: aoty_module.top_albums_of_year(yy, 100), []) or []:
            for n, s in zip(it.get("genres") or [], it.get("genre_slugs") or []):
                n = (n or "").strip()
                if n and s:
                    mapping.setdefault(n.lower(), (s, n))
    # Keep only a map we actually built, in memory and on disk. An empty
    # one means AOTY didn't answer, and holding it would leave every
    # For You genre row empty for a day after AOTY came back.
    if mapping:
        with _genre_map_lock:
            _genre_map_cache["at"] = time.monotonic()
            _genre_map_cache["map"] = mapping
        lastfm_disk_cache.set(_GENRE_MAP_DISK_KEY, mapping)
    return mapping


# Listening windows blended into the taste profile, and how much each
# counts. The recent window is what makes the page move with you; the
# longer one is ballast so a single evening on one artist doesn't
# redefine your taste. Play counts aren't comparable between windows (a
# six-month count dwarfs a one-month one), so each window is normalised
# against its own top artist before these weights apply.
_TASTE_WINDOWS: tuple[tuple[str, float], ...] = (("1month", 2.0), ("6month", 1.0))

# Tags pulled per artist. Last.fm orders them strongest-first, and the
# specific ones a listener actually cares about ("slowcore", "emo rap")
# sit below the broad ones, so a shallow read only ever sees "rock".
_TASTE_TAGS_PER_ARTIST = 12

# How hard a tag's global reach discounts it. A logarithmic discount
# barely separates anything — the broadest tag on Last.fm and one absent
# from the chart entirely differ by about 1.5x, which higher tag counts
# on broad tags simply cancel out, so "rock" and "electronic" kept
# winning. A square root spreads them roughly 9x and lets the sub-genres
# through. Measured across a real profile's top genres, broad tags in the
# top twelve: log10 4, **0.25 3, **0.5 1, **0.6 0 — but 0.6 also drops
# "ambient", which genuinely describes part of that listening. 0.5 keeps
# the descriptive ones and still surfaces dariacore and experimental hip
# hop.
_TAG_REACH_EXPONENT = 0.5

# A tag's reach in Last.fm's global chart, used to discount broad tags.
# Tags outside the global top chart report no reach at all, which is the
# common case for exactly the sub-genres worth surfacing — they're scored
# as if they had this reach rather than as infinitely specific, so a
# typo'd or junk tag can't outrank a real one on obscurity alone.
_TAG_REACH_FLOOR = 5000.0

# A tag carried by only one of the listener's artists needs to be that
# artist's defining genre to count, not a footnote on them. Last.fm's
# 0..100 tag strength makes the distinction: Quadeca is "art pop" and
# "folktronica" at 100 and "emo rap" at 59, and a single artist's
# third-strongest tag was enough to put emo rap on a listener's page as a
# genre they don't recognise. The niche bonus above made it worse, since
# a rarely-used tag is exactly the kind that gets boosted.
#
# A plain "two or more artists" rule doesn't work: breadth and backer
# count rise together, so it readmits "electronic" and "indie rock" while
# still dropping genuinely specific single-artist genres.
_SOLO_TAG_MIN_STRENGTH = 80.0


def _seed_artists() -> list[dict]:
    """Top artists blended across listening windows, most relevant first.

    Reading a single six-month window made the page effectively static:
    the same five artists drove it for months. Blending a recent window
    over a longer one lets it follow what someone is actually listening
    to now while staying stable against one night's binge.
    """
    merged: dict[str, dict] = {}
    for period, weight in _TASTE_WINDOWS:
        rows = _rec_safe(lambda p=period: lastfm.get_top_artists(p, limit=15), [])
        if not rows:
            continue
        top_count = max((float(r.get("playcount") or 0) for r in rows), default=0.0)
        if top_count <= 0:
            top_count = 1.0
        for row in rows:
            name = (row.get("name") or "").strip()
            if not name:
                continue
            # Normalised within its own window so the windows are
            # comparable before weighting.
            score = (float(row.get("playcount") or 0) / top_count) * weight
            entry = merged.get(name.lower())
            if entry is None:
                merged[name.lower()] = {"name": name, "score": score}
            else:
                entry["score"] += score
    return sorted(merged.values(), key=lambda e: e["score"], reverse=True)


# How far each signal counts when ranking candidates inside a genre.
# Genre affinity is deliberately absent: every candidate in a genre row
# shares that genre, so it can't separate them — it does its work when
# choosing which genres to show at all.
_SCORE_W_ORBIT = 0.45
_SCORE_W_QUALITY = 0.30
_SCORE_W_NOVELTY = 0.25

# Ratings shrink toward this until enough people have voted. AOTY lets a
# 95 from eleven listeners outrank an 88 from three thousand, which is
# noise winning over evidence; the prior pulls thin ratings back toward
# the middle until they've earned their score.
_QUALITY_PRIOR = 70.0
_QUALITY_PRIOR_WEIGHT = 60.0


def _listening_orbit(seeds: list[dict]) -> dict:
    """`artist (lower) -> affinity` for everyone within one hop of the
    listener's top artists on Last.fm's similar-artist graph.

    This is the signal that turns a genre chart into a recommendation.
    Without it a genre row is the same list for everyone who happens to
    share that genre; with it, "highly rated shoegaze" becomes "highly
    rated shoegaze by artists your listening actually connects to". On a
    real profile about a fifth of a genre's candidates land in here —
    dense enough to rank on, sparse enough to discriminate.

    """
    orbit: dict[str, float] = {}
    if not seeds:
        return orbit

    def _sims(entry):
        return entry, _rec_safe(
            lambda: lastfm.get_similar_artists(entry["name"], limit=50), []
        )

    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="orbit") as pool:
        for entry, sims in pool.map(_sims, seeds[:_ORBIT_SEEDS]):
            affinity = float(entry.get("score") or 0) or 1.0
            for s in sims:
                nm = (s.get("name") or "").strip().lower()
                if not nm:
                    continue
                try:
                    match = float(s.get("match") or 0.0)
                except (TypeError, ValueError):
                    match = 0.0
                orbit[nm] = orbit.get(nm, 0.0) + affinity * match
    # The seeds are deliberately NOT boosted into their own orbit. Doing
    # that made a listener's own top artists lead every genre row —
    # Quadeca headed both "Art Pop" and "Folktronica" for someone whose
    # most-played artist is Quadeca. They still appear when the graph
    # links them to another seed, which is a real signal; they just don't
    # get a free ride to the top of a discovery row.
    # Normalise so the weights below mean the same thing regardless of how
    # many seeds contributed or how heavily they're played.
    peak = max(orbit.values(), default=0.0)
    if peak > 0:
        for k in orbit:
            orbit[k] /= peak
    return orbit


# Seeds expanded into the orbit. Each costs one Last.fm call, and the
# graph saturates quickly — eight seeds already reach ~400 artists.
_ORBIT_SEEDS = 8


def _rank_by_taste(rows: list, orbit: dict, played: set) -> list:
    """Order AOTY listing rows by how well they fit this listener.

    Three parts: whether the artist sits in the listener's orbit, how
    well-rated the album is once thin rating counts are discounted, and a
    penalty for artists already in heavy rotation — a row of albums by
    people you already play is a mirror, not a recommendation.
    """
    if not rows:
        return []

    def _score(row) -> float:
        artist = (row.get("artist") or "").strip().lower()
        orbit_fit = orbit.get(artist, 0.0)

        raw = float(row.get("score") or 0.0)
        votes = float(row.get("rating_count") or 0.0)
        # Bayesian shrink toward the prior until the vote count earns it.
        quality = (raw * votes + _QUALITY_PRIOR * _QUALITY_PRIOR_WEIGHT) / (
            votes + _QUALITY_PRIOR_WEIGHT
        ) / 100.0

        novelty = 0.0 if artist in played else 1.0
        return (
            _SCORE_W_ORBIT * orbit_fit
            + _SCORE_W_QUALITY * quality
            + _SCORE_W_NOVELTY * novelty
        )

    return sorted(rows, key=_score, reverse=True)


# Cold-path timings worth keeping after the fact. A bare print goes to
# stdout, which a packaged launch discards — the same reason the player
# mirrors its `[perf] load` line into audio.log. NullHandler if the data
# dir isn't writable so logging never raises on a request thread.
perf_log = logging.getLogger("tideway.perf")
perf_log.setLevel(logging.INFO)
perf_log.propagate = False
if not perf_log.handlers:
    try:
        from logging.handlers import RotatingFileHandler

        from app.paths import user_data_dir

        _ph = RotatingFileHandler(
            str(user_data_dir() / "perf.log"),
            maxBytes=1_000_000,
            backupCount=3,
        )
        _ph.setFormatter(
            logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S")
        )
        perf_log.addHandler(_ph)
    except Exception:
        perf_log.addHandler(logging.NullHandler())


def _taste_profile() -> dict:
    """Infer taste from Last.fm: recency-blended top artists, and their
    community tags aggregated into genres mapped to AOTY slugs (the full
    taxonomy, so sub-genres survive). A disconnected or empty profile is
    fine — sections that depend on it just don't render. This is the
    "listening history" half of the popularity-x-history ranking (#307).
    """
    _t0 = time.monotonic()
    connected = bool(_rec_safe(lambda: lastfm.status().get("connected"), False))
    _t_status = time.monotonic()
    if not connected:
        return {"connected": False, "artist_names": set(), "genres": []}
    top = _seed_artists()
    _t_seed = time.monotonic()
    artist_names = {e["name"].strip().lower() for e in top if e.get("name")}

    # How widely each tag is applied across all of Last.fm. Broad tags
    # ("rock", "electronic") are enormous and say almost nothing about an
    # individual; the sub-genres worth acting on are far rarer.
    chart_tags = _rec_safe(lambda: lastfm.get_chart_top_tags(limit=250), [])
    _t_chart_tags = time.monotonic()
    tag_reach = {
        (t.get("name") or "").strip().lower(): float(t.get("reach") or 0)
        for t in chart_tags
    }

    def _tags_for(entry):
        nm = (entry.get("name") or "").strip()
        if not nm:
            return []
        affinity = float(entry.get("score") or 0) or 1.0
        tags = _rec_safe(
            lambda: lastfm.get_artist_top_tags(nm, limit=_TASTE_TAGS_PER_ARTIST), []
        )
        out = []
        for tag in tags:
            name = (tag.get("name") or "").strip().lower()
            if not name:
                continue
            raw_strength = float(tag.get("count") or 0)
            strength = raw_strength / 100.0
            # Discount by how commonly the tag is applied globally. Without
            # this the ranking just recovers the broadest tag every artist
            # carries, because breadth and tag strength rise together —
            # Boards of Canada is tagged "electronic" (84) as strongly as
            # "ambient" (100), and "idm" is the one that actually describes
            # them. Log so the discount is gentle rather than a cliff.
            reach = max(tag_reach.get(name, 0.0), _TAG_REACH_FLOOR)
            out.append((
                name,
                affinity * strength / (reach ** _TAG_REACH_EXPONENT),
                nm,
                raw_strength,
            ))
        return out

    weights: dict[str, float] = {}
    backers: dict[str, set] = {}
    peak_strength: dict[str, float] = {}
    if top:
        with ThreadPoolExecutor(max_workers=6, thread_name_prefix="taste") as pool:
            for pairs in pool.map(_tags_for, top[:15]):
                for name, w, artist, raw in pairs:
                    if not name:
                        continue
                    weights[name] = weights.get(name, 0.0) + w
                    backers.setdefault(name, set()).add(artist)
                    peak_strength[name] = max(peak_strength.get(name, 0.0), raw)

    # Map inferred genre names to AOTY's full-taxonomy slugs so specific
    # sub-genres (shoegaze, slowcore, art pop) survive instead of dropping.
    # Anything AOTY doesn't recognise falls out here, which also discards
    # Last.fm descriptors that aren't genres at all ("japanese", "seen
    # live") without needing a blocklist.
    _t_artist_tags = time.monotonic()
    name_to_slug = _aoty_genre_slug_map()
    _t_slugs = time.monotonic()
    genres: list = []
    seen_slugs: set = set()
    for gname, _w in sorted(weights.items(), key=lambda kv: kv[1], reverse=True):
        # One artist's passing association isn't a genre the listener has.
        if len(backers.get(gname, ())) < 2 and \
                peak_strength.get(gname, 0.0) < _SOLO_TAG_MIN_STRENGTH:
            continue
        hit = name_to_slug.get(gname)
        if hit and hit[0] and hit[0] not in seen_slugs:
            seen_slugs.add(hit[0])
            genres.append((hit[0], hit[1], _w))
        if len(genres) >= _TASTE_GENRE_MAX:
            break

    # Obscurity: how much of your top rotation overlaps Last.fm's global
    # charts. A niche listener (little overlap) should have raw popularity
    # count for less and genre fit for more, or "Popular in Your Orbit"
    # just becomes the global chart. 0 = fully niche, 1 = fully mainstream.
    chart = _rec_safe(lambda: lastfm.get_chart_top_artists(limit=500), [])
    _t_chart_artists = time.monotonic()
    chart_names = {
        (a.get("name") or "").strip().lower() for a in chart if a.get("name")
    }
    mainstream_ratio = (
        len(artist_names & chart_names) / len(artist_names) if artist_names else 0.5
    )
    # Every For You row blocks on this build behind _taste_cache_lock, so
    # a cold profile is the whole page's time-to-first-row. Measured at
    # roughly 30 s on a real cold start without anything saying which of
    # these six phases owned it — five are Last.fm round trips and one
    # (_aoty_genre_slug_map) harvests a couple of years of AOTY pages.
    # Same one-line-at-the-bottom shape as the player's `[perf] load`.
    _ms = lambda a, b: (b - a) * 1000.0
    _perf = (
        f"[perf] taste_profile total={_ms(_t0, _t_chart_artists):.0f}ms "
        f"status={_ms(_t0, _t_status):.0f}ms "
        f"seed_artists={_ms(_t_status, _t_seed):.0f}ms "
        f"chart_tags={_ms(_t_seed, _t_chart_tags):.0f}ms "
        f"artist_tags={_ms(_t_chart_tags, _t_artist_tags):.0f}ms "
        f"genre_slugs={_ms(_t_artist_tags, _t_slugs):.0f}ms "
        f"chart_artists={_ms(_t_slugs, _t_chart_artists):.0f}ms "
        f"artists={len(top)} genres={len(genres)}"
    )
    print(_perf, flush=True)
    perf_log.info(_perf)
    return {
        "connected": True,
        "artist_names": artist_names,
        "genres": genres,
        "mainstream_ratio": mainstream_ratio,
        # Computed once here and handed to every row: it costs eight
        # Last.fm calls, and each row re-deriving it would multiply that
        # for no benefit.
        "orbit": _listening_orbit(top),
    }


def _aoty_section(key, title, subtitle, listing, profile, taste_rank, deep=False,
                  owned: Optional[set] = None, rotate: bool = False,
                  size: int = _SECTION_SIZE) -> dict:
    """Build one AOTY-backed section. When `taste_rank`, re-order the
    (cheap) AOTY listing by a blend of popularity (AOTY score) and genre
    affinity before resolving only the top slice to Tidal.

    The blend is obscurity-aware: for a niche listener popularity counts
    for less and genre fit for more, so their rows don't collapse into the
    global chart. `deep` inverts it — genre fit with a popularity *penalty*
    — to surface the hidden-gem end of a genre ("Deep Cuts")."""
    items = list(listing or [])
    if taste_rank or deep:
        top_slugs = {s for s, _, _ in profile.get("genres", [])}
        mainstream = profile.get("mainstream_ratio", 0.5)
        if deep:
            # Favor genre fit, penalize chart popularity -> lesser-known.
            def _score(it):
                pop = float(it.get("score") or 0)
                aff = 40.0 if (set(it.get("genre_slugs") or []) & top_slugs) else 0.0
                return aff - pop * 0.3
        else:
            # pop weight 0.3 (niche) .. 0.8 (mainstream); affinity the inverse.
            pop_w = 0.3 + 0.5 * mainstream
            aff_w = 40.0 - 20.0 * mainstream

            def _score(it):
                pop = float(it.get("score") or 0)  # AOTY 0..100
                aff = aff_w if (set(it.get("genre_slugs") or []) & top_slugs) else 0.0
                return pop * pop_w + aff

        items.sort(key=_score, reverse=True)
    # Rotate rather than always resolving the head of the ranking. The
    # underlying chart barely moves week to week, so without this the row
    # shows the same albums until the year turns over.
    items = _rotate(items, _SECTION_RESOLVE_POOL) if rotate else items[:_SECTION_RESOLVE_POOL]
    # Resolution is one Tidal search per album on a cold cache, and it
    # is the last unmeasured stretch of the For You cold load. The taste
    # profile accounts for 4.5 s of roughly thirty; the AOTY listing
    # above is cached for a day. If the rest is here, this line says so.
    _t_resolve = time.monotonic()
    resolved = _rec_safe(lambda: aoty_resolver.resolve_listing(items), []) or []
    _resolve_ms = (time.monotonic() - _t_resolve) * 1000.0
    if _resolve_ms >= 250.0:
        _perf = (
            f"[perf] rec_resolve key={key} "
            f"resolve={_resolve_ms:.0f}ms "
            f"listing_items={len(items)} resolved={len(resolved)}"
        )
        print(_perf, flush=True)
        perf_log.info(_perf)
    albums = [
        it["tidal_album"]
        for it in resolved
        if it.get("tidal_album") and it["tidal_album"].get("available")
    ]
    return {
        "key": key,
        "title": title,
        "subtitle": subtitle,
        "albums": _dedupe_cap_albums(albums, size, exclude=owned),
    }


def _section_fans_also_like(
    owned: Optional[set] = None, size: int = _SECTION_SIZE
) -> dict:
    """Listener-overlap discovery (#307): artists that people who like your
    top artists also play, resolved to their Tidal albums. Driven by
    Last.fm's `artist.getSimilar` collaborative-filtering graph — "fans of X
    also listen to Y" — so every pick is corroborated by real shared
    listening rather than a structural link. That's the distinction from the
    old relationship-graph row: a bandmate or collaborator only counts here
    if fans of the seed actually listen to them, and getSimilar's graph is
    built from listening, so obscure names with no audience never enter the
    candidate pool in the first place.

    Cross-seed corroboration: an artist that several of your favorites share
    ranks highest (their Last.fm `match` scores sum across seeds).
    Opportunistic — drops out when there's too little to fill a shelf."""
    # Same recency-blended seeds the rest of the page uses. Reading a raw
    # six-month window here left this row anchored to whatever dominated
    # half a year while the genre rows had already moved on.
    top = _seed_artists()
    seeds = [(t.get("name") or "").strip() for t in top[:6]]
    seeds = [s for s in seeds if s]
    # Everything the user already plays — this row is for discovery, so we
    # don't hand back the favorites that seeded it.
    own = {(t.get("name") or "").strip().lower() for t in top if t.get("name")}
    if not seeds:
        return {
            "key": "fans_also_like",
            "title": "Fans Also Like",
            "subtitle": "Artists listeners of your favorites also play",
            "albums": [],
        }

    def _sims(seed):
        return _rec_safe(lambda s=seed: lastfm.get_similar_artists(s, limit=15), [])

    # Aggregate similar artists across seeds. Last.fm's `match` (0..1) is the
    # overlap strength; summing it rewards artists shared by several of your
    # favorites, and we attribute each pick to the seed it matched strongest.
    scored: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="fansim") as pool:
        for seed, sims in zip(seeds, pool.map(_sims, seeds)):
            for s in sims:
                nm = (s.get("name") or "").strip()
                low = nm.lower()
                if not nm or low in own:
                    continue
                try:
                    match = float(s.get("match") or 0.0)
                except (TypeError, ValueError):
                    match = 0.0
                entry = scored.get(low)
                if entry is None:
                    scored[low] = {"name": nm, "score": match, "seed": seed, "best": match}
                elif match > entry["best"]:
                    entry["score"] += match
                    entry["best"] = match
                    entry["seed"] = seed
                else:
                    entry["score"] += match

    # Round-robin across seeds rather than taking the global top by score.
    # Summed match favours whichever seed has the densest neighbourhood on
    # Last.fm's graph, and a seed like a game soundtrack sits in a tight
    # cluster where everything scores high — left unchecked it filled a
    # third of the shelf with one cluster. Taking the strongest remaining
    # pick from each seed in turn spans the user's taste instead, the same
    # way _album_recommendations round-robins across reasons.
    by_seed: "OrderedDict[str, list]" = OrderedDict()
    for e in sorted(scored.values(), key=lambda e: e["score"], reverse=True):
        by_seed.setdefault(e["seed"], []).append(e)

    ranked: list[dict] = []
    while len(ranked) < _FANS_CANDIDATES:
        progressed = False
        for entries in by_seed.values():
            if not entries:
                continue
            ranked.append(entries.pop(0))
            progressed = True
            if len(ranked) >= _FANS_CANDIDATES:
                break
        if not progressed:
            break

    def _albums_for(entry):
        res = _rec_safe(lambda: tidal.search(entry["name"], limit=3), {}) or {}
        arts = res.get("artists") or []
        if not arts:
            return []
        artist_obj = arts[0]
        # Tidal search can collapse a distinct similar-artist name back onto
        # an artist the user already plays (e.g. "John Mayer Trio" resolves to
        # John Mayer). Discovery means new artists, so drop it when the
        # *resolved* artist is one of their favorites, not just when the
        # candidate name is.
        if (getattr(artist_obj, "name", "") or "").strip().lower() in own:
            return []
        albs = _rec_safe(lambda a=artist_obj: list(a.get_albums(limit=2) or []), [])
        out = []
        for alb in albs:
            d = _rec_safe(lambda a=alb: album_to_dict(a), None)
            if d and d.get("available"):
                d["reason"] = f"Fans of {entry['seed']} also like"
                out.append(d)
        return out

    albums: list = []
    if ranked:
        with ThreadPoolExecutor(max_workers=6, thread_name_prefix="fansres") as pool:
            for a in pool.map(_albums_for, ranked):
                albums.extend(a)
    albums = _dedupe_cap_albums(albums, size, exclude=owned)
    return {
        "key": "fans_also_like",
        "title": "Fans Also Like",
        "subtitle": "Artists listeners of your favorites also play",
        # Drop the row unless it earns its place — opportunistic by design.
        "albums": albums if len(albums) >= 3 else [],
    }


def _genre_blend(key: str, title: str, subtitle: str, fetch, profile,
                 owned: Optional[set] = None, size: int = _SECTION_SIZE) -> dict:
    """One row blended across the listener's top genres.

    AOTY's genre page yields only a handful of albums per section, so a
    single genre can't fill a shelf. Interleaving the listener's genres
    round-robin fills it while keeping the row representative of their
    taste rather than of whichever genre happens to be listed deepest —
    the same reason "Fans Also Like" round-robins across seeds.
    """
    genres = profile.get("genres", [])[:_GENRE_BLEND_SEEDS]
    if not genres:
        return {"key": key, "title": title, "subtitle": subtitle, "albums": []}

    orbit = profile.get("orbit") or {}
    played = profile.get("artist_names") or set()

    def _for(seed):
        slug, name, _w = seed
        rows = _rec_safe(lambda s=slug: fetch(s), []) or []
        # Rank by fit before rotating, so the rotation walks through a
        # list ordered for this listener rather than through AOTY's
        # ranking. Without this the row is the same chart for everyone
        # who happens to share the genre.
        rows = _rank_by_taste(rows, orbit, played)
        return name, _rotate(rows[:_GENRE_RANK_POOL], _GENRE_ROTATION_WINDOW,
                             _GENRE_ROTATION_STRIDE)

    per_genre: "OrderedDict[str, list]" = OrderedDict()
    with ThreadPoolExecutor(max_workers=5, thread_name_prefix="genreblend") as pool:
        for name, rows in pool.map(_for, genres):
            if rows:
                per_genre[name] = list(rows)

    interleaved: list[dict] = []
    while True:
        progressed = False
        for rows in per_genre.values():
            if rows:
                interleaved.append(rows.pop(0))
                progressed = True
        if not progressed:
            break

    resolved = _rec_safe(
        lambda: aoty_resolver.resolve_listing(interleaved[:_SECTION_RESOLVE_POOL]), []
    ) or []
    albums = [
        it["tidal_album"]
        for it in resolved
        if it.get("tidal_album") and it["tidal_album"].get("available")
    ]
    return {
        "key": key,
        "title": title,
        "subtitle": subtitle,
        "albums": _dedupe_cap_albums(albums, size, exclude=owned),
    }


# Static metadata for the main-page rows, in display order. The manifest
# endpoint hands these to the frontend so it can paint skeleton rows
# before any section resolves; each row's albums then arrive from its own
# /recommendations/section/<key> request. "fans" is listener-overlap
# discovery and only exists when Last.fm is connected.
# key, title, subtitle, view_more. Each row now has a "show more"
# drill-down: "genres" opens its richer row-per-genre page; the rest open
# a generic grid of that row at /for-you/<key>. The shelf shows
# _SECTION_SIZE and the drill-down shows the rest of the already-resolved
# pool, so "show more" costs no extra Tidal resolution.
_REC_SECTION_META: list[tuple[str, str, str, Optional[str]]] = [
    ("new", "New Releases For You",
     "Fresh in the genres you listen to", "/for-you/new"),
    ("genres", "From Your Genres",
     "Highest rated in the genres you listen to", "/for-you/genres"),
    ("popular", "Popular in Your Orbit",
     "Highly rated this year, tuned to your genres", "/for-you/popular"),
    ("fans", "Fans Also Like",
     "Artists listeners of your favorites also play", "/for-you/fans"),
]
_REC_SECTION_KEYS = [k for k, *_ in _REC_SECTION_META]
_REC_VIEW_MORE = {k: vm for k, _t, _s, vm in _REC_SECTION_META}


def _build_one_rec_section(
    key: str, profile: dict, owned: set, size: int = _SECTION_SIZE
) -> Optional[dict]:
    """Build a single For You row, capped to `size` albums. Shared by the
    whole-page build and the per-section endpoint so the two can't drift;
    each row fans out its own AOTY / Tidal / Last.fm calls. `size` is the
    display cap only — the resolve pool is unchanged, so the drill-down's
    larger `size` shows more of the already-resolved albums for free."""
    section: Optional[dict] = None
    if key == "new":
        # New releases scoped to the listener's genres, rather than AOTY's
        # global this-week list re-ranked by taste (which mostly surfaced
        # whatever was popular that week regardless of genre).
        section = _genre_blend(
            "new_releases", "New Releases For You",
            "Fresh in the genres you listen to",
            lambda s: aoty_module.recent_releases_by_genre(s, 30), profile,
            owned=owned, size=size,
        )
    elif key == "genres":
        # The genre canon, all-time rather than "best of <this year>".
        section = _genre_blend(
            "from_your_genres", "From Your Genres",
            "Highest rated in the genres you listen to",
            lambda s: aoty_module.top_albums_by_genre(s, 50), profile,
            owned=owned, size=size,
        )
    elif key == "popular":
        year = datetime.now().year
        section = _aoty_section(
            "popular", "Popular in Your Orbit",
            "Highly rated this year, tuned to your genres",
            _rec_safe(lambda: aoty_module.top_albums_of_year(year, 100), []),
            profile, True, owned=owned, rotate=True, size=size,
        )
    elif key == "fans":
        # Listener-overlap discovery — only when Last.fm is connected
        # (that's where the seed artists and their getSimilar graph
        # come from).
        if not profile.get("connected"):
            return None
        section = _section_fans_also_like(owned=owned, size=size)
    if section is None:
        return None
    view_more = _REC_VIEW_MORE.get(key)
    if view_more:
        section = {**section, "view_more": view_more}
    return section


def _build_recommendation_sections() -> list[dict]:
    """Assemble the sectioned "For You" page. Section builders run in
    parallel (each fans out its own Tidal/AOTY calls); empty sections are
    dropped so the page never shows a bare heading."""
    profile = _taste_profile_cached()
    # Resolved once and handed to every builder so each excludes saved
    # albums *before* truncating to the shelf size, rather than spending
    # slots on albums a later pass would discard.
    owned = _owned_album_ids()

    keys = [k for k in _REC_SECTION_KEYS if k != "fans" or profile.get("connected")]
    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="recsec") as pool:
        futs = {
            pool.submit(_build_one_rec_section, k, profile, owned): k
            for k in keys
        }
        for fut in futs:
            r = _rec_safe(lambda f=fut: f.result(), None)
            if r:
                results[futs[fut]] = r

    ordered = [
        results.get("new"),
        results.get("genres"),
        results.get("popular"),
        results.get("fans"),
    ]
    # Saved albums are already excluded inside each builder, ahead of
    # truncation, so nothing to filter here — just drop empty rows.
    out = [s for s in ordered if s and s.get("albums")]

    blend = _blend_top_row(out)
    if not blend:
        return out
    # Pulling picks up into the blend thins the rows below it. A shelf
    # left with one or two cards reads as broken rather than short, and
    # its albums are still on the page — they moved up into the blend —
    # so drop it rather than render a stub.
    return [blend] + [s for s in out if len(s["albums"]) >= _BLEND_MIN_REMAINDER]


# Albums on the blended top row.
_BLEND_SIZE = 18
# A row left thinner than this once the blend has taken its picks is
# dropped — the albums are still on the page, one shelf higher.
_BLEND_MIN_REMAINDER = 3


def _blend_top_row(sections: list[dict]) -> Optional[dict]:
    """One shelf drawing the strongest remaining pick from every row in
    turn (#307).

    Deliberately *not* a scored merge. The signals feeding these rows —
    AOTY's 0..100 rating, Last.fm's 0..1 overlap, Tidal's module position
    — measure different things on incomparable scales, and the previous
    attempt at reconciling them used hand-picked constants that made a
    weak Tidal pick outrank a near-perfect Last.fm match. Round-robin
    needs no common scale: it just guarantees no source can dominate.

    Every card keeps a reason, falling back to the row it came from, so
    the shelf stays legible — you can always see why something is there,
    and a source producing junk is visible rather than buried.

    Built from the already-assembled rows, so it costs no extra fetches.
    Picks are removed from their source row to avoid showing an album
    twice on one page.
    """
    pools = [(s, list(s.get("albums") or [])) for s in sections if s.get("albums")]
    if len(pools) < 2:
        # A "blend" of one row is just that row with a different title.
        return None

    picked: list[dict] = []
    taken: set = set()
    while len(picked) < _BLEND_SIZE:
        progressed = False
        for section, pool in pools:
            while pool:
                album = pool.pop(0)
                aid = str(album.get("id") or "")
                if not aid or aid in taken:
                    continue
                entry = dict(album)
                if not entry.get("reason"):
                    entry["reason"] = section["title"]
                picked.append(entry)
                taken.add(aid)
                progressed = True
                break
            if len(picked) >= _BLEND_SIZE:
                break
        if not progressed:
            break

    if len(picked) < 4:
        return None

    # Don't repeat the blended picks further down the page.
    for section in sections:
        section["albums"] = [
            a for a in section["albums"] if str(a.get("id") or "") not in taken
        ]

    return {
        "key": "recommended",
        "title": "Recommended For You",
        "subtitle": "The best of every source, side by side",
        "albums": picked,
    }


@app.get("/api/recommendations/albums")
def recommendations_albums() -> dict:
    """Sectioned taste-based album recommendations for the "For You" page
    (#307): "Made For You", "New Releases For You", per-genre rows, "Popular
    in Your Orbit", and Tidal's "Because you listened to X" modules.

    Returns ``{"enabled": bool, "sections": [{key, title, subtitle,
    albums:[...]}]}``. Off => enabled False, no sections. Cached for 15 min
    because the build fans out many Tidal / Last.fm / AOTY calls."""
    _require_auth()
    if not getattr(settings, "album_recommendations_enabled", True):
        return {"enabled": False, "sections": []}

    def _build() -> dict:
        payload = {"enabled": True, "sections": _build_recommendation_sections()}
        # Record what this build served so row quality can be compared
        # against what actually got played later. Never let analytics
        # break the page.
        _rec_safe(
            lambda: rec_analytics.record_impressions(payload["sections"]), None
        )
        return payload

    return _recs_serve_swr("sections", _build)


@app.get("/api/recommendations/manifest")
def recommendations_manifest() -> dict:
    """The For You page's row list — keys, titles, subtitles only, no
    albums. Lets the page paint skeleton rows instantly and then load each
    row's albums in parallel from /recommendations/section/<key>, instead
    of blocking on one request that builds the whole page. Cheap: an
    enabled check plus a Last.fm-connected check for the 'fans' row."""
    _require_auth()
    if not getattr(settings, "album_recommendations_enabled", True):
        return {"enabled": False, "sections": []}
    connected = bool(_rec_safe(lambda: lastfm.status().get("connected"), False))
    sections = [
        {
            "key": key,
            "title": title,
            "subtitle": subtitle,
            **({"view_more": view_more} if view_more else {}),
        }
        for key, title, subtitle, view_more in _REC_SECTION_META
        if key != "fans" or connected
    ]
    return {"enabled": True, "sections": sections}


@app.get("/api/recommendations/section/{key}")
def recommendations_section(key: str, limit: int = _SECTION_SIZE) -> dict:
    """One For You row, built on demand and cached stale-while-revalidate.

    The page fetches every row through here in parallel, so each pops in
    as it resolves rather than the whole page blocking on the slowest one.
    All rows share the memoised taste profile, so the ~26-call profile is
    paid once per page rather than once per section. `limit` caps the row
    (the shelf's default is _SECTION_SIZE; the "show more" drill-down asks
    for the rest of the already-resolved pool, up to _SECTION_RESOLVE_POOL,
    so it costs no extra resolution). Returns ``{"section": {...}}`` or
    ``{"section": null}`` for an off/empty row (e.g. 'fans' with Last.fm
    disconnected) so the page can drop it."""
    _require_auth()
    if not getattr(settings, "album_recommendations_enabled", True):
        return {"section": None}
    if key not in _REC_SECTION_KEYS:
        raise HTTPException(status_code=404, detail="unknown section")
    size = max(1, min(int(limit), _SECTION_RESOLVE_POOL))

    def _build() -> dict:
        # Timed because the For You page's cold load is the app's worst
        # latency and nobody could say where it went. The taste profile
        # turned out to be 4.5 s of it (measured, see _taste_profile),
        # which leaves most of the wait somewhere in here — resolving
        # each album against Tidal and fetching AOTY pages. Same
        # one-line-per-build shape, so a cold start reports every row.
        _t0 = time.monotonic()
        profile = _taste_profile_cached()
        _t_profile = time.monotonic()
        owned = _owned_album_ids()
        _t_owned = time.monotonic()
        section = _build_one_rec_section(key, profile, owned, size=size)
        _t_section = time.monotonic()
        _ms = lambda a, b: (b - a) * 1000.0
        _perf = (
            f"[perf] rec_section key={key} size={size} "
            f"total={_ms(_t0, _t_section):.0f}ms "
            f"taste_profile={_ms(_t0, _t_profile):.0f}ms "
            f"owned_albums={_ms(_t_profile, _t_owned):.0f}ms "
            f"build_section={_ms(_t_owned, _t_section):.0f}ms "
            f"albums={len((section or {}).get('albums') or [])}"
        )
        print(_perf, flush=True)
        perf_log.info(_perf)
        if section and section.get("albums"):
            _rec_safe(
                lambda: rec_analytics.record_impressions([section]), None
            )
            return {"section": section}
        return {"section": None}

    return _recs_serve_swr(f"section:{key}:{size}", _build)


def _genre_drilldown_sections() -> list[dict]:
    """One section per top genre — the drill-down behind "From Your Genres".

    The shelf on the main page blends the genres together to fill a row;
    here each genre keeps its own row, which is the point of drilling in.
    Both read the same cached genre pages, so opening this costs nothing
    beyond resolving the extra albums to Tidal.
    """
    profile = _taste_profile_cached()
    genres = profile.get("genres", [])[:_GENRE_HUB_MAX]
    if not genres:
        return []
    owned = _owned_album_ids()
    orbit = profile.get("orbit") or {}
    played = profile.get("artist_names") or set()

    def _build(seed):
        slug, name, _w = seed
        return _genre_page(slug, name, 0, _GENRE_PAGE_SIZE, owned, orbit, played)

    with ThreadPoolExecutor(max_workers=5, thread_name_prefix="genredrill") as pool:
        return [
            s for s in pool.map(_build, genres)
            if len(s["albums"]) >= _GENRE_HUB_MIN_ALBUMS
        ]


# Albums per genre row on the drill-down, and per "load more" press.
# Deliberately below a full shelf: the drill-down now carries a dozen
# genre rows, and each album resolved costs a Tidal search on a cold
# cache. Twelve rows of twelve is comparable to what five rows of
# eighteen cost before, and every row can page deeper on demand.
_GENRE_PAGE_SIZE = 12


def _genre_page(slug: str, name: str, offset: int, limit: int,
                owned: Optional[set] = None, orbit: Optional[dict] = None,
                played: Optional[set] = None) -> dict:
    """One window of a genre's canon, for paging in from the drill-down.

    Pagination is over AOTY's listing, not over the rendered albums: an
    entry can drop out here because Tidal doesn't carry it or because the
    listener already owns it, so a window of N rarely renders exactly N.
    Reporting `has_more` off the listing keeps "load more" honest — it
    means "AOTY has further entries", which is the thing that actually
    runs out.
    """
    want = offset + limit
    # Fetch a full listing page even when a small window is asked for, so
    # the weekly rotation below has somewhere to move. One AOTY page
    # either way, so this costs nothing extra.
    listing = _rec_safe(
        lambda: aoty_module.top_albums_by_genre(slug, max(want + 1, _GENRE_PAGE_POOL)), []
    )
    # Start the genre somewhere different each week. Without this the
    # drill-down is a fixed all-time ranking: the same album leads
    # "Shoegaze" forever, which is the staleness the main page rotation
    # was meant to solve — it just never reached this surface.
    #
    # Rotating the sequence rather than the client's offset keeps paging
    # honest: "load more" still walks forward through this week's order
    # instead of jumping around.
    # Same taste ranking the main page applies, so drilling into a genre
    # doesn't drop back to AOTY's generic chart order.
    listing = _rank_by_taste(listing, orbit or {}, played or set())
    # Start inside the best-ranked head, then page forward through the
    # full ranked order — so "load more" still goes deeper rather than
    # circling the same top slice.
    base = _rotation_offset(min(len(listing), _GENRE_RANK_POOL),
                            _GENRE_ROTATION_STRIDE)
    sequence = listing[base:] + listing[:base]
    has_more = want < len(sequence)
    window = sequence[offset:want]
    resolved = _rec_safe(lambda: aoty_resolver.resolve_listing(window), []) or []
    albums = [
        it["tidal_album"]
        for it in resolved
        if it.get("tidal_album") and it["tidal_album"].get("available")
    ]
    return {
        "key": f"genre:{slug}",
        "title": name,
        "subtitle": f"Highest rated {name}",
        "slug": slug,
        "offset": offset,
        # Where the next page starts, in listing positions. The client
        # can't derive this from what it rendered: a window of twelve
        # rarely renders twelve once saved albums and the per-artist cap
        # have taken their cut, so paging by the rendered count re-served
        # rows it had already consumed.
        "next_offset": want,
        "has_more": has_more,
        "albums": _dedupe_cap_albums(albums, limit, exclude=owned),
    }


@app.get("/api/recommendations/genres")
def recommendations_genres() -> dict:
    """A row per genre the listener actually plays (#307)."""
    _require_auth()
    if not getattr(settings, "album_recommendations_enabled", True):
        return {"enabled": False, "sections": []}
    now = time.monotonic()
    with _recs_cache_lock:
        c = _recs_cache.get("genres")
        if c and (now - c[0]) < _RECS_CACHE_TTL_SEC:
            return c[1]
    payload = {"enabled": True, "sections": _genre_drilldown_sections()}
    with _recs_cache_lock:
        _recs_cache["genres"] = (time.monotonic(), payload)
    return payload


@app.get("/api/recommendations/genre/{slug}")
def recommendations_genre(slug: str, offset: int = 0, limit: int = 18) -> dict:
    """One page of a single genre's canon — backs "load more" (#307).

    Not cached: the drill-down's first page comes from the cached
    `/genres` payload, and later pages are a deliberate user action, so
    caching them would mostly hold windows nobody asks for twice. The
    underlying AOTY listing and album resolutions are both cached
    anyway, so a repeat press is cheap.
    """
    _require_auth()
    if not getattr(settings, "album_recommendations_enabled", True):
        return {"enabled": False, "section": None}
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), 50))
    name = next(
        (n for s_, n, _w in _taste_profile_cached().get("genres", []) if s_ == slug),
        slug.partition("-")[2].replace("-", " ").title(),
    )
    profile = _taste_profile_cached()
    name = next(
        (n for s_, n, _w in profile.get("genres", []) if s_ == slug), name
    )
    section = _genre_page(
        slug, name, offset, limit, _owned_album_ids(),
        profile.get("orbit") or {}, profile.get("artist_names") or set(),
    )
    return {"enabled": True, "section": section}


@app.get("/api/recommendations/stats")
def recommendations_stats() -> dict:
    """Per-row engagement for the For You page (#307).

    Answers "which rows are actually working" with numbers rather than
    opinion. Compare `play_rate` *between* rows: the play signal is joined
    from scrobble text so it under-counts, but it under-counts every row
    the same way. `liked` is exact.
    """
    _require_auth()
    scrobbles = _rec_safe(lambda: lastfm.get_recent_tracks(limit=200), [])
    played = rec_analytics.played_keys_from_scrobbles(scrobbles)
    liked = {
        str(getattr(a, "id", "") or "")
        for a in _rec_safe(lambda: list(tidal.get_favorite_albums() or []), [])
    }
    return rec_analytics.stats(played_keys=played, liked_ids=liked)


# ---------------------------------------------------------------------------
# Playlist folders — minimal CRUD. tidalapi exposes create_folder + Folder
# methods but doesn't have a clean "list all folders" surface, so the
# sidebar doesn't render them yet. These endpoints let the UI create/rename/
# delete folders once that listing gap is closed (probably via a raw API
# call when we have a live account to test against).
# ---------------------------------------------------------------------------


class CreateFolderRequest(BaseModel):
    title: str
    parent_id: str = "root"


@app.post("/api/folders")
def create_folder(req: CreateFolderRequest) -> dict:
    _require_auth()
    title = req.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title required")
    try:
        folder = tidal.session.user.create_folder(title, req.parent_id or "root")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"id": folder.id, "name": folder.name}


def _get_folder(folder_id: str):
    try:
        # `user.folder` is the ROOT folder; for any other id we reach into
        # tidalapi's Folder constructor via the public factory.
        if folder_id == "root":
            return tidal.session.user.folder
        return tidalapi.playlist.Folder(tidal.session, folder_id)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))


class RenameFolderRequest(BaseModel):
    title: str


@app.put("/api/folders/{folder_id}")
def rename_folder(folder_id: str, req: RenameFolderRequest) -> dict:
    _require_auth()
    folder = _get_folder(folder_id)
    title = req.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title required")
    try:
        folder.rename(title)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"ok": True}


@app.delete("/api/folders/{folder_id}")
def delete_folder(folder_id: str) -> dict:
    _require_auth()
    folder = _get_folder(folder_id)
    try:
        folder.remove()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"ok": True}


class AddPlaylistsToFolderRequest(BaseModel):
    playlist_ids: list[str]


@app.post("/api/folders/{folder_id}/playlists")
def add_playlists_to_folder(folder_id: str, req: AddPlaylistsToFolderRequest) -> dict:
    _require_auth()
    folder = _get_folder(folder_id)
    try:
        folder.add_items(req.playlist_ids)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"ok": True, "added": len(req.playlist_ids)}


@app.post("/api/playlists/{playlist_id}/tracks/move")
def move_track_in_playlist(playlist_id: str, req: MoveTrackRequest) -> dict:
    """Reorder a track within a user-owned playlist.

    `media_id` is the Tidal track ID; `position` is the 0-based target index.
    tidalapi's UserPlaylist.move_by_id handles the wire protocol.
    """
    _require_auth()
    playlist = _get_owned_playlist(playlist_id)
    try:
        playlist.move_by_id(req.media_id, req.position)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    _invalidate_detail_cache_entry(f"playlist:{playlist_id}")
    return {"ok": True}


# ---------------------------------------------------------------------------
# Static frontend (packaged builds)
#
# When a Vite build exists at <resource_dir>/web/dist, serve it as the
# frontend: hashed assets under /assets (with far-future caching) and an
# SPA fallback that returns index.html for any unmatched GET so React
# Router can handle client-side routes like /search/foo or /settings.
#
# Registered AFTER every /api/* route above — order matters because the
# fallback matches {full_path:path} and would otherwise shadow real API
# endpoints. In dev (vite serves :5173 directly) the dist/ dir doesn't
# exist and this whole block no-ops.
# ---------------------------------------------------------------------------


_DIST_DIR = bundled_resource_dir() / "web" / "dist"

if _DIST_DIR.is_dir():
    _ASSETS_DIR = _DIST_DIR / "assets"
    if _ASSETS_DIR.is_dir():
        # Vite emits hashed filenames under /assets — safe to cache forever.
        app.mount(
            "/assets",
            StaticFiles(directory=_ASSETS_DIR),
            name="assets",
        )

    _INDEX_HTML = _DIST_DIR / "index.html"
    _DIST_ROOT_RESOLVED = _DIST_DIR.resolve()

    @app.get("/{full_path:path}", include_in_schema=False)
    async def _spa_fallback(full_path: str) -> Response:
        # /api and /assets are already routed above; anything landing here
        # is either a top-level static file (favicon.ico, robots.txt) or
        # a client-side route. Resolve-and-check keeps path traversal
        # (`..`) from escaping _DIST_DIR even if Starlette's routing
        # normalization misses something.
        # Unknown /api/* paths should 404, not silently serve the SPA shell —
        # that would make typos in API clients very confusing to debug.
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404)
        if full_path:
            candidate = (_DIST_DIR / full_path).resolve()
            try:
                candidate.relative_to(_DIST_ROOT_RESOLVED)
            except ValueError:
                candidate = None
            if candidate and candidate.is_file():
                return FileResponse(candidate)
        if _INDEX_HTML.is_file():
            # no-store on index.html so a user who updates the app doesn't
            # get stuck on a cached shell pointing at stale hashed bundles.
            return FileResponse(
                _INDEX_HTML, headers={"Cache-Control": "no-store"}
            )
        raise HTTPException(status_code=404)
