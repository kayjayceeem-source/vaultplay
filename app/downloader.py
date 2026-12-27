"""Plug-and-replace yt-dlp download engine, SSRF guard, smart YouTube pacing, and verify-before-activate updater.

All yt-dlp interaction lives behind this module. yt-dlp always runs in an isolated
subprocess (preferring /opt/vaultplay/ytdlp-venv/bin/python) with shell=False.
If yt-dlp is missing or broken, KeepPlay starts and runs normally; only downloads
report a clean unavailable error.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import ipaddress
import json
import logging
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import HTTPException

from .auth import utc_now_iso
from .config import Settings, auto_worker_defaults, make_private_tempdir
from .ram_staging import cleanup_stale_ram_roots, make_download_staging_dir
from .db import db_conn
from .downloader_options import (
    HEIGHT_BY_PRESET,
    VALID_AUDIO_BITRATES,
    VALID_CONTAINERS,
    VALID_PRESETS,
    VALID_SPONSORBLOCK,
    VALID_VIDEO_CODECS,
    detect_url_kind,
    format_label_for,
    is_youtube_url,
    materialize_user_cookies,
    normalize_options,
    parse_safe_extra_flags,
)
from .ingest import (
    ALLOWED_EXTS,
    IGNORED_SUFFIXES,
    encrypt_and_register_video,
    find_duplicate_by_source_sha256,
    sanitize_ingest_error,
)
from .quotas import (
    SETTING_YTDLP_LAST_CHECKED,
    SETTING_YTDLP_LAST_STATUS,
    enforce_user_quota,
    get_remaining_quota_bytes,
    get_app_setting,
    get_ytdlp_auto_update_enabled,
    set_app_setting,
)
from .ytdlp_guard import is_forbidden_ip as _guard_is_forbidden_ip
from .upload_collections import (
    ensure_named_collection,
    find_owned_collection,
    link_media_to_collection,
)

logger = logging.getLogger("vaultplay.downloader")


DEFAULT_ISOLATED_YTDLP_PYTHON = Path("/opt/vaultplay/ytdlp-venv/bin/python")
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

class URLValidationError(ValueError):
    """Raised when a download URL fails scheme, syntax, or SSRF checks."""


def _is_forbidden_ip(ip_str: str) -> bool:
    return _guard_is_forbidden_ip(ip_str)


def validate_download_url(
    raw_url: str,
    *,
    resolver: Callable[..., list[Any]] | None = None,
    host_cache: dict[tuple[str, int], str | None] | None = None,
) -> str:
    """Validate http/https URL and block loopback/private/link-local/reserved IPs (SSRF)."""
    url = (raw_url or "").strip()
    if not url or len(url) > 2048:
        raise URLValidationError("올바른 URL을 입력해 주세요.")
    if any(ch in url for ch in ("\r", "\n", "\x00")):
        raise URLValidationError("URL에 허용되지 않는 제어 문자가 포함되어 있습니다.")

    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise URLValidationError("http:// 또는 https:// 링크만 다운로드할 수 있습니다.")
    if parsed.username is not None or parsed.password is not None:
        raise URLValidationError("인증 정보가 포함된 URL은 허용되지 않습니다.")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise URLValidationError("URL에 호스트 이름이 없습니다.")
    if host in _FORBIDDEN_HOSTNAMES or host.endswith(".local") or host.endswith(".internal"):
        raise URLValidationError("내부 네트워크 주소는 다운로드할 수 없습니다.")

    try:
        parsed_port = parsed.port
    except ValueError as exc:
        raise URLValidationError("URL 포트 번호가 올바르지 않습니다.") from exc
    port = parsed_port or (443 if scheme == "https" else 80)

    # Direct IP literal check before DNS lookup.
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        if _is_forbidden_ip(host):
            raise URLValidationError("내부 네트워크 IP 주소는 다운로드할 수 없습니다.")
        return url
    # Batch memoization: the DNS/SSRF verdict depends only on (host, port), so a batch of
    # many URLs on one host resolves it once. Rejections are cached too, so a blocked
    # host stays blocked for every later URL in the same batch.
    cache_key = (host, port)
    if host_cache is not None and cache_key in host_cache:
        cached_error = host_cache[cache_key]
        if cached_error is not None:
            raise URLValidationError(cached_error)
        return url

    resolve_fn = resolver or socket.getaddrinfo
    try:
        try:
            infos = resolve_fn(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise URLValidationError("호스트 이름을 확인할 수 없습니다.") from exc
        if not infos:
            raise URLValidationError("호스트 이름을 확인할 수 없습니다.")

        for info in infos:
            sockaddr = info[4]
            ip_str = str(sockaddr[0]) if sockaddr else ""
            if not ip_str or _is_forbidden_ip(ip_str):
                raise URLValidationError("내부 네트워크 주소는 다운로드할 수 없습니다.")
    except URLValidationError as exc:
        if host_cache is not None:
            host_cache[cache_key] = str(exc)
        raise
    if host_cache is not None:
        host_cache[cache_key] = None
    return url




def resolve_ytdlp_python(settings: Settings) -> tuple[Path, bool]:
    """Return (python_executable, is_isolated_venv) for running yt-dlp."""
    # Compare the containing bin/ directories, not the resolved interpreters:
    # separate venvs built from the same base Python share one symlink target
    # (e.g. /usr/bin/python3.x), so resolving the executable itself would make a
    # dedicated yt-dlp venv look like the app's own interpreter (v1.0.0.1).
    app_bin_dir = Path(sys.executable).parent.resolve()

    def is_other_venv(candidate: Path) -> bool:
        try:
            return candidate.parent.resolve() != app_bin_dir
        except OSError:
            return True

    if settings.ytdlp_python is not None:
        candidate = settings.ytdlp_python
        return candidate, is_other_venv(candidate)
    if DEFAULT_ISOLATED_YTDLP_PYTHON.exists():
        return DEFAULT_ISOLATED_YTDLP_PYTHON, is_other_venv(DEFAULT_ISOLATED_YTDLP_PYTHON)
    return Path(sys.executable), False


def _codec_filter_clause(video_codec: str) -> str:
    if video_codec == "h264":
        return "[vcodec^=avc1]"
    if video_codec == "vp9":
        return "[vcodec^=vp9]"
    if video_codec == "av1":
        return "[vcodec^=av01]"
    return ""


_RETRY_AFTER_RE = re.compile(r"retry[- ]after\s*[:=]?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)


def _parse_retry_after(text: str) -> float | None:
    """Extract Retry-After seconds from an error message if present."""
    m = _RETRY_AFTER_RE.search(text or "")
    return float(m.group(1)) if m else None


def _is_rate_limit_error(text: str) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in _RATE_LIMIT_MARKERS)


_YTDLP_GUARD_SCRIPT = Path(__file__).resolve().with_name("ytdlp_guard.py")


def _dir_size_bytes(directory: Path) -> int:
    total = 0
    try:
        for root_dir, _dirs, files in os.walk(directory):
            for fname in files:
                try:
                    total += os.path.getsize(os.path.join(root_dir, fname))
                except OSError:
                    pass
    except OSError:
        pass
    return total


DEFAULT_MIN_FREE_DISK_BYTES = 5 * 1024 ** 3
DISK_LOW_MESSAGE = "디스크 여유 공간이 부족하여 다운로드를 중단했습니다"


def min_free_disk_bytes() -> int:
    """Free-space reserve kept on the vault volume (KEEPPLAY_MIN_FREE_DISK_BYTES, default 5 GiB)."""
    raw = os.environ.get("KEEPPLAY_MIN_FREE_DISK_BYTES", "").strip()
    if not raw:
        return DEFAULT_MIN_FREE_DISK_BYTES
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_MIN_FREE_DISK_BYTES


def disk_space_low(path: Path) -> bool:
    """True when free space on the volume holding path is below the reserve."""
    reserve = min_free_disk_bytes()
    if reserve <= 0:
        return False
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return shutil.disk_usage(probe).free < reserve
    except OSError:
        return False


def build_ytdlp_command(
    python_path: Path,
    url: str,
    out_dir: Path,
    preset: str,
    options: dict[str, Any],
    *,
    cookies_path: Path | None = None,
    smart_pacing_sleep: bool = False,
    max_filesize_bytes: int | None = None,
) -> list[str]:
    """Build hardened yt-dlp argv list (shell=False, socket SSRF guard, no --download-archive)."""
    opts = normalize_options(preset, options)
    prefix = (opts.get("filename_prefix") or "").replace("%", "%%")
    tpl_name = f"{prefix} - %(title).110B [%(id)s].%(ext)s" if prefix else "%(title).120B [%(id)s].%(ext)s"
    out_tpl = str(out_dir / tpl_name)

    cmd = [
        str(python_path),
        str(_YTDLP_GUARD_SCRIPT),
        "--ignore-config",
        "--no-exec",
        # No "--proto": that is a curl flag yt-dlp rejects (exit 2). The http/https-only
        # restriction and file:// blocking live in app/ytdlp_guard.py instead.
        "--socket-timeout",
        "30",
        "--continue",
        "--windows-filenames",
        "--no-write-playlist-metafiles",
        "--newline",
        "--progress",
        "--no-overwrites",
        "-o",
        out_tpl,
    ]
    if max_filesize_bytes is not None and max_filesize_bytes > 0:
        cmd.extend(["--max-filesize", str(int(max_filesize_bytes))])

    if opts["allow_playlist"]:
        cmd.append("--yes-playlist")
        # max_items None/0 means unlimited: omit --playlist-end entirely.
        if opts.get("max_items"):
            cmd.extend(["--playlist-end", str(opts["max_items"])])
        if opts["playlist_items"]:
            cmd.extend(["--playlist-items", opts["playlist_items"]])
    else:
        cmd.append("--no-playlist")

    if preset == "mp3":
        cmd.extend([
            "-x",
            "--audio-format",
            "mp3",
            "--audio-quality",
            opts["audio_bitrate"],
        ])
        if opts["embed_metadata"]:
            cmd.append("--add-metadata")
    elif preset == "audio_best":
        cmd.extend(["-f", "ba/best"])
        if opts["embed_metadata"]:
            cmd.append("--add-metadata")
    else:
        codec_clause = _codec_filter_clause(opts["video_codec"])
        height = HEIGHT_BY_PRESET.get(preset)
        if height is not None:
            fmt = (
                f"bv*[height<={height}]{codec_clause}+ba/"
                f"bv*[height<={height}]+ba/"
                f"b[height<={height}]/best"
            )
        elif codec_clause:
            fmt = f"bv*{codec_clause}+ba/bv*+ba/b"
        else:
            fmt = "bv*+ba/b"
        cmd.extend(["-f", fmt])
        if opts["container"] != "auto":
            cmd.extend(["--merge-output-format", opts["container"]])
        if opts["embed_metadata"]:
            cmd.append("--add-metadata")

    if opts["embed_subs"] and preset not in ("mp3", "audio_best"):
        cmd.extend(["--write-subs", "--embed-subs"])
        if opts["sub_langs"]:
            cmd.extend(["--sub-langs", opts["sub_langs"]])

    if opts["sponsorblock"] != "none":
        cmd.extend(["--sponsorblock-remove", opts["sponsorblock"]])

    if cookies_path is not None:
        cmd.extend(["--cookies", str(cookies_path)])

    extra = list(opts.get("extra_flags_list") or [])
    if smart_pacing_sleep:
        existing_flags = set(extra)
        # yt-dlp community pacing for bulk queues (4+ items / playlists).
        if "--sleep-interval" not in existing_flags:
            cmd.extend(["--sleep-interval", "4"])
        if "--max-sleep-interval" not in existing_flags:
            cmd.extend(["--max-sleep-interval", "10"])
        if "--sleep-requests" not in existing_flags:
            cmd.extend(["--sleep-requests", "1.5"])
        if opts["embed_subs"] and preset not in ("mp3", "audio_best") and "--sleep-subtitles" not in existing_flags:
            cmd.extend(["--sleep-subtitles", "2"])

    if extra:
        cmd.extend(extra)

    cmd.extend(["--", url])
    return cmd


# (preset, options, smart_pacing_sleep) combinations whose full argv smoke_check_ytdlp parses.
_SMOKE_PRESETS: tuple[tuple[str, dict[str, Any], bool], ...] = (
    ("1080p", {}, False),
    ("mp3", {"embed_metadata": True}, False),
    ("720p", {"allow_playlist": True, "embed_subs": True, "sponsorblock": "sponsor"}, True),
)


def smoke_check_ytdlp(python_path: Path, timeout: int = 15) -> tuple[bool, str, str]:
    """Verify yt-dlp responds to --version and hardened CLI flags without crashing."""
    if not python_path.exists():
        return False, "", "yt-dlp 실행 환경을 찾을 수 없습니다."
    try:
        v_proc = subprocess.run(
            [str(python_path), "-m", "yt_dlp", "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if v_proc.returncode != 0:
            err = (v_proc.stderr or v_proc.stdout or "yt-dlp --version 실패").strip()[:200]
            return False, "", err
        version = (v_proc.stdout or "").strip().splitlines()[0].strip() if (v_proc.stdout or "").strip() else ""
        if not version:
            return False, "", "yt-dlp 버전 출력이 비어 있습니다."

        # Parse the real hardened argv through the guard (v1.1.0.1): "--version" exits
        # before option parsing, and checking only "--ignore-config --no-exec" missed the
        # invalid "--proto" flag that broke every download. "--help" makes yt-dlp parse
        # every option and exit without any network access.
        for preset, options, pacing in _SMOKE_PRESETS:
            cmd = build_ytdlp_command(
                python_path,
                "https://example.invalid/keepplay-smoke",
                Path(tempfile.gettempdir()),
                preset,
                options,
                smart_pacing_sleep=pacing,
                max_filesize_bytes=1024 ** 3,
            )
            cmd = cmd[: cmd.index("--")] + ["--help"]
            if "--proto" in cmd:
                return False, version, "yt-dlp가 지원하지 않는 --proto 플래그가 포함되어 있습니다."
            h_proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if h_proc.returncode != 0:
                err = (h_proc.stderr or h_proc.stdout or "CLI 플래그 점검 실패").strip()[:200]
                return False, version, err
        return True, version, ""
    except subprocess.TimeoutExpired:
        return False, "", "yt-dlp 점검 시간이 초과되었습니다."
    except OSError as exc:
        return False, "", sanitize_ingest_error(str(exc))[:200]


class YtdlpEngineManager:
    """Isolated yt-dlp version inspector & verify-before-activate updater with rollback."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._update_lock = threading.Lock()
        self._updating = False

    def get_status(
        self,
        *,
        smoke_checker: Callable[[Path], tuple[bool, str, str]] | None = None,
    ) -> dict[str, Any]:
        py_path, isolated = resolve_ytdlp_python(self.settings)
        checker = smoke_checker or smoke_check_ytdlp
        ok, version, err = checker(py_path)
        with db_conn(self.settings.db_path) as con:
            auto_update = get_ytdlp_auto_update_enabled(con)
            last_checked = get_app_setting(con, SETTING_YTDLP_LAST_CHECKED, "")
            last_status = get_app_setting(con, SETTING_YTDLP_LAST_STATUS, "")
        return {
            "available": ok,
            "version": version or None,
            "python_path": str(py_path),
            "isolated_venv": isolated,
            "auto_update": auto_update,
            "last_checked_at": last_checked or None,
            "last_update_status": last_status or None,
            "updating": self._updating,
            "error": err or None,
        }

    def _run_pip(self, python_path: Path, args: list[str], timeout: int = 180) -> tuple[bool, str]:
        try:
            proc = subprocess.run(
                [str(python_path), "-m", "pip", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if proc.returncode == 0:
                return True, (proc.stdout or "").strip()
            msg = (proc.stderr or proc.stdout or f"pip exit {proc.returncode}").strip()
            return False, sanitize_ingest_error(msg)[:240]
        except subprocess.TimeoutExpired:
            return False, "yt-dlp 업데이트 시간이 초과되었습니다."
        except OSError as exc:
            return False, sanitize_ingest_error(str(exc))[:240]

    def _record_check(self, status_text: str) -> str:
        now = utc_now_iso()
        with db_conn(self.settings.db_path) as con:
            set_app_setting(con, SETTING_YTDLP_LAST_CHECKED, now)
            set_app_setting(con, SETTING_YTDLP_LAST_STATUS, status_text[:160])
        return now

    def update(
        self,
        *,
        pip_runner: Callable[[Path, list[str]], tuple[bool, str]] | None = None,
        smoke_checker: Callable[[Path], tuple[bool, str, str]] | None = None,
    ) -> dict[str, Any]:
        """Upgrade yt-dlp with verify-before-activate and automatic rollback on failure."""
        if not self._update_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="이미 yt-dlp 업데이트가 진행 중입니다.")

        self._updating = True
        try:
            py_path, isolated = resolve_ytdlp_python(self.settings)
            checker = smoke_checker or smoke_check_ytdlp
            runner = pip_runner or self._run_pip

            if not isolated and pip_runner is None:
                now = self._record_check("blocked: isolated venv required")
                return {
                    "ok": False,
                    "previous_version": None,
                    "current_version": None,
                    "updated": False,
                    "rolled_back": False,
                    "error": "전용 yt-dlp 가상환경이 설정되지 않아 앱 본체 보호를 위해 업데이트를 건너뛰었습니다.",
                    "last_checked_at": now,
                    "last_update_status": "blocked: isolated venv required",
                }

            prev_ok, prev_version, _ = checker(py_path)

            # Strategy A: atomic staged-venv swap when upgrading a real isolated venv directory.
            venv_dir = py_path.parent.parent if py_path.parent.name == "bin" else None
            if (
                pip_runner is None
                and isolated
                and venv_dir is not None
                and venv_dir.exists()
                and os.access(str(venv_dir.parent), os.W_OK)
            ):
                staged = self._update_via_staged_venv(venv_dir, prev_ok, prev_version, checker)
                if staged is not None:
                    return staged

            # Strategy B: in-place upgrade in isolated venv + smoke check + automatic rollback.
            up_ok, up_err = runner(py_path, ["install", "--upgrade", "--quiet", "yt-dlp"])
            if up_ok:
                verify_ok, new_version, verify_err = checker(py_path)
                if verify_ok:
                    changed = bool(new_version and new_version != prev_version)
                    status_msg = f"updated:{new_version}" if changed else f"up_to_date:{new_version}"
                    now = self._record_check(status_msg)
                    return {
                        "ok": True,
                        "previous_version": prev_version or None,
                        "current_version": new_version,
                        "updated": changed,
                        "rolled_back": False,
                        "error": None,
                        "last_checked_at": now,
                        "last_update_status": status_msg,
                    }
                fail_reason = f"업데이트 검증 실패: {verify_err}"
            else:
                fail_reason = f"업데이트 설치 실패: {up_err}"

            # Automatic rollback to previous working version.
            rolled_back = False
            restored_version = prev_version or None
            if prev_ok and prev_version:
                rb_ok, _ = runner(
                    py_path,
                    ["install", "--force-reinstall", "--quiet", f"yt-dlp=={prev_version}"],
                )
                if rb_ok:
                    rb_check_ok, rb_ver, _ = checker(py_path)
                    if rb_check_ok:
                        rolled_back = True
                        restored_version = rb_ver or prev_version

            status_msg = f"rolled_back:{restored_version}" if rolled_back else "failed"
            now = self._record_check(status_msg)
            return {
                "ok": False,
                "previous_version": prev_version or None,
                "current_version": restored_version,
                "updated": False,
                "rolled_back": rolled_back,
                "error": fail_reason,
                "last_checked_at": now,
                "last_update_status": status_msg,
            }
        finally:
            self._updating = False
            self._update_lock.release()

    def _update_via_staged_venv(
        self,
        venv_dir: Path,
        prev_ok: bool,
        prev_version: str,
        checker: Callable[[Path], tuple[bool, str, str]],
    ) -> dict[str, Any] | None:
        """Build & smoke-test a fresh staged venv before atomically swapping it live."""
        staging_dir = venv_dir.parent / f"{venv_dir.name}.staging-{uuid.uuid4().hex[:8]}"
        backup_dir = venv_dir.parent / f"{venv_dir.name}.prev-{uuid.uuid4().hex[:8]}"
        try:
            mk = subprocess.run(
                [sys.executable, "-m", "venv", str(staging_dir)],
                capture_output=True,
                text=True,
                timeout=90,
            )
            if mk.returncode != 0:
                shutil.rmtree(staging_dir, ignore_errors=True)
                return None

            staged_py = staging_dir / "bin" / "python"
            up_ok, up_err = self._run_pip(staged_py, ["install", "--upgrade", "--quiet", "yt-dlp"])
            if not up_ok:
                shutil.rmtree(staging_dir, ignore_errors=True)
                status_msg = f"kept:{prev_version}" if prev_ok else "failed"
                now = self._record_check(status_msg)
                return {
                    "ok": False,
                    "previous_version": prev_version or None,
                    "current_version": prev_version or None,
                    "updated": False,
                    "rolled_back": bool(prev_ok),
                    "error": f"스테이징 설치 실패 (기존 버전 유지): {up_err}",
                    "last_checked_at": now,
                    "last_update_status": status_msg,
                }

            verify_ok, new_version, verify_err = checker(staged_py)
            if not verify_ok:
                shutil.rmtree(staging_dir, ignore_errors=True)
                status_msg = f"kept:{prev_version}" if prev_ok else "failed"
                now = self._record_check(status_msg)
                return {
                    "ok": False,
                    "previous_version": prev_version or None,
                    "current_version": prev_version or None,
                    "updated": False,
                    "rolled_back": bool(prev_ok),
                    "error": f"스테이징 검증 실패 (기존 버전 유지): {verify_err}",
                    "last_checked_at": now,
                    "last_update_status": status_msg,
                }

            # Atomic directory swap: live -> backup, staging -> live, delete backup.
            os.rename(venv_dir, backup_dir)
            try:
                os.rename(staging_dir, venv_dir)
            except OSError:
                os.rename(backup_dir, venv_dir)
                raise
            shutil.rmtree(backup_dir, ignore_errors=True)

            changed = bool(new_version and new_version != prev_version)
            status_msg = f"updated:{new_version}" if changed else f"up_to_date:{new_version}"
            now = self._record_check(status_msg)
            return {
                "ok": True,
                "previous_version": prev_version or None,
                "current_version": new_version,
                "updated": changed,
                "rolled_back": False,
                "error": None,
                "last_checked_at": now,
                "last_update_status": status_msg,
            }
        except Exception as exc:
            shutil.rmtree(staging_dir, ignore_errors=True)
            if backup_dir.exists() and not venv_dir.exists():
                try:
                    os.rename(backup_dir, venv_dir)
                except OSError:
                    pass
            logger.warning("Staged yt-dlp update failed, falling back: %s", exc)
            return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
_TRACKING_PARAMS = {"si", "feature", "pp", "ab_channel", "themeRefresh"}


def canonical_download_url(url: str, allow_playlist: bool = False) -> str:
    """Canonical key for duplicate detection.

    YouTube watch / youtu.be / shorts / embed / live links for the same video map to
    one key. When playlist mode is on and a list id is present, the playlist id is
    part of the key. Other sites keep scheme/host/path and query minus tracking params.
    """
    raw = (url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw
    host = (parsed.hostname or "").lower().rstrip(".")
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    if is_youtube_url(raw):
        parts = [p for p in parsed.path.split("/") if p]
        video_id = ""
        if host == "youtu.be" and parts:
            video_id = parts[0]
        elif parts and parts[0] == "watch":
            video_id = (query.get("v") or [""])[0]
        elif len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
            video_id = parts[1]
        list_id = (query.get("list") or [""])[0]
        if allow_playlist and list_id:
            return f"youtube:list:{list_id}"
        if video_id and _YT_ID_RE.match(video_id):
            return f"youtube:{video_id}"
        if list_id:
            return f"youtube:list:{list_id}"
    kept = sorted(
        (k, v)
        for k, vals in query.items()
        if k not in _TRACKING_PARAMS and not k.lower().startswith("utm_")
        for v in vals
    )
    path = parsed.path.rstrip("/") or "/"
    scheme = (parsed.scheme or "https").lower()
    return urllib.parse.urlunsplit((scheme, host, path, urllib.parse.urlencode(kept), ""))


def download_quality_key(preset: str, opts: dict[str, Any]) -> str:
    """Preset/resolution identity: same URL with a different preset or quality is not a duplicate."""
    preset = str(preset or "best")
    bits = [preset]
    if preset in ("mp3", "audio_best"):
        bits.append(str(opts.get("audio_bitrate") or "192k") if preset == "mp3" else "")
    else:
        bits.append(str(opts.get("container") or "auto"))
        bits.append(str(opts.get("video_codec") or "auto"))
    bits.append("playlist" if opts.get("allow_playlist") else "single")
    if opts.get("allow_playlist"):
        bits.append(str(opts.get("max_items") or "all"))
        bits.append(str(opts.get("playlist_items") or ""))
    return "|".join(bits)


def make_dedup_key(url: str, preset: str, options_json: str | dict[str, Any]) -> str:
    """Precomputed duplicate key stored on download_jobs.dedup_key."""
    if isinstance(options_json, dict):
        opts = options_json
    else:
        try:
            opts = json.loads(options_json or "{}")
        except json.JSONDecodeError:
            opts = {}
    if not isinstance(opts, dict):
        opts = {}
    url_key = canonical_download_url(url, bool(opts.get("allow_playlist")))
    return url_key + "\x1f" + download_quality_key(preset, opts)


def _find_duplicate_job(con: Any, owner_id: int, dedup_key: str) -> Optional[Any]:
    """Indexed lookup: queued/active job, or done job whose media still exists outside trash."""
    rows = con.execute(
        "SELECT * FROM download_jobs WHERE owner_id = ? AND dedup_key = ? "
        "AND status IN ('queued','paused','sleeping','downloading','ingesting','done') "
        "ORDER BY created_at DESC",
        (owner_id, dedup_key),
    ).fetchall()
    for row in rows:
        if str(row["status"]) == "done":
            try:
                media_ids = json.loads(row["media_ids_json"] or "[]")
            except json.JSONDecodeError:
                media_ids = []
            if not media_ids:
                continue
            placeholders = ",".join("?" for _ in media_ids)
            alive = con.execute(
                f"SELECT 1 FROM media_items WHERE owner_id = ? AND deleted_at IS NULL AND id IN ({placeholders}) LIMIT 1",
                [owner_id, *[str(m) for m in media_ids]],
            ).fetchone()
            if alive is None:
                continue
        return row
    return None


def _serialize_job(row: Any) -> dict[str, Any]:
    try:
        options = json.loads(row["options_json"] or "{}")
    except json.JSONDecodeError:
        options = {}
    try:
        media_ids = json.loads(row["media_ids_json"] or "[]")
    except json.JSONDecodeError:
        media_ids = []
    return {
        "id": str(row["id"]),
        "url": str(row["url"]),
        "preset": str(row["preset"]),
        "options": options,
        "collection_id": row["collection_id"],
        "status": str(row["status"]),
        "progress_pct": float(row["progress_pct"] or 0.0),
        "speed_text": str(row["speed_text"] or ""),
        "eta_text": str(row["eta_text"] or ""),
        "title": str(row["title"] or ""),
        "format_label": str(row["format_label"] or ""),
        "media_ids": media_ids,
        "error_message": str(row["error_message"] or ""),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _sanitize_source_name(name: str) -> str:
    """Strip leading dots/spaces so dot-prefixed download titles never look like hidden files."""
    p = Path(name)
    ext = p.suffix
    stem = p.stem.lstrip(". ").strip()
    if not stem:
        stem = "download"
    return f"{stem}{ext}"


def _collect_downloaded_files(out_dir: Path) -> list[Path]:
    files: list[Path] = []
    for child in sorted(out_dir.rglob("*")):
        if child.is_symlink() or not child.is_file():
            continue
        rel_parts = child.relative_to(out_dir).parts
        # Skip files inside hidden subdirectories (e.g. .temp/), but allow dot-leading media filenames
        # in the private per-job output directory.
        if any(part.startswith(".") for part in rel_parts[:-1]):
            continue
        if child.name.lower().endswith(IGNORED_SUFFIXES):
            continue
        if child.suffix.lower() in ALLOWED_EXTS:
            files.append(child)
    return files



class DownloadWorker:
    """Concurrent yt-dlp download runner with dynamic concurrency, smart YouTube pacing & 429 backoff."""

    def __init__(
        self,
        settings: Settings,
        master_key: bytes | None,
        *,
        runner: Callable[..., None] | None = None,
        url_resolver: Callable[..., list[Any]] | None = None,
        now_fn: Callable[[], float] | None = None,
        cooldown_schedule: tuple[float, ...] = (60.0, 180.0, 600.0),
    ) -> None:
        self.settings = settings
        self.master_key = master_key
        self.engine = YtdlpEngineManager(settings)
        self._custom_runner = runner
        self._url_resolver = url_resolver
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
        with self._lock:
            rem = self._yt_cooldown_until - self._now_fn()
            return max(0.0, rem)

    def _record_youtube_rate_limit(self) -> float:
        with self._lock:
            idx = min(self._yt_backoff_step, len(self._cooldown_schedule) - 1)
            delay = float(self._cooldown_schedule[idx])
            self._yt_backoff_step = min(self._yt_backoff_step + 1, len(self._cooldown_schedule))
            self._yt_cooldown_until = self._now_fn() + delay
            return delay

    def _clear_youtube_rate_limit(self) -> None:
        with self._lock:
            self._yt_backoff_step = 0
            self._yt_cooldown_until = 0.0

    def set_runner(self, runner: Callable[..., None] | None) -> None:
        self._custom_runner = runner

    def set_url_resolver(self, resolver: Callable[..., list[Any]] | None) -> None:
        self._url_resolver = resolver

    def start(self) -> None:
        cleanup_stale_ram_roots()
        self._stop_event.clear()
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

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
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
        if url_info["kind"] == "channel" and "allow_playlist" not in (options or {}):
            opts["allow_playlist"] = True

        with db_conn(self.settings.db_path) as con:
            enforce_user_quota(con, owner_id, incoming_bytes=0)
            if collection_id:
                owned = find_owned_collection(con, owner_id, collection_id)
                if owned is None:
                    raise HTTPException(status_code=404, detail="선택한 컬렉션을 찾을 수 없습니다.")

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
        with db_conn(self.settings.db_path) as con:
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
    ) -> dict[str, Any]:
        lim = max(1, min(200, int(limit)))
        off = max(0, int(offset))
        st_filter = (status or "all").strip().lower()
        if st_filter not in ("all", "active", "history"):
            raise HTTPException(status_code=422, detail="status는 all, active, history 중 하나여야 합니다.")

        with db_conn(self.settings.db_path) as con:
            counts_row = con.execute(
                "SELECT "
                "  SUM(CASE WHEN status IN ('queued','paused','sleeping','downloading','ingesting') THEN 1 ELSE 0 END) AS active_count, "
                "  SUM(CASE WHEN status = 'paused' THEN 1 ELSE 0 END) AS paused_count, "
                "  SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS completed_count, "
                "  SUM(CASE WHEN status IN ('failed','canceled') THEN 1 ELSE 0 END) AS failed_count, "
                "  SUM(CASE WHEN status IN ('done','failed','canceled') THEN 1 ELSE 0 END) AS total_history, "
                "  COUNT(*) AS total_count "
                "FROM download_jobs WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()

            if st_filter == "active":
                where_sql = "owner_id = ? AND status IN ('queued','paused','sleeping','downloading','ingesting')"
                total_for_view = int(counts_row["active_count"] or 0)
            elif st_filter == "history":
                where_sql = "owner_id = ? AND status IN ('done','failed','canceled')"
                total_for_view = int(counts_row["total_history"] or 0)
            else:
                where_sql = "owner_id = ?"
                total_for_view = int(counts_row["total_count"] or 0)

            rows = con.execute(
                f"SELECT * FROM download_jobs WHERE {where_sql} "
                "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (owner_id, lim, off),
            ).fetchall()

        serialized = [_serialize_job(r) for r in rows]
        active_count = int(counts_row["active_count"] or 0)
        completed_count = int(counts_row["completed_count"] or 0)
        failed_count = int(counts_row["failed_count"] or 0)
        total_history = int(counts_row["total_history"] or 0)
        total_count = int(counts_row["total_count"] or 0)

        return {
            "jobs": serialized,
            "items": serialized,
            "active_count": active_count,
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
        with db_conn(self.settings.db_path) as con:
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
        with db_conn(self.settings.db_path) as con:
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
            delay = self._sleep_delay_for(attempts, retry_after)
            wake_at = datetime.fromtimestamp(time.time() + delay, timezone.utc).isoformat(timespec="seconds")
            con.execute(
                "UPDATE download_jobs SET status = 'sleeping', pause_reason = 'auto_rate_limit', "
                "sleep_attempts = ?, wake_at = ?, speed_text = '', eta_text = '', error_message = ?, updated_at = ? "
                "WHERE id = ?",
                (
                    attempts,
                    wake_at,
                    "YouTube 속도 제한(429)으로 잠시 휴식 중입니다. 시간이 지나면 1개를 먼저 시험해 보고 다시 시작합니다.",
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

    def wake_due_canary(self) -> Optional[str]:
        """Wake exactly ONE sleeping job (canary) whose wake_at has passed."""
        with self._lock:
            if self._canary_job_id is not None:
                return None
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with db_conn(self.settings.db_path) as con:
            row = con.execute(
                "SELECT id, owner_id, url, preset, options_json, collection_id FROM download_jobs "
                "WHERE status = 'sleeping' AND (wake_at IS NULL OR wake_at <= ?) "
                "ORDER BY wake_at ASC, created_at ASC LIMIT 1",
                (now_iso,),
            ).fetchone()
            if row is None:
                return None
            jid = str(row["id"])
            owner = int(row["owner_id"])
            with self._lock:
                if owner in self._paused_users:
                    return None
                self._canary_job_id = jid
                self._canary_verified = False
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
        self._wake_remaining_sleeping()

    def _canary_finished(self, job_id: str, success: bool) -> None:
        with self._lock:
            if self._canary_job_id != job_id:
                return
            verified = self._canary_verified or success
            self._canary_job_id = None
            self._canary_verified = False
        if verified:
            self._wake_remaining_sleeping(reset_backoff=True)

    def _wake_remaining_sleeping(self, reset_backoff: bool = False) -> None:
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT id, owner_id, url, preset, options_json, collection_id FROM download_jobs "
                "WHERE status = 'sleeping' ORDER BY created_at ASC"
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
            with self._lock:
                self._canary_job_id = None
            self._sleep_for_rate_limit(owner_id, job_id)
            return
        # canceled or otherwise ended: release canary role so another can be tried
        with self._lock:
            self._canary_job_id = None
            self._canary_verified = False

    def pause_all(self, owner_id: int) -> dict[str, Any]:
        """Pause all queued/downloading jobs for owner_id and block new dispatches."""
        now = utc_now_iso()
        with db_conn(self.settings.db_path) as con:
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
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT id, url, preset, options_json, collection_id "
                "FROM download_jobs WHERE owner_id = ? AND status IN ('paused', 'sleeping') "
                "ORDER BY created_at ASC, id ASC",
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
        with db_conn(self.settings.db_path) as con:
            con.execute("BEGIN IMMEDIATE")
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
        with db_conn(self.settings.db_path) as con:
            con.execute("BEGIN IMMEDIATE")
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
                "UPDATE download_jobs SET status = 'queued', error_message = '', pause_reason = NULL, "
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

    def retry_failed(self, owner_id: int) -> list[dict[str, Any]]:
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
            except HTTPException:
                break
        return created

    def cancel(self, owner_id: int, job_id: str) -> dict[str, Any]:
        with db_conn(self.settings.db_path) as con:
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
        return self.enqueue(
            owner_id=owner_id,
            url=url,
            preset=preset,
            options=opts,
            collection_id=collection_id,
        )

    def delete(self, owner_id: int, job_id: str) -> None:
        with db_conn(self.settings.db_path) as con:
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
        with db_conn(self.settings.db_path) as con:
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
            self._pending_by_user.setdefault(owner_id, []).append(
                (job_id, owner_id, url, preset, opts, collection_id, url_info)
            )
            self._slot_cond.notify_all()
        self._ensure_dispatch_thread()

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
                    jobs.pop(0)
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
        py_path, _ = resolve_ytdlp_python(self.settings)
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
        proc = subprocess.Popen(
            cmd,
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
                msg = last_err_line or f"yt-dlp가 오류 코드 {rc}로 종료되었습니다."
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
        job_tmpdir = make_download_staging_dir(self.settings, prefix="vp-dl-")
        out_dir = job_tmpdir / "out"
        out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        cookies_path: Path | None = None
        acquired_slot = False
        acquired_yt_sem = False
        try:
            if not slot_acquired:
                if not self._acquire_run_slot(owner_id, job_id):
                    return
            acquired_slot = True
            if self._is_canceled(job_id) or self._is_paused(job_id):
                return

            if self.master_key is None:
                raise RuntimeError("볼트가 잠겨 있어 다운로드를 암호화할 수 없습니다.")

            # Smart YouTube 429 cooldown check
            if url_info.get("is_youtube") and options.get("smart_pacing", True):
                rem = self.get_youtube_cooldown_remaining()
                with self._lock:
                    is_canary = self._canary_job_id == job_id
                # The canary is the probe itself, so it must run even while the cooldown is active.
                if rem > 0 and not is_canary:
                    self._auto_pause_for_rate_limit(owner_id, job_id)
                    return

            use_yt_batch = self._should_use_youtube_batch_pacing(url_info, options)
            if use_yt_batch:
                self._yt_batch_sem.acquire()
                acquired_yt_sem = True
                if self._is_canceled(job_id) or self._is_paused(job_id):
                    return

            if use_yt_batch:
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
            with db_conn(self.settings.db_path) as con:
                cur = con.execute(
                    "UPDATE download_jobs SET status = 'downloading', progress_pct = 1.0, updated_at = ? "
                    "WHERE id = ? AND status NOT IN ('paused', 'canceled')",
                    (utc_now_iso(), job_id),
                )
            if cur.rowcount == 0 or self._is_paused(job_id) or self._is_canceled(job_id):
                return

            if options.get("use_cookies"):
                cookies_path = materialize_user_cookies(
                    self.settings, self.master_key, owner_id, job_tmpdir
                )
                if cookies_path is not None:
                    with self._lock:
                        self._cookie_paths[job_id] = cookies_path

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
                # ALWAYS delete decrypted cookies immediately after yt-dlp finishes.
                self._unlink_job_cookies(job_id)
                if cookies_path is not None:
                    cookies_path.unlink(missing_ok=True)
                    cookies_path = None

            if self._is_canceled(job_id) or self._is_paused(job_id):
                return

            if url_info.get("is_youtube"):
                self._clear_youtube_rate_limit()

            if disk_space_low(self.settings.vault_dir):
                raise RuntimeError(DISK_LOW_MESSAGE)

            files = _collect_downloaded_files(out_dir)
            if not files:
                raise RuntimeError("다운로드된 미디어 파일이 없습니다.")

            self._update_job(job_id, status="ingesting", progress_pct=96.0, speed_text="", eta_text="")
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
                if self._on_media_ingested is not None:
                    try:
                        self._on_media_ingested(mid, owner_id)
                    except Exception:
                        pass

                with db_conn(self.settings.db_path) as con:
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
                if url_info.get("is_youtube") and _is_rate_limit_error(raw_msg):
                    self._record_youtube_rate_limit()
                    self._sleep_for_rate_limit(owner_id, job_id, _parse_retry_after(raw_msg))
                    return
                else:
                    msg = sanitize_ingest_error(raw_msg)[:240]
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
            shutil.rmtree(job_tmpdir, ignore_errors=True)
            if acquired_yt_sem:
                self._yt_batch_sem.release()
            if acquired_slot:
                self._release_run_slot(owner_id, job_id)
            with self._lock:
                self._canceled.discard(job_id)
                self._queued_by_user.get(owner_id, set()).discard(job_id)
                self._active_yt_jobs.discard(job_id)
