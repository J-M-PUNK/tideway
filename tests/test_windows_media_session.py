"""Windows media session bridge (app/windows_media_session.py).

The WinRT projection only exists on Windows and CI runs on Linux, so
these tests swap in stand-in `winrt.*` modules. They cover what the
bridge decides — routing, status mapping, what reaches the session —
not WinRT itself; that part was exercised against a real SMTC session
when the bridge was written.
"""
from __future__ import annotations

import sys
import threading
import types

import pytest

from app import windows_media_session as wms


class _Status:
    PLAYING = "status-playing"
    PAUSED = "status-paused"
    STOPPED = "status-stopped"


class _Props:
    title = artist = album_title = None


class _Updater:
    def __init__(self) -> None:
        self.type = None
        self.music_properties = _Props()
        self.thumbnail = "unset"
        self.updates = 0

    def update(self) -> None:
        self.updates += 1


class _Smtc:
    def __init__(self) -> None:
        self.is_enabled = False
        self.is_play_enabled = self.is_pause_enabled = False
        self.is_next_enabled = self.is_previous_enabled = False
        self.playback_status = None
        self.display_updater = _Updater()
        self.handler = None
        self.removed_token = None

    def add_button_pressed(self, handler):
        self.handler = handler
        return "token-1"

    def remove_button_pressed(self, token) -> None:
        self.removed_token = token


class _Player:
    instances: list["_Player"] = []

    def __init__(self) -> None:
        self.command_manager = types.SimpleNamespace(is_enabled=True)
        self.system_media_transport_controls = _Smtc()
        self.closed = False
        _Player.instances.append(self)

    def close(self) -> None:
        self.closed = True


class _StreamRef:
    @staticmethod
    def create_from_uri(uri):
        return ("stream-ref", uri)


@pytest.fixture
def fake_winrt(monkeypatch):
    _Player.instances = []
    mods = {
        "winrt": types.ModuleType("winrt"),
        "winrt.windows": types.ModuleType("winrt.windows"),
        "winrt.windows.foundation": types.SimpleNamespace(
            Uri=lambda s: ("uri", s)
        ),
        "winrt.windows.media": types.SimpleNamespace(
            MediaPlaybackStatus=_Status,
            MediaPlaybackType=types.SimpleNamespace(MUSIC="type-music"),
        ),
        "winrt.windows.media.playback": types.SimpleNamespace(
            MediaPlayer=_Player
        ),
        "winrt.windows.storage.streams": types.SimpleNamespace(
            RandomAccessStreamReference=_StreamRef
        ),
    }
    for name, mod in mods.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setattr(wms.sys, "platform", "win32")
    return _Player


def _smtc(player_cls) -> _Smtc:
    assert len(player_cls.instances) == 1
    return player_cls.instances[0].system_media_transport_controls


def test_status_mapping():
    assert wms.playback_status_name("playing") == "PLAYING"
    assert wms.playback_status_name("paused") == "PAUSED"
    for other in ("idle", "loading", "error", ""):
        assert wms.playback_status_name(other) == "STOPPED"


def test_artwork_only_passes_absolute_http_urls():
    url = "https://resources.tidal.com/images/a/b/640x640.jpg"
    assert wms.artwork_uri(url) == url
    assert wms.artwork_uri("http://127.0.0.1:47823/cover.jpg")
    assert wms.artwork_uri("/api/cover/1") is None
    assert wms.artwork_uri("") is None


def test_routes_match_the_hotkey_endpoints():
    # The keyboard's toggle key arrives as Play or Pause depending on
    # the status we report; both go to the frontend toggle, as the
    # pynput listener's single key did.
    assert wms.BUTTON_ROUTES == {
        0: "/api/hotkey/play_pause",
        1: "/api/hotkey/play_pause",
        6: "/api/hotkey/next",
        7: "/api/hotkey/previous",
    }


def test_start_is_a_no_op_off_windows(monkeypatch):
    monkeypatch.setattr(wms.sys, "platform", "linux")
    bridge = wms.WindowsMediaSessionBridge()
    assert bridge.start() is False
    assert bridge.active is False


def test_start_reports_false_without_winrt(monkeypatch):
    # A None entry in sys.modules makes the import raise ImportError,
    # which is what a build without the projection packages hits.
    monkeypatch.setattr(wms.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winrt.windows.foundation", None)
    bridge = wms.WindowsMediaSessionBridge()
    assert bridge.start() is False
    assert bridge.active is False


def test_start_registers_and_applies_cached_state(fake_winrt):
    bridge = wms.WindowsMediaSessionBridge()
    # Updates that arrive before start() are cached, then applied.
    bridge.update_state(types.SimpleNamespace(state="paused"))
    bridge.update_metadata(title="T", artist="A", album="Al")
    assert bridge.start() is True
    assert bridge.start() is True  # idempotent
    player = fake_winrt.instances[0]
    assert player.command_manager.is_enabled is False
    smtc = _smtc(fake_winrt)
    assert smtc.is_enabled
    assert smtc.is_play_enabled and smtc.is_pause_enabled
    assert smtc.is_next_enabled and smtc.is_previous_enabled
    assert smtc.playback_status == _Status.PAUSED
    props = smtc.display_updater.music_properties
    assert (props.title, props.artist, props.album_title) == ("T", "A", "Al")
    assert smtc.display_updater.type == "type-music"


def test_updates_reach_the_session(fake_winrt):
    bridge = wms.WindowsMediaSessionBridge()
    bridge.start()
    smtc = _smtc(fake_winrt)
    bridge.update_state(types.SimpleNamespace(state="playing"))
    assert smtc.playback_status == _Status.PLAYING
    bridge.update_state(types.SimpleNamespace(state="idle"))
    assert smtc.playback_status == _Status.STOPPED

    before = smtc.display_updater.updates
    bridge.update_metadata(
        title="Song", artist="Band", album="Record",
        artwork_url="https://example.test/c.jpg",
    )
    updater = smtc.display_updater
    assert updater.updates == before + 1
    assert updater.music_properties.title == "Song"
    assert updater.thumbnail == ("stream-ref", ("uri", "https://example.test/c.jpg"))
    bridge.update_metadata(title="Song", artwork_url="/relative.jpg")
    assert updater.thumbnail is None


def test_button_presses_post_to_local_api(fake_winrt, monkeypatch):
    posted: list[tuple[str, str]] = []
    done = threading.Event()

    def record(base_url, path):
        posted.append((base_url, path))
        done.set()

    monkeypatch.setattr(wms, "_safe_post", record)
    bridge = wms.WindowsMediaSessionBridge()
    bridge.set_base_url("http://127.0.0.1:47823/")
    bridge.start()
    handler = _smtc(fake_winrt).handler

    handler(None, types.SimpleNamespace(button=6))
    assert done.wait(2)
    assert posted == [("http://127.0.0.1:47823", "/api/hotkey/next")]

    # Buttons we don't enable (Stop, FastForward, ...) post nothing.
    done.clear()
    handler(None, types.SimpleNamespace(button=2))
    assert not done.wait(0.2)


def test_stop_releases_the_session(fake_winrt):
    bridge = wms.WindowsMediaSessionBridge()
    bridge.start()
    player = fake_winrt.instances[0]
    smtc = player.system_media_transport_controls
    bridge.stop()
    assert smtc.removed_token == "token-1"
    assert smtc.is_enabled is False
    assert player.closed
    assert bridge.active is False
    bridge.stop()  # second stop is a no-op
    # Updates after stop are cached only; the released session
    # keeps the last status it was given.
    bridge.update_state(types.SimpleNamespace(state="playing"))
    assert smtc.playback_status == _Status.STOPPED
