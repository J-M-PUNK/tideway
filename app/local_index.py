"""Index of downloaded tracks on disk, keyed by Tidal track ID.

The downloader writes a TIDAL_TRACK_ID tag into every file we produce.
This maps track ID to file path so the player can play a Tidal track
from disk when it has been downloaded. It is filled by the downloader
as files finish and by the local library scan (app/local_library.py),
which reads the same tag while it indexes the music folders.

Thread-safe: writes happen from the download worker threads, reads happen
from FastAPI request handlers. A single lock guards both.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Optional


class LocalIndex:
    def __init__(self) -> None:
        self._by_id: dict[str, Path] = {}
        self._lock = threading.Lock()

    def add(self, track_id: str, path: Path) -> None:
        with self._lock:
            self._by_id[str(track_id)] = path

    def get(self, track_id: str) -> Optional[Path]:
        with self._lock:
            path = self._by_id.get(str(track_id))
        if path is None:
            return None
        # Files can be deleted out from under us. Drop stale entries so we
        # don't keep pointing at a ghost.
        if not path.exists():
            with self._lock:
                self._by_id.pop(str(track_id), None)
            return None
        return path

    def ids(self) -> set[str]:
        with self._lock:
            snapshot = dict(self._by_id)
        # Drop stale entries during snapshot so the set we hand out matches
        # the actual filesystem.
        stale = [(tid, p) for tid, p in snapshot.items() if not p.exists()]
        if stale:
            with self._lock:
                # Re-check path identity under the lock — another thread may
                # have called add(tid, new_path) in the gap, and we don't
                # want to pop the fresh entry based on a stale path check.
                for tid, snap_path in stale:
                    if self._by_id.get(tid) == snap_path:
                        self._by_id.pop(tid, None)
            for tid, _ in stale:
                snapshot.pop(tid, None)
        return set(snapshot.keys())
