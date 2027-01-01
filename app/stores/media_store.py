"""Media domain store — SQL queries for media_items and badges."""
from __future__ import annotations

import sqlite3
from typing import Any


def fetch_trash_and_edited_counts(con: sqlite3.Connection, owner_id: int) -> tuple[int, int]:
    """Return (trash_count, edited_count) for owner_id in one round-trip."""
    row = con.execute(
        "SELECT "
        "  SUM(CASE WHEN deleted_at IS NOT NULL THEN 1 ELSE 0 END) AS trash_count, "
        "  SUM(CASE WHEN deleted_at IS NULL AND (parent_media_id IS NOT NULL OR edited_at IS NOT NULL) THEN 1 ELSE 0 END) AS edited_count "
        "FROM media_items WHERE owner_id = ?",
        (owner_id,),
    ).fetchone()
    if row is None:
        return 0, 0
    return int(row["trash_count"] or 0), int(row["edited_count"] or 0)


def count_media_badges(con: sqlite3.Connection, owner_id: int) -> dict[str, int]:
    trash, edited = fetch_trash_and_edited_counts(con, owner_id)
    return {"trash_count": trash, "edited_count": edited}


def fetch_media_by_id(con: sqlite3.Connection, owner_id: int, media_id: str) -> sqlite3.Row | None:
    return con.execute(
        "SELECT m.*, wp.position_sec, wp.updated_at AS progress_updated_at "
        "FROM media_items m "
        "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
        "WHERE m.id = ? AND m.owner_id = ?",
        (owner_id, media_id, owner_id),
    ).fetchone()
