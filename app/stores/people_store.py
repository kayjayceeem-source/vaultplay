"""People domain store — SQL queries for people list and counts."""
from __future__ import annotations

import sqlite3


def fetch_people_list_rows(con: sqlite3.Connection, owner_id: int) -> list[sqlite3.Row]:
    return con.execute(
        "SELECT p.id, p.name, p.cover_face_id, p.is_hidden, p.is_favorite, p.birthday, p.updated_at, "
        "       COALESCE(c.media_count, 0) AS media_count, "
        "       COALESCE(c.face_count, 0) AS face_count "
        "FROM people p "
        "LEFT JOIN people_list_counts c ON c.person_id = p.id "
        "WHERE p.owner_id = ? "
        "ORDER BY p.is_favorite DESC, media_count DESC, p.updated_at DESC",
        (owner_id,),
    ).fetchall()
