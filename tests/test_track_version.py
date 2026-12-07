"""Tidal's track `version` (remix / edit label) reaches the UI and the
downloaded files (#543).

Tidal keeps "Extended Mix", "Live" etc. apart from the title, so an
album with several mixes of one song has identical titles. Before this,
the frontend only got the bare title, and the downloader named and
tagged files by it, so the second mix of a song was "found" as the
first one's file and skipped onto it.
"""

from __future__ import annotations

import dataclasses
import types

import pytest

from app.downloader import DownloadItem, _build_path, _find_existing, _populate_item_from_track
from app.settings import Settings


def _parse_track(monkeypatch, title: str, version, tid: str):
    """A real tidalapi Track run through its own parse_track, so
    `full_name` comes from tidalapi rather than from this test."""
    import app.tidal_client  # noqa: F401  (installs the parse patch)
    from tidalapi.media import Track

    monkeypatch.setattr("tidalapi.media.Media.parse", lambda self, j, a=None: None)
    track = Track.__new__(Track)
    track.session = types.SimpleNamespace(
        config=types.SimpleNamespace(
            listen_base_url="https://listen", share_base_url="https://share"
        )
    )
    track.id = tid
    track.album = None
    track.available = True
    track.title = title
    track.name = title
    track.artists = [types.SimpleNamespace(name="Artist")]
    track.artist = track.artists[0]
    track.track_num = 1
    track.volume_num = 1
    track.explicit = False
    track.version = None
    payload = {"url": None}
    if version is not None:
        payload["version"] = version
    Track.parse_track(track, payload)
    return track


def _fake_track(version):
    return types.SimpleNamespace(
        id="1",
        name="Song",
        version=version,
        duration=100,
        track_num=1,
        explicit=False,
        artists=[],
        album=None,
        share_url=None,
        mixes={},
        media_metadata_tags=[],
        isrc=None,
        ai=None,
    )


@pytest.mark.parametrize("version", ["Extended Mix", None])
def test_track_to_dict_carries_version(version):
    import server

    out = server.track_to_dict(_fake_track(version))
    assert out["name"] == "Song"
    assert out["version"] == version


def test_track_to_dict_without_version_attribute():
    """Objects that never had the attribute (cached / partial) still
    serialize, with version None."""
    import server

    t = _fake_track(None)
    del t.version
    assert server.track_to_dict(t)["version"] is None


def test_download_title_includes_version(monkeypatch):
    track = _parse_track(monkeypatch, "Ghost", "Extended Mix", "11")
    item = DownloadItem(item_id="a", url="")
    _populate_item_from_track(item, track, None, None)
    assert item.title == "Ghost (Extended Mix)"


def test_download_title_without_version_is_bare(monkeypatch):
    track = _parse_track(monkeypatch, "Ghost", None, "10")
    item = DownloadItem(item_id="a", url="")
    _populate_item_from_track(item, track, None, None)
    assert item.title == "Ghost"


def test_two_mixes_of_one_song_get_separate_files(monkeypatch, tmp_path):
    """The original mix being on disk must not count as the remix
    being downloaded."""
    settings = dataclasses.replace(Settings(), output_dir=str(tmp_path))
    original = DownloadItem(item_id="a", url="")
    remix = DownloadItem(item_id="b", url="")
    _populate_item_from_track(
        original, _parse_track(monkeypatch, "Ghost", None, "10"), None, None
    )
    _populate_item_from_track(
        remix, _parse_track(monkeypatch, "Ghost", "Extended Mix", "11"), None, None
    )

    original_path = _build_path(original, settings, ".flac")
    assert _build_path(remix, settings, ".flac") != original_path

    original_path.parent.mkdir(parents=True, exist_ok=True)
    original_path.write_bytes(b"fLaC")
    assert _find_existing(original, settings) == original_path
    assert _find_existing(remix, settings) is None
