"""DLNA passthrough for local files (#485).

A local FLAC goes to the renderer as its own FLAC frames, the same
bounded per-track file a Tidal stream gets, so what the renderer
decodes is sample-for-sample what is on disk. Other local codecs keep
the live PCM re-encode. Local tracks carry their own tags and artwork
to the renderer, the artwork served from the stream server because a
renderer can't read our disk.

The renderer here is the test: it pulls the stream over HTTP the way
one does and decodes what it got.
"""
from __future__ import annotations

import socket
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from app.audio.http_stream import (
    RingBuffer,
    TrackFileSource,
    start_stream_http_server,
)
from app.audio.player import (
    PCMPlayer,
    StreamInfo,
    _dlna_source,
    _local_track_meta,
    _Preload,
)
from app.audio.upnp import UpnpManager, _SessionState
from tests.test_local_library import _flac, _mp3

_RATE = 96000


def _hires_flac(path: Path, seconds: float = 2.0, **tags: str) -> np.ndarray:
    """Write a 24-bit/96 kHz stereo FLAC of noise (so every bit of
    every sample matters) with tags and an embedded picture, the way a
    purchased hi-res album arrives. Returns the samples written."""
    import av
    from mutagen.flac import FLAC, Picture

    path.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(7)
    n = int(_RATE * seconds)
    # 24-bit values carried in s32, the layout FFmpeg's FLAC encoder
    # takes for 24-bit input.
    samples = (rng.integers(-(2**23), 2**23, size=(2, n)) << 8).astype(np.int32)
    with av.open(str(path), "w", format="flac") as container:
        stream = container.add_stream("flac", rate=_RATE)
        stream.layout = "stereo"
        stream.codec_context.format = "s32"
        stream.codec_context.options = {"bits_per_raw_sample": "24"}
        for start in range(0, n, 4608):
            chunk = np.ascontiguousarray(samples[:, start:start + 4608])
            frame = av.AudioFrame.from_ndarray(chunk, format="s32p", layout="stereo")
            frame.sample_rate = _RATE
            frame.pts = start
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)

    audio = FLAC(str(path))
    for key, value in tags.items():
        audio[key] = value
    pic = Picture()
    pic.type = 3
    pic.mime = "image/png"
    pic.data = b"\x89PNG local cover"
    audio.add_picture(pic)
    audio.save()
    return samples


def _decode(data_or_path) -> tuple[np.ndarray, int, int]:
    """Decode to (samples [channels, n], sample rate, bits per sample)."""
    import io

    import av

    src = io.BytesIO(data_or_path) if isinstance(data_or_path, bytes) else str(data_or_path)
    with av.open(src) as container:
        stream = container.streams.audio[0]
        bits = stream.codec_context.bits_per_raw_sample
        rate = stream.codec_context.sample_rate
        chunks = []
        for frame in container.decode(stream):
            arr = frame.to_ndarray()
            if not frame.format.is_planar:
                # Packed: one row of interleaved samples.
                arr = arr.reshape(-1, len(frame.layout.channels)).T
            chunks.append(arr)
    return np.concatenate(chunks, axis=1), rate, bits


def _http(port: int, request: bytes) -> tuple[bytes, bytes]:
    sock = socket.create_connection(("127.0.0.1", port), timeout=10.0)
    try:
        sock.sendall(request)
        chunks = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    finally:
        sock.close()
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    return head, body


@pytest.fixture
def dlna_server():
    buffer = RingBuffer()
    server = start_stream_http_server(
        buffer, stream_path="/dlna/stream", content_type="audio/flac", dlna=True,
    )
    yield server
    server.shutdown()
    server.server_close()
    buffer.close()


def _serve(server, path: Path, track_id: int, start_s: float = 0.0) -> TrackFileSource:
    src = TrackFileSource(str(path), track_id=track_id, start_s=start_s)
    src.start()
    assert src.ready.wait(30)
    assert not src.failed
    server.track_source = src
    return src


# --- what the renderer receives ---------------------------------------


def test_renderer_gets_the_files_own_samples(tmp_path, dlna_server):
    path = tmp_path / "Album" / "01.flac"
    written = _hires_flac(path, title="Hi-res")
    src = _serve(dlna_server, path, track_id=11)
    try:
        port = dlna_server.server_address[1]
        head, body = _http(
            port, b"GET /dlna/stream?ts=11 HTTP/1.1\r\nHost: x\r\n\r\n",
        )
        assert head.startswith(b"HTTP/1.1 200"), head
        assert f"Content-Length: {len(body)}".encode() in head
        got, rate, bits = _decode(body)
        assert (rate, bits) == (_RATE, 24)
        assert np.array_equal(got, written)
    finally:
        src.close()


def test_resume_trims_to_the_offset_without_touching_samples(tmp_path, dlna_server):
    path = tmp_path / "01.flac"
    _hires_flac(path)
    on_disk, _, _ = _decode(path)
    src = _serve(dlna_server, path, track_id=12, start_s=1.0)
    try:
        port = dlna_server.server_address[1]
        _, body = _http(port, b"GET /dlna/stream?ts=12 HTTP/1.1\r\nHost: x\r\n\r\n")
        got, _, _ = _decode(body)
        # Trimmed on a FLAC frame boundary next to the offset; whatever
        # is served is the tail of the file, unchanged.
        skipped = on_disk.shape[1] - got.shape[1]
        assert abs(skipped - _RATE) < 8192
        assert np.array_equal(got, on_disk[:, skipped:])
    finally:
        src.close()


# --- artwork ----------------------------------------------------------


def test_registered_cover_is_served_and_nothing_else(dlna_server):
    port = dlna_server.server_address[1]
    token = dlna_server.register_cover(b"\xff\xd8 art", "image/jpeg")
    head, body = _http(port, f"GET /localcover/{token} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    assert head.startswith(b"HTTP/1.1 200")
    assert b"Content-Type: image/jpeg" in head
    assert body == b"\xff\xd8 art"
    head, body = _http(port, f"HEAD /localcover/{token} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    assert head.startswith(b"HTTP/1.1 200") and body == b""
    for probe in ("deadbeef", "..%2F..%2Fsettings.json", ""):
        head, _ = _http(port, f"GET /localcover/{probe} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        assert head.startswith(b"HTTP/1.1 404"), probe


def test_oversized_cover_is_not_registered(dlna_server):
    from app.audio.http_stream import _COVER_MAX_BYTES

    assert dlna_server.register_cover(b"x" * (_COVER_MAX_BYTES + 1), "image/png") is None


def test_announce_points_the_renderer_at_the_local_cover(tmp_path, dlna_server):
    path = tmp_path / "a.flac"
    _hires_flac(path, seconds=0.2, title="T")
    meta = _local_track_meta(str(path), 0.2)
    session = SimpleNamespace(
        stream_url=f"http://192.168.1.9:{dlna_server.server_address[1]}/dlna/stream",
        http_server=dlna_server,
    )
    didl = UpnpManager._build_track_didl(MagicMock(), meta, session, "uri")
    marker = "/localcover/"
    assert marker in didl
    token = didl.split(marker, 1)[1].split("<", 1)[0]
    _, body = _http(
        dlna_server.server_address[1],
        f"GET /localcover/{token} HTTP/1.1\r\nHost: x\r\n\r\n".encode(),
    )
    assert body == b"\x89PNG local cover"


# --- player: what it hands the DLNA manager ---------------------------


def test_dlna_source_rules():
    flac = StreamInfo(source="local", codec="flac")
    mp3 = StreamInfo(source="local", codec="mp3")
    urls = ["http://cdn/init", "http://cdn/1"]
    assert _dlna_source(urls, None, StreamInfo(source="stream")) == urls
    assert _dlna_source(None, "/m/a.flac", flac) == "/m/a.flac"
    # Passthrough carries FLAC frames only; anything else is re-encoded.
    assert _dlna_source(None, "/m/a.mp3", mp3) is None
    assert _dlna_source(None, "/m/a.flac", None) is None
    assert _dlna_source(None, None, flac) is None


def test_local_track_meta_reads_tags_and_falls_back(tmp_path):
    tagged = tmp_path / "x.flac"
    _hires_flac(tagged, seconds=0.2, title="Song", artist="Band", album="LP")
    meta = _local_track_meta(str(tagged), 0.2)
    assert (meta["title"], meta["artist"], meta["album"]) == ("Song", "Band", "LP")
    assert meta["cover_path"] == str(tagged)
    assert meta["cover_id"] == ""

    bare = _flac(tmp_path / "Untitled Thing.flac")
    meta = _local_track_meta(str(bare), 1.0)
    assert meta["title"] == "Untitled Thing"
    assert meta["cover_path"] == ""


def test_local_resolve_sets_now_playing_meta_only_for_real_loads(tmp_path):
    path = _flac(tmp_path / "a.flac", title="Local one")
    p = PCMPlayer(lambda: None, local_lookup=lambda tid: str(path))
    p._current_track_meta = {"title": "previous Tidal track"}

    spec, _d, info, _b, meta = p._resolve_source("local:x", None, set_current_meta=False)
    assert spec == str(path) and info.codec == "flac"
    assert meta["title"] == "Local one"
    assert p._current_track_meta == {"title": "previous Tidal track"}

    p._resolve_source("local:x", None)
    assert p._current_track_meta["title"] == "Local one"


def test_player_hands_over_local_flac_but_not_mp3(tmp_path):
    p = PCMPlayer(lambda: None)
    p._source_path = "/m/a.flac"
    p._current_stream_info = StreamInfo(source="local", codec="flac")
    assert p.get_current_dlna_source() == "/m/a.flac"
    p._current_stream_info = StreamInfo(source="local", codec="mp3")
    assert p.get_current_dlna_source() is None


def test_preloaded_local_flac_is_offered_for_staging():
    p = PCMPlayer(lambda: None)
    p._preload = _Preload(
        track_id="local:abc",
        quality=None,
        duration_ms=1000,
        stream_info=StreamInfo(source="local", codec="flac"),
        source_urls=None,
        source_path="/m/b.flac",
        track_meta={"title": "Next"},
    )
    assert p.get_preloaded_source() == ("/m/b.flac", {"title": "Next"}, "local:abc")
    p._preload.stream_info = StreamInfo(source="local", codec="aac")
    assert p.get_preloaded_source() is None


# --- manager: staging a local file as the next track ------------------


def test_local_flac_is_staged_as_next_track(tmp_path):
    path = tmp_path / "next.flac"
    _hires_flac(path, seconds=0.3, title="Next up")
    av_ctl = MagicMock()
    av_ctl.supports_next_uri.return_value = True
    # The NextURI goes out from a watcher thread once the file is
    # servable, so wait on the send itself.
    sent = threading.Event()
    av_ctl.set_next_av_transport_uri.side_effect = lambda *a: sent.set()
    session = _SessionState(device=MagicMock(), openhome_device=MagicMock(), av=av_ctl, rc=None)
    session.stream_url = "http://192.168.1.9:9999/dlna/stream"
    session.http_server = SimpleNamespace(
        track_source=None, next_track_source=None, dlna=True,
        register_cover=lambda body, ctype: "tok",
    )
    session.passthrough_active = True
    session.current_announced.set()
    session.gapless = True
    mgr = UpnpManager.__new__(UpnpManager)
    mgr._session_lock = threading.Lock()
    mgr._session = session
    mgr._metadata_provider = None
    mgr._rebind_lock = threading.Lock()
    mgr._renderer_clock_active = False

    ok = mgr.set_next_track(
        str(path), metadata=_local_track_meta(str(path), 0.3), track_id="local:n",
    )
    try:
        assert ok is True
        staged = session.http_server.next_track_source
        assert staged is not None and staged.ready.wait(30) and not staged.failed
        assert sent.wait(30)
        uri, didl = av_ctl.set_next_av_transport_uri.call_args.args
        assert uri.endswith(f"?ts={staged.track_id}")
        assert "Next up" in didl and "/localcover/tok" in didl
        got, _, _ = _decode(Path(staged.path).read_bytes())
        on_disk, _, _ = _decode(path)
        assert np.array_equal(got, on_disk)
    finally:
        if session.next_track_source is not None:
            session.next_track_source.close()


def test_mp3_is_not_offered_as_passthrough(tmp_path):
    # The player never hands an MP3 over; the manager refuses one too.
    path = _mp3(tmp_path / "a.mp3", title="x")
    from app.audio.player import _probe_local_stream_info

    info, _ = _probe_local_stream_info(str(path))
    assert _dlna_source(None, str(path), info) is None
