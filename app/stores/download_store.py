"""Download domain store — SQL queries for download jobs and presets."""
from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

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


def insert_batch_children_atomic(
    con: Any,
    *,
    owner_id: int,
    batch_id: str,
    entries: list[dict[str, str]],
    preset: str,
    opts: dict[str, Any],
    collection_id: str | None,
    start_paused: bool,
) -> list[dict[str, Any]]:
    """Insert up to 1,000+ child download_jobs in ONE single SQLite transaction, deduplicating cleanly."""
    child_opts = {k: v for k, v in opts.items() if k != "extra_flags_list"}
    child_opts["allow_playlist"] = False
    opts_json = json.dumps(child_opts)
    fmt_label = format_label_for(preset, child_opts)
    initial_status = "paused" if start_paused else "queued"
    pause_reason = "manual" if start_paused else None
    now = utc_now_iso()

    # Load existing active/completed dedup keys for this owner in a single query
    existing_keys = {
        str(r["dedup_key"])
        for r in con.execute(
            "SELECT dedup_key FROM download_jobs "
            "WHERE owner_id = ? AND dedup_key IS NOT NULL "
            "  AND status IN ('queued','paused','sleeping','downloading','ingesting','done')",
            (int(owner_id),),
        ).fetchall()
    }

    # Pre-download [video_id] dedup against owner's non-deleted library (e.g. MeTube imports)
    library_video_ids = get_owner_library_video_ids(con, int(owner_id)) if not opts.get("force_redownload") else set()

    rows_to_insert: list[tuple[Any, ...]] = []
    inserted_specs: list[dict[str, Any]] = []
    seen_in_batch: set[str] = set()

    for entry in entries:
        url = str(entry.get("url") or "").strip()
        if not url:
            continue
        entry_vid = str(entry.get("video_id") or "").strip() or extract_url_video_id(url) or ""
        if entry_vid and entry_vid in library_video_ids:
            continue
        title = str(entry.get("title") or "").strip()[:240]
        dkey = make_dedup_key(url, preset, child_opts)
        if dkey in existing_keys or dkey in seen_in_batch:
            continue
        seen_in_batch.add(dkey)
        job_id = uuid.uuid4().hex
        rows_to_insert.append(
            (
                job_id,
                int(owner_id),
                url,
                preset,
                opts_json,
                collection_id,
                initial_status,
                title,
                fmt_label,
                dkey,
                pause_reason,
                batch_id,
                0,
                now,
                now,
            )
        )
        inserted_specs.append({"id": job_id, "url": url, "title": title})

    if rows_to_insert:
        con.executemany(
            "INSERT INTO download_jobs "
            "(id, owner_id, url, preset, options_json, collection_id, status, "
            " progress_pct, speed_text, eta_text, title, format_label, media_ids_json, "
            " error_message, dedup_key, pause_reason, batch_id, queue_priority, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', '', ?, ?, '[]', '', ?, ?, ?, ?, ?, ?)",
            rows_to_insert,
        )
    return inserted_specs

