"""Download domain store — SQL queries for download jobs and presets."""
from __future__ import annotations

from ..auth import utc_now_iso
from fastapi import HTTPException
from ..db import db_conn, db_write_conn
from ..downloader_options import serialize_job as _serialize_job
from ..downloader_options import VALID_PRESETS, detect_url_kind, normalize_options
from ..downloader_options import format_label_for, make_dedup_key
from .duplicates_store import extract_url_video_id, get_owner_library_video_ids

import json
import logging
import subprocess

logger = logging.getLogger('vaultplay.downloader')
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

    _insert_batch_children_atomic_step(con, rows_to_insert)
    return inserted_specs


def dw_recover_pending_jobs(self) -> int:
    """After a restart, schedule DB jobs left queued/downloading and resume sleeping probes."""
    with db_write_conn(self.settings.db_path) as con:
        con.execute(
            "UPDATE download_jobs SET status = 'queued', updated_at = ? "
            "WHERE status IN ('downloading', 'ingesting')",
            (utc_now_iso(),),
        )
        rows = con.execute(
            "SELECT id, owner_id, url, preset, options_json, collection_id FROM download_jobs "
            "WHERE status = 'queued' ORDER BY queue_priority DESC, created_at ASC"
        ).fetchall()
        sleeping = con.execute("SELECT 1 FROM download_jobs WHERE status = 'sleeping' LIMIT 1").fetchone()
    recovered = 0
    for row in rows:
        job_id = str(row["id"])
        owner_id = int(row["owner_id"])
        url = str(row["url"])
        preset = str(row["preset"])
        try:
            opts = normalize_options(preset, json.loads(row["options_json"] or "{}"))
        except (ValueError, json.JSONDecodeError):
            opts = normalize_options(preset, {})
        url_info = detect_url_kind(url)
        with self._slot_cond:
            self._queued_by_user.setdefault(owner_id, set()).add(job_id)
            if url_info.get("is_youtube"):
                self._active_yt_jobs.add(job_id)
        self._schedule_job(job_id, owner_id, url, preset, opts, row["collection_id"], url_info)
        recovered += 1
    if sleeping is not None:
        # After a restart the clock is unknown: send one probe, not every job.
        self._yt_restart_probe_pending = True
        self._ensure_wake_thread()
    if recovered:
        logger.info("download queue recovered after restart jobs=%s", recovered)
    return recovered


def dw_pause_batch(self, owner_id: int, batch_id: str) -> dict[str, Any]:
    with db_write_conn(self.settings.db_path) as con:
        brow = con.execute(
            "SELECT id FROM download_batches WHERE id = ? AND owner_id = ?",
            (batch_id, int(owner_id)),
        ).fetchone()
        if brow is None:
            raise HTTPException(status_code=404, detail="배치 다운로드를 찾을 수 없습니다.")
        rows = con.execute(
            "SELECT id FROM download_jobs WHERE owner_id = ? AND batch_id = ? "
            "AND status IN ('queued','sleeping','downloading')",
            (int(owner_id), batch_id),
        ).fetchall()
        jids = [str(r["id"]) for r in rows]
        if jids:
            now = utc_now_iso()
            con.execute(
                "UPDATE download_jobs SET status = 'paused', pause_reason = 'manual', "
                "speed_text = '', eta_text = '', updated_at = ? "
                "WHERE owner_id = ? AND batch_id = ? AND status IN ('queued','sleeping','downloading')",
                (now, int(owner_id), batch_id),
            )
    procs: list[subprocess.Popen] = []
    with self._slot_cond:
        for jid in jids:
            self._paused_jobs.add(jid)
            self._auto_paused_jobs.discard(jid)
            self._sleeping_jobs.discard(jid)
            self._drop_waiting_locked(owner_id, jid)
            p = self._procs.get(jid)
            if p is not None:
                procs.append(p)
        pend = self._pending_by_user.get(owner_id)
        if pend and jids:
            jid_set = set(jids)
            self._pending_by_user[owner_id] = [sp for sp in pend if sp[0] not in jid_set]
            if not self._pending_by_user[owner_id]:
                self._pending_by_user.pop(owner_id, None)
        if self._canary_job_id in set(jids):
            logger.warning("download canary removed by batch action job=%s; releasing canary", self._canary_job_id)
            self._canary_job_id = None
            self._canary_verified = False
        self._slot_cond.notify_all()
    for p in procs:
        self._terminate_proc(p)
    return {"ok": True, "batch_id": batch_id, "paused": len(jids)}


def dw_resume_batch(self, owner_id: int, batch_id: str) -> dict[str, Any]:
    with db_write_conn(self.settings.db_path) as con:
        brow = con.execute(
            "SELECT id FROM download_batches WHERE id = ? AND owner_id = ?",
            (batch_id, int(owner_id)),
        ).fetchone()
        if brow is None:
            raise HTTPException(status_code=404, detail="배치 다운로드를 찾을 수 없습니다.")
        rows = con.execute(
            "SELECT * FROM download_jobs WHERE owner_id = ? AND batch_id = ? "
            "AND status IN ('paused','sleeping') ORDER BY queue_priority DESC, created_at ASC",
            (int(owner_id), batch_id),
        ).fetchall()
        if rows:
            con.execute(
                "UPDATE download_jobs SET status = 'queued', pause_reason = NULL, wake_at = NULL, updated_at = ? "
                "WHERE owner_id = ? AND batch_id = ? AND status IN ('paused','sleeping')",
                (utc_now_iso(), int(owner_id), batch_id),
            )
    resumed = 0
    if rows:
        with self._slot_cond:
            pending = self._pending_by_user.setdefault(owner_id, [])
            existing_pending = {sp[0] for sp in pending}
            for r in rows:
                jid = str(r["id"])
                self._paused_jobs.discard(jid)
                self._auto_paused_jobs.discard(jid)
                self._sleeping_jobs.discard(jid)
                if jid not in existing_pending:
                    try:
                        opts = normalize_options(str(r["preset"]), json.loads(r["options_json"] or "{}"))
                    except Exception:
                        opts = normalize_options(str(r["preset"]), {})
                    pending.append((jid, owner_id, str(r["url"]), str(r["preset"]), opts, r["collection_id"], detect_url_kind(str(r["url"]))))
                    resumed += 1
            self._slot_cond.notify_all()
        self._ensure_dispatch_thread()
    return {"ok": True, "batch_id": batch_id, "resumed": resumed}


def dw_cancel_batch(self, owner_id: int, batch_id: str) -> dict[str, Any]:
    with db_write_conn(self.settings.db_path) as con:
        brow = con.execute(
            "SELECT id FROM download_batches WHERE id = ? AND owner_id = ?",
            (batch_id, int(owner_id)),
        ).fetchone()
        if brow is None:
            raise HTTPException(status_code=404, detail="배치 다운로드를 찾을 수 없습니다.")
        rows = con.execute(
            "SELECT id FROM download_jobs WHERE owner_id = ? AND batch_id = ? "
            "AND status IN ('queued','paused','sleeping','downloading','ingesting')",
            (int(owner_id), batch_id),
        ).fetchall()
        jids = [str(r["id"]) for r in rows]
        now = utc_now_iso()
        con.execute(
            "UPDATE download_batches SET status = 'canceled', updated_at = ? WHERE id = ? AND owner_id = ?",
            (now, batch_id, int(owner_id)),
        )
        if jids:
            con.execute(
                "UPDATE download_jobs SET status = 'canceled', speed_text = '', eta_text = '', "
                "error_message = '사용자가 취소했습니다.', updated_at = ? "
                "WHERE owner_id = ? AND batch_id = ? "
                "AND status IN ('queued','paused','sleeping','downloading','ingesting')",
                (now, int(owner_id), batch_id),
            )
    procs: list[subprocess.Popen] = []
    with self._slot_cond:
        for jid in jids:
            self._canceled.add(jid)
            self._paused_jobs.discard(jid)
            self._sleeping_jobs.discard(jid)
            self._drop_waiting_locked(owner_id, jid)
            self._queued_by_user.get(owner_id, set()).discard(jid)
            p = self._procs.get(jid)
            if p is not None:
                procs.append(p)
        pend = self._pending_by_user.get(owner_id)
        if pend and jids:
            jid_set = set(jids)
            self._pending_by_user[owner_id] = [sp for sp in pend if sp[0] not in jid_set]
            if not self._pending_by_user[owner_id]:
                self._pending_by_user.pop(owner_id, None)
        if self._canary_job_id in set(jids):
            logger.warning("download canary removed by batch action job=%s; releasing canary", self._canary_job_id)
            self._canary_job_id = None
            self._canary_verified = False
        self._slot_cond.notify_all()
    for p in procs:
        self._terminate_proc(p)
    return {"ok": True, "batch_id": batch_id, "canceled": len(jids)}


def dw_retry_failed_batch(self, owner_id: int, batch_id: str) -> dict[str, Any]:
    with db_write_conn(self.settings.db_path) as con:
        brow = con.execute(
            "SELECT id FROM download_batches WHERE id = ? AND owner_id = ?",
            (batch_id, int(owner_id)),
        ).fetchone()
        if brow is None:
            raise HTTPException(status_code=404, detail="배치 다운로드를 찾을 수 없습니다.")
        rows = con.execute(
            "SELECT * FROM download_jobs WHERE owner_id = ? AND batch_id = ? "
            "AND status IN ('failed','canceled') ORDER BY created_at ASC",
            (int(owner_id), batch_id),
        ).fetchall()
        if rows:
            now = utc_now_iso()
            con.execute(
                "UPDATE download_jobs SET status = 'queued', progress_pct = 0, speed_text = '', eta_text = '', "
                "error_message = '', pause_reason = NULL, wake_at = NULL, updated_at = ? "
                "WHERE owner_id = ? AND batch_id = ? AND status IN ('failed','canceled')",
                (now, int(owner_id), batch_id),
            )
            con.execute(
                "UPDATE download_batches SET status = 'ready', updated_at = ? WHERE id = ? AND owner_id = ?",
                (now, batch_id, int(owner_id)),
            )
    retried = 0
    if rows:
        with self._slot_cond:
            pending = self._pending_by_user.setdefault(owner_id, [])
            existing_pending = {sp[0] for sp in pending}
            user_queued = self._queued_by_user.setdefault(owner_id, set())
            for r in rows:
                jid = str(r["id"])
                self._canceled.discard(jid)
                self._paused_jobs.discard(jid)
                user_queued.add(jid)
                if jid not in existing_pending:
                    try:
                        opts = normalize_options(str(r["preset"]), json.loads(r["options_json"] or "{}"))
                    except Exception:
                        opts = normalize_options(str(r["preset"]), {})
                    pending.append((jid, owner_id, str(r["url"]), str(r["preset"]), opts, r["collection_id"], detect_url_kind(str(r["url"]))))
                    retried += 1
            self._slot_cond.notify_all()
        self._ensure_dispatch_thread()
    ids = [str(r["id"]) for r in rows]
    return {"ok": True, "batch_id": batch_id, "retried": retried, "jobs": self.get_retry_jobs(owner_id, ids)}


def dw_prioritize_job(self, owner_id: int, job_id: str) -> dict[str, Any]:
    """Promote a queued/paused/sleeping job to the very front of owner_id's download queue ('먼저 받기')."""
    with db_write_conn(self.settings.db_path) as con:
        row = con.execute(
            "SELECT * FROM download_jobs WHERE id = ? AND owner_id = ?",
            (job_id, int(owner_id)),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="다운로드 작업을 찾을 수 없습니다.")
        st = str(row["status"])
        if st not in ("queued", "paused", "sleeping"):
            raise HTTPException(status_code=409, detail="대기 중인 작업만 먼저 받기로 올릴 수 있습니다.")
        max_p = int(
            con.execute(
                "SELECT COALESCE(MAX(queue_priority), 0) AS m FROM download_jobs "
                "WHERE owner_id = ? AND status IN ('queued','paused','sleeping')",
                (int(owner_id),),
            ).fetchone()["m"]
        )
        new_p = max_p + 1
        now = utc_now_iso()
        new_st = "queued"
        con.execute(
            "UPDATE download_jobs SET queue_priority = ?, status = ?, error_message = '', pause_reason = NULL, wake_at = NULL, updated_at = ? "
            "WHERE id = ? AND owner_id = ?",
            (new_p, new_st, now, job_id, int(owner_id)),
        )
        updated = con.execute("SELECT * FROM download_jobs WHERE id = ?", (job_id,)).fetchone()

    url = str(row["url"])
    preset = str(row["preset"])
    try:
        raw_opts = json.loads(row["options_json"] or "{}")
    except json.JSONDecodeError:
        raw_opts = {}
    try:
        opts = normalize_options(preset, raw_opts)
    except ValueError:
        opts = normalize_options(preset, {})
    url_info = detect_url_kind(url)
    col_id = row["collection_id"]

    # v1.7.3: '먼저 받기' moves the job first, but never probes YouTube before the global wait.

    # Move to index 0 (or insert at index 0 if sleeping/paused wasn't in _pending_by_user)
    with self._slot_cond:
        self._paused_jobs.discard(job_id)
        self._auto_paused_jobs.discard(job_id)
        self._sleeping_jobs.discard(job_id)
        self._paused_users.discard(owner_id)
        self._queued_by_user.setdefault(owner_id, set()).add(job_id)
        if url_info.get("is_youtube"):
            self._active_yt_jobs.add(job_id)
        pend = self._pending_by_user.setdefault(owner_id, [])
        idx = next((i for i, sp in enumerate(pend) if sp[0] == job_id), None)
        if idx is not None:
            if idx > 0:
                spec = pend.pop(idx)
                pend.insert(0, spec)
        elif not any(job_id in ids for ids in self._running_by_user.values()):
            # M1: do not queue a second copy of a job that is already running.
            pend.insert(0, (job_id, owner_id, url, preset, opts, col_id, url_info))
        self._slot_cond.notify_all()
    self._ensure_dispatch_thread()
    return _serialize_job(updated)


def dw_list_jobs_paginated(
    self,
    owner_id: int,
    *,
    limit: int = 50,
    offset: int = 0,
    status: str = "all",
    group_batches: bool = False,
) -> dict[str, Any]:
    lim = max(1, min(200, int(limit)))
    off = max(0, int(offset))
    st_filter = (status or "all").strip().lower()
    if st_filter not in ("all", "active", "history"):
        raise HTTPException(status_code=422, detail="status는 all, active, history 중 하나여야 합니다.")

    standalone_sql = " AND batch_id IS NULL" if group_batches else ""
    with db_conn(self.settings.db_path) as con:
        counts_row = con.execute(
            "SELECT "
            "  SUM(CASE WHEN status IN ('queued','paused','sleeping','downloading','ingesting') THEN 1 ELSE 0 END) AS active_count, "
            "  SUM(CASE WHEN status IN ('downloading','ingesting') THEN 1 ELSE 0 END) AS running_count, "
            "  SUM(CASE WHEN status IN ('queued','paused','sleeping') THEN 1 ELSE 0 END) AS queue_count, "
            "  SUM(CASE WHEN status = 'paused' THEN 1 ELSE 0 END) AS paused_count, "
            "  SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS completed_count, "
            "  SUM(CASE WHEN status IN ('failed','canceled') THEN 1 ELSE 0 END) AS failed_count, "
            "  SUM(CASE WHEN status IN ('done','failed','canceled') THEN 1 ELSE 0 END) AS total_history, "
            "  COUNT(*) AS total_count "
            "FROM download_jobs WHERE owner_id = ?",
            (owner_id,),
        ).fetchone()

        if st_filter == "active":
            where_sql = f"owner_id = ? AND status IN ('queued','paused','sleeping','downloading','ingesting'){standalone_sql}"
            order_sql = (
                "ORDER BY CASE status WHEN 'downloading' THEN 0 WHEN 'ingesting' THEN 1 "
                "WHEN 'queued' THEN 2 WHEN 'sleeping' THEN 3 ELSE 4 END, "
                "queue_priority DESC, created_at ASC, rowid ASC"  # rowid preserves insertion order within one second
            )
        elif st_filter == "history":
            where_sql = f"owner_id = ? AND status IN ('done','failed','canceled'){standalone_sql}"
            order_sql = "ORDER BY created_at DESC, id DESC"
        else:
            where_sql = f"owner_id = ?{standalone_sql}"
            order_sql = "ORDER BY created_at DESC, id DESC"

        total_for_view = int(
            con.execute(f"SELECT COUNT(*) AS c FROM download_jobs WHERE {where_sql}", (owner_id,)).fetchone()["c"]
        )
        rows = con.execute(
            f"SELECT * FROM download_jobs WHERE {where_sql} {order_sql} LIMIT ? OFFSET ?",
            (owner_id, lim, off),
        ).fetchall()
        batches = summarize_owner_batches(con, owner_id, limit=50)

    serialized = [_serialize_job(r) for r in rows]
    active_count = int(counts_row["active_count"] or 0)
    running_count = int(counts_row["running_count"] or 0)
    queue_count = int(counts_row["queue_count"] or 0)
    completed_count = int(counts_row["completed_count"] or 0)
    failed_count = int(counts_row["failed_count"] or 0)
    total_history = int(counts_row["total_history"] or 0)
    total_count = int(counts_row["total_count"] or 0)

    return {
        "jobs": serialized,
        "items": serialized,
        "batches": batches,
        "active_count": active_count,
        "running_count": running_count,
        "queue_count": queue_count,
        "paused_count": int(counts_row["paused_count"] or 0),
        "all_paused": self.is_all_paused(owner_id),
        "completed_count": completed_count,
        "failed_count": failed_count,
        "total_history": total_history,
        "total_count": total_count,
        "limit": lim,
        "offset": off,
        "has_more": (off + len(serialized)) < total_for_view,
    }


def dw_pause_job(self, owner_id: int, job_id: str) -> dict[str, Any]:
    """Atomically pause a single download job, kill its process group, and delete temp cookies."""
    now = utc_now_iso()
    with db_write_conn(self.settings.db_path) as con:
        row = con.execute(
            "SELECT * FROM download_jobs WHERE id = ? AND owner_id = ?",
            (job_id, owner_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="다운로드 작업을 찾을 수 없습니다.")
        status = str(row["status"])
        if status == "paused":
            return _serialize_job(row)
        if status not in ("queued", "downloading", "sleeping"):
            raise HTTPException(status_code=409, detail="현재 상태에서는 일시정지할 수 없습니다.")
        con.execute(
            "UPDATE download_jobs SET status = 'paused', speed_text = '', eta_text = '', "
            "error_message = '', pause_reason = 'manual', updated_at = ? WHERE id = ?",
            (now, job_id),
        )
        updated = con.execute("SELECT * FROM download_jobs WHERE id = ?", (job_id,)).fetchone()

    with self._slot_cond:
        self._auto_paused_jobs.discard(job_id)
        self._sleeping_jobs.discard(job_id)
        self._paused_jobs.add(job_id)
        if self._canary_job_id == job_id:
            logger.warning("download canary paused job=%s; releasing canary", job_id)
            self._canary_job_id = None
            self._canary_verified = False
        self._drop_waiting_locked(owner_id, job_id)
        if owner_id in self._queued_by_user:
            self._queued_by_user[owner_id].discard(job_id)
        proc = self._procs.get(job_id)
        self._slot_cond.notify_all()

    # P0 security: immediately delete decrypted temporary cookies.txt on pause.
    self._unlink_job_cookies(job_id)
    if proc is not None:
        self._terminate_proc(proc)
    return _serialize_job(updated)


def dw_resume_job(self, owner_id: int, job_id: str) -> dict[str, Any]:
    """Atomically resume a single paused/sleeping download job and re-dispatch it."""
    now = utc_now_iso()
    with db_write_conn(self.settings.db_path) as con:
        row = con.execute(
            "SELECT * FROM download_jobs WHERE id = ? AND owner_id = ?",
            (job_id, owner_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="다운로드 작업을 찾을 수 없습니다.")
        status = str(row["status"])
        if status not in ("paused", "sleeping"):
            raise HTTPException(status_code=409, detail="일시정지된 작업만 재개할 수 있습니다.")
        con.execute(
            "UPDATE download_jobs SET status = 'queued', error_message = '', pause_reason = NULL, wake_at = NULL, "
            "updated_at = ? WHERE id = ?",
            (now, job_id),
        )
        updated = con.execute("SELECT * FROM download_jobs WHERE id = ?", (job_id,)).fetchone()

    url = str(row["url"])
    preset = str(row["preset"])
    try:
        raw_opts = json.loads(row["options_json"] or "{}")
    except json.JSONDecodeError:
        raw_opts = {}
    try:
        opts = normalize_options(preset, raw_opts)
    except ValueError:
        opts = normalize_options(preset, {})
    url_info = detect_url_kind(url)
    col_id = row["collection_id"]

    with self._slot_cond:
        self._paused_jobs.discard(job_id)
        self._auto_paused_jobs.discard(job_id)
        self._sleeping_jobs.discard(job_id)
        self._paused_users.discard(owner_id)
        self._queued_by_user.setdefault(owner_id, set()).add(job_id)
        if url_info.get("is_youtube"):
            self._active_yt_jobs.add(job_id)
        self._slot_cond.notify_all()

    # v1.7.3: a manual resume never bypasses the global YouTube wait.
    self._schedule_job(job_id, owner_id, url, preset, opts, col_id, url_info)
    return _serialize_job(updated)


def dw_get_retry_jobs(self, owner_id: int, ids: list[str]) -> list[dict[str, Any]]:
    """Read tracked retry jobs, independent of list pagination and batch grouping."""
    out: list[dict[str, Any]] = []
    with db_conn(self.settings.db_path) as con:
        for start in range(0, len(ids), 200):
            chunk = ids[start:start + 200]
            marks = ",".join("?" for _ in chunk)
            rows = con.execute(
                f"SELECT * FROM download_jobs WHERE owner_id = ? AND id IN ({marks})",
                (int(owner_id), *chunk),
            ).fetchall()
            out.extend(_serialize_job(r) for r in rows)
            found = {str(r["id"]) for r in rows}
            for missing in chunk:
                if missing in found:
                    continue
                b = con.execute(
                    "SELECT * FROM download_batches WHERE owner_id = ? AND id = ?",
                    (int(owner_id), missing),
                ).fetchone()
                if b is None:
                    continue
                children = con.execute(
                    "SELECT status FROM download_jobs WHERE owner_id = ? AND batch_id = ?",
                    (int(owner_id), missing),
                ).fetchall()
                states = [str(c["status"]) for c in children]
                state = "downloading"
                if b["status"] == "failed":
                    state = "failed"
                elif b["status"] == "canceled":
                    state = "canceled"
                elif b["status"] != "expanding" and not any(
                    st in ("queued", "paused", "sleeping", "downloading", "ingesting") for st in states
                ):
                    state = "failed" if any(st != "done" for st in states) else "done"
                out.append({
                    "id": missing, "batch_id": missing, "is_batch": True,
                    "url": str(b["source_url"]), "title": str(b["title"] or ""),
                    "status": state, "progress_pct": (
                        100.0 * sum(st in ("done", "failed", "canceled") for st in states) / len(states)
                        if states else 0
                    ),
                    "error_message": str(b["error_message"] or ""),
                })
    return out


def dw_cancel(self, owner_id: int, job_id: str) -> dict[str, Any]:
    with db_write_conn(self.settings.db_path) as con:
        row = con.execute(
            "SELECT * FROM download_jobs WHERE id = ? AND owner_id = ?",
            (job_id, owner_id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="다운로드 작업을 찾을 수 없습니다.")
        status = str(row["status"])
        if status in ("done", "failed", "canceled"):
            return _serialize_job(row)
        now = utc_now_iso()
        con.execute(
            "UPDATE download_jobs SET status = 'canceled', error_message = '사용자가 취소했습니다.', "
            "speed_text = '', eta_text = '', updated_at = ? WHERE id = ?",
            (now, job_id),
        )
        updated = con.execute("SELECT * FROM download_jobs WHERE id = ?", (job_id,)).fetchone()

    with self._slot_cond:
        self._canceled.add(job_id)
        if self._canary_job_id == job_id:
            logger.warning("download canary canceled job=%s; releasing canary", job_id)
            self._canary_job_id = None
            self._canary_verified = False
        proc = self._procs.get(job_id)
        self._slot_cond.notify_all()
    if proc is not None:
        self._terminate_proc(proc)
    return _serialize_job(updated)


def summarize_owner_batches(con: Any, owner_id: int, *, limit: int = 50, batch_id: str | None = None) -> list[dict[str, Any]]:
    """Return batch group cards with live aggregated child counts (strictly owner_id-scoped)."""
    rows = con.execute(
        "SELECT b.id, b.title, b.source_url, b.status AS batch_status, b.error_message, "
        "       b.total_expected, b.created_at, b.updated_at, "
        "       COUNT(j.id) AS total, "
        "       SUM(CASE WHEN j.status = 'done' THEN 1 ELSE 0 END) AS done, "
        "       SUM(CASE WHEN j.status IN ('downloading','ingesting') THEN 1 ELSE 0 END) AS running, "
        "       SUM(CASE WHEN j.status IN ('queued','sleeping') THEN 1 ELSE 0 END) AS queued, "
        "       SUM(CASE WHEN j.status = 'paused' THEN 1 ELSE 0 END) AS paused, "
        "       SUM(CASE WHEN j.status = 'failed' THEN 1 ELSE 0 END) AS failed, "
        "       SUM(CASE WHEN j.status = 'canceled' THEN 1 ELSE 0 END) AS canceled "
        "FROM download_batches b "
        "LEFT JOIN download_jobs j ON j.batch_id = b.id AND j.owner_id = b.owner_id "
        "WHERE b.owner_id = ? " + ("AND b.id = ? " if batch_id is not None else "") +
        "GROUP BY b.id "
        "ORDER BY b.created_at DESC LIMIT ?",
        (int(owner_id), str(batch_id), max(1, min(100, int(limit)))) if batch_id is not None
        else (int(owner_id), max(1, min(100, int(limit)))),
    ).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        total = int(r["total"] or 0)
        done = int(r["done"] or 0)
        running = int(r["running"] or 0)
        queued = int(r["queued"] or 0)
        paused = int(r["paused"] or 0)
        failed = int(r["failed"] or 0)
        canceled = int(r["canceled"] or 0)
        bstatus = str(r["batch_status"] or "ready")
        if bstatus == "ready" and total > 0 and (running + queued + paused) == 0:
            bstatus = "done" if (failed == 0 and canceled < total) else ("canceled" if canceled == total else "done")
        active = running + queued + paused
        finished = done + failed + canceled
        pct = round((finished / total) * 100.0, 1) if total > 0 else 0.0
        out.append(
            {
                "id": str(r["id"]),
                "batch_id": str(r["id"]),
                "title": str(r["title"] or r["source_url"]),
                "source_url": str(r["source_url"]),
                "status": bstatus,
                "error_message": str(r["error_message"] or ""),
                "total_expected": int(r["total_expected"] or total),
                "total": total,
                "done": done,
                "running": running,
                "active": active,
                "queued": queued,
                "paused": paused,
                "failed": failed,
                "canceled": canceled,
                "progress_pct": pct,
                "created_at": str(r["created_at"]),
                "updated_at": str(r["updated_at"]),
            }
        )
    return out



def _insert_batch_children_atomic_step(con, rows_to_insert):
    if rows_to_insert:
        con.executemany(
            "INSERT INTO download_jobs "
            "(id, owner_id, url, preset, options_json, collection_id, status, "
            " progress_pct, speed_text, eta_text, title, format_label, media_ids_json, "
            " error_message, dedup_key, pause_reason, batch_id, queue_priority, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', '', ?, ?, '[]', '', ?, ?, ?, ?, ?, ?)",
            rows_to_insert,
        )

