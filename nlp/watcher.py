"""Watchdog-based local folder monitor that ignores temp files and queues changes."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Callable, Optional

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer


IGNORED_SUFFIXES = (".tmp", ".crdownload", ".part", ".download", ".swp", ".swx", "~")
IGNORED_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}


def is_ignored_file(path_str: str) -> bool:
    name = os.path.basename(path_str)
    if not name or name in IGNORED_NAMES or name.startswith("~$") or name.startswith("."):
        return True
    lower = name.lower()
    return any(lower.endswith(suf) for suf in IGNORED_SUFFIXES)


class _DebouncedHandler(FileSystemEventHandler):
    def __init__(
        self,
        on_upsert: Callable[[str], None],
        on_delete: Callable[[str], None],
        on_move: Callable[[str, str], None],
    ) -> None:
        self.on_upsert = on_upsert
        self.on_delete = on_delete
        self.on_move = on_move
        self._timers: dict[str, threading.Timer] = {}
        self._lock = threading.Lock()

    def _schedule_upsert(self, path: str) -> None:
        if is_ignored_file(path) or os.path.isdir(path):
            return
        with self._lock:
            old = self._timers.pop(path, None)
            if old:
                old.cancel()
            t = threading.Timer(0.6, self.on_upsert, args=(path,))
            t.daemon = True
            self._timers[path] = t
            t.start()

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._schedule_upsert(event.src_path)

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._schedule_upsert(event.src_path)

    def on_deleted(self, event: FileSystemEvent) -> None:
        if not event.is_directory and not is_ignored_file(event.src_path):
            self.on_delete(event.src_path)

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            if is_ignored_file(event.dest_path):
                self.on_delete(event.src_path)
            else:
                self.on_move(event.src_path, event.dest_path)


class FolderWatcher:
    """Manages Watchdog Observer lifecycle for a user-authorized local directory."""

    def __init__(
        self,
        on_upsert: Callable[[str], None],
        on_delete: Callable[[str], None],
        on_move: Callable[[str, str], None],
    ) -> None:
        self._on_upsert = on_upsert
        self._on_delete = on_delete
        self._on_move = on_move
        self._observer: Optional[Observer] = None
        self.watched_dir: Optional[str] = None

    def start(self, directory: str) -> None:
        self.stop()
        p = Path(directory).resolve()
        if not p.is_dir():
            raise ValueError(f"Watch directory does not exist: {directory}")
        handler = _DebouncedHandler(self._on_upsert, self._on_delete, self._on_move)
        obs = Observer()
        obs.schedule(handler, str(p), recursive=True)
        obs.daemon = True
        obs.start()
        self._observer = obs
        self.watched_dir = str(p)

    def stop(self) -> None:
        if self._observer is not None:
            self._observer.stop()
            self._observer.join(timeout=2.0)
            self._observer = None
        self.watched_dir = None
