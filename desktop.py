"""Packaged desktop entry point.

Starts the FastAPI server on a fixed loopback port, opens a pywebview
window pointed at it, and tears everything down cleanly when the window
closes. Single-instance: a second launch detects the running copy via
/api/health, asks it to focus its window, and exits.

Import chain note: importing `server` eagerly instantiates TidalClient,
Downloader, and everything else. That's intentional — we want to fail
fast (missing data dir, broken session file, etc.) before showing the
window, so the user sees a real error in the console instead of a
hung blank webview.
"""
from __future__ import annotations

import argparse
import io
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional


# PyInstaller's windowed mode on Windows (`console=False` in the spec)
# starts the process with no console attached, so `sys.stdout` and
# `sys.stderr` come up as `None`. Anything that calls `.write()` or
# `.isatty()` on them then crashes — uvicorn's DefaultFormatter is the
# canonical victim, but every `print(..., file=sys.stderr, ...)` we have
# would trip the same wire. Wire both streams to os.devnull so logging
# is silently dropped instead of bringing the app down at startup.
#
# encoding="utf-8" + errors="replace" matters: without them the wrapper
# inherits the locale code page (cp1250 on Polish Windows, cp1252 on
# Western European, etc.) with strict error handling. A `print()` of a
# string containing characters outside that code page raises
# UnicodeEncodeError, which bricks any worker thread that prints a
# non-ASCII track title. Issues #7, #36, #70 all trace back to this.
if sys.stdout is None:
    sys.stdout = io.TextIOWrapper(
        open(os.devnull, "wb"),
        encoding="utf-8",
        errors="replace",
        write_through=True,
    )
if sys.stderr is None:
    sys.stderr = io.TextIOWrapper(
        open(os.devnull, "wb"),
        encoding="utf-8",
        errors="replace",
        write_through=True,
    )

# Dev-mode + console-mode frozen builds also have real stderr/stdout,
# which on Windows still inherit the locale code page with strict
# errors. Reconfigure to errors="replace" so a print of a non-encodable
# character degrades to a `?` instead of raising. No behavior change on
# Linux/macOS where the default encoding is already UTF-8.
for _stream in (sys.stdout, sys.stderr):
    reconfigure = getattr(_stream, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(errors="replace")
        except (ValueError, OSError):
            # Some wrappers (e.g. pytest captures, the io.TextIOWrapper
            # we just created above with errors already set) refuse a
            # second reconfigure. Not load-bearing — skip.
            pass


def _configure_webview2_autoplay() -> None:
    """Let WebView2 autoplay audible media without a user gesture.

    Windows-only. Music-video playback in the app relies on hls.js
    (Chromium doesn't decode HLS natively), and Chromium's default
    autoplay policy blocks audible playback until the Media
    Engagement Index for the origin is high enough. That makes
    videos start muted with a one-click-to-unmute.

    For the packaged app, the "origin" is a fresh loopback with no
    engagement history every launch — the policy never relaxes
    naturally. Overriding via the Chromium flag matches what every
    Electron-based music app (Spotify desktop, Tidal desktop,
    Apple Music Web) does.

    WebView2 reads WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS at startup,
    so setting it before `webview.start()` is sufficient. No-op on
    macOS (WKWebView has its own autoplay handling) and on Linux
    (WebKitGTK uses a different mechanism that users can configure
    through GNOME / KDE policy).
    """
    if not sys.platform.startswith("win"):
        return
    # Merge with any pre-existing value — dev builds may already
    # set other flags we shouldn't stomp on.
    existing = os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "")
    flag = "--autoplay-policy=no-user-gesture-required"
    if flag not in existing:
        os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
            f"{existing} {flag}".strip()
        )


# Binding 127.0.0.1 (not 0.0.0.0) keeps the server invisible to the LAN —
# the desktop app is a single-user tool and nothing on it should be
# reachable from another device.
HOST = "127.0.0.1"
# Port is deterministic so the single-instance probe always knows where
# to look. Picked from the IANA user/ephemeral range, far from common
# dev-server ports to minimize conflicts. If you hit a clash, change
# here AND in the launcher probe below.
PORT = 47823

HEALTH_URL = f"http://{HOST}:{PORT}/api/health"
FOCUS_URL = f"http://{HOST}:{PORT}/api/_internal/focus"


def _probe_existing_instance(timeout: float = 0.5) -> bool:
    """Return True if a sibling app is already serving on PORT.

    False covers both "port is free" and "port is held by something
    else." In the latter case we let uvicorn's bind error surface —
    squatting on our own port without the health marker is something
    the user will want to see, not silently suppress.
    """
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            import json
            body = json.loads(resp.read().decode("utf-8"))
            return body.get("app") == "tidal-downloader"
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _ask_existing_to_focus() -> None:
    """Best-effort: poke the running instance to raise its window."""
    try:
        req = urllib.request.Request(FOCUS_URL, method="POST")
        with urllib.request.urlopen(req, timeout=1.0):
            pass
    except Exception:
        # The running instance may not have a window (headless dev run)
        # or may be shutting down — nothing useful we can do either way.
        pass


# Single-instance lock, held for the life of the process. The OS drops
# it when the process exits, crash included, so a stale lock can't
# outlive its owner and block the next launch.
_instance_lock_file = None

# How long a launch that lost the lock waits for the winner to come up
# (or to go away) before giving up. Covers a cold start and the 10 s
# exit watchdog of an instance that is shutting down.
_INSTANCE_WAIT_SEC = 60.0
_INSTANCE_POLL_SEC = 0.25


def _try_instance_lock() -> bool:
    """Take the single-instance lock without blocking. True if held.

    The health probe alone can't serialize launches: several started
    within the same second (a few clicks on the shortcut) all probe
    before any of them has a server up, all see nothing, and all start
    — seven windows over one backend, where the update installer then
    can't replace a running exe. Taking an exclusive OS lock is atomic,
    so exactly one of them wins.
    """
    global _instance_lock_file
    if _instance_lock_file is not None:
        return True
    from app.paths import user_data_dir

    f = open(user_data_dir() / "instance.lock", "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _instance_lock_file = f
    return True


def _claim_instance() -> str:
    """Decide whether this launch starts the app.

    Returns "start" when this process holds the lock and nothing else is
    serving, "deferred" when another instance is (it has been asked to
    focus its window), and "stuck" when another launch holds the lock
    but never came up within `_INSTANCE_WAIT_SEC`.

    A launch that loses the lock keeps polling both ways out: the winner
    answering /api/health (focus it and exit), or the lock coming free
    (the holder quit or crashed, so this launch takes over). The second
    is what lets a relaunch during the old instance's shutdown start
    normally instead of focusing a window that is about to close.
    """
    deadline = time.monotonic() + _INSTANCE_WAIT_SEC
    while True:
        if _try_instance_lock():
            # Holding the lock rules out every instance that takes it,
            # but not one from a build older than the lock that is
            # still serving on the port.
            if _probe_existing_instance():
                _ask_existing_to_focus()
                return "deferred"
            return "start"
        if _probe_existing_instance():
            _ask_existing_to_focus()
            return "deferred"
        if time.monotonic() >= deadline:
            return "stuck"
        time.sleep(_INSTANCE_POLL_SEC)


def _child_env() -> dict:
    """Environment for spawning system binaries from a frozen build.

    AppRun (AppImage) and PyInstaller prepend our bundled library dir
    to LD_LIBRARY_PATH so the frozen app finds its own libraries. A
    child process inherits that, so a system binary — the browser
    fallback's /bin/sh, xdg-open — loads our bundled libreadline /
    libtinfo instead of the host's and dies with
    "undefined symbol: rl_trim_arg_from_keyseq". AppRun stashes the
    pristine host value in TIDEWAY_HOST_LD_LIBRARY_PATH; PyInstaller
    stashes its own pre-launch value in LD_LIBRARY_PATH_ORIG. Restore
    whichever we have, else drop the var, so children link against the
    host's libraries. No-op when not frozen — nothing to leak.
    """
    env = dict(os.environ)
    if not getattr(sys, "frozen", False):
        return env
    host = env.get("TIDEWAY_HOST_LD_LIBRARY_PATH")
    if host is None:
        host = env.get("LD_LIBRARY_PATH_ORIG")
    if host:
        env["LD_LIBRARY_PATH"] = host
    else:
        env.pop("LD_LIBRARY_PATH", None)
    return env


def _open_in_browser(url: str) -> None:
    """Open `url` in the user's browser without leaking the bundle's
    library path into the opener.

    macOS (`open`) and Windows (`os.startfile`) openers don't exec a
    shell that would load our libs, so webbrowser is used directly.
    A frozen Linux build must spawn the opener with a sanitized
    environment (see _child_env); webbrowser itself goes through
    /bin/sh, which is exactly what crashes, so call the opener
    directly. If no opener is found we print the URL rather than
    re-trip the crash.
    """
    if sys.platform != "linux" or not getattr(sys, "frozen", False):
        import webbrowser

        webbrowser.open(url)
        return
    import shutil
    import subprocess

    env = _child_env()
    path_dirs = env.get("PATH")
    for opener in ("xdg-open", "gio"):
        exe = shutil.which(opener, path=path_dirs)
        if not exe:
            continue
        argv = [exe, "open", url] if opener == "gio" else [exe, url]
        try:
            subprocess.Popen(
                argv,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return
        except OSError:
            continue
    print(
        f"[desktop] Couldn't find xdg-open. Open this in your browser: {url}",
        file=sys.stderr,
        flush=True,
    )


def _run_uvicorn_in_thread() -> "uvicorn.Server":  # type: ignore[name-defined]
    """Start uvicorn on a daemon thread and return the Server handle so
    the main thread can stop it on window close."""
    import uvicorn

    # Import server here, not at module top, so a caller that only wants
    # the probe helpers (e.g. tests) doesn't pay the full import cost.
    import server as _server  # noqa: F401 — side-effectful init

    config = uvicorn.Config(
        "server:app",
        host=HOST,
        port=PORT,
        log_level="info",
        # Disable reload / workers — single process is what pywebview
        # expects, and reload would spawn a second server that doesn't
        # share the download broker state.
        reload=False,
        workers=1,
        # Keep the access log quiet in packaged builds; uvicorn's default
        # formatter is noisy for a GUI app.
        access_log=False,
        # Stay on the stock asyncio loop rather than letting uvicorn pick
        # uvloop, which `uvicorn[standard]` pulls in and selects by
        # default. python-zeroconf's QueryScheduler keeps uvloop's idle
        # handle armed, so the loop busy-spins instead of sleeping: one
        # service browser costs ~9% of a core, and Cast and Tidal Connect
        # each start one, which is the ~20% idle burn reported in #308.
        # Measured on the same machine, idle with no client attached:
        # uvloop 24.8%, asyncio 0.1%.
        #
        # uvloop earns its keep on servers juggling thousands of
        # connections. This one serves a single local WebView plus the
        # occasional audio stream to a speaker on the LAN, so there is no
        # throughput here for it to win back.
        loop="asyncio",
    )
    server = uvicorn.Server(config)

    def _run() -> None:
        try:
            server.run()
        except Exception as exc:
            print(f"[desktop] uvicorn crashed: {exc!r}", file=sys.stderr, flush=True)

    threading.Thread(target=_run, daemon=True, name="uvicorn").start()

    # Wait for the server to accept connections before we open the
    # window — opening too early gives the user a white flash while
    # pywebview retries the initial load.
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if server.started:
            return server
        time.sleep(0.05)
    # Started flag never flipped — likely a bind failure or import
    # error. Let pywebview open anyway so the user sees *something*;
    # the console will show the real error.
    print("[desktop] uvicorn did not report started within 10s", file=sys.stderr, flush=True)
    return server


# Flipped by the first _graceful_shutdown call. Makes it idempotent —
# the post-start() path, the Linux closed-event path, and the exit
# watchdog can all call it without double-flushing state — and lets
# the watchdog's diagnostics say whether the clean path ever ran.
_graceful_ran = threading.Event()


def _graceful_shutdown(server: "uvicorn.Server") -> None:  # type: ignore[name-defined]
    """Signal uvicorn to stop and flush state to disk. Runs on the main
    thread after the pywebview window closes (or from the Linux closed
    handler / exit watchdog).

    Every step prints a trace line. Quit-hang reports arrive as
    "terminal prints nothing", which is only diagnosable if the
    shutdown path narrates how far it got."""
    if _graceful_ran.is_set():
        return
    _graceful_ran.set()
    print("[desktop] shutdown: signaling uvicorn", file=sys.stderr, flush=True)
    try:
        server.should_exit = True
    except Exception as exc:
        print(f"[desktop] shutdown: uvicorn signal failed: {exc!r}", file=sys.stderr, flush=True)
    # Flush the downloader's pending-queue snapshot so a reopen picks up
    # where we left off. The worker threads are daemons and will be
    # killed on process exit; the state on disk is what matters.
    print("[desktop] shutdown: persisting download queue", file=sys.stderr, flush=True)
    try:
        import server as _server
        _server.downloader._persist_pending()  # type: ignore[attr-defined]
    except Exception as exc:
        print(f"[desktop] shutdown: download-queue persist failed: {exc!r}", file=sys.stderr, flush=True)

    # Tear down the macOS Now Playing integration before the
    # interpreter finalizes. MediaRemote retains our nowPlayingInfo
    # (Python-backed NSNumbers) and MPRemoteCommandCenter blocks; a
    # callback fired on its serial queue during finalization re-enters
    # the dying interpreter and trips libpthread's pthread_exit abort
    # ("Tideway quit unexpectedly", crash thread on
    # com.apple.MediaRemote...serialQueue). stop() removes every Python
    # object from Apple's side so a late callback has nothing to call.
    print("[desktop] shutdown: stopping Now Playing bridge", file=sys.stderr, flush=True)
    try:
        import server as _server
        bridge = getattr(_server, "macos_now_playing_bridge", None)
        if bridge is not None:
            bridge.stop()
    except Exception as exc:
        print(f"[desktop] shutdown: Now Playing stop failed: {exc!r}", file=sys.stderr, flush=True)

    # Same for the Linux MPRIS service: disconnect from the session
    # bus so desktop widgets drop the player entry immediately instead
    # of showing a dead "Tideway" until the bus notices the connection
    # is gone. No-op off Linux or when the service never started.
    try:
        import server as _server
        mpris = getattr(_server, "mpris_bridge", None)
        if mpris is not None:
            mpris.stop()
    except Exception as exc:
        print(f"[desktop] shutdown: MPRIS stop failed: {exc!r}", file=sys.stderr, flush=True)

    # And the Windows media session, so the volume flyout drops the
    # Tideway card on quit instead of keeping a dead one. No-op off
    # Windows or when the session never registered.
    try:
        import server as _server
        win_media = getattr(_server, "windows_media_session_bridge", None)
        if win_media is not None:
            win_media.stop()
    except Exception as exc:
        print(f"[desktop] shutdown: media session stop failed: {exc!r}", file=sys.stderr, flush=True)

    # Close the audio OutputStream before the interpreter exits.
    # sounddevice registers an atexit Pa_Terminate(); if a stream is
    # still open when Python finalizes, PortAudio tears it down from
    # that atexit hook against a live CoreAudio callback and aborts
    # (malloc heap corruption -> "Tideway quit unexpectedly"). This
    # only started biting once the macOS quit paths actually
    # terminated the process. stop() does the ordered teardown
    # (abort + close the stream, stop the decoder thread) so
    # Pa_Terminate has nothing left to free.
    print("[desktop] shutdown: stopping audio engine", file=sys.stderr, flush=True)
    try:
        import server as _server
        player = getattr(_server, "_pcm_player_singleton", None)
        if player is not None:
            player.stop()
    except Exception as exc:
        print(f"[desktop] shutdown: audio stop failed: {exc!r}", file=sys.stderr, flush=True)
    print("[desktop] shutdown: state flushed", file=sys.stderr, flush=True)


# Ensures only one watchdog thread starts no matter how many close
# paths try to arm it.
_watchdog_armed = threading.Event()


def _arm_exit_watchdog(
    server: "uvicorn.Server",  # type: ignore[name-defined]
    deadline_s: float = 10.0,
) -> None:
    """Guarantee the process dies once a window close has begun.

    The geometry-cache fix removes the known close-path deadlock, but
    pywebview's GTK backend has a wider history of the loop wedging
    during teardown (r0x0r/pywebview #95, #690, #793) — and any wedge
    between the `closing` event and the `closed` event leaves the
    Linux closed-handler's os._exit unreachable. Armed from `closing`
    (the first thing pywebview fires when a close starts). If the
    process is still alive `deadline_s` later, log a diagnostic naming
    which threads are alive and whether the clean shutdown ever ran,
    flush state, and force-exit. State is safe: `_graceful_shutdown`
    is idempotent and every worker thread is a daemon designed to die
    with the process.

    On the normal path the process exits within moments of the close
    and the (daemon) watchdog dies with it, having done nothing.
    """
    if _watchdog_armed.is_set():
        return
    _watchdog_armed.set()

    def _watch() -> None:
        time.sleep(deadline_s)
        clean = _graceful_ran.is_set()
        print(
            f"[desktop] exit watchdog: still alive {deadline_s:.0f}s after the "
            f"window close began (clean shutdown ran: {clean}) — forcing exit. "
            "If you are reporting a quit hang, include the lines above.",
            file=sys.stderr,
            flush=True,
        )
        alive = ", ".join(
            f"{t.name}{'' if t.daemon else ' (non-daemon)'}"
            for t in threading.enumerate()
        )
        print(f"[desktop] exit watchdog: threads alive: {alive}", file=sys.stderr, flush=True)
        _graceful_shutdown(server)
        os._exit(0)

    threading.Thread(target=_watch, daemon=True, name="exit-watchdog").start()


def _enable_webview_media_prefs() -> None:
    """Patch the Cocoa backend with the WKWebView config pywebview 6.2
    ships without: private `fullScreenEnabled` pref so HTML
    Fullscreen works on macOS; inline-media playback; PiP media
    playback; and — critically — an autoresizing mask on the WKWebView
    so zooming the window actually grows the content instead of
    leaving the web view stranded at its initial size while the OS
    window background (white) fills the gap.

    Best-effort: any import / attribute failure falls through silently
    — we'd rather ship with one tweak disabled than crash at startup
    if Apple renames a key.
    """
    if sys.platform != "darwin":
        return
    try:
        from webview.platforms.cocoa import BrowserView
        import AppKit
    except Exception:
        return
    try:
        from app import window_chrome as _window_chrome
    except Exception:
        _window_chrome = None  # type: ignore[assignment]
    original_init = BrowserView.__init__

    def patched_init(self, window):  # type: ignore[no-untyped-def]
        original_init(self, window)
        # Register the new BrowserView's NSWindow with the chrome
        # tinter so the titlebar inherits the app's theme color.
        # `self.window` is the NSWindow on the cocoa BrowserView;
        # falling through silently if pywebview ever renames it
        # leaves the original system gradient titlebar — visible
        # but not broken.
        if _window_chrome is not None:
            try:
                ns = getattr(self, "window", None)
                if ns is not None:
                    _window_chrome.register_macos_nswindow(ns)
            except Exception:
                pass
        try:
            config = self.webview.configuration()
            prefs = config.preferences()
            # Private WKPreferences SPI — all addressed via KVC using
            # the underscore-stripped key (KVC strips the leading `_`
            # when mapping to the `_setXxx:` selector). Names verified
            # against WebKit source in WKPreferencesPrivate.h.
            for key in (
                "fullScreenEnabled",
                "allowsPictureInPictureMediaPlayback",
                "allowsInlineMediaPlayback",
                "inlineMediaPlaybackRequiresPlaysInlineAttribute",
                "mediaSourceEnabled",
            ):
                try:
                    prefs.setValue_forKey_(
                        False if key == "inlineMediaPlaybackRequiresPlaysInlineAttribute" else True,
                        key,
                    )
                except Exception:
                    # New SDKs have started throwing on certain
                    # private keys — keep going so one-off rejections
                    # don't stop the others from applying.
                    pass
            # Public API — explicit belt-and-suspenders even though
            # it's also handled via the pref above on macOS.
            try:
                config.setAllowsInlineMediaPlayback_(True)
            except Exception:
                pass
        except Exception:
            pass
        # Window resize fix — without this mask, the WKWebView keeps
        # its initial 1280x800 frame and the OS window chrome (white)
        # shows around it whenever the user zooms or drags the edge.
        try:
            self.webview.setAutoresizingMask_(
                AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable
            )
        except Exception:
            pass

    BrowserView.__init__ = patched_init


# X11/GDK button numbers for the mouse's dedicated side buttons, and the
# history move each one means. GDK numbers buttons from 1, so these are
# the 8th and 9th physical buttons — the same pair X11 reports for the
# thumb rest on essentially every mouse that has them.
_GDK_BUTTON_BACK = 8
_GDK_BUTTON_FORWARD = 9
_GDK_HISTORY_BUTTONS = {
    _GDK_BUTTON_BACK: "back",
    _GDK_BUTTON_FORWARD: "forward",
}


def gdk_history_move(button: int) -> Optional[str]:
    """Which history move a GDK button number means, if any.

    Split out from the signal handler so the mapping is testable
    without a GTK main loop.
    """
    return _GDK_HISTORY_BUTTONS.get(button)


def _wire_gtk_mouse_nav() -> None:
    """Route the mouse's Back/Forward side buttons to history on the GTK
    backend (#316).

    These buttons cannot be handled in the web layer on Linux. WebKitGTK
    does not deliver the 4th and 5th buttons to the DOM at all, which
    MDN states plainly: "On Linux (GTK), the 4th button and the 5th
    button are not supported." So the app's `mouseup` listener — which
    does work on WebView2 and WKWebView — never fires there, and the
    buttons instead did whatever GTK did with them, which is what the
    reporter saw as unpredictable behaviour over the sidebar.

    GDK does deliver them, as buttons 8 and 9 on `button-press-event`,
    so the handler belongs at that layer. Returning True marks the event
    handled so WebKitGTK does not also act on it.

    pywebview only connects that signal itself for frameless windows
    with easy_drag, and Tideway sets easy_drag=False, so the signal is
    free. We hook the BrowserView constructor because the widget does
    not exist before then — the same approach _enable_webview_media_prefs
    already uses for Cocoa.
    """
    if not sys.platform.startswith("linux"):
        return
    try:
        from webview.platforms.gtk import BrowserView
    except Exception:
        # No GTK backend in this environment (Qt, or the AppImage's
        # no-backend fallback). Nothing to wire up.
        return

    original_init = BrowserView.__init__

    def patched_init(self, window):  # type: ignore[no-untyped-def]
        original_init(self, window)

        def on_button_press(_widget, event):  # type: ignore[no-untyped-def]
            button = getattr(event, "button", 0)
            move = gdk_history_move(button)
            if move is None:
                # 8 and 9 are what X11 reports for the thumb buttons, but
                # that is convention rather than something GDK's docs
                # promise, and this could not be tried on a real GTK
                # widget before shipping. Naming any other extra button
                # we see means a report says which number to map instead
                # of costing another round trip, the way #309's silent
                # paths did.
                if button > 3:
                    logging.getLogger("tideway.audio").info(
                        f"[desktop] unmapped mouse button {button} "
                        "(expected 8=back, 9=forward)"
                    )
                return False
            # WebKit's own back/forward list, which is what the router's
            # pushState entries land in, so moving through it delivers
            # the popstate React Router navigates on. Preferred over
            # evaluating `history.back()`: pywebview's evaluate_js blocks
            # on a semaphore that only the GTK main loop can release, and
            # this handler runs on that loop, so calling it here would
            # deadlock the way the geometry read used to.
            if move == "back":
                if self.webview.can_go_back():
                    self.webview.go_back()
            elif self.webview.can_go_forward():
                self.webview.go_forward()
            # Consume it either way: at the ends of the history there is
            # nothing to do, but letting it through would hand the button
            # back to whatever GTK did with it before.
            return True

        self.webview.connect("button-press-event", on_button_press)

    BrowserView.__init__ = patched_init


def _guard_cocoa_window_move() -> None:
    """Stop a macOS 26 (Tahoe) startup crash in pywebview's Cocoa
    backend (issue #215).

    pywebview sets the window frame inside BrowserView.__init__ —
    move() when there's a restored position, else center() — and that
    fires the `windowDidMove_` window-delegate callback. On macOS 26 the
    NSWindow has not been ordered onto a display yet at that point, so
    `NSWindow.screen()` returns None and pywebview's handler crashes
    dereferencing `screen().frame()` (older macOS returned a screen
    here). The dock icon flashes and the process dies before any window
    appears, with no recovery.

    Swap pywebview's WindowDelegate for a subclass whose windowDidMove_
    skips the event while the window has no screen — a "moved" event for
    a window that isn't on a display yet carries no usable geometry
    anyway. Subclassing (rather than reassigning the method on the
    existing class) registers the override cleanly through PyObjC so
    AppKit actually dispatches to it, and pywebview instantiates the
    delegate by reference — `BrowserView.WindowDelegate.alloc().init()`
    — so swapping the class attribute before any window is created is
    all it takes.

    Best-effort and darwin-only: if a future pywebview restructures its
    delegate the guard quietly no-ops, leaving the original behaviour
    rather than introducing a new failure.
    """
    if sys.platform != "darwin":
        return
    try:
        import objc
        from webview.platforms.cocoa import BrowserView
    except Exception:
        return
    base_delegate = getattr(BrowserView, "WindowDelegate", None)
    if base_delegate is None or not hasattr(base_delegate, "windowDidMove_"):
        return

    class _GuardedWindowDelegate(base_delegate):  # type: ignore[misc,valid-type]
        def windowDidMove_(self, notification):  # type: ignore[no-untyped-def]
            i = BrowserView.get_instance("window", notification.object())
            if i is not None:
                win = getattr(i, "window", None)
                # screen() is None until the window is placed on a
                # display — which is exactly the __init__-time move that
                # crashes on macOS 26. Skip it; there's nothing to emit.
                if win is None or win.screen() is None:
                    return
            objc.super(_GuardedWindowDelegate, self).windowDidMove_(notification)

    BrowserView.WindowDelegate = _GuardedWindowDelegate


def main(argv: Optional[list[str]] = None) -> int:
    # Applied before the webview backend loads — WebView2 reads the
    # env var at init time.
    _configure_webview2_autoplay()

    parser = argparse.ArgumentParser(description="Tideway desktop app")
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Open in the default browser instead of a pywebview window "
        "(useful on systems without WebView2).",
    )
    args = parser.parse_args(argv)

    # The desktop shell serves the built frontend from web/dist. In a
    # source checkout that folder only exists after a Vite build, and
    # without it the window opens on a JSON 404 — which renders as a
    # blank white page with no clue what went wrong (#262). Refuse to
    # start with instructions instead. Frozen builds and the Flatpak
    # bundle the folder, so this only ever trips a source run.
    from app.paths import bundled_resource_dir

    if not (bundled_resource_dir() / "web" / "dist" / "index.html").is_file():
        print(
            "[desktop] web/dist is missing — the frontend hasn't been "
            "built, so the window would come up blank. Build it first:\n"
            "  cd web && npm install && npm run build\n"
            "then re-run desktop.py. (For day-to-day frontend work use "
            "./run.sh, which serves the UI from Vite instead.)",
            file=sys.stderr,
            flush=True,
        )
        return 1

    # Single-instance guard: one launch takes the instance lock and
    # starts; any other launch focuses it and exits (see _claim_instance).
    claim = _claim_instance()
    if claim == "deferred":
        return 0
    if claim == "stuck":
        print(
            "[desktop] another Tideway launch holds the instance lock but "
            f"never came up within {_INSTANCE_WAIT_SEC:.0f}s. If no "
            "Tideway window is open, end any Tideway processes in Task "
            "Manager / Activity Monitor and start it again.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    server = _run_uvicorn_in_thread()

    if args.browser:
        _open_in_browser(f"http://{HOST}:{PORT}/")
        try:
            # Block main thread until Ctrl-C or uvicorn exits on its own.
            while not server.should_exit:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        _graceful_shutdown(server)
        return 0

    try:
        import webview  # pywebview
        _enable_webview_media_prefs()
        _guard_cocoa_window_move()
        _wire_gtk_mouse_nav()
    except ImportError:
        print(
            "[desktop] pywebview not installed; falling back to default browser. "
            "Install with: pip install pywebview",
            file=sys.stderr,
            flush=True,
        )
        _open_in_browser(f"http://{HOST}:{PORT}/")
        try:
            while not server.should_exit:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        _graceful_shutdown(server)
        return 0

    # On Windows we suppress the OS-drawn caption (min/max/close) and
    # let the React shell paint its own integrated titlebar — same
    # pattern as VS Code, Discord, Spotify. macOS keeps the native
    # traffic lights (re-implementing them faithfully is a tar pit and
    # Mac users have strong muscle memory for their position and
    # behavior); the existing transparent-titlebar tinting in
    # window_chrome.py already blends them into the app body. Linux
    # stays untouched — GTK CSD theming varies too much across distros
    # to do reliably.
    use_frameless = sys.platform == "win32"

    # Restore the window's last size + position. settings.window_* is
    # -1 until the first close, so a fresh install still gets the
    # 1280x800 default and pywebview's centred placement (x/y=None).
    # Negative x/y are legitimate on multi-monitor setups, so only
    # the -1 sentinel is treated as "unset".
    import server as _server

    _win_w, _win_h, _win_x, _win_y = 1280, 800, None, None
    try:
        _sw = int(getattr(_server.settings, "window_width", -1))
        _sh = int(getattr(_server.settings, "window_height", -1))
        _sx = int(getattr(_server.settings, "window_x", -1))
        _sy = int(getattr(_server.settings, "window_y", -1))
        if _sw >= 800 and _sh >= 600:
            _win_w, _win_h = _sw, _sh
        if _sx != -1 or _sy != -1:
            _win_x, _win_y = _sx, _sy
    except Exception:
        pass

    # pywebview's Cocoa backend ignores create_window's x / y and the
    # create-time size, so on macOS the window always comes up centred
    # at the default size. _restore_macos_geometry() re-applies the
    # persisted geometry after the window is shown; this flag gates it
    # so a fresh install keeps pywebview's centred default.
    _have_saved_geom = _win_x is not None and _win_y is not None

    window = webview.create_window(
        "Tideway",
        f"http://{HOST}:{PORT}/",
        width=_win_w,
        height=_win_h,
        x=_win_x,
        y=_win_y,
        min_size=(800, 600),
        frameless=use_frameless,
        # easy_drag would make every mousedown try to drag the window,
        # which breaks button clicks and feels laggy. We declare drag
        # regions explicitly via CSS `-webkit-app-region: drag` on the
        # React titlebar instead.
        easy_drag=False,
    )

    # Live geometry cache, fed by pywebview's resized / moved events.
    # _save_window_geometry used to read window.width/.height/.x/.y at
    # close time, but on the GTK backend those getters marshal to the
    # main loop via glib.idle_add and then BLOCK on a semaphore until
    # the idle callback runs. The `closing` event's handlers execute
    # synchronously ON that same main loop (it's a should_lock Event,
    # fired from close_window), so the geometry read deadlocked the
    # loop against itself: it sat in semaphore.acquire() waiting for
    # an idle callback that only the blocked loop could run. Nothing
    # after the deadlock ever happened — no destroy, no `closed`
    # event, no shutdown logs, webview.start() never returned — which
    # is exactly the Linux "window closes but the process survives
    # until killed" report. Caching the values as the events deliver
    # them costs an int store per resize/move and makes the close
    # path entirely backend-free.
    _geom = {"w": _win_w, "h": _win_h, "x": _win_x, "y": _win_y}

    def _on_window_resized(width: int, height: int) -> None:
        _geom["w"], _geom["h"] = int(width), int(height)

    def _on_window_moved(x: int, y: int) -> None:
        _geom["x"], _geom["y"] = int(x), int(y)

    try:
        window.events.resized += _on_window_resized
        window.events.moved += _on_window_moved
    except Exception as exc:
        # Geometry restore degrades to the last persisted values —
        # visible but not load-bearing. Log it: a backend that stops
        # delivering these events is worth knowing about.
        print(
            f"[desktop] geometry event hooks failed: {exc!r}",
            file=sys.stderr,
            flush=True,
        )

    def _save_window_geometry() -> None:
        """Persist the cached size + position so the next launch
        restores it. Reads ONLY the event-fed cache — never the
        window object — so it is safe to call from any thread,
        including inside the `closing` event on the GUI loop (see the
        deadlock note above the cache)."""
        try:
            from app.settings import save_settings as _save_settings

            w, h = int(_geom["w"]), int(_geom["h"])
            # A minimized/zero-size read is junk; keep the last good
            # geometry rather than persisting a collapsed window.
            if w < 800 or h < 600:
                return
            _server.settings.window_width = w
            _server.settings.window_height = h
            # x/y stay None until the first moved event (fresh install
            # that was never dragged) — keep the persisted values
            # untouched rather than writing a fake origin.
            if _geom["x"] is not None and _geom["y"] is not None:
                _server.settings.window_x = int(_geom["x"])
                _server.settings.window_y = int(_geom["y"])
            _save_settings(_server.settings)
        except Exception as exc:
            print(
                f"[desktop] window geometry save failed: {exc!r}",
                file=sys.stderr,
                flush=True,
            )

    # Close behavior. On Windows / Linux the X destroys the window and
    # the process exits. On macOS we follow the platform convention:
    # the X hides the window without quitting, and the dock icon
    # brings it back. Cmd+Q still quits because that goes through
    # NSApplication.terminate, a separate code path that doesn't
    # fire pywebview's `closing` event. Same for the in-app Quit
    # menu's `_quit_app` below, which calls window.destroy() directly.
    #
    # We removed the Windows tray icon in v1.5.2 because hide-to-tray
    # was unexpected and the tray's only purpose was to bring the
    # window back. macOS has the dock for that, so it's not unexpected.

    def _show_window() -> None:
        # Used by the focus callback for second-instance launches and
        # by the dock-icon reopen handler on macOS: bring the existing
        # window to front instead of spawning a second one.
        try:
            window.show()
        except Exception:
            pass
        try:
            window.restore()
        except Exception:
            pass

    def _quit_app() -> None:
        # Used by the in-app Quit menu's /api/_internal/quit
        # endpoint. Bypasses the closing-to-hide path on macOS by
        # calling destroy directly, so capture geometry first.
        print("[desktop] quit requested from app menu", file=sys.stderr, flush=True)
        _save_window_geometry()
        try:
            window.destroy()
        except Exception as exc:
            # A destroy that fails means the Quit click "did nothing"
            # from the user's perspective — log the actual error so a
            # report contains it instead of silence.
            print(
                f"[desktop] quit: window destroy failed: {exc!r}",
                file=sys.stderr,
                flush=True,
            )

    if sys.platform == "darwin":
        def _on_closing_macos() -> bool:
            """Cancel the X-button close path and hide instead.

            Returning False from `closing` tells pywebview to keep the
            window alive. Cmd+Q and the in-app Quit menu both bypass
            this handler (they go through NSApp.terminate / window
            .destroy respectively), so the user can still quit; only
            the X click is intercepted."""
            _save_window_geometry()
            try:
                window.hide()
            except Exception:
                pass
            return False

        try:
            window.events.closing += _on_closing_macos
        except Exception:
            pass

        def _macos_quit() -> None:
            # A real quit (Dock right-click → Quit, Apple-menu Quit,
            # Cmd+Q) must tear down every window, not just the main
            # one — pywebview only stops the run loop once the last
            # window closes, so leaving a mini-player open would
            # otherwise keep the process alive. Mirrors the in-app
            # Quit's destroy() path, which the existing graceful
            # shutdown already hangs off of.
            _save_window_geometry()
            for w in list(webview.windows):
                try:
                    w.destroy()
                except Exception:
                    pass

        # Re-show the hidden window when the user clicks the dock icon,
        # and take over applicationShouldTerminate: so OS-level quit
        # paths actually quit. Wired AFTER webview.start() (via the
        # `shown` event) so NSApp and pywebview's app delegate exist;
        # both helpers are idempotent.
        def _install_macos_app_hooks() -> None:
            try:
                from app import window_chrome as _window_chrome
                _window_chrome.install_macos_dock_reopen(_show_window)
                _window_chrome.install_macos_quit_handler(_macos_quit)
            except Exception:
                pass

        try:
            window.events.shown += _install_macos_app_hooks
        except Exception:
            pass

        _geom_restored: list[bool] = []

        def _restore_macos_geometry() -> None:
            """Re-apply the persisted size + position once the window
            exists. Needed because pywebview's Cocoa backend ignores
            the geometry passed to create_window — the window always
            comes up centred at the default size otherwise. One-shot:
            a later dock-reopen must not stomp a position the user
            moved the window to during the session."""
            if not _have_saved_geom or _geom_restored:
                return
            _geom_restored.append(True)
            try:
                window.resize(_win_w, _win_h)
            except Exception:
                pass
            try:
                window.move(_win_x, _win_y)
            except Exception:
                pass

        try:
            window.events.shown += _restore_macos_geometry
        except Exception:
            pass
    else:
        # Windows / Linux: the X destroys the window and the process
        # exits, so geometry has to be captured here, in the closing
        # event, while the window is still alive. The save reads only
        # the event-fed cache — it must NOT touch the window object,
        # because this handler runs synchronously on the GUI loop (see
        # the deadlock note above the cache). Returning True lets the
        # close proceed unchanged.
        def _on_closing_win_linux() -> bool:
            print(
                "[desktop] window close requested",
                file=sys.stderr,
                flush=True,
            )
            _save_window_geometry()
            # Arm the watchdog at the earliest moment of the close —
            # any wedge between here and the `closed` event would
            # otherwise leave the process alive with no recourse.
            _arm_exit_watchdog(server)
            return True

        try:
            window.events.closing += _on_closing_win_linux
        except Exception:
            pass

        # Linux-only force-exit. pywebview's WebKitGTK backend has a
        # long-standing issue where `webview.start()` doesn't always
        # return after the window is destroyed; the Flatpak sandbox
        # makes this more reliable to hit, leaving the process alive
        # with no UI and the user having to kill it from a terminal.
        # The `closed` event still fires inside the stuck GTK loop, so
        # we hook it, run the same graceful shutdown the post-start()
        # path runs, and hard-exit. _graceful_shutdown is idempotent,
        # so this is safe when start() *does* return naturally — the
        # finally block's call becomes a no-op.
        if sys.platform.startswith("linux"):
            def _on_closed_linux() -> None:
                print(
                    "[desktop] window closed; exiting",
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    _graceful_shutdown(server)
                except Exception:
                    pass
                # os._exit (not sys.exit) so finalizers / atexit hooks
                # can't reintroduce the hang they were trying to avoid
                # — sounddevice's atexit Pa_Terminate has hung on
                # Linux/Flatpak too, and at this point the window is
                # already gone so the user has decided to quit.
                os._exit(0)

            try:
                window.events.closed += _on_closed_linux
            except Exception:
                pass

    # Mini-player state. Held here so a second request doesn't spawn a
    # duplicate window — we just focus the existing one. We don't try
    # to share state with the main window beyond URL routing; both
    # windows subscribe to the same SSE stream and POST to the same
    # transport endpoints, so playback stays coherent for free.
    mini_window = {"value": None}

    def _open_mini_player() -> None:
        w = mini_window.get("value")
        if w is not None:
            try:
                w.show()
                w.restore()
                return
            except Exception:
                # Stale ref — previous mini-player was destroyed.
                mini_window["value"] = None
        try:
            mw = webview.create_window(
                "Tidal Mini",
                f"http://{HOST}:{PORT}/mini",
                width=360,
                height=120,
                min_size=(280, 100),
                on_top=True,
                resizable=True,
                frameless=False,
            )
        except Exception as exc:
            print(
                f"[desktop] mini-player open failed: {exc!r}",
                file=sys.stderr,
                flush=True,
            )
            return
        # Clear the ref when the window closes so a reopen spawns a
        # fresh one instead of waking a destroyed reference.
        try:
            mw.events.closed += lambda: mini_window.__setitem__("value", None)
        except Exception:
            pass
        mini_window["value"] = mw

    # --- Safari-driven PKCE login (macOS) ----------------------------
    # Preferred on macOS because WKWebView can't host appleid.apple.com
    # (it hard-traps) and a huge share of Tidal accounts are Sign-in-
    # with-Apple. Flow:
    #
    #   1. `open -a Safari <pkce_url>` hands the login URL to Safari,
    #      which can handle every SSO provider natively.
    #   2. A daemon thread polls Safari via AppleScript ("get URL of
    #      every tab of every window") every 500 ms.
    #   3. When a tab's URL contains `code=` and `tidal.com`, we grab
    #      it and POST to /api/auth/pkce/complete just like the old
    #      in-app path did. The user is logged in the moment Safari
    #      lands on the Oops page, no paste required.
    #
    # First call triggers a macOS Automation permission prompt
    # ("Tideway wants to control Safari"). If the user denies, we flag
    # the phase as `unauthorized` and the frontend falls back to the
    # classic paste flow so login is still reachable.
    safari_login_state: dict[str, object] = {"running": False}

    def _start_safari_login(pkce_url: str) -> None:
        if safari_login_state.get("running"):
            # A previous attempt is still polling — don't spawn a
            # second thread. Just hand the user back to the already-
            # opened Safari tab.
            try:
                import subprocess as _sp
                _sp.Popen(
                    ["/usr/bin/open", "-a", "Safari"],
                    stdout=_sp.DEVNULL,
                    stderr=_sp.DEVNULL,
                )
            except Exception:
                pass
            return

        import re
        import subprocess

        print(
            f"[desktop] safari-login: opening Safari at {pkce_url[:80]}...",
            file=sys.stderr,
            flush=True,
        )
        try:
            subprocess.Popen(
                ["/usr/bin/open", "-a", "Safari", pkce_url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            print(
                f"[desktop] safari-login: open Safari failed: {exc!r}",
                file=sys.stderr,
                flush=True,
            )
            try:
                _server.set_inapp_login_phase("unauthorized")
            except Exception:
                pass
            return

        _TIMEOUT_S = 10 * 60
        _APPLESCRIPT = (
            'tell application "Safari"\n'
            '    set urlList to {}\n'
            '    repeat with w in windows\n'
            '        repeat with t in tabs of w\n'
            '            set end of urlList to URL of t\n'
            '        end repeat\n'
            '    end repeat\n'
            '    return urlList\n'
            'end tell\n'
        )
        _URL_RE = re.compile(r"https?://[^\s,]+")

        def _poll() -> None:
            safari_login_state["running"] = True
            start = time.monotonic()
            announced_authorized = False
            try:
                while True:
                    if time.monotonic() - start > _TIMEOUT_S:
                        print(
                            "[desktop] safari-login: 10 minute timeout",
                            file=sys.stderr,
                            flush=True,
                        )
                        try:
                            _server.set_inapp_login_phase("closed")
                        except Exception:
                            pass
                        return
                    try:
                        result = subprocess.run(
                            ["/usr/bin/osascript", "-e", _APPLESCRIPT],
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                    except Exception as exc:
                        print(
                            f"[desktop] safari-login: osascript exec failed: {exc!r}",
                            file=sys.stderr,
                            flush=True,
                        )
                        time.sleep(0.5)
                        continue

                    if result.returncode != 0:
                        err = (result.stderr or "").strip()
                        denied = (
                            "-1743" in err
                            or "-128" in err
                            or "not authorized" in err.lower()
                            or "user canceled" in err.lower()
                        )
                        if denied:
                            print(
                                "[desktop] safari-login: automation denied: "
                                f"{err[:200]}",
                                file=sys.stderr,
                                flush=True,
                            )
                            try:
                                _server.set_inapp_login_phase("unauthorized")
                            except Exception:
                                pass
                            return
                        # Safari may still be launching ("application
                        # isn't running" shows up for a second or two).
                        time.sleep(0.5)
                        continue

                    if not announced_authorized:
                        announced_authorized = True
                        print(
                            "[desktop] safari-login: automation ok, polling",
                            file=sys.stderr,
                            flush=True,
                        )

                    for url in _URL_RE.findall(result.stdout or ""):
                        if "code=" in url and "tidal.com" in url:
                            print(
                                "[desktop] safari-login: captured redirect "
                                f"{url[:120]}",
                                file=sys.stderr,
                                flush=True,
                            )
                            try:
                                req = urllib.request.Request(
                                    f"http://{HOST}:{PORT}/api/auth/pkce/complete",
                                    data=json.dumps({"redirect_url": url}).encode(),
                                    headers={"Content-Type": "application/json"},
                                    method="POST",
                                )
                                with urllib.request.urlopen(req, timeout=30) as resp:
                                    resp.read()
                                print(
                                    "[desktop] safari-login: pkce/complete posted",
                                    file=sys.stderr,
                                    flush=True,
                                )
                            except Exception as exc:
                                print(
                                    f"[desktop] safari-login: pkce/complete "
                                    f"failed: {exc!r}",
                                    file=sys.stderr,
                                    flush=True,
                                )
                            try:
                                _server.set_inapp_login_phase("idle")
                            except Exception:
                                pass
                            # Tidy up the Oops tab. Best effort — if the
                            # user already closed it, the script is a
                            # no-op.
                            try:
                                subprocess.run(
                                    [
                                        "/usr/bin/osascript",
                                        "-e",
                                        'tell application "Safari" to close '
                                        '(every tab of every window whose URL '
                                        'contains "tidal.com/android/login/auth")',
                                    ],
                                    capture_output=True,
                                    timeout=5,
                                )
                            except Exception:
                                pass
                            # Raise our own window so the user lands
                            # back in Tideway signed in.
                            try:
                                from PyObjCTools import AppHelper
                                AppHelper.callAfter(window.show)
                            except Exception:
                                pass
                            return
                    time.sleep(0.5)
            finally:
                safari_login_state["running"] = False

        threading.Thread(
            target=_poll, name="safari-login-poll", daemon=True
        ).start()

    # --- In-app PKCE login window (Windows / Linux fallback) ---------
    # State shared with the navigation hook so we only capture the
    # redirect once per attempt, and so we can destroy the window
    # from the hook without tripping pywebview's "window already
    # closed" error when the user also closes it manually.
    login_state: dict[str, object] = {"window": None, "captured": False}

    def _open_login_window(pkce_url: str) -> None:
        """Open a child pywebview window at Tidal's PKCE login URL
        and watch for the post-signin redirect.

        After a successful login Tidal redirects to a URL that
        carries the OAuth code as a query-string param. We detect
        that by polling the child window's current URL on a short
        timer and checking for `code=`. Polling is more reliable
        than pywebview's `loaded` event alone: on some platforms
        the event fires once per full navigation, but Tidal's
        login does a couple of JS-driven replaceState calls that
        an event-only hook misses.
        """
        if login_state.get("window") is not None:
            try:
                w = login_state["window"]
                w.show()  # type: ignore[attr-defined]
                w.restore()  # type: ignore[attr-defined]
            except Exception:
                pass
            return

        login_state["captured"] = False
        print(
            f"[desktop] inapp-login: opening child window for {pkce_url[:80]}...",
            file=sys.stderr,
            flush=True,
        )
        try:
            lw = webview.create_window(
                "Sign in to Tidal",
                pkce_url,
                width=480,
                height=720,
                resizable=True,
            )
        except Exception as exc:
            print(
                f"[desktop] inapp-login: create_window failed: {exc!r}",
                file=sys.stderr,
                flush=True,
            )
            return

        stop_poll = threading.Event()

        def _complete(url: str) -> None:
            if login_state.get("captured"):
                return
            login_state["captured"] = True
            stop_poll.set()
            try:
                _server.set_inapp_login_phase("idle")
            except Exception:
                pass
            print(
                f"[desktop] inapp-login: captured redirect {url[:120]}...",
                file=sys.stderr,
                flush=True,
            )
            try:
                req = urllib.request.Request(
                    f"http://{HOST}:{PORT}/api/auth/pkce/complete",
                    data=json.dumps({"redirect_url": url}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=30) as resp:
                    body = resp.read().decode("utf-8", errors="replace")
                    print(
                        f"[desktop] inapp-login: pkce/complete ok status="
                        f"{resp.status} body={body[:200]}",
                        file=sys.stderr,
                        flush=True,
                    )
            except Exception as exc:
                print(
                    f"[desktop] inapp-login: pkce/complete failed: {exc!r}",
                    file=sys.stderr,
                    flush=True,
                )
            try:
                lw.destroy()
            except Exception:
                pass
            # Clear the stashed ref here too. `closed` normally fires
            # from destroy() and does this, but if destroy() raises
            # the ref would otherwise leak and block the next
            # attempt's "existing window? just raise it" branch from
            # opening a fresh window.
            login_state["window"] = None

        # Hard cap on how long we'll sit polling a login window
        # before giving up. 10 minutes is long enough to accommodate
        # 2FA prompts, fumbled passwords, etc., without wedging a
        # daemon thread forever if the user walks away.
        _LOGIN_TIMEOUT_S = 10 * 60

        # Domains we bail out of hard. WKWebView on macOS has a
        # well-documented hard-trap problem with Apple's Sign-in-with-
        # Apple page — loading appleid.apple.com inside an embedded
        # web view kills the host process with a SIGTRAP that Python
        # can't catch. Google and Facebook exhibit similar "you're
        # not Safari, refuse to render" behaviours that are less
        # severe but still unreliable. The only path Apple itself
        # endorses for third-party OAuth is ASWebAuthenticationSession,
        # which pywebview doesn't expose. So when the login flow
        # tries to jump to one of these providers we close our window
        # fast and let the user fall back to the system-browser +
        # paste path, which always works.
        _SSO_BAIL_DOMAINS = (
            "appleid.apple.com",
            "accounts.google.com",
            "facebook.com/login",
            "facebook.com/dialog/oauth",
        )

        def _abort_sso(url: str) -> None:
            print(
                f"[desktop] inapp-login: SSO provider detected ({url[:80]}), "
                "opening system browser at the original Tidal login URL "
                "and closing in-app window",
                file=sys.stderr,
                flush=True,
            )
            stop_poll.set()
            try:
                _server.set_inapp_login_phase("aborted_sso")
            except Exception:
                pass
            # Hand the user off to their default browser at Tidal's
            # PKCE URL. Safari (or whatever they have set) handles
            # appleid.apple.com just fine, so they can complete the
            # SSO flow and end up on the Oops page where the URL is
            # ready to paste back into the app. Without this auto-
            # open the user just sees their click "do nothing" and
            # has to manually find the paste flow.
            try:
                import webbrowser as _wb
                _wb.open(pkce_url, new=2)
            except Exception as exc:
                print(
                    f"[desktop] inapp-login: failed to open system "
                    f"browser fallback: {exc!r}",
                    file=sys.stderr,
                    flush=True,
                )
            try:
                lw.destroy()
            except Exception:
                pass
            login_state["window"] = None

        def _poll_url() -> None:
            """Check the current URL every 300 ms and fire _complete
            as soon as a code shows up. Runs on a daemon thread so
            it doesn't block anything; self-exits when the window
            closes, we've captured a code, or the timeout fires.

            Also watches for navigation into SSO providers that
            can't render in our embedded WKWebView (see above) and
            bails out before WKWebView trips its trap."""
            last_url: str = ""
            attempts = 0
            start = time.monotonic()
            while not stop_poll.is_set():
                attempts += 1
                if time.monotonic() - start > _LOGIN_TIMEOUT_S:
                    print(
                        "[desktop] inapp-login: 10 minute timeout, giving up",
                        file=sys.stderr,
                        flush=True,
                    )
                    try:
                        lw.destroy()
                    except Exception:
                        pass
                    login_state["window"] = None
                    return
                try:
                    url = lw.get_current_url()
                except Exception:
                    url = None
                if isinstance(url, str) and url != last_url:
                    last_url = url
                    if attempts < 30:
                        print(
                            f"[desktop] inapp-login: nav -> {url[:200]}",
                            file=sys.stderr,
                            flush=True,
                        )
                    if any(d in url for d in _SSO_BAIL_DOMAINS):
                        _abort_sso(url)
                        return
                    if "code=" in url:
                        _complete(url)
                        return
                stop_poll.wait(0.3)

        poll_thread = threading.Thread(
            target=_poll_url, name="inapp-login-poll", daemon=True
        )
        poll_thread.start()

        def _on_closed() -> None:
            stop_poll.set()
            login_state["window"] = None
            # If we closed without a captured code or SSO abort,
            # the user closed the window manually. Flag it so the
            # frontend exits its spinner state instead of waiting
            # 10 minutes for the timeout.
            try:
                if not login_state.get("captured"):
                    _server.set_inapp_login_phase("closed")
            except Exception:
                pass

        def _on_loaded_inject_css() -> None:
            """Hide the SSO sign-in buttons on Tidal's login page and
            paint a banner that tells the user this window is
            email+password only. Runs on every page load inside the
            login window. Tidal's React app hashes its class names so
            attribute selectors miss; we walk the DOM by text content
            instead, hide any element whose visible text is just an
            SSO provider name, and re-run on mutations because Tidal
            re-mounts the auth section after initial render."""
            try:
                lw.evaluate_js(
                    """
                    (function () {
                      var SSO_TEXTS = ['apple', 'google', 'facebook',
                        'sign in with apple', 'sign in with google',
                        'sign in with facebook', 'continue with apple',
                        'continue with google', 'continue with facebook'];
                      function hideSsoButtons() {
                        // Walk every interactive element and check
                        // its trimmed text against the SSO list.
                        var nodes = document.querySelectorAll('button, a, [role="button"]');
                        nodes.forEach(function (el) {
                          var t = (el.textContent || '').trim().toLowerCase();
                          if (SSO_TEXTS.indexOf(t) >= 0) {
                            el.style.display = 'none';
                            // Hide a couple of ancestors too — providers
                            // are usually inside a wrapper that holds
                            // the icon + label as siblings.
                            var p = el.parentElement;
                            for (var i = 0; i < 2 && p; i++) {
                              if (p.children.length === 1) {
                                p.style.display = 'none';
                              }
                              p = p.parentElement;
                            }
                          }
                        });
                      }
                      function paintBanner() {
                        if (document.getElementById('tideway-banner')) return;
                        var b = document.createElement('div');
                        b.id = 'tideway-banner';
                        b.textContent = 'Use email + password only. ' +
                          'Apple / Google / Facebook sign-in opens your ' +
                          'normal browser instead.';
                        b.style.cssText = 'position:fixed;top:0;left:0;right:0;' +
                          'z-index:99999;background:#16BBF2;color:#000;' +
                          'padding:8px 16px;font:600 12px -apple-system,' +
                          'BlinkMacSystemFont,Helvetica,sans-serif;' +
                          'text-align:center;';
                        document.body.appendChild(b);
                      }
                      hideSsoButtons();
                      paintBanner();
                      // Tidal's React tree re-mounts the auth area after
                      // first paint; observe and re-hide as nodes appear.
                      var obs = new MutationObserver(function () {
                        hideSsoButtons();
                        paintBanner();
                      });
                      obs.observe(document.body, {childList: true, subtree: true});
                    })();
                    """
                )
            except Exception:
                pass

        try:
            lw.events.closed += _on_closed
        except Exception:
            pass
        try:
            lw.events.loaded += _on_loaded_inject_css
        except Exception:
            pass
        login_state["window"] = lw

    # --- AOTY Cloudflare clearance ------------------------------------
    # A solve is done when the harvested cookie actually fetches the
    # page. Not when a cookie exists, and not when the DOM looks right
    # — both were tried and both were guesses about a state only
    # Cloudflare knows.
    #
    # The cookie alone proves nothing: pywebview keeps a persistent
    # profile, so an expired clearance from a previous run is in the jar
    # the moment the window opens. The DOM was the second attempt, and
    # measurement killed it. `_cf_chl_opt` stays defined on the cleared
    # page, so testing for it never recognises success. AOTY's own
    # `#centerContent` wrapper does distinguish the pages — but after
    # the challenge navigates, `evaluate_js` on the hidden child window
    # starts returning None rather than a boolean, so the check becomes
    # unreadable rather than merely wrong, and whether it happened to
    # answer turned on timing.
    #
    # What that cost: a solve returned a clearance harvested at 19
    # cookies where a settled one carries 33, the next request was
    # challenged, `_fetch` spent its single re-solve on it, and the row
    # went empty with the scraper marked blocked — while the identical
    # request seconds later took 361ms. That is the "rows hang, then
    # eventually load" report.
    #
    # One HTTP request with the cookie settles it, and costs nothing
    # against a solve that routinely runs 30 to 90 seconds.
    _CF_CHALLENGE_TIMEOUT_SEC = 90.0
    _CF_CHALLENGE_POLL_SEC = 1.5
    # Short: this runs inside the poll loop, and a slow answer
    # should cost another poll rather than stall the solve.
    _CF_VALIDATE_TIMEOUT_SEC = 15.0

    # `create_window` needs a running GUI loop, and the solver's first
    # caller is the AOTY prewarm thread, which starts during FastAPI
    # lifespan — several seconds before `webview.start()` down below.
    # Registering the solver is not the same as being able to use it,
    # so the solver waits on this rather than racing the loop. Set from
    # the main window's `shown` event, which only fires once pywebview
    # is actually running.
    _gui_ready = threading.Event()

    def _mark_gui_ready() -> None:
        _gui_ready.set()

    try:
        window.events.shown += _mark_gui_ready
    except Exception:
        # No `shown` event on this backend. The solver's wait below then
        # times out and AOTY degrades to its blocked notice, which is
        # the honest outcome — better than opening a window into a loop
        # that may not exist.
        pass

    def _harvest_cookies(win) -> dict:
        """Flatten pywebview's cookie jar into {name: value}.

        `get_cookies()` returns a list of SimpleCookie objects, one per
        cookie, so the values live one level down in the Morsels.
        """
        jar: dict = {}
        for cookie in win.get_cookies() or []:
            try:
                items = cookie.items()
            except AttributeError:
                # Backend returned something that isn't a SimpleCookie.
                # Skip it rather than guessing at its shape.
                continue
            for name, morsel in items:
                value = getattr(morsel, "value", None)
                if value is not None:
                    jar[name] = value
        return jar

    def _read_user_agent(win) -> str:
        """`navigator.userAgent` from the window, or "" if it won't say.

        Read once, up front. `evaluate_js` on the hidden child window is
        dependable while the interstitial is up and stops returning
        values once the challenge navigates away, so the moment to ask
        is before that — and the answer cannot change mid-solve anyway.
        """
        try:
            value = win.evaluate_js("navigator.userAgent")
        except Exception:
            return ""
        return str(value) if value else ""

    def _clearance_works(url: str, cookies: dict, user_agent: str) -> bool:
        """Does this cookie actually get us the page?

        The solver used to infer readiness from the DOM — first from
        `window._cf_chl_opt`, then from AOTY's own `#centerContent`
        wrapper. Both were guesses about a state only Cloudflare knows,
        and measurement killed the second one: after the challenge
        redirects, `evaluate_js` on the hidden child window starts
        returning None rather than a boolean, so the check is not merely
        wrong, it is unreadable. Whether it happened to return True
        turned on timing.

        The cost of guessing was real. A solve handed back a clearance
        harvested at 19 cookies where a settled one carries 33; the very
        next request was challenged, `_fetch` spent its single re-solve
        on it, and the row went empty with the scraper marked blocked —
        while the same request seconds later took 361ms.

        So stop inferring and ask. One HTTP request with the cookie
        settles it definitively, and it is nothing against a solve that
        routinely runs 30 to 90 seconds.
        """
        # Imported here rather than at module scope: desktop.py's import
        # chain runs before the app window exists and this is only ever
        # needed once a solve is already under way.
        from curl_cffi import requests as cffi_requests

        try:
            resp = cffi_requests.get(
                url,
                cookies=cookies,
                impersonate="chrome",
                headers={"User-Agent": user_agent},
                timeout=_CF_VALIDATE_TIMEOUT_SEC,
            )
        except Exception:
            # Network hiccup rather than a verdict on the cookie; the
            # caller keeps polling and will try again.
            return False
        return resp.status_code == 200

    def _solve_aoty_challenge(probe_url: str, rejected_token=None):
        """Clear AOTY's Cloudflare challenge in a hidden webview.

        Opens an off-screen child window at `probe_url`, lets the
        engine run Cloudflare's JavaScript the way it would for any
        page, and returns the resulting cookie jar plus the User-Agent
        that earned it — `cf_clearance` is bound to that UA, so the
        caller has to replay both together.

        `rejected_token` is the clearance value the caller just had
        refused, if any. Because pywebview keeps a persistent profile,
        the jar usually already holds a working cookie and this returns
        almost immediately; when that cookie is the one that just
        failed, we keep waiting for Cloudflare to mint a different one
        instead of handing back the same dud.

        The window is hidden and unfocused: this fires from the AOTY
        prewarm thread at startup and from drill-down requests, and
        neither should steal focus or flash a window at the user.

        Cost is one round trip, typically a few seconds once WebView2
        is warm (up to ~40s on a cold start), and often near-instant on
        later launches since the profile carries the cookie over.

        Returns None if the challenge never cleared, which the caller
        treats as "blocked" and surfaces in the UI.
        """
        try:
            import webview as _webview
        except Exception:
            return None

        # Don't touch `create_window` until the GUI loop is up.
        if not _gui_ready.wait(_CF_CHALLENGE_TIMEOUT_SEC):
            print("[aoty] webview never signalled ready; skipping clearance",
                  file=sys.stderr, flush=True)
            return None

        print(f"[aoty] solving Cloudflare challenge via webview: {probe_url}",
              file=sys.stderr, flush=True)
        try:
            cw = _webview.create_window(
                "aoty-clearance",
                probe_url,
                hidden=True,
                focus=False,
                width=1280,
                height=900,
            )
        except Exception as exc:
            print(f"[aoty] clearance window failed to open: {exc!r}",
                  file=sys.stderr, flush=True)
            return None

        try:
            user_agent = ""
            deadline = time.time() + _CF_CHALLENGE_TIMEOUT_SEC
            while time.time() < deadline:
                time.sleep(_CF_CHALLENGE_POLL_SEC)
                if not user_agent:
                    user_agent = _read_user_agent(cw)
                try:
                    cookies = _harvest_cookies(cw)
                except Exception:
                    # The window is mid-navigation. Expected during the
                    # challenge's own reloads; keep waiting.
                    continue
                token = cookies.get("cf_clearance")
                if not token or token == rejected_token:
                    # Either the challenge is still running, or the only
                    # cookie on hand is the one that just got refused.
                    continue
                # The UA was captured up front, while the interstitial
                # still had a working JS context. It cannot change
                # mid-solve, and reading it here instead would mean
                # asking exactly when evaluate_js stops answering.
                if not user_agent:
                    user_agent = _read_user_agent(cw)
                    if not user_agent:
                        continue
                if not _clearance_works(probe_url, cookies, user_agent):
                    # Cookie exists but Cloudflare is not honouring it
                    # yet. Keep waiting rather than handing back
                    # something that will fail on first use.
                    continue
                return cookies, user_agent
            print(
                f"[aoty] challenge did not clear within "
                f"{_CF_CHALLENGE_TIMEOUT_SEC:.0f}s",
                file=sys.stderr,
                flush=True,
            )
            return None
        finally:
            try:
                cw.destroy()
            except Exception:
                # Window already gone (app quitting mid-solve). Nothing
                # to clean up.
                pass

    # Register the focus callback so a second launch can raise us. The
    # callable runs on whatever thread the FastAPI handler lives on, so
    # schedule the actual restore onto the pywebview thread via its
    # event-dispatch mechanism.
    import json
    import urllib.request
    import server as _server
    _server.register_focus_callback(_show_window)
    # Register the quit callback so the in-app "Quit" menu entry can
    # destroy the window and exit the process.
    _server.register_quit_callback(_quit_app)
    # Register the mini-player callback so the in-app "Open mini
    # player" control can spawn a second pywebview window.
    _server.register_mini_player_callback(_open_mini_player)

    # Native folder dialog for Settings → Music folders. pywebview has
    # no dialog title parameter, so the title is unused here; the
    # Flatpak doesn't reach this at all (server.py goes to the
    # file-chooser portal there, see app/folder_picker.py).
    def _choose_folder(_title: str) -> "str | None":
        chosen = window.create_file_dialog(webview.FileDialog.FOLDER)
        return str(chosen[0]) if chosen else None

    _server.register_folder_dialog_callback(_choose_folder)

    # Register the integrated-titlebar control callbacks. The React
    # shell calls /api/_internal/window/{info,minimize,maximize,close}
    # to drive a custom titlebar when the OS chrome is suppressed
    # (Windows frameless mode). On macOS the React shell reads /info
    # to learn the platform, then defers to the native traffic lights
    # — minimize/close still wire up so a future Linux/in-app menu can
    # reach them, but maximize_toggle is a Windows-only HWND ShowWindow
    # call.
    try:
        from app import window_chrome as _window_chrome
        from app import window_controls as _window_controls

        def _close_via_chrome() -> None:
            # Equivalent to clicking the OS red-X. Destroys the
            # window and exits the process.
            try:
                window.destroy()
            except Exception:
                pass

        def _hwnd_provider() -> int:
            try:
                hwnd = _window_chrome.find_pywebview_hwnd(window)
                return int(hwnd) if hwnd else 0
            except Exception:
                return 0

        _window_controls.configure(
            frameless=use_frameless,
            hwnd_provider=_hwnd_provider,
            on_minimize=lambda: window.minimize(),
            on_close=_close_via_chrome,
        )
    except Exception as exc:
        # window_controls registration is decorative — failing here
        # leaves the React titlebar without working buttons but the
        # rest of the app intact. Log so a packaged build can be
        # diagnosed via the captured uvicorn output.
        print(
            f"[desktop] window_controls registration failed: {exc!r}",
            file=sys.stderr,
            flush=True,
        )
    # Register the in-app login callback so the frontend can kick off
    # the PKCE flow without the user having to copy the Oops URL.
    # macOS has two complications the other platforms don't:
    #   1. WKWebView hard-traps on appleid.apple.com, so the in-app
    #      pywebview window can't host Sign-in-with-Apple.
    #   2. The Safari + AppleScript auto-capture workaround relies on
    #      the user granting Automation permission AND keeping Safari
    #      as the tab owner, which empirically trips over enough
    #      real-world setups that the plain paste-the-Oops-URL flow
    #      is more reliable end-to-end.
    # So on macOS we skip the callback — /api/auth/login/inapp/start
    # returns `supported: false` and the frontend falls back to the
    # paste flow, opening Safari itself via /api/open-external.
    # Windows / Linux keep the inline pywebview child window.
    if sys.platform != "darwin":
        _server.register_inapp_login_callback(_open_login_window)

    # Cloudflare clearance for the AOTY scraper. albumoftheyear.org
    # serves a site-wide *managed* challenge, which is cleared by
    # executing Cloudflare's JavaScript — something no TLS-impersonating
    # HTTP client can do, but the webview we already ship does natively.
    # See app/aoty_clearance.py for the full rationale; this half is
    # just "open a hidden window and read the result back".
    from app import aoty_clearance as _aoty_clearance
    _aoty_clearance.register_solver(_solve_aoty_challenge)

    # macOS: re-apply chrome on multiple events because pywebview's
    # cocoa backend installs the WebView as the NSWindow's
    # contentView only AFTER the page finishes loading (line
    # 386 of pywebview's cocoa.py: `setContentView_(webview)`
    # inside webView_didFinishNavigation_). At BrowserView
    # __init__ AND at the `shown` event, the contentView is
    # still plain NSView and the WebView isn't reachable. Only
    # after `loaded` fires is the contentView actually the
    # WebView. We hook BOTH `shown` (for early styleMask /
    # backgroundColor settings that affect the chrome layer)
    # AND `loaded` (for the WebView-aware steps that actually
    # make the band blend). Diagnostic log records both.
    if sys.platform == "darwin":
        try:
            from app import window_chrome as _window_chrome

            def _on_shown_macos_chrome() -> None:
                try:
                    _window_chrome.reapply_macos_chrome()
                except Exception:
                    pass

            def _on_loaded_macos_chrome() -> None:
                # The contentView swap happens here — by now
                # nswindow.contentView() returns the WebView.
                # Reapplying lets our chrome code see the
                # right view and resize / configure it.
                try:
                    _window_chrome.reapply_macos_chrome()
                except Exception:
                    pass

            window.events.shown += _on_shown_macos_chrome
            window.events.loaded += _on_loaded_macos_chrome
        except Exception:
            pass

    # Windows: tint the title bar to match the app's background
    # color. The hwnd doesn't exist until after the window is
    # actually shown, so we hook the `shown` event rather than
    # registering at create time. macOS handles tinting in the
    # BrowserView constructor patch (see _enable_webview_media_prefs)
    # AND on shown (above) so styleMask changes stick.
    if sys.platform == "win32":
        try:
            from app import window_chrome as _window_chrome
            from app import window_controls as _window_controls_mod

            def _on_shown_tint() -> None:
                try:
                    hwnd = _window_chrome.find_pywebview_hwnd(window)
                    if not hwnd:
                        return
                    _window_chrome.register_windows_hwnd(hwnd)
                    # When the launcher created the window
                    # frameless (Windows VS-Code-style chrome),
                    # add WS_THICKFRAME back so the OS runs
                    # native edge resize, and subclass the
                    # WindowProc on the GUI thread so later
                    # drag/resize triggers from worker threads
                    # land on the right thread for ReleaseCapture
                    # to actually release the WebView2 child's
                    # mouse capture.
                    if use_frameless:
                        _window_controls_mod.enable_native_resize(hwnd)
                        _window_controls_mod.ensure_wndproc_subclass(hwnd)
                except Exception:
                    # Anything in the lookup or DWM call going wrong
                    # leaves the OS-default titlebar — visible but
                    # off-color. Worth not crashing for.
                    pass

            window.events.shown += _on_shown_tint
        except Exception:
            pass

    try:
        # gui=None lets pywebview pick the native backend
        # (edgechromium/WebView2 on Windows, WebKit on macOS,
        # WebKitGTK / QtWebEngine on Linux).
        #
        # private_mode defaults to True, which gives the webview an
        # ephemeral profile that's wiped on exit. That reset the
        # "dismissed" flags the UI stores in localStorage every restart:
        # the Last.fm connect nudge and the per-version update banner
        # both came back on every launch (#276). Point storage at a
        # stable dir under the app data folder so those flags — and any
        # future localStorage/cookie state — survive restarts.
        from app.paths import user_data_dir

        webview_storage = user_data_dir() / "webview"
        webview_storage.mkdir(parents=True, exist_ok=True)
        try:
            webview.start(
                private_mode=False, storage_path=str(webview_storage)
            )
        except webview.errors.WebViewException as exc:
            # Linux only: pywebview needs GTK (with python-gobject +
            # gir1.2-webkit2) or QT (with PyQt5 + QtWebEngine) installed
            # at the system level. The AppImage doesn't bundle either —
            # dynamically linking GTK / WebKit2GTK across the matrix of
            # distros and minor versions out there is a tar pit, and
            # users on a mainstream desktop distro already have one
            # backend installed. When neither is available (Arch /
            # Omarchy without python-gobject is the canonical failure
            # mode), pywebview raises WebViewException at start() time.
            # Fall back to the system browser so the user can still
            # use Tideway while they install the missing packages, and
            # print actionable instructions for the major distros.
            print(
                f"[desktop] pywebview can't open a native window: {exc}",
                file=sys.stderr,
                flush=True,
            )
            # Tailor the advice to how Tideway was actually started. The
            # host-package instructions are right for a source run and
            # actively wrong under Flatpak, where the sandbox cannot see
            # host site-packages at all — telling a Flatpak user to run
            # pacman sends them after a fix that cannot work (#424).
            # Reuse server.py's detector rather than re-checking
            # $FLATPAK_ID here: it also looks for /.flatpak-info, and
            # some hosts mount one without setting the other. `_server`
            # is already imported above, unconditionally.
            if _server._running_in_flatpak():
                print(
                    "[desktop] No pywebview backend inside the Flatpak "
                    "sandbox, so Tideway runs in your browser instead. The "
                    "GTK/WebKit backend is meant to be provided by the "
                    "runtime this build ships against, so this is a bug in "
                    "the Flatpak rather than something to fix on your "
                    "system — installing host packages will not help, "
                    "because the sandbox cannot see them. Please report it "
                    "with this output: "
                    "https://github.com/J-M-PUNK/tideway/issues",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                print(
                    "[desktop] No pywebview backend in this build, so "
                    "Tideway runs in your browser instead. This is the "
                    "supported mode for the Linux AppImage; the native "
                    "window needs PyGObject or Qt, which the AppImage "
                    "can't bundle portably across distros. The packages "
                    "below only help if you run Tideway from source, not "
                    "from the AppImage:\n"
                    "  Debian/Ubuntu:  sudo apt install python3-gi "
                    "gir1.2-webkit2-4.1\n"
                    "  Fedora:         sudo dnf install python3-gobject "
                    "webkit2gtk4.1\n"
                    "  Arch/Omarchy:   sudo pacman -S python-gobject "
                    "webkit2gtk-4.1",
                    file=sys.stderr,
                    flush=True,
                )
            print(
                f"[desktop] Opening http://{HOST}:{PORT}/ in your browser. "
                "Quit with Ctrl-C in this terminal.",
                file=sys.stderr,
                flush=True,
            )
            _open_in_browser(f"http://{HOST}:{PORT}/")
            try:
                while not server.should_exit:
                    time.sleep(0.5)
            except KeyboardInterrupt:
                pass
    finally:
        print("[desktop] GUI loop ended; shutting down", file=sys.stderr, flush=True)
        _graceful_shutdown(server)
        print("[desktop] shutdown complete; exiting", file=sys.stderr, flush=True)

    return 0


if __name__ == "__main__":
    sys.exit(main())
