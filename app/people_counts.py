"""Persisted per-person media/face counts for the People list.

v1.7.2: the People list used to count faces with a GROUP BY over all faces on
every request. Counts now live in people_list_counts. Triggers in db.py mark a
person dirty when their faces change or when media that holds them is trashed,
restored or deleted. A read recomputes only dirty or missing rows.
"""
from __future__ import annotations

from typing import Any


def refresh_people_list_counts(con: Any, owner_id: int) -> int:
    """Recompute counts for dirty or missing people of one owner. Returns the number refreshed."""
    oid = int(owner_id)
    todo = [
        str(r["id"])
        for r in con.execute(
            "SELECT p.id AS id FROM people p "
            "LEFT JOIN people_list_counts c ON c.person_id = p.id "
            "WHERE p.owner_id = ? AND (c.person_id IS NULL OR c.dirty = 1)",
            (oid,),
        )
    ]
    if not todo:
        return 0
    for start in range(0, len(todo), 500):
        chunk = todo[start:start + 500]
        ph = ",".join("?" for _ in chunk)
        con.execute(
            "INSERT INTO people_list_counts(person_id, owner_id, media_count, face_count, dirty) "
            "SELECT p.id, p.owner_id, "
            "  COUNT(DISTINCT CASE WHEN m.deleted_at IS NULL THEN f.media_id END), "
            "  COUNT(CASE WHEN m.deleted_at IS NULL THEN f.id END), 0 "
            "FROM people p "
            "LEFT JOIN media_faces f ON f.person_id = p.id AND f.owner_id = p.owner_id "
            "LEFT JOIN media_items m ON m.id = f.media_id AND m.owner_id = p.owner_id "
            f"WHERE p.id IN ({ph}) GROUP BY p.id "
            "ON CONFLICT(person_id) DO UPDATE SET media_count = excluded.media_count, "
            "face_count = excluded.face_count, dirty = 0",
            chunk,
        )
    return len(todo)


def has_dirty_people_counts(con: Any, owner_id: int) -> bool:
    """Read-only check whether any person for owner_id needs a count refresh."""
    row = con.execute(
        "SELECT 1 FROM people p "
        "LEFT JOIN people_list_counts c ON c.person_id = p.id "
        "WHERE p.owner_id = ? AND (c.person_id IS NULL OR c.dirty = 1) LIMIT 1",
        (int(owner_id),),
    ).fetchone()
    return row is not None
