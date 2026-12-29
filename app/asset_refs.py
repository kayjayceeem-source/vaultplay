"""Reference checks before unlinking encrypted asset files.

Compressed copies used to share the source row's thumb/preview assets, and other
features may point several rows at one file. A permanent delete must therefore
unlink an asset only after no remaining row references it.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .ingest import asset_path
from .proxy import proxy_asset_id


def asset_is_referenced(conn: sqlite3.Connection, asset_id: str) -> bool:
    """True when any media row (including trashed), frame, or proxy still uses asset_id."""
    if not asset_id:
        return False
    row = conn.execute(
        "SELECT 1 FROM media_items "
        "WHERE video_asset_id = ? OR thumb_asset_id = ? OR preview_asset_id = ? LIMIT 1",
        (asset_id, asset_id, asset_id),
    ).fetchone()
    if row is not None:
        return True
    row = conn.execute("SELECT 1 FROM video_frames WHERE asset_id = ? LIMIT 1", (asset_id,)).fetchone()
    if row is not None:
        return True
    for (rel,) in conn.execute(
        "SELECT proxy_relpath FROM media_items WHERE proxy_relpath IS NOT NULL"
    ).fetchall():
        if proxy_asset_id(rel) == asset_id:
            return True
    return False


def unlink_unreferenced_assets(conn: sqlite3.Connection, vault_dir: Path, asset_ids: list[str]) -> list[str]:
    """Unlink each asset that no row references any more. Returns the ids actually removed."""
    removed: list[str] = []
    for aid in dict.fromkeys(a for a in asset_ids if a):
        if asset_is_referenced(conn, aid):
            continue
        try:
            asset_path(vault_dir, aid).unlink(missing_ok=True)
            removed.append(aid)
        except OSError:
            continue
    return removed
