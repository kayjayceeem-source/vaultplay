"""Plug-and-replace yt-dlp download engine, SSRF guard, smart YouTube pacing, and verify-before-activate updater.

All yt-dlp interaction lives behind this module. yt-dlp always runs in an isolated
subprocess (preferring ytdlp-venv in this installation) with shell=False.
If yt-dlp is missing or broken, KeepPlay starts and runs normally; only downloads
report a clean unavailable error.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import HTTPException

from .auth import utc_now_iso
from .config import Settings, auto_worker_defaults
from .ram_staging import cleanup_stale_ram_roots, make_download_staging_dir
from .db import db_conn, db_write_conn
from .duplicates import extract_url_video_id, get_owner_library_video_ids
from .download_batches import (
    expand_collection_url,
    insert_batch_children_atomic,
    list_batch_jobs_paginated,
    summarize_owner_batches,
)
from .downloader_options import (
    VALID_PRESETS,
    detect_url_kind,
    format_label_for,
    materialize_user_cookies,
    normalize_options,
)
from .ingest import (
    encrypt_and_register_video,
    sanitize_ingest_error,
)
from .quotas import (
    SETTING_YTDLP_LAST_CHECKED,
    enforce_user_quota,
    get_remaining_quota_bytes,
    get_app_setting,
    get_ytdlp_auto_update_enabled,
)
from .upload_collections import (
    ensure_named_collection,
    find_owned_collection,
    link_media_to_collection,
)

from .youtube_rate_limit import (
    YoutubeLimitClock,
    YoutubePace,
    classify_youtube_limit,
    status_message as youtube_status_message,
)
from .download_errors import (
    DownloadToolUnavailable,
    classify_download_error,
    contains_tool_failure,
    is_tool_process_failure,
    start_download_tool,
    tool_unavailable,
)

logger = logging.getLogger("vaultplay.downloader")

from .downloader_engine import (  # noqa: F401 - public re-exports
    URLValidationError,
    YtdlpEngineManager,
    codec_filter_clause as _codec_filter_clause,
    collect_downloaded_files as _collect_downloaded_files,
    dir_size_bytes as _dir_size_bytes,
    find_duplicate_job as _find_duplicate_job,
    is_forbidden_ip as _is_forbidden_ip,
    is_rate_limit_error as _is_rate_limit_error,
    parse_retry_after as _parse_retry_after,
    sanitize_source_name as _sanitize_source_name,
    serialize_job as _serialize_job,
    sha256_file as _sha256_file,
    build_ytdlp_command,
    canonical_download_url,
    disk_space_low,
    download_quality_key,
    make_dedup_key,
    min_free_disk_bytes,
    smoke_check_ytdlp,
    validate_download_url,
)


# Each installation owns its downloader; copies elsewhere must never touch live.
DEFAULT_ISOLATED_YTDLP_PYTHON = Path(__file__).resolve().parents[1] / "ytdlp-venv" / "bin" / "python"
DOWNLOAD_COLLECTION_NAME = "다운로드"

SETTING_DL_MAX_GLOBAL = "download_max_concurrent_global"
SETTING_DL_MAX_PER_USER = "download_max_concurrent_per_user"
SETTING_INGEST_MAX = "ingest_max_concurrent"

_AUTO_WORKERS = auto_worker_defaults()
DEFAULT_DL_MAX_GLOBAL = _AUTO_WORKERS["download_workers"]


def _env_floats(name: str, default: tuple[float, ...]) -> tuple[float, ...]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        vals = tuple(float(x) for x in raw.split(",") if x.strip())
        return vals or default
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


# Sleeping (잠시 휴식) backoff after YouTube 429: 60s -> 180s -> 420s -> 900s, cap 15 min, ±15% jitter.
SLEEP_BACKOFF_SCHEDULE = _env_floats("KEEPPLAY_DL_SLEEP_BACKOFF", (60.0, 180.0, 420.0, 900.0))
SLEEP_BACKOFF_CAP_SEC = _env_float("KEEPPLAY_DL_SLEEP_CAP", 900.0)
SLEEP_JITTER_RATIO = 0.15
SLEEP_TIME_SCALE = _env_float("KEEPPLAY_DL_SLEEP_SCALE", 1.0)  # tests shrink this
WAKE_POLL_SEC = _env_float("KEEPPLAY_DL_WAKE_POLL", 2.0)
# Small randomized gap between consecutive bulk dispatches from the same user.
BULK_DISPATCH_JITTER_SEC = (_env_float("KEEPPLAY_DL_JITTER_MIN", 1.0), _env_float("KEEPPLAY_DL_JITTER_MAX", 3.0))
DEFAULT_DL_MAX_PER_USER = _AUTO_WORKERS["max_user_download_jobs"]

SETTING_YOUTUBE_COOKIES_MODE = "youtube_cookies_mode"


def youtube_cookies_mode(settings) -> str:
    """Single switch for YouTube cookies: 'fallback' (default) or 'always'.

    Environment KEEPPLAY_YOUTUBE_COOKIES wins, then the app setting of the same
    name. Kaycee decided (2026-12-31) to keep fallback: cookies only when blocked.
    """
    raw = os.environ.get("KEEPPLAY_YOUTUBE_COOKIES", "").strip().lower()
    if raw not in ("always", "fallback"):
        try:
            with db_conn(settings.db_path) as con:
                raw = str(get_app_setting(con, SETTING_YOUTUBE_COOKIES_MODE, "") or "").strip().lower()
        except Exception:
            raw = ""
    return "always" if raw == "always" else "fallback"
DEFAULT_INGEST_MAX = _AUTO_WORKERS["ingest_workers"]

_PROGRESS_RE = re.compile(
    r"\[download\]\s+(\d+(?:\.\d+)?)%"
    r"(?:.*?\sat\s+(\S+))?"
    r"(?:.*?\sETA\s+(\S+))?"
)
_DEST_RE = re.compile(r"\[(?:download|ExtractAudio|Merger)\]\s+Destination:\s+(.+)")

_FORBIDDEN_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})

_RATE_LIMIT_MARKERS = (
    "http error 429",
    "too many requests",
    "sign in to confirm",
    "rate-limited",
    "rate limit",
)









def resolve_ytdlp_python(settings: Settings) -> tuple[Path, bool]:
    """Return (python_executable, is_isolated_venv) for running yt-dlp."""
    # Compare the containing bin/ directories, not the resolved interpreters:
    # separate venvs built from the same base Python share one symlink target
    # (e.g. /usr/bin/python3.x), so resolving the executable itself would make a
    # dedicated yt-dlp venv look like the app's own interpreter (v1.0.0.1).
    # Writing to the resolved environment is separately guarded by
    # ytdlp_venv.ensure_update_allowed() before every update.
    app_bin_dir = Path(sys.executable).parent.resolve()

    def is_other_venv(candidate: Path) -> bool:
        try:
            return candidate.parent.resolve() != app_bin_dir
        except OSError:
            return True

    if settings.ytdlp_python is not None:
        candidate = settings.ytdlp_python
        return candidate, is_other_venv(candidate)
    candidate = DEFAULT_ISOLATED_YTDLP_PYTHON
    # Report a broken dedicated venv as such; only fall back when there is none.
    for path in (candidate, candidate.parent.parent):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            # Execution will report the access failure as a download-tool error.
            pass
        return candidate, is_other_venv(candidate)
    return Path(sys.executable), False




_RETRY_AFTER_RE = re.compile(r"retry[- ]after\s*[:=]?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)






_YTDLP_GUARD_SCRIPT = Path(__file__).resolve().with_name("ytdlp_guard.py")




DEFAULT_MIN_FREE_DISK_BYTES = 5 * 1024 ** 3
DISK_LOW_MESSAGE = "디스크 여유 공간이 부족하여 다운로드를 중단했습니다"








# (preset, options, smart_pacing_sleep) combinations whose full argv smoke_check_ytdlp parses.
_SMOKE_PRESETS: tuple[tuple[str, dict[str, Any], bool], ...] = (
    ("1080p", {}, False),
    ("mp3", {"embed_metadata": True}, False),
    ("720p", {"allow_playlist": True, "embed_subs": True, "sponsorblock": "sponsor"}, True),
)








_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
_TRACKING_PARAMS = {"si", "feature", "pp", "ab_channel", "themeRefresh"}

















class DownloadWorker:
    """Concurrent yt-dlp download runner with dynamic concurrency, smart YouTube pacing & 429 backoff."""

    def __init__(
        self,
        settings: Settings,
        master_key: bytes | None,
        *,
        runner: Callable[..., None] | None = None,
        url_resolver: Callable[..., list[Any]] | None = None,
        batch_expander: Callable[..., tuple[str, list[dict[str, str]]]] | None = None,
        now_fn: Callable[[], float] | None = None,
        cooldown_schedule: tuple[float, ...] = (60.0, 180.0, 600.0),
    ) -> None:
        self.settings = settings
        self.master_key = master_key
        self.engine = YtdlpEngineManager(settings)
        self._custom_runner = runner
        self._url_resolver = url_resolver
        self._batch_expander = batch_expander
        self._now_fn = now_fn or time.monotonic
        self._cooldown_schedule = cooldown_schedule
        self._lock = threading.Lock()
        self._slot_cond = threading.Condition(self._lock)
        self._procs: dict[str, subprocess.Popen] = {}
        self._canceled: set[str] = set()
        self._paused_users: set[int] = set()
        # Jobs/users paused by YouTube 429 auto-backoff (safe to auto-resume). Manual pauses are never auto-resumed.
        self._auto_paused_jobs: set[str] = set()
        self._sleeping_jobs: set[str] = set()
        self._canary_job_id: str | None = None
        self._canary_verified = False
        self._wake_thread: threading.Thread | None = None
        self._last_dispatch_by_user: dict[int, float] = {}
        self._pending_by_user: dict[int, list[tuple[Any, ...]]] = {}
        self._dispatch_thread: threading.Thread | None = None
        self._auto_paused_users: set[int] = set()
        # Fair-share dispatch: waiting job ids per user (FIFO) and round-robin cursor.
        self._waiting_by_user: dict[int, list[str]] = {}
        self._rr_last_user: int | None = None
        self._paused_jobs: set[str] = set()
        self._cookie_paths: dict[str, Path] = {}
        self._queued_by_user: dict[int, set[str]] = {}
        self._enqueue_lock = threading.Lock()
        self._running_by_user: dict[int, set[str]] = {}
        self._running_global = 0
        self._active_yt_jobs: set[str] = set()
        self._yt_batch_sem = threading.Semaphore(1)
        self._yt_cooldown_until: float = 0.0
        self._yt_backoff_step: int = 0
        # v1.7.3: one clock for all YouTube jobs, and a sustained pace.
        self._yt_clock = YoutubeLimitClock(self._now_fn, SLEEP_TIME_SCALE)
        self._yt_pace = YoutubePace(
            time.monotonic,
            SLEEP_TIME_SCALE,
            settings=settings,
            bulk_gap=lambda: BULK_DISPATCH_JITTER_SEC,
        )
        self._yt_restart_probe_pending = False
        self._max_global, self._max_per_user = self._load_concurrency_settings()
        # Keep ThreadPoolExecutor wide enough (12) so runtime concurrency tuning applies immediately.
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=12,
            thread_name_prefix="kp-dl",
        )
        self._stop_event = threading.Event()
        self._auto_thread: threading.Thread | None = None
        self._on_media_ingested: Callable[[str, int], None] | None = None

    def _load_concurrency_settings(self) -> tuple[int, int]:
        try:
            with db_conn(self.settings.db_path) as con:
                g_raw = get_app_setting(con, SETTING_DL_MAX_GLOBAL, "")
                u_raw = get_app_setting(con, SETTING_DL_MAX_PER_USER, "")
            g = max(1, min(12, int(g_raw))) if g_raw else max(1, min(12, DEFAULT_DL_MAX_GLOBAL))
            u = max(1, min(6, int(u_raw))) if u_raw else max(1, min(6, DEFAULT_DL_MAX_PER_USER))
            return g, u
        except Exception:
            return DEFAULT_DL_MAX_GLOBAL, DEFAULT_DL_MAX_PER_USER

    def set_master_key(self, master_key: bytes) -> None:
        self.master_key = master_key

    def set_on_media_ingested(self, cb: Callable[[str, int], None] | None) -> None:
        self._on_media_ingested = cb

    def get_concurrency(self) -> tuple[int, int]:
        with self._lock:
            return self._max_global, self._max_per_user

    def update_concurrency(self, global_max: int, per_user_max: int) -> None:
        with self._slot_cond:
            self._max_global = max(1, min(8, int(global_max)))
            self._max_per_user = max(1, min(4, int(per_user_max)))
            self._slot_cond.notify_all()

    def get_youtube_cooldown_remaining(self) -> float:
        return self._yt_clock.remaining()

    def _record_youtube_rate_limit(self, kind: str = "http_429", retry_after: float | None = None) -> float:
        was_limited = self._yt_clock.is_limited()
        delay = self._yt_clock.note_limit(kind, retry_after)
        if not was_limited:
            # Halve the hourly budget once per blocking episode, not on every failed probe.
            self._yt_pace.note_limit()
        snap = self._yt_clock.snapshot()
        logger.info(
            "youtube limit kind=%s step=%s wait=%.1fs hourly_budget=%s",
            kind, snap["step"], delay, self._yt_pace.budget,
        )
        self._refresh_youtube_sleep_status()
        return delay

    def _clear_youtube_rate_limit(self) -> None:
        if self._yt_clock.note_success():
            self._yt_pace.note_recovered()

    def _youtube_wait_message(self) -> str:
        snap = self._yt_clock.snapshot()
        return youtube_status_message(snap["kind"], snap["remaining_sec"])

    def _youtube_probe_iso(self) -> str:
        rem = self._yt_clock.remaining()
        return datetime.fromtimestamp(time.time() + rem, timezone.utc).isoformat(timespec="seconds")

    def _refresh_youtube_sleep_status(self) -> None:
        """Show the global wait on every sleeping YouTube job (DB update pushes SSE)."""
        if not self._yt_clock.is_limited():
            return
        with db_write_conn(self.settings.db_path) as con:
            con.execute(
                "UPDATE download_jobs SET wake_at = ?, error_message = ?, updated_at = ? "
                "WHERE status = 'sleeping' AND pause_reason = 'auto_rate_limit'",
                (self._youtube_probe_iso(), self._youtube_wait_message(), utc_now_iso()),
            )

    def set_runner(self, runner: Callable[..., None] | None) -> None:
        self._custom_runner = runner

    def set_url_resolver(self, resolver: Callable[..., list[Any]] | None) -> None:
        self._url_resolver = resolver

    def start(self) -> None:
        cleanup_stale_ram_roots()
        self._stop_event.clear()
        try:
            self.recover_pending_jobs()
        except Exception:
            logger.exception("Download queue recovery after restart failed")
        self._ensure_watchdog_thread()
        if (
            self.settings.enable_worker
            and self.settings.ytdlp_auto_update_interval_sec > 0
            and (self._auto_thread is None or not self._auto_thread.is_alive())
        ):
            self._auto_thread = threading.Thread(
                target=self._auto_update_loop,
                name="keepplay-ytdlp-autoupdate",
                daemon=True,
            )
            self._auto_thread.start()


    def scheduler_status(self) -> dict[str, Any]:
        """Read-only snapshot of in-memory download scheduler state (admin diagnostics)."""
        with self._slot_cond:
            pending = sum(len(v) for v in self._pending_by_user.values())
            status = {
                "running_global": self._running_global,
                "running_by_user": {str(k): len(v) for k, v in self._running_by_user.items()},
                "max_global": self._max_global,
                "pending": pending,
                "canary_job_id": self._canary_job_id,
                "paused_users": sorted(self._paused_users),
                "sleeping_jobs": len(self._sleeping_jobs),
                "dispatch_alive": bool(self._dispatch_thread and self._dispatch_thread.is_alive()),
            }
        status["cooldown_remaining_sec"] = round(self.get_youtube_cooldown_remaining(), 1)
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT status, COUNT(*) AS n FROM download_jobs "
                "WHERE status IN ('queued','paused','sleeping','downloading','ingesting') GROUP BY status"
            ).fetchall()
        status["db_counts"] = {str(r["status"]): int(r["n"]) for r in rows}
        return status

    def recover_pending_jobs(self) -> int:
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

    def _ensure_watchdog_thread(self) -> None:
        with self._lock:
            wd = getattr(self, "_watchdog_thread", None)
            if wd is not None and wd.is_alive():
                return
            self._watchdog_thread = threading.Thread(target=self._watchdog_loop, name="kp-dl-watchdog", daemon=True)
            self._watchdog_thread.start()

    def _wake_watchdog(self) -> None:
        ev = getattr(self, "_watchdog_wake", None)
        if ev is not None:
            ev.set()

    def _has_active_work(self) -> bool:
        with self._slot_cond:
            return bool(
                self._running_global > 0
                or any(self._queued_by_user.values())
                or self._sleeping_jobs
            )

    def _watchdog_loop(self) -> None:
        if not hasattr(self, "_watchdog_wake"):
            self._watchdog_wake = threading.Event()
        stalled_since: float | None = None
        while not self._stop_event.is_set():
            if not self._has_active_work():
                self._watchdog_wake.wait(timeout=600.0)
                self._watchdog_wake.clear()
                if self._stop_event.is_set() or not self._has_active_work():
                    stalled_since = None
                    continue
            if self._stop_event.wait(10.0):
                break
            try:
                stalled_since = self._watchdog_check(stalled_since)
            except Exception:
                logger.exception("Download watchdog check failed")

    def _watchdog_check(self, stalled_since: float | None, stall_sec: float = 60.0) -> float | None:
        """If queued jobs sit with nothing running, no cooldown and no pause, log and re-dispatch."""
        with self._slot_cond:
            running = self._running_global
            paused_users = set(self._paused_users)
        with db_conn(self.settings.db_path) as con:
            if paused_users:
                marks = ",".join("?" for _ in paused_users)
                queued = int(con.execute(
                    f"SELECT COUNT(*) FROM download_jobs WHERE status = 'queued' AND owner_id NOT IN ({marks})",
                    tuple(paused_users),
                ).fetchone()[0])
            else:
                queued = int(con.execute("SELECT COUNT(*) FROM download_jobs WHERE status = 'queued'").fetchone()[0])
        cooldown = self.get_youtube_cooldown_remaining()
        if queued <= 0 or running > 0 or cooldown > 0:
            return None
        now = time.monotonic()
        if stalled_since is None:
            return now
        if now - stalled_since < stall_sec:
            return stalled_since
        snap = self.scheduler_status()
        logger.warning("download watchdog: %s queued jobs but none running for %.0fs; state=%s", queued, now - stalled_since, snap)
        self._requeue_orphaned_queued()
        self._ensure_dispatch_thread()
        self._wake_watchdog()
        with self._slot_cond:
            self._slot_cond.notify_all()
        return None

    def _requeue_orphaned_queued(self) -> int:
        """Put DB 'queued' jobs that are missing from the in-memory pending lists back in line."""
        added = 0
        with self._slot_cond:
            # M1: read the DB and register under the same lock so a concurrent
            # enqueue/resume/prioritize cannot insert the same job_id twice.
            with db_conn(self.settings.db_path) as con:
                rows = con.execute(
                    "SELECT id, owner_id, url, preset, options_json, collection_id FROM download_jobs "
                    "WHERE status = 'queued' ORDER BY queue_priority DESC, created_at ASC"
                ).fetchall()
            for row in rows:
                job_id = str(row["id"])
                if self._job_already_tracked_locked(job_id):
                    continue
                owner_id = int(row["owner_id"])
                if owner_id in self._paused_users:
                    continue  # I1: paused users are not requeued until resumed
                preset = str(row["preset"])
                try:
                    opts = normalize_options(preset, json.loads(row["options_json"] or "{}"))
                except (ValueError, json.JSONDecodeError):
                    opts = normalize_options(preset, {})
                url = str(row["url"])
                self._pending_by_user.setdefault(owner_id, []).append(
                    (job_id, owner_id, url, preset, opts, row["collection_id"], detect_url_kind(url))
                )
                added += 1
            if added:
                self._slot_cond.notify_all()
        if added:
            self._ensure_dispatch_thread()
        return added

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._wake_watchdog()
        with self._slot_cond:
            procs = list(self._procs.values())
            self._slot_cond.notify_all()
        for proc in procs:
            self._terminate_proc(proc)
        if self._auto_thread is not None and self._auto_thread.is_alive():
            self._auto_thread.join(timeout=timeout)
        self._pool.shutdown(wait=False, cancel_futures=True)
        downloads = None
        try:
            from .ram_staging import ram_root
            downloads = ram_root() / "downloads"
            if downloads.exists() and not downloads.is_symlink():
                import shutil
                shutil.rmtree(downloads, ignore_errors=True)
        except Exception:
            pass

    def active_count(self) -> int:
        with self._lock:
            return sum(len(s) for s in self._queued_by_user.values())

    def _auto_update_loop(self) -> None:
        while not self._stop_event.wait(timeout=60.0):
            try:
                self.maybe_run_auto_update()
            except Exception:
                logger.exception("Unhandled error in yt-dlp auto-update check")

    def maybe_run_auto_update(
        self,
        *,
        pip_runner: Callable[[Path, list[str]], tuple[bool, str]] | None = None,
        smoke_checker: Callable[[Path], tuple[bool, str, str]] | None = None,
    ) -> dict[str, Any] | None:
        if self.active_count() > 0:
            return None
        with db_conn(self.settings.db_path) as con:
            if not get_ytdlp_auto_update_enabled(con):
                return None
            last_raw = get_app_setting(con, SETTING_YTDLP_LAST_CHECKED, "")
        if last_raw:
            try:
                last_dt = datetime.fromisoformat(last_raw)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
                if elapsed < self.settings.ytdlp_auto_update_interval_sec:
                    return None
            except ValueError:
                pass
        return self.engine.update(pip_runner=pip_runner, smoke_checker=smoke_checker)

    def enqueue(
        self,
        *,
        owner_id: int,
        url: str,
        preset: str = "best",
        options: dict[str, Any] | None = None,
        collection_id: str | None = None,
        host_cache: dict[tuple[str, int], str | None] | None = None,
    ) -> dict[str, Any]:
        if preset not in VALID_PRESETS:
            raise HTTPException(status_code=422, detail="지원하지 않는 다운로드 프리셋입니다.")
        try:
            clean_url = validate_download_url(url, resolver=self._url_resolver, host_cache=host_cache)
        except URLValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            opts = normalize_options(preset, options)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # Auto-enable playlist mode if URL is a channel/playlist and caller did not explicitly force single
        url_info = detect_url_kind(clean_url)
        if url_info["kind"] in ("channel", "playlist") and "allow_playlist" not in (options or {}):
            opts["allow_playlist"] = True

        with db_write_conn(self.settings.db_path) as con:
            enforce_user_quota(con, owner_id, incoming_bytes=0)
            if collection_id:
                owned = find_owned_collection(con, owner_id, collection_id)
                if owned is None:
                    raise HTTPException(status_code=404, detail="선택한 컬렉션을 찾을 수 없습니다.")

            # v1.5.1: Channel/user/playlist URLs with allow_playlist=True expand non-blocking into a grouped batch
            from .instagram_listing import parse_instagram_profile

            # A profile link is a collection even when the playlist checkbox is off.
            # The download page always sends allow_playlist=false unless that box is checked.
            instagram_profile = parse_instagram_profile(clean_url) is not None
            should_expand = (
                url_info["kind"] in ("channel", "playlist")
                and (bool(opts.get("allow_playlist")) or instagram_profile)
                and (
                    self._batch_expander is not None
                    or self._custom_runner is None
                    or instagram_profile
                )
            )
            if should_expand:
                return self._enqueue_batch_expansion(
                    con, owner_id, clean_url, preset, opts, collection_id, host_cache=host_cache
                )

            # Pre-download [video_id] dedup against owner's non-deleted library (e.g. MeTube imports)
            if preset == "best" and not (options or {}).get("force_redownload"):
                url_vid = extract_url_video_id(clean_url)
                if url_vid and url_vid in get_owner_library_video_ids(con, owner_id):
                    return {
                        "id": "",
                        "url": clean_url,
                        "preset": preset,
                        "status": "skipped",
                        "duplicate": True,
                        "already_in_library": True,
                        "message": "이미 보관함에 있음",
                    }

            # Pre-download duplicate detection: same canonical URL + same preset/quality.
            dedup_key = make_dedup_key(clean_url, preset, opts)
            with self._enqueue_lock:
                dup = _find_duplicate_job(con, owner_id, dedup_key)
                if dup is not None:
                    existing = _serialize_job(dup)
                    existing["duplicate"] = True
                    return existing
                return self._enqueue_new(
                    con, owner_id, clean_url, preset, opts, collection_id, url_info
                )

    def _enqueue_new(
        self,
        con: Any,
        owner_id: int,
        clean_url: str,
        preset: str,
        opts: dict[str, Any],
        collection_id: str | None,
        url_info: dict[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            user_queued = self._queued_by_user.setdefault(owner_id, set())
            job_id = uuid.uuid4().hex
            user_queued.add(job_id)
            if url_info["is_youtube"]:
                self._active_yt_jobs.add(job_id)

        now = utc_now_iso()
        fmt_label = format_label_for(preset, opts)
        # Strip derived extra_flags_list when persisting JSON
        persisted_opts = {k: v for k, v in opts.items() if k != "extra_flags_list"}
        with self._lock:
            start_paused = owner_id in self._paused_users
            if start_paused:
                self._paused_jobs.add(job_id)
        initial_status = "paused" if start_paused else "queued"
        try:
            con.execute(
                "INSERT INTO download_jobs "
                "(id, owner_id, url, preset, options_json, collection_id, status, "
                " progress_pct, speed_text, eta_text, title, format_label, media_ids_json, "
                " error_message, dedup_key, pause_reason, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', '', '', ?, '[]', '', ?, ?, ?, ?)",
                (
                    job_id,
                    owner_id,
                    clean_url,
                    preset,
                    json.dumps(persisted_opts),
                    collection_id,
                    initial_status,
                    fmt_label,
                    make_dedup_key(clean_url, preset, opts),
                    "manual" if start_paused else None,
                    now,
                    now,
                ),
            )
            row = con.execute("SELECT * FROM download_jobs WHERE id = ?", (job_id,)).fetchone()
        except Exception:
            with self._lock:
                self._queued_by_user.get(owner_id, set()).discard(job_id)
                self._active_yt_jobs.discard(job_id)
                self._paused_jobs.discard(job_id)
            raise

        if not start_paused:
            self._schedule_job( job_id, owner_id, clean_url, preset, opts, collection_id, url_info)
        return _serialize_job(row)

    def _enqueue_batch_expansion(
        self,
        con: Any,
        owner_id: int,
        clean_url: str,
        preset: str,
        opts: dict[str, Any],
        collection_id: str | None,
        *,
        host_cache: dict[tuple[str, int], str | None] | None = None,
    ) -> dict[str, Any]:
        """Create a download_batches row immediately (non-blocking) and expand child videos in background."""
        batch_id = uuid.uuid4().hex
        now = utc_now_iso()
        con.execute(
            "INSERT INTO download_batches "
            "(id, owner_id, title, source_url, status, error_message, total_expected, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'expanding', '', 0, ?, ?)",
            (batch_id, int(owner_id), clean_url, clean_url, now, now),
        )
        # Commit BEFORE starting the background thread so _expand_batch_worker sees the parent batch row
        # and does not race on SQLite write lock / FK check on fast multi-core hosts.
        con.commit()
        t = threading.Thread(
            target=self._expand_batch_worker,
            args=(batch_id, int(owner_id), clean_url, preset, dict(opts), collection_id, host_cache),
            name=f"kp-dl-expand-{batch_id[:8]}",
            daemon=True,
        )
        t.start()
        return {
            "id": batch_id,
            "batch_id": batch_id,
            "is_batch": True,
            "url": clean_url,
            "title": clean_url,
            "preset": preset,
            "status": "expanding",
            "progress_pct": 0.0,
            "created_at": now,
            "updated_at": now,
        }

    def _expand_batch_worker(
        self,
        batch_id: str,
        owner_id: int,
        source_url: str,
        preset: str,
        opts: dict[str, Any],
        collection_id: str | None,
        host_cache: dict[tuple[str, int], str | None] | None,
    ) -> None:
        cookie_path: Path | None = None
        cookie_dir: Path | None = None
        try:
            from .instagram_listing import parse_instagram_profile

            # Instagram profile listing needs the stored login cookies up front.
            # Other batch listings start without cookies and retry once if needed.
            instagram_profile = parse_instagram_profile(source_url)
            if instagram_profile is not None and self.master_key is not None:
                from .config import make_private_tempdir
                cookie_dir = Path(make_private_tempdir(self.settings, prefix="kp-bck-"))
                # Argument order is (settings, master_key, owner_id, tmpdir), same as
                # the single-download path. Swapping key and owner made batch listing
                # look up a cookie file that does not exist.
                cookie_path = materialize_user_cookies(
                    self.settings, self.master_key, owner_id, cookie_dir
                )
            if self._batch_expander is None and instagram_profile is not None:
                from .instagram_batch import expand_instagram_batch

                expand_instagram_batch(
                    self,
                    batch_id,
                    owner_id,
                    source_url,
                    preset,
                    opts,
                    collection_id,
                    cookie_path,
                )
                return
            if self._batch_expander is not None:
                batch_title, raw_entries = self._batch_expander(source_url, opts)
            else:
                try:
                    batch_title, raw_entries = expand_collection_url(
                        self.settings,
                        source_url,
                        max_items=opts.get("max_items"),
                        cookie_path=cookie_path,
                    )
                except Exception as first_exc:
                    from .cookie_pick import looks_like_auth_error, write_matching_cookies

                    if (
                        cookie_path is not None
                        or instagram_profile is not None
                        or self.master_key is None
                        or not (
                            getattr(first_exc, "cookies_may_help", False)
                            or looks_like_auth_error(str(first_exc))
                        )
                    ):
                        raise
                    from .config import make_private_tempdir

                    cookie_dir = Path(make_private_tempdir(self.settings, prefix="kp-bck-"))
                    cookie_path = materialize_user_cookies(
                        self.settings, self.master_key, owner_id, cookie_dir
                    )
                    if cookie_path is not None:
                        cookie_path = write_matching_cookies(
                            cookie_path, cookie_path.read_bytes(), source_url
                        )
                    if cookie_path is None:
                        raise
                    batch_title, raw_entries = expand_collection_url(
                        self.settings,
                        source_url,
                        max_items=opts.get("max_items"),
                        cookie_path=cookie_path,
                    )

            # Check if batch was canceled while expanding
            with db_conn(self.settings.db_path) as con:
                brow = con.execute(
                    "SELECT status FROM download_batches WHERE id = ? AND owner_id = ?",
                    (batch_id, owner_id),
                ).fetchone()
                if brow is None or str(brow["status"]) == "canceled":
                    return

            # Validate child URLs with shared host_cache (SSRF guard)
            hcache: dict[tuple[str, int], str | None] = dict(host_cache or {})
            valid_entries: list[dict[str, str]] = []
            for ent in raw_entries:
                u = str(ent.get("url") or "").strip()
                if not u:
                    continue
                try:
                    clean_u = validate_download_url(u, resolver=self._url_resolver, host_cache=hcache)
                except URLValidationError:
                    continue
                valid_entries.append({
                    "url": clean_u,
                    "title": str(ent.get("title") or clean_u),
                    # I2: keep yt-dlp's entry id so pre-download [video_id] dedup also
                    # works for URLs that do not embed the id.
                    "video_id": str(ent.get("video_id") or "").strip(),
                })

            if not valid_entries:
                with db_write_conn(self.settings.db_path) as con:
                    con.execute(
                        "UPDATE download_batches SET status = 'failed', error_message = ?, updated_at = ? "
                        "WHERE id = ? AND owner_id = ? AND status != 'canceled'",
                        ("이 링크에서 다운로드할 영상을 찾지 못했습니다.", utc_now_iso(), batch_id, owner_id),
                    )
                return

            with self._lock:
                start_paused = owner_id in self._paused_users

            # Insert ALL child download_jobs in ONE single SQLite transaction
            with db_write_conn(self.settings.db_path) as con:
                # L2: re-check inside the write transaction so a cancel that landed
                # during child URL validation can never be resurrected to 'ready'.
                brow = con.execute(
                    "SELECT status FROM download_batches WHERE id = ? AND owner_id = ?",
                    (batch_id, owner_id),
                ).fetchone()
                if brow is None or str(brow["status"]) == "canceled":
                    con.execute("ROLLBACK")
                    return
                inserted = insert_batch_children_atomic(
                    con,
                    owner_id=owner_id,
                    batch_id=batch_id,
                    entries=valid_entries,
                    preset=preset,
                    opts=opts,
                    collection_id=collection_id,
                    start_paused=start_paused,
                )
                con.execute(
                    "UPDATE download_batches SET title = ?, status = 'ready', total_expected = ?, updated_at = ? "
                    "WHERE id = ? AND owner_id = ? AND status != 'canceled'",
                    (batch_title or source_url, len(inserted), utc_now_iso(), batch_id, owner_id),
                )

            child_opts = dict(opts)
            child_opts["allow_playlist"] = False
            with self._lock:
                user_queued = self._queued_by_user.setdefault(owner_id, set())
                for spec in inserted:
                    jid = spec["id"]
                    user_queued.add(jid)
                    if start_paused:
                        self._paused_jobs.add(jid)

            if not start_paused and inserted:
                with self._slot_cond:
                    pending = self._pending_by_user.setdefault(owner_id, [])
                    for spec in inserted:
                        uinfo = detect_url_kind(spec["url"])
                        pending.append((spec["id"], owner_id, spec["url"], preset, child_opts, collection_id, uinfo))
                    self._slot_cond.notify_all()
                self._ensure_dispatch_thread()
        except Exception as exc:
            msg = str(exc) if isinstance(exc, RuntimeError) else "채널/목록을 불러오는 중 오류가 발생했습니다."
            try:
                with db_write_conn(self.settings.db_path) as con:
                    con.execute(
                        "UPDATE download_batches SET status = 'failed', error_message = ?, updated_at = ? "
                        "WHERE id = ? AND owner_id = ? AND status != 'canceled'",
                        (msg[:300], utc_now_iso(), batch_id, owner_id),
                    )
            except Exception:
                pass
        finally:
            if cookie_path is not None:
                try:
                    cookie_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if cookie_dir is not None:
                import shutil
                shutil.rmtree(cookie_dir, ignore_errors=True)

    def list_batches(self, owner_id: int, limit: int = 50) -> list[dict[str, Any]]:
        with db_conn(self.settings.db_path) as con:
            return summarize_owner_batches(con, owner_id, limit=limit)

    def list_batch_jobs(
        self,
        owner_id: int,
        batch_id: str,
        *,
        status: str = "all",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        with db_conn(self.settings.db_path) as con:
            return list_batch_jobs_paginated(con, owner_id, batch_id, status=status, limit=limit, offset=offset)

    def pause_batch(self, owner_id: int, batch_id: str) -> dict[str, Any]:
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

    def resume_batch(self, owner_id: int, batch_id: str) -> dict[str, Any]:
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

    def cancel_batch(self, owner_id: int, batch_id: str) -> dict[str, Any]:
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

    def retry_failed_batch(self, owner_id: int, batch_id: str) -> dict[str, Any]:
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

    def prioritize_job(self, owner_id: int, job_id: str) -> dict[str, Any]:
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

    def list_jobs(self, owner_id: int, limit: int = 100) -> list[dict[str, Any]]:
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT * FROM download_jobs WHERE owner_id = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (owner_id, limit),
            ).fetchall()
        return [_serialize_job(r) for r in rows]

    def list_jobs_paginated(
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

    def clear_by_status(self, owner_id: int, statuses: tuple[str, ...]) -> int:
        placeholders = ",".join("?" for _ in statuses)
        with db_write_conn(self.settings.db_path) as con:
            cur = con.execute(
                f"DELETE FROM download_jobs WHERE owner_id = ? AND status IN ({placeholders})",
                (owner_id, *statuses),
            )
            return int(cur.rowcount or 0)

    def is_all_paused(self, owner_id: int) -> bool:
        with self._lock:
            return owner_id in self._paused_users

    def _is_paused(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._paused_jobs

    def _unlink_job_cookies(self, job_id: str) -> None:
        with self._lock:
            cpath = self._cookie_paths.pop(job_id, None)
        if cpath is not None:
            try:
                cpath.unlink(missing_ok=True)
            except OSError:
                pass

    def _sleep_delay_for(self, attempts: int, retry_after: float | None = None) -> float:
        """Backoff for sleeping jobs: Retry-After if given, else jittered 60/180/420/900s (cap 15 min)."""
        if retry_after is not None and retry_after > 0:
            base = min(float(retry_after), SLEEP_BACKOFF_CAP_SEC)
        else:
            idx = min(max(0, attempts - 1), len(SLEEP_BACKOFF_SCHEDULE) - 1)
            base = min(SLEEP_BACKOFF_SCHEDULE[idx], SLEEP_BACKOFF_CAP_SEC)
        jitter = 1.0 + random.uniform(-SLEEP_JITTER_RATIO, SLEEP_JITTER_RATIO)
        return max(0.01, base * jitter * SLEEP_TIME_SCALE)

    def _sleep_for_rate_limit(
        self,
        owner_id: int,
        job_id: str,
        retry_after: float | None = None,
    ) -> None:
        """Put a job into 'sleeping' (잠시 휴식) after YouTube 429. Never touches manual 'paused'."""
        with db_write_conn(self.settings.db_path) as con:
            row = con.execute(
                "SELECT status, pause_reason, sleep_attempts FROM download_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None or str(row["status"]) in ("canceled", "done"):
                return
            if str(row["status"]) == "paused" or str(row["pause_reason"] or "") == "manual":
                return
            with self._lock:
                if owner_id in self._paused_users:
                    return
            attempts = int(row["sleep_attempts"] or 0) + 1
            # v1.7.3: every sleeping YouTube job shows the same global probe time.
            wake_at = self._youtube_probe_iso()
            con.execute(
                "UPDATE download_jobs SET status = 'sleeping', pause_reason = 'auto_rate_limit', "
                "sleep_attempts = ?, wake_at = ?, speed_text = '', eta_text = '', error_message = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    attempts,
                    wake_at,
                    self._youtube_wait_message(),
                    utc_now_iso(),
                    job_id,
                ),
            )
        with self._slot_cond:
            self._sleeping_jobs.add(job_id)
            if self._canary_job_id == job_id:
                self._canary_job_id = None
            self._slot_cond.notify_all()
        self._ensure_wake_thread()

    # Backwards-compatible name used by older call sites.
    def _auto_pause_for_rate_limit(self, owner_id: int, job_id: str, delay: float | None = None) -> None:
        logger.info("download sleep entered (rate limit) job=%s owner=%s delay=%s", job_id, owner_id, delay)
        self._sleep_for_rate_limit(owner_id, job_id, delay)

    def _ensure_wake_thread(self) -> None:
        with self._lock:
            if self._wake_thread is not None and self._wake_thread.is_alive():
                return
            self._wake_thread = threading.Thread(target=self._wake_loop, name="kp-dl-wake", daemon=True)
            self._wake_thread.start()

    def _wake_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.wake_due_canary()
            except Exception:
                logger.exception("Canary wake check failed")
            if self._stop_event.wait(WAKE_POLL_SEC):
                return
            with db_conn(self.settings.db_path) as con:
                left = con.execute("SELECT 1 FROM download_jobs WHERE status = 'sleeping' LIMIT 1").fetchone()
            with self._lock:
                canary = self._canary_job_id
            if left is None and canary is None:
                return

    def _wake_due_instagram(self) -> None:
        """Requeue Instagram jobs that slept for a rate limit once the backoff ended."""
        from .instagram_limits import GATE

        if GATE.cooldown_remaining() > 0:
            return
        with db_write_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT id, owner_id, url, preset, options_json, collection_id FROM download_jobs "
                "WHERE status = 'sleeping' AND pause_reason = 'instagram_backoff' ORDER BY created_at ASC"
            ).fetchall()
            if not rows:
                return
            con.execute(
                "UPDATE download_jobs SET status = 'queued', wake_at = NULL, pause_reason = NULL, "
                "error_message = '', updated_at = ? WHERE status = 'sleeping' AND pause_reason = 'instagram_backoff'",
                (utc_now_iso(),),
            )
        for r in rows:
            jid = str(r["id"])
            owner = int(r["owner_id"])
            with self._lock:
                if owner in self._paused_users:
                    continue
            try:
                opts = normalize_options(str(r["preset"]), json.loads(r["options_json"] or "{}"))
            except (ValueError, json.JSONDecodeError):
                opts = normalize_options(str(r["preset"]), {})
            with self._slot_cond:
                self._sleeping_jobs.discard(jid)
                self._queued_by_user.setdefault(owner, set()).add(jid)
            self._schedule_job(jid, owner, str(r["url"]), str(r["preset"]), opts, r["collection_id"], detect_url_kind(str(r["url"])))
        logger.info("instagram backoff ended; requeued jobs=%s", len(rows))

    def wake_due_canary(self) -> Optional[str]:
        """Wake exactly ONE sleeping YouTube job, and only when the global clock allows a probe.

        Per-job wake_at is display only. The global clock decides, so many sleeping
        jobs can never cause probes more often than one per global wait.
        """
        self._wake_due_instagram()
        clock = self._yt_clock
        with self._lock:
            if self._canary_job_id is not None:
                return None
        if clock.probe_running():
            return None
        if clock.is_limited():
            if clock.remaining() > 0:
                return None
        elif not self._yt_restart_probe_pending:
            return None
        with db_write_conn(self.settings.db_path) as con:
            row = con.execute(
                "SELECT id, owner_id, url, preset, options_json, collection_id FROM download_jobs "
                "WHERE status = 'sleeping' AND COALESCE(pause_reason, '') = 'auto_rate_limit' "
                "ORDER BY queue_priority DESC, created_at ASC LIMIT 1"
            ).fetchone()
            if row is None:
                self._yt_restart_probe_pending = False
                return None
            jid_candidate = str(row["id"])
            if clock.is_limited():
                if not clock.claim_probe(jid_candidate):
                    return None
            else:
                self._yt_restart_probe_pending = False
                with self._lock:
                    self._yt_clock.limited = True
                    self._yt_clock.probe_job = jid_candidate
                    self._yt_clock.probe_at = self._now_fn()
            jid = str(row["id"])
            owner = int(row["owner_id"])
            with self._lock:
                if owner in self._paused_users:
                    clock.release_probe(jid)
                    return None
                self._canary_job_id = jid
                self._canary_verified = False
                logger.info("download canary woken job=%s", jid)
            con.execute(
                "UPDATE download_jobs SET status = 'queued', wake_at = NULL, error_message = '', updated_at = ? "
                "WHERE id = ? AND status = 'sleeping'",
                (utc_now_iso(), jid),
            )
        preset = str(row["preset"])
        try:
            opts = normalize_options(preset, json.loads(row["options_json"] or "{}"))
        except (ValueError, json.JSONDecodeError):
            opts = normalize_options(preset, {})
        url = str(row["url"])
        with self._slot_cond:
            self._sleeping_jobs.discard(jid)
            self._queued_by_user.setdefault(owner, set()).add(jid)
        self._schedule_job( jid, owner, url, preset, opts, row["collection_id"], detect_url_kind(url))
        return jid

    def _canary_progress(self, job_id: str, pct: float) -> None:
        """Real progress from the canary proves YouTube is accepting requests again."""
        with self._lock:
            if self._canary_job_id != job_id or self._canary_verified or pct <= 1.0:
                return
            self._canary_verified = True
            logger.info("download canary progress verified job=%s pct=%.1f", job_id, pct)
        self._clear_youtube_rate_limit()
        self._wake_remaining_sleeping()

    def _canary_finished(self, job_id: str, success: bool) -> None:
        with self._lock:
            if self._canary_job_id != job_id:
                return
            verified = self._canary_verified or success
            logger.info("download canary finished job=%s success=%s verified=%s", job_id, success, verified)
            self._canary_job_id = None
            self._canary_verified = False
        if verified:
            self._clear_youtube_rate_limit()
            self._wake_remaining_sleeping(reset_backoff=True)

    def _wake_remaining_sleeping(self, reset_backoff: bool = False) -> None:
        with db_write_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT id, owner_id, url, preset, options_json, collection_id FROM download_jobs "
                "WHERE status = 'sleeping' AND COALESCE(pause_reason, '') = 'auto_rate_limit' "
                "ORDER BY created_at ASC"
            ).fetchall()
            ids = [str(r["id"]) for r in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                con.execute(
                    f"UPDATE download_jobs SET status = 'queued', wake_at = NULL, pause_reason = NULL, "
                    f"sleep_attempts = 0, error_message = '', updated_at = ? WHERE id IN ({placeholders}) AND status = 'sleeping'",
                    (utc_now_iso(), *ids),
                )
            if reset_backoff:
                con.execute("UPDATE download_jobs SET sleep_attempts = 0 WHERE sleep_attempts != 0 AND status != 'sleeping'")
        if reset_backoff:
            self._clear_youtube_rate_limit()
        for r in rows:
            jid = str(r["id"])
            owner = int(r["owner_id"])
            preset = str(r["preset"])
            try:
                opts = normalize_options(preset, json.loads(r["options_json"] or "{}"))
            except (ValueError, json.JSONDecodeError):
                opts = normalize_options(preset, {})
            url = str(r["url"])
            with self._slot_cond:
                self._sleeping_jobs.discard(jid)
                self._queued_by_user.setdefault(owner, set()).add(jid)
            self._schedule_job( jid, owner, url, preset, opts, r["collection_id"], detect_url_kind(url))

    def _auto_resume_rate_limited(self) -> None:
        """Legacy entry point: run one canary check (never wakes manual paused jobs)."""
        self.wake_due_canary()

    def _canary_check_end(self, owner_id: int, job_id: str) -> None:
        """After a canary run ends: success/progress wakes the rest; no progress re-sleeps the canary."""
        with self._lock:
            if self._canary_job_id != job_id:
                return
        with db_conn(self.settings.db_path) as con:
            row = con.execute("SELECT status FROM download_jobs WHERE id = ?", (job_id,)).fetchone()
        status = str(row["status"]) if row else ""
        if status == "sleeping":
            return  # already re-slept by 429 handler (backoff increased)
        if status == "done":
            self._canary_finished(job_id, True)
            return
        with self._lock:
            verified = self._canary_verified
        if verified:
            self._canary_finished(job_id, True)
            return
        if status in ("failed",):
            # v1.7.3: a probe that failed for a non-limit reason (e.g. format) stays
            # failed; release the probe so the next waiting job can be tried.
            with self._lock:
                self._canary_job_id = None
            self._yt_clock.release_probe(job_id)
            self._ensure_wake_thread()
            return
        # canceled or otherwise ended: release canary role so another can be tried
        with self._lock:
            self._canary_job_id = None
            self._canary_verified = False
        self._yt_clock.release_probe(job_id)

    def pause_all(self, owner_id: int) -> dict[str, Any]:
        """Pause all queued/downloading jobs for owner_id and block new dispatches."""
        now = utc_now_iso()
        with db_write_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT id FROM download_jobs WHERE owner_id = ? "
                "AND status IN ('queued','downloading','paused','sleeping')",
                (owner_id,),
            ).fetchall()
            job_ids = [str(r["id"]) for r in rows]
            if job_ids:
                placeholders = ",".join("?" for _ in job_ids)
                con.execute(
                    f"UPDATE download_jobs SET status = 'paused', speed_text = '', eta_text = '', "
                    f"error_message = '', pause_reason = 'manual', updated_at = ? WHERE id IN ({placeholders})",
                    (now, *job_ids),
                )

        procs_to_stop: list[subprocess.Popen] = []
        with self._slot_cond:
            self._paused_users.add(owner_id)
            self._auto_paused_users.discard(owner_id)
            if self._canary_job_id in set(job_ids):
                logger.warning("download canary paused by pause_all job=%s; releasing canary", self._canary_job_id)
                self._canary_job_id = None
                self._canary_verified = False
            for jid in job_ids:
                self._auto_paused_jobs.discard(jid)
                self._paused_jobs.add(jid)
                proc = self._procs.get(jid)
                if proc is not None:
                    procs_to_stop.append(proc)
            self._slot_cond.notify_all()

        for jid in job_ids:
            self._unlink_job_cookies(jid)
        for proc in procs_to_stop:
            self._terminate_proc(proc)
        return {"ok": True, "all_paused": True, "paused_count": len(job_ids)}

    def resume_all(self, owner_id: int) -> dict[str, Any]:
        """Resume all paused jobs for owner_id and re-dispatch to worker pool."""
        now = utc_now_iso()
        to_submit: list[tuple[str, str, str, dict[str, Any], str | None, dict[str, Any]]] = []
        with db_write_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT id, url, preset, options_json, collection_id "
                "FROM download_jobs WHERE owner_id = ? AND status IN ('paused', 'sleeping') "
                "ORDER BY created_at ASC, rowid ASC",
                (owner_id,),
            ).fetchall()
            job_ids = [str(r["id"]) for r in rows]
            if job_ids:
                placeholders = ",".join("?" for _ in job_ids)
                con.execute(
                    f"UPDATE download_jobs SET status = 'queued', error_message = '', pause_reason = NULL, updated_at = ? "
                    f"WHERE id IN ({placeholders})",
                    (now, *job_ids),
                )
            for r in rows:
                jid = str(r["id"])
                url = str(r["url"])
                preset = str(r["preset"])
                try:
                    raw_opts = json.loads(r["options_json"] or "{}")
                except json.JSONDecodeError:
                    raw_opts = {}
                try:
                    opts = normalize_options(preset, raw_opts)
                except ValueError:
                    opts = normalize_options(preset, {})
                url_info = detect_url_kind(url)
                to_submit.append((jid, url, preset, opts, r["collection_id"], url_info))

        with self._slot_cond:
            self._paused_users.discard(owner_id)
            self._auto_paused_users.discard(owner_id)
            user_queued = self._queued_by_user.setdefault(owner_id, set())
            for jid, _url, _preset, _opts, _col, url_info in to_submit:
                self._paused_jobs.discard(jid)
                self._auto_paused_jobs.discard(jid)
                user_queued.add(jid)
                if url_info.get("is_youtube"):
                    self._active_yt_jobs.add(jid)
            self._slot_cond.notify_all()

        for jid, url, preset, opts, col_id, url_info in to_submit:
            self._schedule_job( jid, owner_id, url, preset, opts, col_id, url_info)
        return {"ok": True, "all_paused": False, "resumed_count": len(to_submit)}

    def pause_job(self, owner_id: int, job_id: str) -> dict[str, Any]:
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

    def resume_job(self, owner_id: int, job_id: str) -> dict[str, Any]:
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


    def cancel_active(self, owner_id: int) -> int:
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT id FROM download_jobs WHERE owner_id = ? "
                "AND status IN ('queued','paused','sleeping','downloading','ingesting')",
                (owner_id,),
            ).fetchall()
        canceled = 0
        for row in rows:
            try:
                self.cancel(owner_id, str(row["id"]))
                canceled += 1
            except HTTPException:
                pass
        return canceled

    def get_retry_jobs(self, owner_id: int, ids: list[str]) -> list[dict[str, Any]]:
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

    def retry_failed(self, owner_id: int, errors: list[str] | None = None) -> list[dict[str, Any]]:
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT id FROM download_jobs WHERE owner_id = ? AND status = 'failed' "
                "ORDER BY created_at DESC LIMIT 20",
                (owner_id,),
            ).fetchall()
        created: list[dict[str, Any]] = []
        for row in rows:
            try:
                created.append(self.retry(owner_id, str(row["id"])))
            except HTTPException as exc:
                if errors is not None:
                    errors.append(str(exc.detail))
                break
        return created

    def cancel(self, owner_id: int, job_id: str) -> dict[str, Any]:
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

    def retry(self, owner_id: int, job_id: str) -> dict[str, Any]:
        with db_conn(self.settings.db_path) as con:
            row = con.execute(
                "SELECT * FROM download_jobs WHERE id = ? AND owner_id = ?",
                (job_id, owner_id),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="다운로드 작업을 찾을 수 없습니다.")
            if str(row["status"]) in ("queued", "downloading", "ingesting"):
                raise HTTPException(status_code=409, detail="이미 진행 중인 다운로드입니다.")
            url = str(row["url"])
            preset = str(row["preset"])
            try:
                opts = json.loads(row["options_json"] or "{}")
            except json.JSONDecodeError:
                opts = {}
            collection_id = row["collection_id"]
        result = dict(self.enqueue(
            owner_id=owner_id,
            url=url,
            preset=preset,
            options=opts,
            collection_id=collection_id,
        ))
        result["retry_of"] = str(job_id)
        # Preserve the human-readable title until the new attempt reports its own.
        if row["title"] and result.get("id") and not result.get("is_batch") and not result.get("title"):
            with db_write_conn(self.settings.db_path) as con:
                con.execute(
                    "UPDATE download_jobs SET title = ? WHERE id = ? AND owner_id = ? AND title = ''",
                    (str(row["title"]), str(result["id"]), owner_id),
                )
            result["title"] = str(row["title"])
        return result

    def delete(self, owner_id: int, job_id: str) -> None:
        with db_write_conn(self.settings.db_path) as con:
            row = con.execute(
                "SELECT status FROM download_jobs WHERE id = ? AND owner_id = ?",
                (job_id, owner_id),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="다운로드 작업을 찾을 수 없습니다.")
            if str(row["status"]) in ("queued", "downloading", "ingesting"):
                raise HTTPException(status_code=409, detail="진행 중인 작업은 먼저 취소해 주세요.")
            con.execute("DELETE FROM download_jobs WHERE id = ? AND owner_id = ?", (job_id, owner_id))

    def _terminate_proc(self, proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                return
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return
            time.sleep(0.1)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass

    def _update_job(self, job_id: str, **fields: Any) -> None:
        fields["updated_at"] = utc_now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [job_id]
        with db_write_conn(self.settings.db_path) as con:
            con.execute(f"UPDATE download_jobs SET {cols} WHERE id = ?", vals)

    def _is_canceled(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._canceled

    def _fair_share_locked(self) -> int:
        """Slots one user may hold: global_max // users with running or waiting jobs (min 1)."""
        active = {u for u, jobs in self._running_by_user.items() if jobs}
        active |= {u for u, jobs in self._waiting_by_user.items() if jobs}
        return max(1, self._max_global // max(1, len(active)))

    def _next_rr_user_locked(self) -> int | None:
        """Round-robin among users whose oldest waiting job can start under fair share."""
        fair = self._fair_share_locked()
        candidates = sorted(
            u for u, jobs in self._waiting_by_user.items()
            if jobs
            and u not in self._paused_users
            and len(self._running_by_user.get(u, ())) < fair
        )
        if not candidates:
            return None
        if self._rr_last_user is None:
            return candidates[0]
        for u in candidates:
            if u > self._rr_last_user:
                return u
        return candidates[0]

    def _drop_waiting_locked(self, owner_id: int, job_id: str) -> None:
        jobs = self._waiting_by_user.get(owner_id)
        if jobs and job_id in jobs:
            jobs.remove(job_id)
            if not jobs:
                self._waiting_by_user.pop(owner_id, None)

    def _schedule_job(
        self,
        job_id: str,
        owner_id: int,
        url: str,
        preset: str,
        opts: dict[str, Any],
        collection_id: str | None,
        url_info: dict[str, Any],
    ) -> None:
        """Queue a job for fair-share dispatch (no thread is held while it waits)."""
        with self._slot_cond:
            if self._job_already_tracked_locked(job_id):
                return
            self._pending_by_user.setdefault(owner_id, []).append(
                (job_id, owner_id, url, preset, opts, collection_id, url_info)
            )
            self._slot_cond.notify_all()
        self._ensure_dispatch_thread()

    def _job_already_tracked_locked(self, job_id: str) -> bool:
        """True when job_id is already pending or running. Caller holds _slot_cond."""
        if any(job_id in ids for ids in self._running_by_user.values()):
            return True
        return any(spec[0] == job_id for jobs in self._pending_by_user.values() for spec in jobs)

    def _ensure_dispatch_thread(self) -> None:
        with self._lock:
            if self._dispatch_thread is not None and self._dispatch_thread.is_alive():
                return
            self._dispatch_thread = threading.Thread(target=self._dispatch_loop, name="kp-dl-dispatch", daemon=True)
            self._dispatch_thread.start()

    def _dispatch_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._dispatch_once()
            except Exception:
                # A transient error (e.g. thread start failure) must never silently kill the dispatcher.
                logger.exception("Download dispatcher iteration failed")
                self._stop_event.wait(0.5)

    def _dispatch_once(self) -> None:
        spec = None
        with self._slot_cond:
            # Drop canceled/paused heads so they never block a user's queue.
            for owner, jobs in list(self._pending_by_user.items()):
                while jobs and (
                    jobs[0][0] in self._canceled
                    or jobs[0][0] in self._paused_jobs
                    or owner in self._paused_users
                ):
                    dropped = jobs.pop(0)
                    # A promoted canary dropped here never reaches _run_job/_canary_check_end.
                    # Release it so sleeping jobs can be probed again.
                    if self._canary_job_id == dropped[0]:
                        logger.warning("download canary dropped from queue job=%s owner=%s; releasing canary", dropped[0], owner)
                        self._canary_job_id = None
                        self._canary_verified = False
                if not jobs:
                    self._pending_by_user.pop(owner, None)
            if self._running_global < self._max_global:
                fair = self._fair_share_pending_locked()
                candidates = sorted(
                    u for u, jobs in self._pending_by_user.items()
                    if jobs and len(self._running_by_user.get(u, ())) < fair
                )
                pick = None
                if candidates:
                    pick = candidates[0]
                    if self._rr_last_user is not None:
                        pick = next((u for u in candidates if u > self._rr_last_user), candidates[0])
                if pick is not None:
                    spec = self._pending_by_user[pick].pop(0)
                    if not self._pending_by_user[pick]:
                        self._pending_by_user.pop(pick, None)
                    self._rr_last_user = pick
                    # M1: never reserve a second slot for a job that is already running.
                    if spec[0] in self._running_by_user.get(pick, ()):
                        logger.warning("download dispatch skipped duplicate running job=%s", spec[0])
                        spec = None
                        self._slot_cond.notify_all()
                    else:
                        self._running_global += 1
                        self._running_by_user.setdefault(pick, set()).add(spec[0])
            if spec is None:
                self._slot_cond.wait(timeout=0.5)
                return
        try:
            self._pool.submit(self._run_job, *spec, True)
        except Exception:
            # Give the reserved slot back so a failed submit cannot leak concurrency.
            self._release_run_slot(spec[1], spec[0])
            raise

    def _fair_share_pending_locked(self) -> int:
        active = {u for u, jobs in self._running_by_user.items() if jobs}
        active |= {u for u, jobs in self._pending_by_user.items() if jobs}
        return max(1, self._max_global // max(1, len(active)))

    def _acquire_run_slot(
self, owner_id: int, job_id: str) -> bool:
        """Wait for a slot using per-user FIFO + round-robin across users (fair share)."""
        with self._slot_cond:
            self._waiting_by_user.setdefault(owner_id, []).append(job_id)
            try:
                while (
                    not self._stop_event.is_set()
                    and job_id not in self._canceled
                    and job_id not in self._paused_jobs
                    and owner_id not in self._paused_users
                ):
                    queue = self._waiting_by_user.get(owner_id, [])
                    if (
                        self._running_global < self._max_global
                        and queue
                        and queue[0] == job_id
                        and self._next_rr_user_locked() == owner_id
                    ):
                        self._drop_waiting_locked(owner_id, job_id)
                        self._rr_last_user = owner_id
                        self._running_global += 1
                        self._running_by_user.setdefault(owner_id, set()).add(job_id)
                        self._slot_cond.notify_all()
                        return True
                    self._slot_cond.wait(timeout=0.5)
                return False
            finally:
                self._drop_waiting_locked(owner_id, job_id)

    def _release_run_slot(self, owner_id: int, job_id: str) -> None:
        with self._slot_cond:
            if job_id in self._running_by_user.get(owner_id, ()):
                self._running_by_user[owner_id].discard(job_id)
                self._running_global = max(0, self._running_global - 1)
            self._slot_cond.notify_all()

    def _should_use_youtube_batch_pacing(
        self,
        url_info: dict[str, Any],
        options: dict[str, Any],
    ) -> bool:
        if not options.get("smart_pacing", True):
            return False
        if not url_info.get("is_youtube"):
            return False
        if options.get("allow_playlist") or url_info.get("kind") in ("playlist", "channel"):
            return True
        with self._lock:
            return len(self._active_yt_jobs) >= 4

    def _run_subprocess_download(
        self,
        job_id: str,
        url: str,
        preset: str,
        options: dict[str, Any],
        out_dir: Path,
        *,
        cookies_path: Path | None = None,
        smart_pacing_sleep: bool = False,
        max_filesize_bytes: int | None = None,
    ) -> None:
        try:
            py_path, _ = resolve_ytdlp_python(self.settings)
        except OSError as exc:
            raise tool_unavailable("download", type(exc).__name__) from exc
        cmd = build_ytdlp_command(
            py_path,
            url,
            out_dir,
            preset,
            options,
            cookies_path=cookies_path,
            smart_pacing_sleep=smart_pacing_sleep,
            max_filesize_bytes=max_filesize_bytes,
        )
        proc = start_download_tool(
            subprocess.Popen,
            cmd,
            "download",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
            shell=False,
        )
        with self._lock:
            self._procs[job_id] = proc

        timed_out = threading.Event()
        quota_exceeded = threading.Event()
        disk_low = threading.Event()
        watch_done = threading.Event()

        def _on_timeout() -> None:
            timed_out.set()
            self._terminate_proc(proc)

        watchdog = threading.Timer(float(self.settings.download_timeout_sec), _on_timeout)
        watchdog.daemon = True
        watchdog.start()

        # Free-space reserve guard: runs for every account, including unlimited-quota ones,
        # and independently of yt-dlp output so a silent download is still stopped in time.
        def _watch_disk() -> None:
            while not watch_done.wait(1.0):
                if disk_space_low(self.settings.vault_dir):
                    disk_low.set()
                    self._terminate_proc(proc)
                    return

        disk_watcher = threading.Thread(target=_watch_disk, name="kp-dl-diskguard", daemon=True)
        disk_watcher.start()

        started = time.monotonic()
        last_push = 0.0
        last_size_check = 0.0
        last_err_line = ""
        tool_failed = False
        detected_title = ""
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if self._is_canceled(job_id) or self._is_paused(job_id):
                    self._terminate_proc(proc)
                    return
                if disk_low.is_set():
                    self._terminate_proc(proc)
                    raise RuntimeError(DISK_LOW_MESSAGE)
                now_m = time.monotonic()
                if timed_out.is_set() or (now_m - started) > self.settings.download_timeout_sec:
                    timed_out.set()
                    self._terminate_proc(proc)
                    raise RuntimeError("다운로드 제한 시간을 초과했습니다.")
                if max_filesize_bytes is not None and (now_m - last_size_check) >= 0.5:
                    last_size_check = now_m
                    if _dir_size_bytes(out_dir) > max_filesize_bytes:
                        quota_exceeded.set()
                        self._terminate_proc(proc)
                        raise HTTPException(
                            status_code=413,
                            detail="저장 공간 한도를 초과하여 다운로드를 중단했습니다.",
                        )

                line = raw_line.strip()
                if not line:
                    continue
                if contains_tool_failure(line):
                    tool_failed = True
                if "ERROR:" in line or _is_rate_limit_error(line):
                    last_err_line = line
                m_dest = _DEST_RE.search(line)
                if m_dest and not detected_title:
                    detected_title = Path(m_dest.group(1).strip()).stem[:120]
                    self._update_job(job_id, title=detected_title)
                m_prog = _PROGRESS_RE.search(line)
                if m_prog:
                    if (now_m - last_push) >= 0.4:
                        pct = min(99.0, max(0.0, float(m_prog.group(1))))
                        spd = (m_prog.group(2) or "")[:40]
                        eta = (m_prog.group(3) or "")[:40]
                        self._update_job(job_id, progress_pct=pct, speed_text=spd, eta_text=eta)
                        self._canary_progress(job_id, pct)
                        last_push = now_m

            rc = proc.wait()
            if self._is_canceled(job_id) or self._is_paused(job_id):
                return
            if disk_low.is_set() or disk_space_low(self.settings.vault_dir):
                raise RuntimeError(DISK_LOW_MESSAGE)
            if timed_out.is_set():
                raise RuntimeError("다운로드 제한 시간을 초과했습니다.")
            if quota_exceeded.is_set():
                raise HTTPException(
                    status_code=413,
                    detail="저장 공간 한도를 초과하여 다운로드를 중단했습니다.",
                )
            if max_filesize_bytes is not None and _dir_size_bytes(out_dir) > max_filesize_bytes:
                raise HTTPException(
                    status_code=413,
                    detail="저장 공간 한도를 초과하여 다운로드를 중단했습니다.",
                )
            if rc != 0:
                if tool_failed or is_tool_process_failure(rc):
                    raise tool_unavailable("download", f"exit={rc}")
                msg = last_err_line or f"다운로드 엔진이 오류 코드 {rc}로 종료되었습니다."
                raise RuntimeError(msg)
        finally:
            watchdog.cancel()
            watch_done.set()
            with self._lock:
                self._procs.pop(job_id, None)

    def _run_job(
        self,
        job_id: str,
        owner_id: int,
        url: str,
        preset: str,
        options: dict[str, Any],
        collection_id: str | None,
        url_info: dict[str, Any],
        slot_acquired: bool = False,
    ) -> None:
        from .adaptive_controller import CONTROLLER as _KP_CTRL, slot as _kp_slot
        # Ensure adaptive download gate never undercuts DownloadManager's configured concurrency.
        _dl_want = max(1, int(self.get_concurrency()[0])) if hasattr(self, "get_concurrency") else 4
        _dl_gate = _KP_CTRL.gates["download"]
        if _dl_gate.limit < _dl_want:
            _dl_gate.set_limit(_dl_want)
        with _kp_slot("download", interactive=False):
            job_tmpdir: Path | None = None
            cookies_path: Path | None = None
            # The dispatcher reserves the slot before submitting, so protect it from here on.
            acquired_slot = bool(slot_acquired)
            acquired_yt_sem = False
            yt_paced = False
            try:
                job_tmpdir = make_download_staging_dir(self.settings, prefix="vp-dl-")
                out_dir = job_tmpdir / "out"
                out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not slot_acquired:
                    if not self._acquire_run_slot(owner_id, job_id):
                        return
                acquired_slot = True
                if self._is_canceled(job_id) or self._is_paused(job_id):
                    return

                if self.master_key is None:
                    raise RuntimeError("볼트가 잠겨 있어 다운로드를 암호화할 수 없습니다.")

                # Smart YouTube 429 cooldown check
                yt_paced = False
                if url_info.get("is_youtube"):
                    clock = self._yt_clock
                    with self._lock:
                        is_canary = self._canary_job_id == job_id
                    blocked = clock.is_limited() and not (is_canary and clock.is_probe(job_id))
                    if blocked and clock.probe_running() is False and clock.remaining() <= 0 and not is_canary:
                        # The wait is over and no probe runs: this job becomes the single probe.
                        if clock.claim_probe(job_id):
                            with self._lock:
                                self._canary_job_id = job_id
                                self._canary_verified = False
                            blocked = False
                    if blocked:
                        self._sleep_for_rate_limit(owner_id, job_id)
                        return
                    if not self._yt_pace.acquire(
                        lambda: self._is_canceled(job_id) or self._is_paused(job_id),
                        self._stop_event,
                        bulk=self._should_use_youtube_batch_pacing(url_info, options),
                    ):
                        return
                    yt_paced = True
                    # A limit may have started while this job waited for its pace slot.
                    if clock.is_limited() and not clock.is_probe(job_id):
                        self._yt_pace.release()
                        yt_paced = False
                        self._sleep_for_rate_limit(owner_id, job_id)
                        return

                use_yt_batch = self._should_use_youtube_batch_pacing(url_info, options)
                # The global YouTube pace already enforces concurrency 1-2 and the
                # 5-10 s gap. Do not stack the legacy single-job jitter on top.
                if use_yt_batch and not yt_paced:
                    self._yt_batch_sem.acquire()
                    acquired_yt_sem = True
                    if self._is_canceled(job_id) or self._is_paused(job_id):
                        return

                if use_yt_batch and not yt_paced:
                    # Small randomized jitter between consecutive bulk dispatches from the same user.
                    with self._lock:
                        last = self._last_dispatch_by_user.get(owner_id)
                        self._last_dispatch_by_user[owner_id] = time.monotonic()
                    if last is not None:
                        gap = random.uniform(*BULK_DISPATCH_JITTER_SEC)
                        self._stop_event.wait(gap)
                        if self._is_canceled(job_id) or self._is_paused(job_id):
                            return

                if disk_space_low(self.settings.vault_dir):
                    raise RuntimeError(DISK_LOW_MESSAGE)

                if self._is_paused(job_id) or self._is_canceled(job_id):
                    return
                with db_write_conn(self.settings.db_path) as con:
                    cur = con.execute(
                        "UPDATE download_jobs SET status = 'downloading', progress_pct = 1.0, updated_at = ? "
                        "WHERE id = ? AND status NOT IN ('paused', 'canceled')",
                        (utc_now_iso(), job_id),
                    )
                if cur.rowcount == 0 or self._is_paused(job_id) or self._is_canceled(job_id):
                    return

                from .cookie_pick import prefers_cookies_up_front, write_matching_cookies

                # Ignore the old per-download use_cookies flag. Instagram gets
                # matching stored cookies up front; other sites start without them.
                # v1.7.3: one setting decides YouTube cookie use. Default "fallback"
                # keeps today's behavior (cookies only after an auth-like failure).
                yt_cookies_always = (
                    url_info.get("is_youtube") and youtube_cookies_mode(self.settings) == "always"
                )
                if (prefers_cookies_up_front(url) or yt_cookies_always) and self.master_key is not None:
                    cookies_path = materialize_user_cookies(
                        self.settings, self.master_key, owner_id, job_tmpdir
                    )
                    if cookies_path is not None:
                        cookies_path = write_matching_cookies(
                            cookies_path, cookies_path.read_bytes(), url
                        )
                    if cookies_path is not None:
                        with self._lock:
                            self._cookie_paths[job_id] = cookies_path

                instagram_held = False
                from .instagram_listing import instagram_shortcode
                if instagram_shortcode(url):
                    from .instagram_limits import GATE
                    GATE.load_persisted(self.settings)
                    if GATE.cooldown_remaining() > 0:
                        reason = GATE.cooldown_reason() or "rate_limit"
                        from .instagram_listing import ERROR_MESSAGES
                        if reason == "rate_limit":
                            from .instagram_batch import sleep_instagram_jobs_for_limit
                            sleep_instagram_jobs_for_limit(self, job_id, GATE.cooldown_remaining())
                            self._ensure_wake_thread()
                            return
                        self._update_job(
                            job_id,
                            status="paused",
                            pause_reason="instagram_cooldown",
                            error_message=ERROR_MESSAGES.get(reason, ERROR_MESSAGES["rate_limit"]),
                        )
                        return
                    if not GATE.acquire(lambda: self._is_canceled(job_id) or self._is_paused(job_id)):
                        return
                    instagram_held = True

                try:
                    if self._custom_runner is not None:
                        def _report_progress(pct: float, *, title: str | None = None, speed: str = "", eta: str = "") -> None:
                            upd: dict[str, Any] = {"progress_pct": min(99.0, max(0.0, float(pct)))}
                            if title:
                                upd["title"] = str(title)[:120]
                            if speed:
                                upd["speed_text"] = str(speed)[:40]
                            if eta:
                                upd["eta_text"] = str(eta)[:40]
                            self._update_job(job_id, **upd)
                            self._canary_progress(job_id, float(pct))

                        self._custom_runner(
                            job_id=job_id,
                            url=url,
                            preset=preset,
                            options=options,
                            out_dir=out_dir,
                            is_canceled=lambda: self._is_canceled(job_id),
                            report_progress=_report_progress,
                        )
                    else:
                        with db_conn(self.settings.db_path) as con:
                            remaining_quota = get_remaining_quota_bytes(con, owner_id)
                            if remaining_quota is not None and remaining_quota <= 0:
                                enforce_user_quota(con, owner_id, incoming_bytes=1)
                        try:
                            self._run_subprocess_download(
                                job_id,
                                url,
                                preset,
                                options,
                                out_dir,
                                cookies_path=cookies_path,
                                smart_pacing_sleep=use_yt_batch,
                                max_filesize_bytes=remaining_quota,
                            )
                        except Exception as first_exc:
                            from .cookie_pick import looks_like_auth_error, prefers_cookies_up_front, write_matching_cookies

                            can_retry = (
                                cookies_path is None
                                and not prefers_cookies_up_front(url)
                                and self.master_key is not None
                                and looks_like_auth_error(str(first_exc))
                                and not self._is_canceled(job_id)
                                and not self._is_paused(job_id)
                            )
                            if not can_retry:
                                raise
                            retry_cookies = materialize_user_cookies(
                                self.settings, self.master_key, owner_id, job_tmpdir
                            )
                            if retry_cookies is not None:
                                retry_cookies = write_matching_cookies(
                                    retry_cookies, retry_cookies.read_bytes(), url
                                )
                            if retry_cookies is None:
                                raise
                            cookies_path = retry_cookies
                            with self._lock:
                                self._cookie_paths[job_id] = cookies_path
                            self._run_subprocess_download(
                                job_id,
                                url,
                                preset,
                                options,
                                out_dir,
                                cookies_path=cookies_path,
                                smart_pacing_sleep=use_yt_batch,
                                max_filesize_bytes=remaining_quota,
                            )
                finally:
                    if instagram_held:
                        from .instagram_limits import GATE
                        GATE.release()
                        instagram_held = False
                    # ALWAYS delete decrypted cookies immediately after yt-dlp finishes.
                    self._unlink_job_cookies(job_id)
                    if cookies_path is not None:
                        cookies_path.unlink(missing_ok=True)
                        cookies_path = None

                if self._is_canceled(job_id) or self._is_paused(job_id):
                    return

                if url_info.get("is_youtube"):
                    self._yt_pace.note_completion()
                    # Another download may have hit a limit while this one was already running.
                    # Its completion must not erase that limit or strand the sleeping jobs.
                    if self._yt_clock.is_limited() and self._yt_clock.is_probe(job_id):
                        self._clear_youtube_rate_limit()
                        self._wake_remaining_sleeping()
                elif instagram_held:
                    from .instagram_limits import GATE
                    GATE.note_success()

                if disk_space_low(self.settings.vault_dir):
                    raise RuntimeError(DISK_LOW_MESSAGE)

                # The network download is finished; local encryption need not hold a YouTube slot.
                if yt_paced:
                    self._yt_pace.release()
                    yt_paced = False

                files = _collect_downloaded_files(out_dir)
                if not files:
                    raise RuntimeError("다운로드된 미디어 파일이 없습니다.")

                # A pause, cancellation or resume can occur after the checks above.
                # Only the still-downloading job may enter ingestion.
                with db_write_conn(self.settings.db_path) as con:
                    cur = con.execute(
                        "UPDATE download_jobs SET status = 'ingesting', progress_pct = 96.0, "
                        "speed_text = '', eta_text = '', updated_at = ? "
                        "WHERE id = ? AND status = 'downloading'",
                        (utc_now_iso(), job_id),
                    )
                if cur.rowcount == 0:
                    return
                self._canary_progress(job_id, 96.0)
                media_ids: list[str] = []
                first_title = ""

                for fpath in files:
                    if self._is_canceled(job_id) or self._is_paused(job_id):
                        return
                    fsize = fpath.stat().st_size
                    # Opt 2: compute SHA-256 inline during LFME2 encryption (single disk read),
                    # then check duplicate & enforce quota atomically inside serialized_quota_write.
                    clean_name = _sanitize_source_name(fpath.name)
                    mid = encrypt_and_register_video(
                        settings=self.settings,
                        master_key=self.master_key,
                        owner_id=owner_id,
                        src_path=fpath,
                        source_name=clean_name,
                        file_size=fsize,
                        sha256_hex=None,
                        default_channel="다운로드",
                    )
                    if not first_title:
                        first_title = Path(clean_name).stem[:120]
                    media_ids.append(mid)
                    from .instagram_listing import instagram_shortcode
                    post_code = instagram_shortcode(url)
                    if post_code:
                        from .duplicates import extract_bracket_video_id
                        from .instagram_dedupe import record_instagram_source
                        child_id = extract_bracket_video_id(clean_name) or ""
                        with db_write_conn(self.settings.db_path) as con:
                            record_instagram_source(con, owner_id, post_code, mid, child_id)
                    if self._on_media_ingested is not None:
                        try:
                            self._on_media_ingested(mid, owner_id)
                        except Exception:
                            pass

                    with db_write_conn(self.settings.db_path) as con:
                        trashed = con.execute(
                            "SELECT 1 FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NOT NULL",
                            (mid, owner_id),
                        ).fetchone()
                        if trashed is None:
                            dl_col = ensure_named_collection(con, owner_id, DOWNLOAD_COLLECTION_NAME)
                            link_media_to_collection(con, dl_col.id, mid)
                            if collection_id:
                                target = find_owned_collection(con, owner_id, collection_id)
                                if target is not None and target.id != dl_col.id:
                                    link_media_to_collection(con, target.id, mid)

                if not media_ids:
                    raise RuntimeError("저장할 수 있는 미디어 파일이 없습니다.")

                self._canary_finished(job_id, True)
                upd_fields: dict[str, Any] = {
                    "status": "done",
                    "progress_pct": 100.0,
                    "speed_text": "",
                    "eta_text": "",
                    "media_ids_json": json.dumps(media_ids),
                    "error_message": "",
                }
                if first_title:
                    upd_fields["title"] = first_title
                self._update_job(job_id, **upd_fields)
            except HTTPException as exc:
                if not self._is_canceled(job_id) and not self._is_paused(job_id):
                    logger.warning("download failed job=%s reason=%s", job_id, classify_download_error(str(exc.detail)))
                    self._update_job(
                        job_id,
                        status="failed",
                        speed_text="",
                        eta_text="",
                        error_message=str(exc.detail)[:240],
                    )
            except Exception as exc:
                if not self._is_canceled(job_id) and not self._is_paused(job_id):
                    raw_msg = str(exc)
                    if isinstance(exc, DownloadToolUnavailable):
                        msg = raw_msg
                    elif url_info.get("is_youtube") and _is_rate_limit_error(raw_msg):
                        kind = classify_youtube_limit(raw_msg)
                        logger.warning("download sleeping job=%s reason=rate_limit kind=%s", job_id, kind)
                        self._record_youtube_rate_limit(kind, _parse_retry_after(raw_msg))
                        self._sleep_for_rate_limit(owner_id, job_id)
                        return
                    else:
                        msg = sanitize_ingest_error(raw_msg)[:240]
                        from .instagram_listing import instagram_shortcode
                        if instagram_shortcode(url):
                            low = raw_msg.lower()
                            category = ""
                            if "429" in low or "too many requests" in low:
                                category = "rate_limit"
                            elif "challenge" in low:
                                category = "challenge"
                            elif "login" in low or "cookies" in low:
                                category = "login"
                            if category:
                                from .instagram_batch import pause_instagram_jobs as _pause_instagram_jobs, sleep_instagram_jobs_for_limit
                                from .instagram_limits import GATE
                                from .instagram_listing import ERROR_MESSAGES
                                wait = GATE.note_block(category)
                                GATE.persist(self.settings)
                                if category == "rate_limit":
                                    # v1.7.3: rate limits rest and retry automatically after the backoff.
                                    sleep_instagram_jobs_for_limit(self, job_id, wait)
                                    self._ensure_wake_thread()
                                    return
                                _pause_instagram_jobs(self, category)
                                msg = ERROR_MESSAGES[category]
                                if category == "login":
                                    msg = ERROR_MESSAGES["cookies_required"]
                    logger.warning("download failed job=%s reason=%s", job_id, classify_download_error(raw_msg))
                    self._update_job(
                        job_id,
                        status="failed",
                        speed_text="",
                        eta_text="",
                        error_message=msg,
                    )
            finally:
                self._canary_check_end(owner_id, job_id)
                if cookies_path is not None:
                    cookies_path.unlink(missing_ok=True)
                if job_tmpdir is not None:
                    shutil.rmtree(job_tmpdir, ignore_errors=True)
                if acquired_yt_sem:
                    self._yt_batch_sem.release()
                if yt_paced:
                    self._yt_pace.release()
                if acquired_slot:
                    self._release_run_slot(owner_id, job_id)
                with self._lock:
                    self._canceled.discard(job_id)
                    self._queued_by_user.get(owner_id, set()).discard(job_id)
                    self._active_yt_jobs.discard(job_id)
                # v1.6.1 R1: if resumed while previous run was still exiting, re-schedule immediately.
                try:
                    is_queued = False
                    with db_conn(self.settings.db_path) as conn:
                        row = conn.execute(
                            "SELECT status FROM download_jobs WHERE id = ?",
                            (job_id,),
                        ).fetchone()
                        if row is not None and str(row["status"]) == "queued":
                            is_queued = True
                    if is_queued:
                        with self._slot_cond:
                            user_paused = owner_id in self._paused_users or job_id in self._paused_jobs
                            if not user_paused:
                                self._queued_by_user.setdefault(owner_id, set()).add(job_id)
                                if url_info.get("is_youtube"):
                                    self._active_yt_jobs.add(job_id)
                        if not user_paused:
                            self._schedule_job(job_id, owner_id, url, preset, options, collection_id, url_info)
                except Exception:
                    logger.exception("R1 reschedule check failed for job %s", job_id)



from .hooks import register_hook as _register_hook
_register_hook("get_make_dedup_key", lambda: make_dedup_key)
_register_hook("get_resolve_ytdlp_python", lambda: resolve_ytdlp_python)
