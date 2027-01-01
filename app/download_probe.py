"""Playlist / URL Pre-Probe via yt-dlp with full SSRF, OOM, timeout, and concurrency guardrails.

Security constraints (P0):
- validate_download_url() before spawning subprocess.
- Subprocess runs strictly via python -m app.ytdlp_guard (blocks private/CGNAT/loopback redirects & non-http schemes).
- Hardcoded safe flags: --flat-playlist --dump-single-json --ignore-config --no-exec --no-warnings --playlist-end N (capped at 200).
- timeout=25s + start_new_session=True + os.killpg(pid, SIGKILL) on timeout/cap/cancel.
- Hard stdout byte cap (10 MiB default) to prevent OOM on giant channels / JSON bombs.
- Per-user concurrency semaphore (max 2), global concurrency semaphore (max 4), and per-user sliding-window rate limit.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from collections import deque
from typing import Any, Callable
from pathlib import Path
from urllib.parse import urlparse

_YTDLP_GUARD_SCRIPT = Path(__file__).resolve().parent / "ytdlp_guard.py"

from fastapi import HTTPException

from .download_errors import (
    DownloadToolUnavailable,
    is_tool_process_failure,
    start_download_tool,
    tool_unavailable,
)

from .config import Settings
from .downloader_engine import URLValidationError, resolve_ytdlp_python, validate_download_url

PROBE_MAX_ITEMS_HARD_CAP = 200
PROBE_DEFAULT_TIMEOUT_SEC = 25.0
PROBE_DEFAULT_MAX_STDOUT_BYTES = 10 * 1024 * 1024  # 10 MiB
PROBE_GLOBAL_MAX_CONCURRENT = 4
PROBE_USER_MAX_CONCURRENT = 2
PROBE_RATE_LIMIT_MAX = 20
PROBE_RATE_LIMIT_WINDOW_SEC = 60.0

_state_lock = threading.Lock()
_global_sem = threading.BoundedSemaphore(PROBE_GLOBAL_MAX_CONCURRENT)
_user_active: dict[int, int] = {}
_user_hits: dict[int, deque[float]] = {}


def _kill_proc_group(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=3.0)
    except Exception:
        pass


def _acquire_probe_slot(owner_id: int) -> None:
    now = time.monotonic()
    with _state_lock:
        hits = _user_hits.setdefault(owner_id, deque())
        cutoff = now - PROBE_RATE_LIMIT_WINDOW_SEC
        while hits and hits[0] < cutoff:
            hits.popleft()
        if len(hits) >= PROBE_RATE_LIMIT_MAX:
            raise HTTPException(
                status_code=429,
                detail="미리보기 요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.",
            )
        cur = _user_active.get(owner_id, 0)
        if cur >= PROBE_USER_MAX_CONCURRENT:
            raise HTTPException(
                status_code=429,
                detail="이미 진행 중인 미리보기 요청이 많습니다. 잠시 후 다시 시도해 주세요.",
            )
        if not _global_sem.acquire(blocking=False):
            raise HTTPException(
                status_code=429,
                detail="서버 미리보기 대기열이 가득 찼습니다. 잠시 후 다시 시도해 주세요.",
            )
        _user_active[owner_id] = cur + 1
        hits.append(now)


def _release_probe_slot(owner_id: int) -> None:
    with _state_lock:
        cur = _user_active.get(owner_id, 0)
        if cur <= 1:
            _user_active.pop(owner_id, None)
        else:
            _user_active[owner_id] = cur - 1
    try:
        _global_sem.release()
    except ValueError:
        pass


def reset_probe_limits_for_tests() -> None:
    """Clear per-user rate limit & active counters (unit tests only)."""
    with _state_lock:
        _user_hits.clear()
        _user_active.clear()


def _safe_http_url(candidate: Any, *, parent_is_youtube: bool = False, entry_id: str = "") -> str:
    s = str(candidate or "").strip()
    if s:
        parsed = urlparse(s)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return s[:2048]
    if parent_is_youtube and entry_id and all(c.isalnum() or c in "-_" for c in entry_id):
        return f"https://www.youtube.com/watch?v={entry_id}"
    return ""


def _sanitize_probe_payload(data: dict[str, Any], source_url: str, capped_max: int) -> dict[str, Any]:
    parsed_src = urlparse(source_url)
    host = (parsed_src.hostname or "").lower()
    parent_is_yt = host in ("youtube.com", "youtu.be") or host.endswith(".youtube.com")

    entries = data.get("entries")
    is_playlist = isinstance(entries, list)
    title = str(data.get("title") or data.get("playlist_title") or "").strip()[:200]
    uploader = str(data.get("uploader") or data.get("channel") or "").strip()[:120]

    items: list[dict[str, Any]] = []
    total_count, truncated = __sanitize_probe_payload_blk(capped_max, data, entries, is_playlist, items, parent_is_yt, source_url, title)

    return {
        "is_playlist": is_playlist and len(items) > 1,
        "title": title or (items[0]["title"] if items else "미디어"),
        "uploader": uploader,
        "source_url": source_url,
        "total_count": max(total_count, len(items)),
        "returned_count": len(items),
        "truncated": truncated,
        "items": items,
    }


def probe_download_url(
    settings: Settings,
    owner_id: int,
    url: str,
    *,
    max_items: int = PROBE_MAX_ITEMS_HARD_CAP,
    timeout_sec: float = PROBE_DEFAULT_TIMEOUT_SEC,
    max_stdout_bytes: int = PROBE_DEFAULT_MAX_STDOUT_BYTES,
    url_resolver: Callable[..., list[Any]] | None = None,
    cmd_builder: Callable[[str, int], list[str]] | None = None,
) -> dict[str, Any]:
    """Run guarded yt-dlp --flat-playlist --dump-single-json with hard byte/time/concurrency caps."""
    try:
        clean_url = validate_download_url(url, resolver=url_resolver)
    except URLValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    capped_max = min(max(1, int(max_items)), PROBE_MAX_ITEMS_HARD_CAP)

    _acquire_probe_slot(owner_id)
    try:
        if cmd_builder is not None:
            cmd = cmd_builder(clean_url, capped_max)
        else:
            py_path, _ = resolve_ytdlp_python(settings)
            cmd = [
                str(py_path),
                str(_YTDLP_GUARD_SCRIPT),
                "--flat-playlist",
                "--dump-single-json",
                "--ignore-config",
                "--no-exec",
                "--no-warnings",
                "--no-check-formats",
                "--playlist-end",
                str(capped_max),
                "--",
                clean_url,
            ]

        try:
            proc = start_download_tool(
                subprocess.Popen,
                cmd,
                "probe",
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                shell=False,
            )
        except DownloadToolUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        timed_out = threading.Event()

        def _on_timeout() -> None:
            timed_out.set()
            _kill_proc_group(proc)

        timer = threading.Timer(float(timeout_sec), _on_timeout)
        timer.daemon = True
        timer.start()

        buf = bytearray()
        overflowed = False
        try:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                if len(buf) + len(chunk) > max_stdout_bytes:
                    overflowed = True
                    _kill_proc_group(proc)
                    break
                buf.extend(chunk)
            if not overflowed:
                proc.wait(timeout=max(1.0, float(timeout_sec)))
        except subprocess.TimeoutExpired:
            timed_out.set()
            _kill_proc_group(proc)
        finally:
            timer.cancel()
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass

        if overflowed:
            raise HTTPException(
                status_code=413,
                detail="미리보기 응답 크기가 허용 한도(10 MB)를 초과했습니다.",
            )
        if timed_out.is_set():
            raise HTTPException(
                status_code=504,
                detail="미리보기 응답 시간이 초과되었습니다.",
            )
        if is_tool_process_failure(proc.returncode):
            err = tool_unavailable("probe", f"exit={proc.returncode}")
            raise HTTPException(status_code=503, detail=str(err))
        if proc.returncode != 0:
            raise HTTPException(
                status_code=422,
                detail="링크 정보를 불러오지 못했습니다. 주소를 확인하거나 바로 다운로드를 시도해 주세요.",
            )

        try:
            parsed = json.loads(buf.decode("utf-8", errors="replace"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(
                status_code=422,
                detail="링크 메타데이터를 해석하지 못했습니다.",
            ) from exc

        if not isinstance(parsed, dict):
            raise HTTPException(status_code=422, detail="링크 메타데이터 형식이 올바르지 않습니다.")
        sanitized = _sanitize_probe_payload(parsed, clean_url, capped_max)
        safe_items = []
        item_host_cache: dict[Any, Any] = {}
        for it in sanitized.get("items", []):
            iu = str(it.get("url") or "").strip()
            if not iu:
                continue
            try:
                validate_download_url(iu, resolver=url_resolver, host_cache=item_host_cache)
                safe_items.append(it)
            except URLValidationError:
                continue
        sanitized["items"] = safe_items
        sanitized["returned_count"] = len(safe_items)
        return sanitized
    finally:
        _release_probe_slot(owner_id)


def __sanitize_probe_payload_blk(capped_max, data, entries, is_playlist, items, parent_is_yt, source_url, title):
    if is_playlist:
        for idx, raw in enumerate(entries[:capped_max], start=1):
            if not isinstance(raw, dict):
                continue
            eid = str(raw.get("id") or "").strip()[:80]
            item_url = _safe_http_url(
                raw.get("webpage_url") or raw.get("url"),
                parent_is_youtube=parent_is_yt,
                entry_id=eid,
            )
            if not item_url:
                continue
            dur = raw.get("duration")
            try:
                dur_sec = max(0.0, float(dur)) if dur is not None else 0.0
            except (TypeError, ValueError):
                dur_sec = 0.0
            thumb = ""
            raw_thumb = raw.get("thumbnail")
            if isinstance(raw_thumb, str) and raw_thumb.startswith(("http://", "https://")):
                thumb = raw_thumb[:1024]
            elif isinstance(raw.get("thumbnails"), list) and raw["thumbnails"]:
                last_t = raw["thumbnails"][-1]
                if isinstance(last_t, dict):
                    tu = str(last_t.get("url") or "")
                    if tu.startswith(("http://", "https://")):
                        thumb = tu[:1024]
            items.append(
                {
                    "index": idx,
                    "id": eid or str(idx),
                    "title": str(raw.get("title") or f"항목 {idx}").strip()[:200],
                    "duration_sec": round(dur_sec, 1),
                    "url": item_url,
                    "thumbnail_url": thumb,
                }
            )
        raw_total = data.get("playlist_count")
        try:
            total_count = int(raw_total) if raw_total is not None else len(items)
        except (TypeError, ValueError):
            total_count = len(items)
        truncated = total_count > len(items) or len(entries) >= capped_max
    else:
        eid = str(data.get("id") or "1").strip()[:80]
        item_url = _safe_http_url(data.get("webpage_url") or source_url, parent_is_youtube=parent_is_yt, entry_id=eid) or source_url
        dur = data.get("duration")
        try:
            dur_sec = max(0.0, float(dur)) if dur is not None else 0.0
        except (TypeError, ValueError):
            dur_sec = 0.0
        thumb = str(data.get("thumbnail") or "")
        if not thumb.startswith(("http://", "https://")):
            thumb = ""
        items.append(
            {
                "index": 1,
                "id": eid,
                "title": title or "단일 미디어",
                "duration_sec": round(dur_sec, 1),
                "url": item_url,
                "thumbnail_url": thumb[:1024],
            }
        )
        total_count = 1
        truncated = False
    return total_count, truncated

