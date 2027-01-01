"""Expand an Instagram profile into batch child jobs, 12 at a time."""
from __future__ import annotations
from .instagram_dedupe import record_instagram_source  # noqa: F401
from .instagram_limits import GATE  # noqa: F401
from .instagram_listing import ERROR_MESSAGES, instagram_shortcode, parse_instagram_profile  # noqa: F401

from pathlib import Path
from typing import Any

from .auth import utc_now_iso
from .db import db_conn, db_write_conn
from .stores.download_store import insert_batch_children_atomic
from .downloader_engine import resolve_ytdlp_python
from .downloader_options import detect_url_kind
from .instagram_dedupe import known_instagram_codes
from .instagram_limits import GATE
from .instagram_listing import (
    CHUNK_SIZE,
    ERROR_MESSAGES,
    InstagramListingError,
    build_listing_command,
    canonical_post_url,
    cookies_have_sessionid,
    filter_instagram_cookies,
    iter_listing_process,
    listing_env,
    parse_instagram_profile,
    sections_for,
)


def _batch_status(worker: Any, batch_id: str, owner_id: int) -> str:
    with db_conn(worker.settings.db_path) as con:
        row = con.execute(
            "SELECT status FROM download_batches WHERE id = ? AND owner_id = ?",
            (batch_id, int(owner_id)),
        ).fetchone()
    if row is None:
        return "canceled"
    return str(row["status"])


def _fail_batch(worker: Any, batch_id: str, owner_id: int, message: str, *, keep_children: bool) -> None:
    status = "ready" if keep_children else "failed"
    with db_write_conn(worker.settings.db_path) as con:
        con.execute(
            "UPDATE download_batches SET status = ?, error_message = ?, updated_at = ? "
            "WHERE id = ? AND owner_id = ? AND status != 'canceled'",
            (status, message[:300], utc_now_iso(), batch_id, int(owner_id)),
        )


def _pause_instagram_jobs(worker: Any, reason: str) -> None:
    message = ERROR_MESSAGES.get(reason, ERROR_MESSAGES["unknown"])
    with db_write_conn(worker.settings.db_path) as con:
        rows = con.execute(
            "SELECT id FROM download_jobs "
            "WHERE status IN ('queued','sleeping','downloading') "
            "AND (url LIKE '%instagram.com/%') "
            "AND COALESCE(pause_reason, '') != 'manual'"
        ).fetchall()
        con.execute(
            "UPDATE download_jobs SET status = 'paused', pause_reason = 'instagram_cooldown', "
            "error_message = ?, updated_at = ? "
            "WHERE status IN ('queued','sleeping','downloading') "
            "AND (url LIKE '%instagram.com/%') "
            "AND COALESCE(pause_reason, '') != 'manual'",
            (message, utc_now_iso()),
        )
    with worker._lock:
        for row in rows:
            worker._paused_jobs.add(str(row["id"]))


def _insert_chunk(
    worker: Any,
    *,
    owner_id: int,
    batch_id: str,
    entries: list[dict[str, str]],
    preset: str,
    opts: dict[str, Any],
    collection_id: str | None,
) -> list[dict[str, Any]]:
    if not entries:
        return []
    with worker._lock:
        start_paused = owner_id in worker._paused_users
    if GATE.cooldown_remaining() > 0:
        start_paused = True
    with db_write_conn(worker.settings.db_path) as con:
        status = con.execute(
            "SELECT status FROM download_batches WHERE id = ? AND owner_id = ?",
            (batch_id, int(owner_id)),
        ).fetchone()
        if status is None or str(status["status"]) == "canceled":
            return []
        known = known_instagram_codes(con, owner_id) if not opts.get("force_redownload") else set()
        fresh = [e for e in entries if e.get("video_id") not in known]
        inserted = insert_batch_children_atomic(
            con,
            owner_id=owner_id,
            batch_id=batch_id,
            entries=fresh,
            preset=preset,
            opts=opts,
            collection_id=collection_id,
            start_paused=start_paused,
        )
        total = con.execute(
            "SELECT COUNT(*) AS c FROM download_jobs WHERE batch_id = ? AND owner_id = ?",
            (batch_id, int(owner_id)),
        ).fetchone()["c"]
        con.execute(
            "UPDATE download_batches SET status = 'ready', total_expected = ?, updated_at = ? "
            "WHERE id = ? AND owner_id = ? AND status NOT IN ('canceled')",
            (int(total), utc_now_iso(), batch_id, int(owner_id)),
        )
    child_opts = dict(opts)
    child_opts["allow_playlist"] = False
    with worker._lock:
        queued = worker._queued_by_user.setdefault(owner_id, set())
        for spec in inserted:
            queued.add(spec["id"])
            if start_paused:
                worker._paused_jobs.add(spec["id"])
    if inserted and not start_paused:
        with worker._slot_cond:
            pending = worker._pending_by_user.setdefault(owner_id, [])
            for spec in inserted:
                pending.append((
                    spec["id"],
                    owner_id,
                    spec["url"],
                    preset,
                    child_opts,
                    collection_id,
                    detect_url_kind(spec["url"]),
                ))
            worker._slot_cond.notify_all()
        worker._ensure_dispatch_thread()
    return inserted



def _sync_completed(worker: Any, owner_id: int, username: str, section: str) -> bool:
    with db_conn(worker.settings.db_path) as con:
        row = con.execute(
            "SELECT 1 FROM instagram_profile_syncs WHERE owner_id = ? AND username = ? AND section = ?",
            (int(owner_id), username, section),
        ).fetchone()
    return row is not None


def _mark_sync_completed(worker: Any, owner_id: int, username: str, section: str) -> None:
    with db_write_conn(worker.settings.db_path) as con:
        con.execute(
            "INSERT INTO instagram_profile_syncs (owner_id, username, section, completed_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(owner_id, username, section) DO UPDATE SET completed_at = excluded.completed_at",
            (int(owner_id), username, section, utc_now_iso()),
        )


def expand_instagram_batch(
    worker: Any,
    batch_id: str,
    owner_id: int,
    source_url: str,
    preset: str,
    opts: dict[str, Any],
    collection_id: str | None,
    cookie_path: Path | None,
) -> None:
    profile = parse_instagram_profile(source_url)
    if profile is None:
        raise InstagramListingError("unknown")

    GATE.load_persisted(worker.settings)
    if GATE.cooldown_remaining() > 0:
        reason = GATE.cooldown_reason() or "rate_limit"
        _fail_batch(worker, batch_id, owner_id, ERROR_MESSAGES.get(reason, ERROR_MESSAGES["rate_limit"]), keep_children=False)
        return

    if cookie_path is None:
        _fail_batch(worker, batch_id, owner_id, ERROR_MESSAGES["cookies_required"], keep_children=False)
        return

    raw = Path(cookie_path).read_bytes()
    filtered = filter_instagram_cookies(raw)
    if not cookies_have_sessionid(filtered):
        _fail_batch(worker, batch_id, owner_id, ERROR_MESSAGES["cookies_required"], keep_children=False)
        return
    cookie_path = Path(cookie_path)
    cookie_path.write_bytes(filtered)
    cookie_path.chmod(0o600)

    try:
        python_path, isolated = resolve_ytdlp_python(worker.settings)
    except OSError as exc:
        raise InstagramListingError("tool") from exc
    if not isolated:
        _fail_batch(worker, batch_id, owner_id, ERROR_MESSAGES["tool"], keep_children=False)
        return

    work_dir = cookie_path.parent
    seen: set[str] = set()
    inserted_total = 0
    listed = 0
    title = profile["username"]

    def cancelled() -> bool:
        return _batch_status(worker, batch_id, owner_id) == "canceled"

    try:
        for section in sections_for(profile):
            if cancelled():
                return
            if not GATE.acquire(cancelled):
                if GATE.cooldown_remaining() > 0:
                    raise InstagramListingError(GATE.cooldown_reason() or "rate_limit")
                return
            held = True
            buffer: list[dict[str, str]] = []
            allow_early_stop = _sync_completed(worker, owner_id, profile["username"], section)
            consecutive_known = 0
            stop_section = False
            section_finished = False
            with db_conn(worker.settings.db_path) as con:
                known_now = known_instagram_codes(con, owner_id)

            def flush() -> None:
                nonlocal inserted_total, buffer
                if not buffer:
                    return
                inserted = _insert_chunk(
                    worker,
                    owner_id=owner_id,
                    batch_id=batch_id,
                    entries=buffer,
                    preset=preset,
                    opts=opts,
                    collection_id=collection_id,
                )
                inserted_total += len(inserted)
                buffer = []

            def on_chunk() -> str:
                nonlocal held
                flush()
                if stop_section:
                    return "stop"
                if held:
                    GATE.release()
                    held = False
                if cancelled():
                    return "stop"
                if not GATE.acquire(cancelled):
                    return "stop"
                held = True
                return "continue"

            try:
                cmd = build_listing_command(python_path, section, profile["username"], cookie_path)
                for record in iter_listing_process(
                    cmd,
                    env=listing_env(work_dir),
                    cancelled=cancelled,
                    on_chunk=on_chunk,
                ):
                    if record.get("type") == "done":
                        section_finished = not bool(record.get("stopped"))
                        continue
                    if record.get("type") != "item":
                        continue
                    code = str(record.get("code") or "")
                    if not code or code in seen:
                        continue
                    if record.get("kind") == "photo":
                        continue
                    seen.add(code)
                    listed += 1
                    if allow_early_stop and not record.get("pinned"):
                        if code in known_now:
                            consecutive_known += 1
                            if consecutive_known >= CHUNK_SIZE:
                                stop_section = True
                        else:
                            consecutive_known = 0
                    buffer.append({
                        "url": canonical_post_url(code),
                        "title": code,
                        "video_id": code,
                    })
                    if len(buffer) >= CHUNK_SIZE:
                        flush()
                    if listed >= 5000:
                        break
                flush()
                if section_finished and not stop_section and not cancelled():
                    _mark_sync_completed(worker, owner_id, profile["username"], section)
            finally:
                if held:
                    GATE.release()
    except InstagramListingError as exc:
        if exc.category in ("rate_limit", "login", "challenge"):
            wait = GATE.note_block(exc.category)
            GATE.persist(worker.settings)
            if exc.category == "rate_limit":
                sleep_instagram_jobs_for_limit(worker, "", wait)
                worker._ensure_wake_thread()
            else:
                _pause_instagram_jobs(worker, exc.category)
        _fail_batch(
            worker,
            batch_id,
            owner_id,
            str(exc),
            keep_children=inserted_total > 0,
        )
        return

    if cancelled():
        return
    if inserted_total == 0 and listed == 0:
        _fail_batch(worker, batch_id, owner_id, "이 링크에서 다운로드할 영상을 찾지 못했습니다.", keep_children=False)
        return
    with db_write_conn(worker.settings.db_path) as con:
        note = ""
        if inserted_total == 0:
            note = "새로 받을 항목이 없습니다."
        con.execute(
            "UPDATE download_batches SET title = ?, status = 'ready', error_message = ?, updated_at = ? "
            "WHERE id = ? AND owner_id = ? AND status != 'canceled'",
            (title, note, utc_now_iso(), batch_id, int(owner_id)),
        )


def sleep_instagram_jobs_for_limit(worker: Any, failed_job_id: str, wait_sec: float) -> None:
    """Put Instagram jobs to sleep after a rate limit; they retry when the backoff ends."""
    from datetime import datetime, timedelta, timezone

    minutes = max(1, int((max(0.0, wait_sec) + 59) // 60))
    message = f"인스타그램이 잠시 요청을 제한했어요, 약 {minutes}분 뒤 다시 시도"
    wake_at = (datetime.now(timezone.utc) + timedelta(seconds=max(1.0, wait_sec))).isoformat(timespec="seconds")
    with db_write_conn(worker.settings.db_path) as con:
        rows = con.execute(
            "SELECT id FROM download_jobs "
            "WHERE (status IN ('queued','sleeping','downloading') OR id = ?) "
            "AND url LIKE '%instagram.com/%' "
            "AND COALESCE(pause_reason, '') != 'manual'",
            (failed_job_id,),
        ).fetchall()
        con.execute(
            "UPDATE download_jobs SET status = 'sleeping', pause_reason = 'instagram_backoff', "
            "wake_at = ?, speed_text = '', eta_text = '', error_message = ?, updated_at = ? "
            "WHERE (status IN ('queued','sleeping','downloading') OR id = ?) "
            "AND url LIKE '%instagram.com/%' "
            "AND COALESCE(pause_reason, '') != 'manual'",
            (wake_at, message, utc_now_iso(), failed_job_id),
        )
    with worker._lock:
        for row in rows:
            worker._sleeping_jobs.add(str(row["id"]))


# Public aliases for cross-module use
pause_instagram_jobs = _pause_instagram_jobs
