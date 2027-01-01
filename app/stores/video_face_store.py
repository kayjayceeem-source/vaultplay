"""Safe video face rescan support (v1.7.1).

Existing faces are copied to media_faces_backup_v171 before a video is rescanned.
After the rescan, faces that belonged to a named person are reattached to the new
face of the same identity (closest embedding within the match distance), so names
are never dropped. If the rescan fails, the backed-up rows are restored.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np

from ..db import db_conn

BACKUP_TABLE = "media_faces_backup_v171"


def ensure_backup_table(con: Any) -> None:
    con.execute(
        f"CREATE TABLE IF NOT EXISTS {BACKUP_TABLE} AS SELECT *, '' AS backed_up_at FROM media_faces WHERE 0"
    )


def backup_video_faces(db_path: Path, owner_id: int, media_id: str) -> int:
    """Copy this video's current faces once. Returns how many rows were copied."""
    with db_conn(db_path) as con:
        ensure_backup_table(con)
        exists = con.execute(
            f"SELECT 1 FROM {BACKUP_TABLE} WHERE media_id = ? AND owner_id = ? LIMIT 1",
            (media_id, int(owner_id)),
        ).fetchone()
        if exists:
            return 0
        cols = [str(r["name"]) for r in con.execute("PRAGMA table_info(media_faces)")]
        col_sql = ", ".join(cols)
        cur = con.execute(
            f"INSERT INTO {BACKUP_TABLE} ({col_sql}, backed_up_at) "
            f"SELECT {col_sql}, datetime('now') FROM media_faces WHERE media_id = ? AND owner_id = ?",
            (media_id, int(owner_id)),
        )
        return int(cur.rowcount or 0)


def _vec(blob: Any) -> np.ndarray | None:
    from ..face_engine import unpack_embedding

    if blob is None:
        return None
    v = unpack_embedding(blob)
    if v is None:
        return None
    n = float(np.linalg.norm(v))
    return None if n <= 0 else np.asarray(v, dtype=np.float64) / n


def reattach_named_faces(db_path: Path, owner_id: int, media_id: str, max_distance: float) -> int:
    """Give named-person identities from the backup to matching new faces. Returns reattached count."""
    oid = int(owner_id)
    with db_conn(db_path) as con:
        ensure_backup_table(con)
        old = con.execute(
            f"SELECT b.* FROM {BACKUP_TABLE} b "
            "JOIN people p ON p.id = b.person_id "
            "WHERE b.media_id = ? AND b.owner_id = ? AND p.name IS NOT NULL AND p.name != ''",
            (media_id, oid),
        ).fetchall()
        if not old:
            return 0
        new = con.execute(
            "SELECT id, person_id, embedding FROM media_faces WHERE media_id = ? AND owner_id = ?",
            (media_id, oid),
        ).fetchall()
        attached = 0
        used: set[str] = set()
        for o in old:
            pid = str(o["person_id"])
            if any(str(n["person_id"] or "") == pid for n in new):
                continue
            ov = _vec(o["embedding"])
            if ov is None:
                continue
            best_id = None
            best = float(max_distance)
            for n in new:
                nid = str(n["id"])
                if nid in used or n["person_id"]:
                    continue
                nv = _vec(n["embedding"])
                if nv is None or nv.shape != ov.shape:
                    continue
                d = float(max(0.0, 1.0 - float(np.dot(ov, nv))))
                if d <= best:
                    best, best_id = d, nid
            if best_id is not None:
                con.execute(
                    "UPDATE media_faces SET person_id = ? WHERE id = ? AND owner_id = ?",
                    (pid, best_id, oid),
                )
                used.add(best_id)
                attached += 1
            else:
                # No matching new face: keep the named face itself so the name stays on this video.
                cols = [c for c in o.keys() if c != "backed_up_at"]
                con.execute(
                    f"INSERT OR IGNORE INTO media_faces ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                    [o[c] for c in cols],
                )
        return attached


def restore_video_faces(db_path: Path, owner_id: int, media_id: str) -> int:
    """Put the backed-up faces back if a rescan failed after changing them."""
    oid = int(owner_id)
    with db_conn(db_path) as con:
        ensure_backup_table(con)
        rows = con.execute(
            f"SELECT * FROM {BACKUP_TABLE} WHERE media_id = ? AND owner_id = ?",
            (media_id, oid),
        ).fetchall()
        if not rows:
            return 0
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM media_faces WHERE media_id = ? AND owner_id = ?", (media_id, oid))
        cols = [c for c in rows[0].keys() if c != "backed_up_at"]
        for r in rows:
            con.execute(
                f"INSERT OR REPLACE INTO media_faces ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [r[c] for c in cols],
            )
        return len(rows)


# Backups are only needed while a failed rescan may still be restored or names
# reattached. After this many days they are pruned (review L1).
BACKUP_RETENTION_DAYS = 7


def _table_exists(con: Any) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (BACKUP_TABLE,)
    ).fetchone()
    return row is not None


def delete_backup_for_media(con: Any, owner_id: int, media_id: str) -> None:
    if _table_exists(con):
        con.execute(
            f"DELETE FROM {BACKUP_TABLE} WHERE media_id = ? AND owner_id = ?",
            (media_id, int(owner_id)),
        )


def delete_backups_for_owner(con: Any, owner_id: int) -> None:
    if _table_exists(con):
        con.execute(f"DELETE FROM {BACKUP_TABLE} WHERE owner_id = ?", (int(owner_id),))
    con.execute("DELETE FROM people_suggestion_state WHERE owner_id = ?", (int(owner_id),))


def prune_old_backups(db_path: Path, retention_days: int = BACKUP_RETENTION_DAYS) -> int:
    """Delete backup rows older than retention_days or whose media no longer exists."""
    with db_conn(db_path) as con:
        if not _table_exists(con):
            return 0
        cur = con.execute(
            f"DELETE FROM {BACKUP_TABLE} WHERE backed_up_at < datetime('now', ?) "
            f"OR media_id NOT IN (SELECT id FROM media_items)",
            (f"-{int(retention_days)} days",),
        )
        return int(cur.rowcount or 0)
