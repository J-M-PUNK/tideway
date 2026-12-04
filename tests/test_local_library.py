"""Local library (app/local_library.py, #485).

The files here are real: tiny FLAC / MP3 / WAV files written with PyAV
and tagged with mutagen, so the scan goes through the same parsers it
uses on a user's collection.
"""
from __future__ import annotations

import os
import wave
from pathlib import Path

import numpy as np
import pytest

from app import local_library as ll
from app.local_library import LocalLibrary, is_local_id, local_id_for


def _encode(path: Path, fmt: str, codec: str) -> None:
    import av

    path.parent.mkdir(parents=True, exist_ok=True)
    with av.open(str(path), "w", format=fmt) as container:
        stream = container.add_stream(codec, rate=44100)
        stream.layout = "stereo"
        sample_fmt = "s16p" if codec == "flac" else "fltp"
        dtype = np.int16 if codec == "flac" else np.float32
        frame = av.AudioFrame.from_ndarray(
            np.zeros((2, 1152), dtype=dtype), format=sample_fmt, layout="stereo"
        )
        frame.sample_rate = 44100
        for packet in stream.encode(frame):
            container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)


def _flac(path: Path, **tags: str) -> Path:
    from mutagen.flac import FLAC

    _encode(path, "flac", "flac")
    if tags:
        audio = FLAC(str(path))
        for key, value in tags.items():
            audio[key] = value
        audio.save()
    return path


def _mp3(path: Path, **tags: str) -> Path:
    from mutagen.easyid3 import EasyID3

    _encode(path, "mp3", "libmp3lame")
    if tags:
        audio = EasyID3()
        for key, value in tags.items():
            audio[key] = value
        audio.save(str(path))
    return path


def _wav(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\0" * 4 * 441)
    return path


def _scan(lib: LocalLibrary, roots) -> LocalLibrary:
    lib.set_roots(roots)
    assert lib.wait_idle(timeout=30)
    return lib


def _by_title(lib: LocalLibrary) -> dict:
    return {t.title: t for t in lib.tracks()}


def test_local_ids_are_stable_and_prefixed(tmp_path):
    p = tmp_path / "a.flac"
    assert local_id_for(p) == local_id_for(tmp_path / "." / "a.flac")
    assert local_id_for(p) != local_id_for(tmp_path / "b.flac")
    assert is_local_id(local_id_for(p))
    assert not is_local_id("77748546")
    assert not is_local_id(None)


def test_scan_reads_tags_from_any_format(tmp_path):
    root = tmp_path / "music"
    _flac(
        root / "x" / "01.flac",
        title="Song A", artist="Band", album="Record",
        albumartist="Band", tracknumber="3/12", discnumber="2/2",
    )
    _mp3(root / "y" / "02.mp3", title="Song B", artist="Singer", album="EP")
    lib = _scan(LocalLibrary(tmp_path / "cache.json"), [root])
    tracks = _by_title(lib)
    a = tracks["Song A"]
    assert (a.artist, a.album, a.album_artist) == ("Band", "Record", "Band")
    assert (a.track_num, a.disc_num, a.ext) == (3, 2, ".flac")
    assert a.local_id == local_id_for(root / "x" / "01.flac")
    assert a.root == str(root)
    b = tracks["Song B"]
    assert (b.artist, b.album, b.ext) == ("Singer", "EP", ".mp3")


def test_untagged_files_fall_back_to_the_folder_layout(tmp_path):
    root = tmp_path / "music"
    _flac(root / "Artist" / "Album" / "Track Name.flac")
    _wav(root / "loose.wav")
    tracks = _by_title(_scan(LocalLibrary(tmp_path / "c.json"), [root]))
    nested = tracks["Track Name"]
    assert (nested.artist, nested.album) == ("Artist", "Album")
    # A file straight in the root has no folders to borrow from, and
    # the root's own name is not an artist.
    loose = tracks["loose"]
    assert (loose.artist, loose.album) == ("Unknown artist", "")


def test_non_audio_and_unparseable_files_are_skipped(tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    (root / "notes.txt").write_text("hi")
    (root / "broken.flac").write_bytes(b"not a flac file")
    _flac(root / "ok.flac", title="Fine")
    lib = _scan(LocalLibrary(tmp_path / "c.json"), [root])
    assert [t.title for t in lib.tracks()] == ["Fine"]


def test_tidal_tagged_files_feed_the_tidal_index(tmp_path):
    root = tmp_path / "music"
    path = _flac(root / "dl.flac", title="Downloaded", tidal_track_id="12345")
    seen: list = []
    lib = _scan(
        LocalLibrary(tmp_path / "c.json", on_tidal_track=lambda tid, p: seen.append((tid, p))),
        [root],
    )
    assert _by_title(lib)["Downloaded"].tidal_id == "12345"
    assert seen == [("12345", path)]


def test_rescan_only_rereads_changed_files(tmp_path, monkeypatch):
    root = tmp_path / "music"
    first = _flac(root / "1.flac", title="One")
    _flac(root / "2.flac", title="Two")
    cache = tmp_path / "cache.json"
    _scan(LocalLibrary(cache), [root])
    assert cache.exists()

    reads: list[Path] = []
    real = ll.read_tags

    def counting(path):
        reads.append(path)
        return real(path)

    monkeypatch.setattr(ll, "read_tags", counting)
    # A new instance (an app restart) reads the cache file and opens
    # nothing.
    lib = _scan(LocalLibrary(cache), [root])
    assert reads == []
    assert sorted(t.title for t in lib.tracks()) == ["One", "Two"]

    from mutagen.flac import FLAC

    audio = FLAC(str(first))
    audio["title"] = "One (remaster)"
    audio.save()
    st = first.stat()
    os.utime(first, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    lib.rescan()
    assert lib.wait_idle(timeout=30)
    assert reads == [first]
    assert sorted(t.title for t in lib.tracks()) == ["One (remaster)", "Two"]


def test_missing_folder_hides_its_tracks_but_keeps_the_cache(tmp_path, monkeypatch):
    share = tmp_path / "share"
    _flac(share / "a.flac", title="On the NAS")
    cache = tmp_path / "cache.json"
    _scan(LocalLibrary(cache), [share])

    hidden = tmp_path / "share-unmounted"
    share.rename(hidden)
    lib = _scan(LocalLibrary(cache), [share])
    assert lib.tracks() == []
    assert lib.status()["unavailable_roots"] == [str(share)]

    # Remounted: the cached tags are reused, nothing is re-read.
    hidden.rename(share)
    reads: list = []
    monkeypatch.setattr(ll, "read_tags", lambda p: reads.append(p))
    lib.rescan()
    assert lib.wait_idle(timeout=30)
    assert [t.title for t in lib.tracks()] == ["On the NAS"]
    assert reads == []
    assert lib.status()["unavailable_roots"] == []


def test_nested_and_duplicate_roots_index_each_file_once(tmp_path):
    root = tmp_path / "music"
    _flac(root / "sub" / "a.flac", title="Once")
    lib = _scan(LocalLibrary(tmp_path / "c.json"), [root, root / "sub", root])
    assert [t.title for t in lib.tracks()] == ["Once"]
    assert lib.status()["roots"] == [str(root)]


def test_removed_files_leave_the_library(tmp_path):
    root = tmp_path / "music"
    path = _flac(root / "gone.flac", title="Gone")
    lib = _scan(LocalLibrary(tmp_path / "c.json"), [root])
    track = lib.tracks()[0]
    path.unlink()
    assert lib.path_for(track.local_id) is None
    lib.rescan()
    assert lib.wait_idle(timeout=30)
    assert lib.tracks() == []


def test_add_file_indexes_a_new_download_without_a_rescan(tmp_path):
    root = tmp_path / "music"
    root.mkdir()
    lib = _scan(LocalLibrary(tmp_path / "c.json"), [root])
    path = _flac(root / "new.flac", title="Fresh")
    track = lib.add_file(path)
    assert track is not None and track.title == "Fresh"
    assert lib.path_for(track.local_id) == path
    # Files outside every library folder aren't the library's business.
    outside = _flac(tmp_path / "elsewhere.flac", title="Nope")
    assert lib.add_file(outside) is None


def test_covers_embedded_and_folder(tmp_path):
    from mutagen.flac import FLAC, Picture

    root = tmp_path / "music"
    embedded = _flac(root / "a" / "1.flac", title="Embedded")
    pic = Picture()
    pic.type = 3
    pic.mime = "image/png"
    pic.data = b"\x89PNG fake"
    audio = FLAC(str(embedded))
    audio.add_picture(pic)
    audio.save()

    folder_art = _flac(root / "b" / "1.flac", title="Folder")
    (root / "b" / "Cover.JPG").write_bytes(b"\xff\xd8 fake jpeg")
    bare = _flac(root / "c" / "1.flac", title="Bare")

    tracks = _by_title(_scan(LocalLibrary(tmp_path / "c.json"), [root]))
    assert tracks["Embedded"].has_cover
    assert tracks["Folder"].has_cover
    assert not tracks["Bare"].has_cover
    assert ll.cover_for(embedded) == (b"\x89PNG fake", "image/png")
    assert ll.cover_for(folder_art) == (b"\xff\xd8 fake jpeg", "image/jpeg")
    assert ll.cover_for(bare) is None


def test_mp3_embedded_cover(tmp_path):
    from mutagen.id3 import APIC, ID3

    path = _mp3(tmp_path / "m" / "a.mp3", title="T")
    tags = ID3(str(path))
    tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="", data=b"jpegbytes"))
    tags.save()
    assert ll.cover_for(path) == (b"jpegbytes", "image/jpeg")


@pytest.mark.parametrize("raw,expected", [("3", 3), ("3/12", 3), (" 07 ", 7), ("A", 0), (None, 0)])
def test_track_number_parsing(raw, expected):
    assert ll._parse_number(raw) == expected
