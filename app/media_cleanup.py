"""Shared cleanup helpers for media-derived caches and indexes (faces, OCR, timeline, preview cache)."""

from __future__ import annotations

import re
from pathlib import Path

from .face_engine import purge_media_faces
from .media_timeline_cache import (
    invalidate_media_timeline_cache,
    remove_legacy_plaintext_filmstrip_for_media,
)
from .smart_ocr import purge_media_ocr

__all__ = [
    "invalidate_media_timeline_cache",
    "preview_cache_path",
    "preview_cache_paths",
    "purge_media_ocr_and_faces",
    "remove_legacy_plaintext_filmstrip_for_media",
]

_SAFE_PREVIEW_ID = re.compile(r"^[A-Za-z0-9_-]{4,96}$")
_PREVIEW_CACHE_PREFIX = {"sm": "smv3_", "hd": "hdprv_"}


def preview_cache_path(vault_dir: Path, kind: str, preview_asset_id: str) -> Path | None:
    """Encrypted preview cache path inside vault_dir, or None if the id is unsafe."""
    if not preview_asset_id or not _SAFE_PREVIEW_ID.match(preview_asset_id):
        return None
    prefix = _PREVIEW_CACHE_PREFIX.get(kind)
    if not prefix:
        return None
    path = vault_dir / f"{prefix}{preview_asset_id}.lfme2"
    if path.parent.resolve() != vault_dir.resolve():
        return None
    return path


def preview_cache_paths(vault_dir: Path, preview_asset_id: str) -> list[Path]:
    """All cached preview variants that belong to one sm preview asset."""
    paths = [preview_cache_path(vault_dir, kind, preview_asset_id) for kind in ("sm", "hd")]
    return [p for p in paths if p is not None]


def purge_media_ocr_and_faces(db_path: Path, vault_dir: Path, owner_id: str, media_id: str) -> None:
    """Purge OCR and face indexes for an edited media item."""
    purge_media_ocr(db_path, owner_id, media_id)
    purge_media_faces(db_path, vault_dir, owner_id, media_id)
