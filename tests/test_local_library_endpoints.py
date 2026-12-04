"""Server wiring for the local library (#485): the folders setting,
the library and cover endpoints, and how the player resolves IDs."""
from __future__ import annotations

import copy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.test_local_library import _flac


@pytest.fixture
def client(tmp_path, monkeypatch):
    import app.settings as _settings_mod
    import server
    from app.local_library import LocalLibrary

    monkeypatch.setattr(_settings_mod, "SETTINGS_FILE", tmp_path / "settings.json")
    original_settings = copy.deepcopy(server.settings)
    server.settings.offline_mode = True
    server.settings.output_dir = str(tmp_path / "downloads")
    server.settings.local_library_folders = []
    (tmp_path / "downloads").mkdir()
    server.downloader.settings = server.settings
    # A library of the test's own, so nothing here scans (or caches)
    # the developer's real music folder.
    monkeypatch.setattr(server, "local_library", LocalLibrary(tmp_path / "library.json"))

    with TestClient(server.app) as c:
        yield c

    server.settings = original_settings
    server.downloader.settings = original_settings


def _wait(server):
    assert server.local_library.wait_idle(timeout=30)


def test_folders_setting_round_trips_and_rescans(client, tmp_path):
    import server

    music = tmp_path / "collection"
    _flac(music / "Artist" / "Album" / "01.flac", title="From the collection")
    r = client.put(
        "/api/settings",
        json={"local_library_folders": [str(music), str(music), f"  {music}  "]},
    )
    assert r.status_code == 200
    # Normalised and de-duplicated.
    assert r.json()["local_library_folders"] == [str(music)]
    _wait(server)

    body = client.get("/api/library/local").json()
    titles = [f["title"] for f in body["files"]]
    assert titles == ["From the collection"]
    entry = body["files"][0]
    assert entry["local_id"].startswith("local:")
    assert entry["root"] == str(music)
    assert body["scan"]["roots"] == [str(Path(server.settings.output_dir)), str(music)]


def test_folders_setting_rejects_relative_paths(client):
    r = client.put("/api/settings", json={"local_library_folders": ["music"]})
    assert r.status_code == 400
    r = client.put("/api/settings", json={"local_library_folders": "C:/music"})
    assert r.status_code == 422


def test_a_folder_that_is_not_mounted_yet_is_accepted(client, tmp_path):
    import server

    missing = tmp_path / "nas" / "music"
    r = client.put("/api/settings", json={"local_library_folders": [str(missing)]})
    assert r.status_code == 200
    _wait(server)
    scan = client.get("/api/library/local").json()["scan"]
    assert scan["unavailable_roots"] == [str(missing)]


def test_cover_endpoint(client, tmp_path):
    import server

    music = tmp_path / "collection"
    _flac(music / "a" / "1.flac", title="With art")
    (music / "a" / "folder.jpg").write_bytes(b"\xff\xd8 jpeg")
    _flac(music / "b" / "1.flac", title="Without")
    client.put("/api/settings", json={"local_library_folders": [str(music)]})
    _wait(server)
    files = {f["title"]: f for f in client.get("/api/library/local").json()["files"]}

    r = client.get(f"/api/library/local/cover/{files['With art']['local_id']}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.content == b"\xff\xd8 jpeg"
    assert client.get(f"/api/library/local/cover/{files['Without']['local_id']}").status_code == 404
    assert client.get("/api/library/local/cover/local:unknown").status_code == 404


def test_player_lookup_resolves_both_kinds_of_id(client, tmp_path):
    import server

    music = tmp_path / "collection"
    path = _flac(music / "x.flac", title="Local")
    client.put("/api/settings", json={"local_library_folders": [str(music)]})
    _wait(server)
    local_id = client.get("/api/library/local").json()["files"][0]["local_id"]
    assert server._local_path_for_track(local_id) == str(path)
    assert server._local_path_for_track("local:does-not-exist") is None

    download = _flac(tmp_path / "downloads" / "d.flac", title="D")
    server.local_index.add("424242", download)
    assert server._local_path_for_track("424242") == str(download)


def test_tidal_connect_refuses_local_tracks(client, monkeypatch):
    import server

    monkeypatch.setattr(server, "_tcr_active", lambda: True)
    r = client.post("/api/player/play_track", json={"track_id": "local:abc"})
    assert r.status_code == 409
    r = client.post("/api/player/load", json={"track_id": "local:abc"})
    assert r.status_code == 409
