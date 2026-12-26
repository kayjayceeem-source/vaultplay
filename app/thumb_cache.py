"""Thread-safe bounded LRU cache and WebP transcoder for decrypted thumbnails."""

from __future__ import annotations

import io
import threading
from collections import OrderedDict
from typing import Optional

from PIL import Image

DEFAULT_MAX_ENTRIES = 512
DEFAULT_MAX_BYTES = 24 * 1024 * 1024  # 24 MiB hard RAM ceiling
DEFAULT_WEBP_QUALITY = 76


def detect_image_mime(data: bytes) -> str:
    """Detect image MIME type from magic bytes (JPEG, PNG, WebP)."""
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return "image/jpeg"


def maybe_transcode_webp(
    data: bytes,
    src_mime: str,
    *,
    quality: int = DEFAULT_WEBP_QUALITY,
) -> tuple[bytes, str]:
    """Transcode JPEG/PNG thumbnail bytes to compact WebP, falling back safely on error."""
    if src_mime == "image/webp":
        return data, "image/webp"
    if src_mime not in ("image/jpeg", "image/png"):
        return data, src_mime
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                converted = img.convert("RGBA")
            elif img.mode != "RGB":
                converted = img.convert("RGB")
            else:
                converted = img
            buf = io.BytesIO()
            converted.save(buf, format="WEBP", quality=quality, method=4)
            webp_bytes = buf.getvalue()
        if webp_bytes:
            return webp_bytes, "image/webp"
    except Exception:
        pass
    return data, src_mime


class ThumbLRUCache:
    """Bounded owner-scoped LRU cache for decrypted/transcoded thumbnail bytes.

    Keys are (owner_id, thumb_asset_id, fmt) where fmt is 'webp' or 'orig'.
    Callers MUST verify DB ownership before reading from this cache.
    """

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._max_bytes = max(1024, int(max_bytes))
        self._lock = threading.Lock()
        self._items: OrderedDict[tuple[int, str, str], tuple[bytes, str]] = OrderedDict()
        self._total_bytes = 0

    def get(self, owner_id: int, thumb_asset_id: str, fmt: str) -> Optional[tuple[bytes, str]]:
        key = (int(owner_id), str(thumb_asset_id), str(fmt))
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                return None
            self._items.move_to_end(key)
            return entry

    def put(
        self,
        owner_id: int,
        thumb_asset_id: str,
        fmt: str,
        data: bytes,
        media_type: str,
    ) -> None:
        size = len(data)
        if size <= 0 or size > self._max_bytes:
            return
        key = (int(owner_id), str(thumb_asset_id), str(fmt))
        with self._lock:
            old = self._items.pop(key, None)
            if old is not None:
                self._total_bytes -= len(old[0])
            self._items[key] = (data, media_type)
            self._total_bytes += size
            while len(self._items) > self._max_entries or self._total_bytes > self._max_bytes:
                _, evicted = self._items.popitem(last=False)
                self._total_bytes -= len(evicted[0])

    def evict_asset(self, owner_id: int, thumb_asset_id: str) -> int:
        oid = int(owner_id)
        aid = str(thumb_asset_id)
        removed = 0
        with self._lock:
            for fmt in ("webp", "orig"):
                old = self._items.pop((oid, aid, fmt), None)
                if old is not None:
                    self._total_bytes -= len(old[0])
                    removed += 1
        return removed

    def evict_owner(self, owner_id: int) -> int:
        oid = int(owner_id)
        removed = 0
        with self._lock:
            keys = [k for k in self._items if k[0] == oid]
            for k in keys:
                old = self._items.pop(k)
                self._total_bytes -= len(old[0])
                removed += 1
        return removed

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._total_bytes = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._items),
                "bytes": self._total_bytes,
                "max_entries": self._max_entries,
                "max_bytes": self._max_bytes,
            }
