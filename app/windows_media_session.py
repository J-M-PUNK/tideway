"""Windows media session (System Media Transport Controls).

Without this module, Tideway has no media session on Windows. The
only media-key handling was the pynput hook in `app/global_keys.py`,
which watches the raw key but doesn't claim it, so Windows still
delivers play/pause to whichever app *does* own a session. With a
YouTube tab open, one key press started the video and toggled
Tideway at the same time (#489).

This bridge is the Windows counterpart of the macOS Now Playing
bridge (`app/audio/macos_now_playing.py`) and the Linux MPRIS service
(`app/mpris.py`):

  1. Registers a System Media Transport Controls (SMTC) session. Windows
     then routes the hardware media keys, the volume flyout's
     transport buttons, and Bluetooth headset buttons to whichever
     session is current, and only to that one. When Tideway is the
     current session, it gets the key and the browser doesn't; when
     the browser is, the reverse.

  2. Routes the session's button presses to the same local HTTP
     endpoints the other bridges and the pynput listener use, so the
     audio engine doesn't have to know anything about WinRT.

  3. Mirrors playback status and the display metadata (pushed by the
     frontend via /api/now-playing) into the session, so the flyout
     and lock screen show the right track and the right play/pause
     state. Windows uses that status to turn the toggle key into a
     Play or Pause press.

An unpackaged desktop app gets an SMTC through a `MediaPlayer` whose
command manager is disabled: the player never plays anything, it only
lends its transport controls. The other route,
`ISystemMediaTransportControlsInterop::GetForWindow`, needs a window
handle, and the server starts before pywebview creates one (and runs
with no window at all under run.sh).

Cleanly degrades:
  - Non-Windows: `start()` returns False and does nothing.
  - Windows without the winrt packages (a stripped build): logs one
    line and returns False. server.py then falls back to the pynput
    listener, so media keys keep working the way they did before.
"""
from __future__ import annotations

import logging
import sys
import threading
from typing import Any, Optional
from urllib import request as urlrequest

log = logging.getLogger(__name__)

# SystemMediaTransportControlsButton values. Spelled out rather than
# read from the winrt enum so the routing table can be tested on any
# platform.
_BUTTON_PLAY = 0
_BUTTON_PAUSE = 1
_BUTTON_NEXT = 6
_BUTTON_PREVIOUS = 7

# Play and Pause both go to the frontend's toggle rather than the
# explicit /api/player/play and /pause endpoints. Windows only sends
# Play while we report not-playing and Pause while we report playing,
# so the intent is the same; the toggle is also what restores the
# last queue when nothing is loaded yet after a launch, which is what
# the media key did before this bridge existed.
BUTTON_ROUTES: dict[int, str] = {
    _BUTTON_PLAY: "/api/hotkey/play_pause",
    _BUTTON_PAUSE: "/api/hotkey/play_pause",
    _BUTTON_NEXT: "/api/hotkey/next",
    _BUTTON_PREVIOUS: "/api/hotkey/previous",
}


def _say(msg: str) -> None:
    """Visible log line, same convention as the other bridges."""
    print(f"[win-media] {msg}", flush=True)


def playback_status_name(state: str) -> str:
    """Map the PCMPlayer state string onto a MediaPlaybackStatus
    member name. Anything that isn't actively playing or paused
    (idle, loading, error) is Stopped as far as Windows is concerned."""
    return {"playing": "PLAYING", "paused": "PAUSED"}.get(state, "STOPPED")


def artwork_uri(url: str) -> Optional[str]:
    """The thumbnail has to be an absolute http(s) URL Windows can
    fetch itself. Anything else is dropped rather than handed to
    `Uri()`, which raises on relative paths."""
    if url.startswith(("https://", "http://")):
        return url
    return None


class WindowsMediaSessionBridge:
    """Owns the SMTC session. Constructed at module import by server.py
    like the other bridges; start() is where the platform check
    happens."""

    def __init__(self, base_url: str = ""):
        self._base_url = base_url.rstrip("/")
        self._lock = threading.Lock()
        self._player: Any = None
        self._smtc: Any = None
        self._button_token: Any = None
        self._winrt: dict[str, Any] = {}
        self._state = "idle"
        self._title = ""
        self._artist = ""
        self._album = ""
        self._artwork_url = ""

    def set_base_url(self, base_url: str) -> None:
        """server.py knows the port only at lifespan time."""
        self._base_url = base_url.rstrip("/")

    @property
    def active(self) -> bool:
        with self._lock:
            return self._smtc is not None

    def start(self) -> bool:
        """Register the session. Returns True when Windows is now
        routing media keys to us, which tells server.py not to start
        the pynput listener as well (both firing would toggle twice).
        Idempotent."""
        if sys.platform != "win32":
            return False
        with self._lock:
            if self._smtc is not None:
                return True
            try:
                from winrt.windows.foundation import Uri
                from winrt.windows.media import (
                    MediaPlaybackStatus,
                    MediaPlaybackType,
                )
                from winrt.windows.media.playback import MediaPlayer
                from winrt.windows.storage.streams import (
                    RandomAccessStreamReference,
                )
            except ImportError as exc:
                _say(f"winrt unavailable, no media session: {exc!r}")
                return False
            self._winrt = {
                "Uri": Uri,
                "MediaPlaybackStatus": MediaPlaybackStatus,
                "RandomAccessStreamReference": RandomAccessStreamReference,
            }
            player = MediaPlayer()
            # Detach the player's own command handling; it plays
            # nothing, and the controls should drive Tideway instead.
            player.command_manager.is_enabled = False
            smtc = player.system_media_transport_controls
            smtc.is_enabled = True
            smtc.is_play_enabled = True
            smtc.is_pause_enabled = True
            smtc.is_next_enabled = True
            smtc.is_previous_enabled = True
            smtc.display_updater.type = MediaPlaybackType.MUSIC
            self._button_token = smtc.add_button_pressed(self._on_button)
            self._player = player
            self._smtc = smtc
            self._apply_locked()
        _say("registered media session")
        return True

    def stop(self) -> None:
        """Drop the session so the flyout stops showing Tideway.
        Called from desktop.py's shutdown path; safe when never
        started."""
        with self._lock:
            smtc, player = self._smtc, self._player
            token = self._button_token
            self._smtc = None
            self._player = None
            self._button_token = None
        if smtc is None:
            return
        smtc.remove_button_pressed(token)
        smtc.is_enabled = False
        player.close()

    # ------------------------------------------------------------------
    # State + metadata (player / HTTP threads)
    # ------------------------------------------------------------------

    def update_state(self, snap: Any) -> None:
        """PCMPlayer subscribe() listener."""
        with self._lock:
            self._state = getattr(snap, "state", "idle") or "idle"
            if self._smtc is not None:
                self._apply_status_locked()

    def update_metadata(
        self,
        *,
        title: str = "",
        artist: str = "",
        album: str = "",
        duration_ms: int = 0,
        artwork_url: str = "",
    ) -> None:
        """Called from /api/now-playing on every track change,
        alongside the macOS and MPRIS mirrors. `duration_ms` is
        accepted for signature parity; the session shows no timeline."""
        with self._lock:
            self._title = title or ""
            self._artist = artist or ""
            self._album = album or ""
            self._artwork_url = artwork_url or ""
            if self._smtc is not None:
                self._apply_metadata_locked()

    def _apply_locked(self) -> None:
        self._apply_status_locked()
        self._apply_metadata_locked()

    def _apply_status_locked(self) -> None:
        status = self._winrt["MediaPlaybackStatus"]
        self._smtc.playback_status = getattr(
            status, playback_status_name(self._state)
        )

    def _apply_metadata_locked(self) -> None:
        updater = self._smtc.display_updater
        props = updater.music_properties
        props.title = self._title
        props.artist = self._artist
        props.album_title = self._album
        uri = artwork_uri(self._artwork_url)
        updater.thumbnail = (
            self._winrt["RandomAccessStreamReference"].create_from_uri(
                self._winrt["Uri"](uri)
            )
            if uri
            else None
        )
        updater.update()

    # ------------------------------------------------------------------
    # Button routing (WinRT thread pool -> local HTTP)
    # ------------------------------------------------------------------

    def _on_button(self, _sender: Any, args: Any) -> None:
        path = BUTTON_ROUTES.get(int(args.button))
        if path is None:
            return
        # The handler runs on a WinRT thread-pool thread; don't hold
        # it for an HTTP round trip.
        threading.Thread(
            target=_safe_post, args=(self._base_url, path), daemon=True
        ).start()


def _safe_post(base_url: str, path: str) -> None:
    if not base_url:
        return
    url = f"{base_url}{path}"
    try:
        req = urlrequest.Request(url, method="POST")
        with urlrequest.urlopen(req, timeout=5.0):  # noqa: S310
            pass
    except OSError as exc:
        # URLError and timeouts both land here. A dead endpoint during
        # startup or shutdown is expected; the next press tries again.
        log.debug("win-media post %s failed: %r", path, exc)
