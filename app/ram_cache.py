"""Bounded in-memory read cache with explicit commit-driven invalidation.

Every SQLite write commit (via db.register_commit_listener) immediately clears
entries for that database path, preventing stale reads while avoiding repeated
SQLite queries on hot tab switches and library reloads.
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, TypeVar

from .db import register_commit_listener
from .hardware import detect_hardware

T = TypeVar("T")


class ReadCache:
    def __init__(self, max_entries: int | None = None) -> None:
        self._max = max_entries or detect_hardware().ram_cache_entries
        self._lock = threading.Lock()
        self._data: OrderedDict[tuple[str, str, Any], Any] = OrderedDict()
        self._hits = 0
        self._misses = 0

    def get(self, db_path: Path, namespace: str, key: Any) -> tuple[bool, Any]:
        k = (str(db_path.resolve()), namespace, key)
        with self._lock:
            if k in self._data:
                self._data.move_to_end(k)
                self._hits += 1
                return True, self._data[k]
            self._misses += 1
            return False, None

    def put(self, db_path: Path, namespace: str, key: Any, value: Any) -> None:
        k = (str(db_path.resolve()), namespace, key)
        with self._lock:
            self._data[k] = value
            self._data.move_to_end(k)
            while len(self._data) > self._max:
                self._data.popitem(last=False)

    def get_or_load(self, db_path: Path, namespace: str, key: Any, loader: Callable[[], T]) -> T:
        hit, val = self.get(db_path, namespace, key)
        if hit:
            return val
        val = loader()
        self.put(db_path, namespace, key, val)
        return val

    def invalidate_db(self, db_path: Path) -> None:
        prefix = str(db_path.resolve())
        with self._lock:
            dead = [k for k in self._data if k[0] == prefix]
            for k in dead:
                self._data.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"entries": len(self._data), "hits": self._hits, "misses": self._misses}


READ_CACHE = ReadCache()
register_commit_listener(READ_CACHE.invalidate_db)
