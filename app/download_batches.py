"""Scalable 1,000+ grouped batch channel/user/playlist expansion & DB helpers (KeepPlay v1.5.1)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from .auth import utc_now_iso
from .download_errors import is_tool_process_failure, start_download_tool, tool_unavailable
from .downloader_engine import serialize_job as _serialize_job, make_dedup_key
from .duplicates import extract_url_video_id, get_owner_library_video_ids
from .downloader_options import format_label_for, is_youtube_url

BATCH_EXPAND_TIMEOUT_SEC = 120.0
BATCH_MAX_EXPAND_ITEMS = 5000


def _reconstruct_entry_url(entry: dict[str, Any], source_url: str) -> str:
    """Extract a safe http(s) per-video URL from a yt-dlp --flat-playlist entry."""
    for key in ("webpage_url", "url", "original_url"):
        val = str(entry.get(key) or "").strip()
        if val:
            parsed = urllib.parse.urlsplit(val)
            if parsed.scheme in ("http", "https") and parsed.netloc:
                return val[:2048]
    entry_id = str(entry.get("id") or "").strip()
    if not entry_id:
        return ""
    if is_youtube_url(source_url) and all(c.isalnum() or c in "-_" for c in entry_id):
        return f"https://www.youtube.com/watch?v={entry_id}"
    parsed_src = urllib.parse.urlsplit(source_url)
    host = (parsed_src.hostname or "").lower()
    if host in ("tiktok.com", "www.tiktok.com", "m.tiktok.com") and entry_id.isdigit():
        # Reconstruct https://www.tiktok.com/@user/video/<id>
        segs = [s for s in (parsed_src.path or "").split("/") if s]
        handle = segs[0] if segs and segs[0].startswith("@") else "@user"
        return f"https://www.tiktok.com/{handle}/video/{entry_id}"
    return ""


BATCH_MAX_STDOUT_BYTES = 32 * 1024 * 1024
BATCH_MAX_STDERR_BYTES = 1 * 1024 * 1024
# I3: at most 2 collection expansions run yt-dlp at the same time (process-wide).
BATCH_EXPAND_CONCURRENCY = 2
_EXPAND_SEMAPHORE = threading.BoundedSemaphore(BATCH_EXPAND_CONCURRENCY)
_YTDLP_GUARD_SCRIPT = Path(__file__).resolve().with_name("ytdlp_guard.py")


class _OutputTooLarge(RuntimeError):
    pass


def _kill_process_group(proc: "subprocess.Popen[bytes]") -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _communicate_capped(
    proc: "subprocess.Popen[bytes]",
    timeout_sec: float,
    *,
    max_stdout: int = BATCH_MAX_STDOUT_BYTES,
    max_stderr: int = BATCH_MAX_STDERR_BYTES,
) -> tuple[bytes, bytes]:
    """Read stdout/stderr with byte caps and a wall-clock timeout; kill the group on either breach."""
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    overflow = threading.Event()

    def pump(stream: Any, sink: list[bytes], cap: int) -> None:
        total = 0
        try:
            while True:
                chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    overflow.set()
                    _kill_process_group(proc)
                    break
                sink.append(chunk)
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    readers = [
        threading.Thread(target=pump, args=(proc.stdout, out_chunks, max_stdout), daemon=True),
        threading.Thread(target=pump, args=(proc.stderr, err_chunks, max_stderr), daemon=True),
    ]
    for t in readers:
        t.start()
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    timed_out = False
    try:
        proc.wait(timeout=max(0.1, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_group(proc)
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            pass
    for t in readers:
        t.join(timeout=3.0)
    if timed_out:
        raise subprocess.TimeoutExpired(proc.args, timeout_sec)
    if overflow.is_set():
        raise _OutputTooLarge("목록 응답이 너무 커서 중단했습니다.")
    return b"".join(out_chunks), b"".join(err_chunks)


def build_expand_command(
    settings: Any,
    source_url: str,
    *,
    cap: int,
    cookie_path: Path | None = None,
) -> list[str]:
    """Build the guarded argv: <ytdlp python> ytdlp_guard.py <yt-dlp flags> -- <url>.

    Routing through ytdlp_guard.py applies the socket SSRF guard and the
    http/https-only protocol guard to the expansion request and its redirects (M1).
    """
    from .downloader_engine import detect_js_runtime, resolve_ytdlp_python

    py_path, _isolated = resolve_ytdlp_python(settings)
    cmd = [
        str(py_path),
        str(_YTDLP_GUARD_SCRIPT),
        "--ignore-config",
        "--no-exec",
        "--no-warnings",
        "--socket-timeout",
        "30",
        "--flat-playlist",
        "--dump-single-json",
        "--yes-playlist",
        "--playlist-end",
        str(cap),
    ]
    js_rt = detect_js_runtime()
    if js_rt:
        cmd.extend(["--js-runtimes", js_rt])
    if cookie_path is not None and cookie_path.is_file():
        cmd.extend(["--cookies", str(cookie_path)])
    cmd.extend(["--", source_url])
    return cmd


def expand_collection_url(
    settings: Any,
    source_url: str,
    *,
    max_items: int | None = None,
    cookie_path: Path | None = None,
    timeout_sec: float = BATCH_EXPAND_TIMEOUT_SEC,
) -> tuple[str, list[dict[str, str]]]:
    """Run guarded yt-dlp --flat-playlist --dump-single-json and return (title, entries)."""
    cap = BATCH_MAX_EXPAND_ITEMS
    if max_items is not None and int(max_items) > 0:
        cap = min(cap, int(max_items))

    cmd = build_expand_command(settings, source_url, cap=cap, cookie_path=cookie_path)

    with _EXPAND_SEMAPHORE:
        proc = start_download_tool(
            subprocess.Popen,
            cmd,
            "batch",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            out, err = _communicate_capped(proc, timeout_sec)
        except subprocess.TimeoutExpired:
            raise RuntimeError("목록을 불러오는 데 시간이 너무 오래 걸려 중단되었습니다.")
        except _OutputTooLarge as exc:
            raise RuntimeError(str(exc)) from exc

    if is_tool_process_failure(proc.returncode, err.decode("utf-8", errors="replace")):
        raise tool_unavailable("batch", f"exit={proc.returncode}")
    if proc.returncode != 0 or not out:
        from .cookie_pick import looks_like_auth_error

        error = RuntimeError("채널/재생목록에서 영상 목록을 가져오지 못했습니다.")
        # Keep raw tool output out of the user-facing message, but remember
        # whether stored cookies should be tried.
        stderr = err.decode("utf-8", errors="replace")
        error.cookies_may_help = looks_like_auth_error(stderr)
        raise error

    try:
        data = json.loads(out.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise RuntimeError("목록 응답을 해석할 수 없습니다.") from exc

    if not isinstance(data, dict):
        raise RuntimeError("목록 응답 형식이 올바르지 않습니다.")

    batch_title = str(data.get("title") or data.get("uploader") or data.get("channel") or source_url).strip()[:240]
    raw_entries = data.get("entries")
    entries: list[dict[str, str]] = []
    if isinstance(raw_entries, list):
        for item in raw_entries:
            if not isinstance(item, dict):
                continue
            item_url = _reconstruct_entry_url(item, source_url)
            if not item_url:
                continue
            item_title = str(item.get("title") or item.get("id") or item_url).strip()[:240]
            item_vid = str(item.get("id") or "").strip()
            entries.append({"url": item_url, "title": item_title, "video_id": item_vid})
            if len(entries) >= cap:
                break
    else:
        single_url = _reconstruct_entry_url(data, source_url) or source_url
        entries.append({
            "url": single_url,
            "title": batch_title,
            "video_id": str(data.get("id") or "").strip(),
        })

    return batch_title, entries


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


def list_batch_jobs_paginated(
    con: Any,
    owner_id: int,
    batch_id: str,
    *,
    status: str = "all",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Return 50-per-page paginated child jobs for an owned batch with status filter."""
    brow = con.execute(
        "SELECT id FROM download_batches WHERE id = ? AND owner_id = ?",
        (batch_id, int(owner_id)),
    ).fetchone()
    if brow is None:
        raise HTTPException(status_code=404, detail="배치 다운로드를 찾을 수 없습니다.")

    lim = max(1, min(200, int(limit)))
    off = max(0, int(offset))
    st = (status or "all").strip().lower()
    if st == "active":
        st_sql = "AND status IN ('downloading','ingesting','queued','paused','sleeping')"
    elif st == "running":
        st_sql = "AND status IN ('downloading','ingesting')"
    elif st == "queued":
        st_sql = "AND status IN ('queued','paused','sleeping')"
    elif st in ("done", "failed", "canceled", "paused"):
        st_sql = f"AND status = '{st}'"
    elif st == "all":
        st_sql = ""
    else:
        raise HTTPException(status_code=422, detail="지원하지 않는 상태 필터입니다.")

    total = int(
        con.execute(
            f"SELECT COUNT(*) AS c FROM download_jobs WHERE owner_id = ? AND batch_id = ? {st_sql}",
            (int(owner_id), batch_id),
        ).fetchone()["c"]
    )
    rows = con.execute(
        f"SELECT * FROM download_jobs WHERE owner_id = ? AND batch_id = ? {st_sql} "
        "ORDER BY CASE status WHEN 'downloading' THEN 0 WHEN 'ingesting' THEN 1 WHEN 'queued' THEN 2 "
        "WHEN 'sleeping' THEN 3 WHEN 'paused' THEN 4 WHEN 'failed' THEN 5 WHEN 'done' THEN 6 ELSE 7 END, "
        "queue_priority DESC, created_at ASC, rowid ASC LIMIT ? OFFSET ?",
        (int(owner_id), batch_id, lim, off),
    ).fetchall()
    items = [_serialize_job(r) for r in rows]
    batches = [b for b in summarize_owner_batches(con, owner_id, limit=100) if b["id"] == batch_id]
    return {
        "batch": batches[0] if batches else {"id": batch_id},
        "items": items,
        "total": total,
        "limit": lim,
        "offset": off,
        "has_more": (off + len(items)) < total,
    }
