"""Download domain store — SQL queries for download jobs and presets."""
from __future__ import annotations

import sqlite3
from typing import Iterable


def count_queued_jobs(con: sqlite3.Connection, paused_users: Iterable[int] = ()) -> int:
    paused = tuple(paused_users)
    if paused:
        marks = ",".join("?" for _ in paused)
        row = con.execute(
            f"SELECT COUNT(*) FROM download_jobs WHERE status = 'queued' AND owner_id NOT IN ({marks})",
            paused,
        ).fetchone()
    else:
        row = con.execute("SELECT COUNT(*) FROM download_jobs WHERE status = 'queued'").fetchone()
    return int(row[0]) if row else 0


def list_download_presets(con: sqlite3.Connection, owner_id: int) -> list[sqlite3.Row]:
    return con.execute(
        "SELECT id, name, preset, audio_only, collection_id, options_json, created_at, updated_at "
        "FROM download_presets WHERE owner_id = ? ORDER BY updated_at DESC",
        (owner_id,),
    ).fetchall()
