"""Local music library: every audio file under the output folder and
the folders the user adds in Settings (#485).

Tidal tracks are addressed by their numeric catalog ID. A file that
didn't come from Tidal has none, so each file here gets a local ID,
`local:<digest of its absolute path>`, that the player, the queue and
the frontend carry exactly like a Tidal ID. The player resolves it
back to a path through `path_for`.

Folders can sit on a NAS, where opening thousands of files over SMB
takes minutes. Tags are therefore kept in a cache file keyed by path,
modification time and size; a rescan only opens files that are new or
changed. A folder that is missing at scan time (an unmounted share)
keeps its cache entries, so remounting it doesn't cost a full re-read,
but its tracks drop out of the library until it is back: listing files
that can't be opened would only produce play errors.

Files the downloader tagged with a Tidal track ID are reported through
`on_tidal_track`, which feeds `LocalIndex`. That is what lets a Tidal
track play from disk when it has been downloaded.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

from mutagen import MutagenError

from app.metadata import read_track_id

LOCAL_ID_PREFIX = "local:"

# Everything PyAV decodes that people keep music in. `.mp4` is here
# because older Tideway downloads used it for AAC audio.
AUDIO_EXTENSIONS = frozenset({
    ".flac", ".m4a", ".mp4", ".mp3", ".ogg", ".oga", ".opus", ".aac",
    ".wav", ".aif", ".aiff", ".wv", ".ape",
})

# Formats the downloader writes a TIDAL_TRACK_ID tag into.
_TIDAL_TAGGED_EXTENSIONS = frozenset({".flac", ".m4a", ".mp4"})

# Folder artwork names, checked case-insensitively, in this order.
_FOLDER_ART_NAMES = (
    "cover.jpg", "cover.jpeg", "cover.png",
    "folder.jpg", "folder.jpeg", "folder.png",
    "front.jpg", "front.jpeg", "front.png",
    "album.jpg", "album.png",
)

_CACHE_VERSION = 1

# While a scan runs, what it has found so far is published this often,
# so a first scan of a large share fills the page as it goes instead of
# showing nothing until the end.
_PUBLISH_EVERY_FILES = 500


def is_local_id(track_id: object) -> bool:
    return isinstance(track_id, str) and track_id.startswith(LOCAL_ID_PREFIX)


def local_id_for(path: Path) -> str:
    """Stable ID for a file: the same path always maps to the same ID,
    across rescans and restarts. normcase folds case on Windows, where
    the filesystem does too."""
    key = os.path.normcase(os.path.abspath(str(path)))
    digest = hashlib.sha1(key.encode("utf-8", "surrogatepass")).hexdigest()
    return LOCAL_ID_PREFIX + digest[:20]


@dataclass(frozen=True)
class LocalTrack:
    local_id: str
    path: str
    root: str
    title: str
    artist: str
    album: str
    album_artist: Optional[str]
    track_num: int
    disc_num: int
    duration: int
    tidal_id: Optional[str]
    size_bytes: int
    ext: str
    mtime: float
    # Embedded artwork or a cover image in the folder; what decides
    # whether the frontend asks the cover endpoint at all.
    has_cover: bool

    def to_dict(self) -> dict:
        return asdict(self)


def _parse_number(raw: Optional[str]) -> int:
    """'3', '3/12' and ' 03 ' all mean 3. Anything else is 0."""
    if not raw:
        return 0
    head = str(raw).split("/", 1)[0].strip()
    return int(head) if head.isdigit() else 0


def read_tags(path: Path) -> Optional[dict]:
    """Display tags for any audio file mutagen understands. Returns
    None when the file can't be parsed as audio; missing tags come back
    as None values and the caller fills them from the folder layout."""
    import mutagen

    try:
        audio = mutagen.File(str(path), easy=True)
    except (MutagenError, OSError):
        # Corrupt, truncated or unreadable (permissions, a share that
        # dropped mid-scan). The file is left out of this scan; a later
        # rescan picks it up if it becomes readable.
        return None
    if audio is None:
        return None
    tags = audio.tags or {}

    def first(key: str) -> Optional[str]:
        try:
            values = tags.get(key)
        except (KeyError, ValueError):
            # EasyID3 raises for keys it has no mapping for.
            return None
        if not values:
            return None
        text = str(values[0]).strip()
        return text or None

    tidal_id = None
    if path.suffix.lower() in _TIDAL_TAGGED_EXTENSIONS:
        tidal_id = read_track_id(path)
    length = getattr(getattr(audio, "info", None), "length", 0) or 0
    return {
        "title": first("title"),
        "artist": first("artist"),
        "album": first("album"),
        "album_artist": first("albumartist"),
        "track_num": _parse_number(first("tracknumber")),
        "disc_num": _parse_number(first("discnumber")),
        "duration": int(length),
        "tidal_id": tidal_id,
        # The easy interface hides picture frames, so this is a second
        # parse. It only happens on a cache miss.
        "has_embedded_cover": _embedded_picture(path) is not None,
    }


def _embedded_picture(path: Path) -> Optional[tuple[bytes, str]]:
    import mutagen

    try:
        audio = mutagen.File(str(path))
    except (MutagenError, OSError):
        return None
    if audio is None:
        return None
    # FLAC (and anything else exposing a `pictures` list).
    pictures = getattr(audio, "pictures", None)
    if pictures:
        front = next((p for p in pictures if p.type == 3), pictures[0])
        return bytes(front.data), front.mime or "image/jpeg"
    tags = audio.tags
    if tags is None:
        return None
    # MP4 / M4A.
    covr = tags.get("covr") if hasattr(tags, "get") else None
    if covr:
        from mutagen.mp4 import MP4Cover

        cover = covr[0]
        mime = "image/png" if getattr(cover, "imageformat", None) == MP4Cover.FORMAT_PNG else "image/jpeg"
        return bytes(cover), mime
    # ID3 (MP3, AIFF, WAV).
    if hasattr(tags, "getall"):
        apics = tags.getall("APIC")
        if apics:
            front = next((a for a in apics if a.type == 3), apics[0])
            return bytes(front.data), front.mime or "image/jpeg"
    # Ogg Vorbis / Opus carry FLAC picture blocks base64-encoded.
    blocks = tags.get("metadata_block_picture") if hasattr(tags, "get") else None
    if blocks:
        from mutagen.flac import Picture, error as FLACError

        try:
            pic = Picture(base64.b64decode(blocks[0]))
        except (ValueError, FLACError):
            return None
        return bytes(pic.data), pic.mime or "image/jpeg"
    return None


def _has_folder_art(lowercase_names: Iterable[str]) -> bool:
    return not set(_FOLDER_ART_NAMES).isdisjoint(lowercase_names)


def _folder_picture(folder: Path) -> Optional[tuple[bytes, str]]:
    try:
        names = {entry.name.lower(): entry.path for entry in os.scandir(folder)}
    except OSError:
        return None
    for name in _FOLDER_ART_NAMES:
        found = names.get(name)
        if found is None:
            continue
        try:
            data = Path(found).read_bytes()
        except OSError:
            continue
        return data, "image/png" if name.endswith(".png") else "image/jpeg"
    return None


def cover_for(path: Path) -> Optional[tuple[bytes, str]]:
    """Artwork for a file: the embedded front cover, else a cover image
    in its folder. Returns (bytes, mime type) or None."""
    return _embedded_picture(path) or _folder_picture(path.parent)


def _track_from(
    path: Path, root: Path, stat: os.stat_result, tags: dict, folder_art: bool,
) -> LocalTrack:
    # Untagged files fall back to the usual Artist/Album/track layout.
    parent = path.parent
    folder_album = parent.name if parent != root else ""
    folder_artist = parent.parent.name if parent != root and parent.parent != root else ""
    artist = tags.get("artist") or tags.get("album_artist") or folder_artist or "Unknown artist"
    return LocalTrack(
        local_id=local_id_for(path),
        path=str(path),
        root=str(root),
        title=tags.get("title") or path.stem,
        artist=artist,
        album=tags.get("album") or folder_album,
        album_artist=tags.get("album_artist"),
        track_num=int(tags.get("track_num") or 0),
        disc_num=int(tags.get("disc_num") or 0),
        duration=int(tags.get("duration") or 0),
        tidal_id=tags.get("tidal_id"),
        size_bytes=stat.st_size,
        ext=path.suffix.lower(),
        mtime=stat.st_mtime,
        has_cover=bool(tags.get("has_embedded_cover")) or folder_art,
    )


class LocalLibrary:
    def __init__(
        self,
        cache_file: Path,
        on_tidal_track: Optional[Callable[[str, Path], None]] = None,
    ) -> None:
        self._cache_file = cache_file
        self._on_tidal_track = on_tidal_track
        self._lock = threading.Lock()
        self._roots: list[Path] = []
        self._tracks: dict[str, LocalTrack] = {}
        # path -> {"mtime_ns", "size", "tags"}
        self._tag_cache: dict[str, dict] = self._load_cache()
        self._scan_thread: Optional[threading.Thread] = None
        self._rescan_requested = False
        self._scanned_files = 0
        self._unavailable_roots: list[str] = []
        self._last_scan_finished: Optional[float] = None

    # ---- cache file -------------------------------------------------

    def _load_cache(self) -> dict[str, dict]:
        try:
            raw = json.loads(self._cache_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            # A damaged cache only costs one full re-read of the tags.
            print(f"[local-library] ignoring unreadable cache: {exc!r}", flush=True)
            return {}
        if not isinstance(raw, dict) or raw.get("version") != _CACHE_VERSION:
            return {}
        files = raw.get("files")
        return files if isinstance(files, dict) else {}

    def _save_cache(self, files: dict[str, dict]) -> None:
        payload = json.dumps({"version": _CACHE_VERSION, "files": files})
        target = self._cache_file
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                prefix=".local_library.", suffix=".tmp", dir=str(target.parent)
            )
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp, target)
        except OSError as exc:
            # The library itself is still correct in memory; only the
            # next startup pays for the missing cache.
            print(f"[local-library] could not save cache: {exc!r}", flush=True)

    # ---- scanning ---------------------------------------------------

    def set_roots(self, roots: Iterable[Path]) -> None:
        """Replace the folders to scan and rescan. Duplicates and
        folders nested inside another root are dropped."""
        resolved: list[Path] = []
        for root in roots:
            path = Path(root).expanduser()
            path = Path(os.path.abspath(str(path)))
            if path not in resolved:
                resolved.append(path)
        kept = [
            r for r in resolved
            if not any(other != r and _is_within(r, other) for other in resolved)
        ]
        with self._lock:
            self._roots = kept
        self.rescan()

    def rescan(self) -> None:
        """Start a scan, or queue one behind the scan already running
        so a change made mid-scan is never missed."""
        with self._lock:
            self._rescan_requested = True
            if self._scan_thread is not None:
                return
            self._scan_thread = threading.Thread(
                target=self._scan_loop, name="local-library-scan", daemon=True
            )
            self._scan_thread.start()

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        """Block until no scan is running. Used by tests."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._lock:
                thread = self._scan_thread
            if thread is None:
                return True
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False
            thread.join(remaining)

    def _scan_loop(self) -> None:
        while True:
            with self._lock:
                if not self._rescan_requested:
                    self._scan_thread = None
                    return
                self._rescan_requested = False
                roots = list(self._roots)
            self._scan(roots)

    def _scan(self, roots: list[Path]) -> None:
        with self._lock:
            previous = dict(self._tracks)
            old_cache = dict(self._tag_cache)
            self._scanned_files = 0
        found: dict[str, LocalTrack] = {}
        new_cache: dict[str, dict] = {}
        unavailable: list[str] = []
        since_publish = 0
        for root in roots:
            if not root.is_dir():
                unavailable.append(str(root))
                # Keep the unmounted folder's cache entries for when it
                # comes back.
                prefix = os.path.normcase(str(root)) + os.sep
                for key, entry in old_cache.items():
                    if os.path.normcase(key).startswith(prefix):
                        new_cache[key] = entry
                continue
            for path, stat, folder_art in _walk_audio(root):
                key = str(path)
                if key in new_cache:
                    continue
                mtime_ns = stat.st_mtime_ns
                cached = old_cache.get(key)
                if (
                    cached
                    and cached.get("mtime_ns") == mtime_ns
                    and cached.get("size") == stat.st_size
                ):
                    tags = cached["tags"]
                else:
                    tags = read_tags(path)
                    if tags is None:
                        continue
                new_cache[key] = {"mtime_ns": mtime_ns, "size": stat.st_size, "tags": tags}
                track = _track_from(path, root, stat, tags, folder_art)
                found[track.local_id] = track
                if track.tidal_id and self._on_tidal_track is not None:
                    self._on_tidal_track(track.tidal_id, path)
                since_publish += 1
                if since_publish >= _PUBLISH_EVERY_FILES:
                    since_publish = 0
                    with self._lock:
                        self._tracks = {**previous, **found}
                        self._scanned_files = len(found)
        with self._lock:
            self._tracks = found
            self._tag_cache = new_cache
            self._scanned_files = len(found)
            self._unavailable_roots = unavailable
            self._last_scan_finished = time.time()
        self._save_cache(new_cache)
        print(
            f"[local-library] scan done: {len(found)} tracks in "
            f"{len(roots) - len(unavailable)} folder(s)"
            + (f", unavailable: {unavailable}" if unavailable else ""),
            flush=True,
        )

    def add_file(self, path: Path) -> Optional[LocalTrack]:
        """Index one file right away (a download that just finished)
        without waiting for the next rescan."""
        path = Path(os.path.abspath(str(path)))
        with self._lock:
            root = next((r for r in self._roots if _is_within(path, r)), None)
        if root is None or path.suffix.lower() not in AUDIO_EXTENSIONS:
            return None
        try:
            stat = path.stat()
        except OSError:
            return None
        tags = read_tags(path)
        if tags is None:
            return None
        try:
            folder_names = [name.lower() for name in os.listdir(path.parent)]
        except OSError:
            folder_names = []
        track = _track_from(path, root, stat, tags, _has_folder_art(folder_names))
        with self._lock:
            self._tracks[track.local_id] = track
            self._tag_cache[str(path)] = {
                "mtime_ns": stat.st_mtime_ns, "size": stat.st_size, "tags": tags,
            }
        return track

    # ---- reads ------------------------------------------------------

    def tracks(self) -> list[LocalTrack]:
        with self._lock:
            return list(self._tracks.values())

    def get(self, local_id: str) -> Optional[LocalTrack]:
        with self._lock:
            return self._tracks.get(local_id)

    def path_for(self, local_id: str) -> Optional[Path]:
        track = self.get(local_id)
        if track is None:
            return None
        path = Path(track.path)
        return path if path.exists() else None

    def status(self) -> dict:
        with self._lock:
            return {
                "scanning": self._scan_thread is not None,
                "scanned_files": self._scanned_files,
                "roots": [str(r) for r in self._roots],
                "unavailable_roots": list(self._unavailable_roots),
                "last_scan_finished": self._last_scan_finished,
            }


def _is_within(path: Path, root: Path) -> bool:
    try:
        common = os.path.commonpath([
            os.path.normcase(str(path)), os.path.normcase(str(root)),
        ])
    except ValueError:
        # Different drives on Windows.
        return False
    return common == os.path.normcase(str(root))


def _walk_audio(root: Path):
    """Yield (path, stat, folder_has_art) for every audio file under
    root. Symlinked directories are not followed, so a link back up the
    tree can't loop the scan."""
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except OSError:
            # Unreadable subfolder: skip it, keep scanning the rest.
            continue
        folder_art = _has_folder_art(entry.name.lower() for entry in entries)
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                    continue
                if not entry.is_file():
                    continue
                if os.path.splitext(entry.name)[1].lower() not in AUDIO_EXTENSIONS:
                    continue
                stat = entry.stat()
            except OSError:
                continue
            yield Path(entry.path), stat, folder_art
