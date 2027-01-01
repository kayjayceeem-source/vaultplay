"""Download URL validation (SSRF guard), yt-dlp argv builder, disk guard, dedup helpers, and engine updater."""

from __future__ import annotations

import hashlib
from contextlib import ExitStack
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import urllib.parse
import uuid

from fastapi import HTTPException
from pathlib import Path
from typing import Any, Callable, Optional

from .auth import utc_now_iso
from .config import Settings, auto_worker_defaults

_AUTO_WORKERS = auto_worker_defaults()
from .db import db_conn
from .engine_packages import gallery_dl_ok, gallery_dl_version, install_args, restore_gallery_dl  # installs "yt-dlp[default]" and gallery-dl
from .downloader_options import (
    HEIGHT_BY_PRESET,
    is_youtube_url,
    normalize_options,
)
from .ingest import ALLOWED_EXTS, IGNORED_SUFFIXES, sanitize_ingest_error
from .quotas import (
    SETTING_YTDLP_LAST_CHECKED,
    SETTING_YTDLP_LAST_STATUS,
    get_app_setting,
    get_ytdlp_auto_update_enabled,
    set_app_setting,
)
from .ytdlp_guard import is_forbidden_ip as _guard_is_forbidden_ip
from .download_errors import is_tool_process_failure, tool_unavailable
from .ytdlp_venv import (
    ProtectedVenvError, UnsafeInterpreterError, check_existing_venv,
    UpdateInProgressError, ensure_update_allowed, relocate_venv, select_base_python,
    venv_update_lock,
)

logger = logging.getLogger("vaultplay.downloader")

_RETRY_AFTER_RE = re.compile(r"retry[- ]after\s*[:=]?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_YTDLP_GUARD_SCRIPT = Path(__file__).resolve().with_name("ytdlp_guard.py")
DEFAULT_MIN_FREE_DISK_BYTES = 5 * 1024 ** 3
_SMOKE_PRESETS: tuple[tuple[str, dict[str, Any], bool], ...] = (
    ("1080p", {}, False),
    ("mp3", {"embed_metadata": True}, False),
    ("720p", {"allow_playlist": True, "embed_subs": True, "sponsorblock": "sponsor"}, True),
)
_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
_TRACKING_PARAMS = {"si", "feature", "pp", "ab_channel", "themeRefresh"}


def resolve_ytdlp_python(*args: Any, **kwargs: Any) -> Any:
    from .hooks import call_hook
    fn = call_hook("get_resolve_ytdlp_python")
    if fn is not None:
        return fn(*args, **kwargs)
    import sys
    return sys.executable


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

    try:
        parsed = urllib.parse.urlsplit(url)
        parsed_host = parsed.hostname
    except ValueError as exc:
        raise URLValidationError("올바른 URL을 입력해 주세요.") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise URLValidationError("http:// 또는 https:// 링크만 다운로드할 수 있습니다.")
    if parsed.username is not None or parsed.password is not None:
        raise URLValidationError("인증 정보가 포함된 URL은 허용되지 않습니다.")

    host = (parsed_host or "").strip().lower().rstrip(".")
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
        except (OSError, UnicodeError) as exc:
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


def _codec_filter_clause(video_codec: str) -> str:
    if video_codec == "h264":
        return "[vcodec^=avc1]"
    if video_codec == "vp9":
        return "[vcodec^=vp9]"
    if video_codec == "av1":
        return "[vcodec^=av01]"
    return ""


def _parse_retry_after(text: str) -> float | None:
    """Extract Retry-After seconds from an error message if present."""
    m = _RETRY_AFTER_RE.search(text or "")
    return float(m.group(1)) if m else None


def _is_rate_limit_error(text: str) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in _RATE_LIMIT_MARKERS)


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


def detect_js_runtime() -> str | None:
    """Detect available JS runtime (deno preferred, else node) for yt-dlp EJS challenge solving."""
    deno_bin = shutil.which("deno")
    if deno_bin:
        return f"deno:{deno_bin}"
    node_bin = shutil.which("node")
    if node_bin:
        return f"node:{node_bin}"
    return None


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
    existing_flags = set(extra)
    if "--js-runtimes" not in existing_flags:
        js_rt = detect_js_runtime()
        if js_rt:
            cmd.extend(["--js-runtimes", js_rt])
    if "--concurrent-fragments" not in existing_flags and "-N" not in existing_flags:
        cmd.extend(["--concurrent-fragments", "4"])
    if smart_pacing_sleep:
        # Lightweight inter-video pacing for YouTube bulk queues (no --sleep-requests per fragment!).
        if "--sleep-interval" not in existing_flags:
            cmd.extend(["--sleep-interval", "2"])
        if "--max-sleep-interval" not in existing_flags:
            cmd.extend(["--max-sleep-interval", "5"])
        if opts["embed_subs"] and preset not in ("mp3", "audio_best") and "--sleep-subtitles" not in existing_flags:
            cmd.extend(["--sleep-subtitles", "2"])

    if extra:
        cmd.extend(extra)

    cmd.extend(["--", url])
    return cmd


def smoke_check_ytdlp(python_path: Path, timeout: int = 15) -> tuple[bool, str, str]:
    """Verify yt-dlp responds to --version and hardened CLI flags without crashing."""
    try:
        if not python_path.exists():
            return False, "", str(tool_unavailable("smoke", "missing"))
        v_proc = subprocess.run(
            [str(python_path), "-m", "yt_dlp", "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if v_proc.returncode != 0:
            output = (v_proc.stderr or "") + chr(10) + (v_proc.stdout or "")
            if is_tool_process_failure(v_proc.returncode, output):
                return False, "", str(tool_unavailable("smoke", f"exit={v_proc.returncode}"))
            err = (v_proc.stderr or v_proc.stdout or "다운로드 엔진 버전 확인 실패").strip()[:200]
            return False, "", err
        version = (v_proc.stdout or "").strip().splitlines()[0].strip() if (v_proc.stdout or "").strip() else ""
        if not version:
            return False, "", "다운로드 엔진 버전 출력이 비어 있습니다."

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
                return False, version, "다운로드 엔진이 지원하지 않는 옵션이 포함되어 있습니다."
            h_proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if h_proc.returncode != 0:
                err = (h_proc.stderr or h_proc.stdout or "CLI 플래그 점검 실패").strip()[:200]
                return False, version, err
        return True, version, ""
    except subprocess.TimeoutExpired:
        return False, "", "다운로드 엔진 점검 시간이 초과되었습니다."
    except OSError as exc:
        return False, "", str(tool_unavailable("smoke", type(exc).__name__))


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
            return False, "다운로드 엔진 업데이트 시간이 초과되었습니다."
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
            raise HTTPException(status_code=409, detail="이미 다운로드 엔진 업데이트가 진행 중입니다.")

        self._updating = True
        process_locks = ExitStack()
        try:
            py_path, isolated = resolve_ytdlp_python(self.settings)
            try:
                ensure_update_allowed(self.settings, py_path)
            except ProtectedVenvError as exc:
                status = "blocked: production venv"
                logger.error("yt-dlp update blocked: %s", exc)
                now = self._record_check(status)
                return {
                    "ok": False,
                    "previous_version": None,
                    "current_version": None,
                    "updated": False,
                    "rolled_back": False,
                    "error": str(exc),
                    "last_checked_at": now,
                    "last_update_status": status,
                }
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
                    "error": "전용 다운로드 엔진 환경이 설정되지 않아 앱 본체 보호를 위해 업데이트를 건너뛰었습니다.",
                    "last_checked_at": now,
                    "last_update_status": "blocked: isolated venv required",
                }

            # Hold one inter-process lock across staging, in-place upgrade and rollback.
            try:
                process_locks.enter_context(venv_update_lock(py_path))
            except UpdateInProgressError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

            try:
                if pip_runner is None:
                    select_base_python()
            except UnsafeInterpreterError as exc:
                return self._blocked_interpreter(str(exc))

            prev_ok, prev_version, _ = checker(py_path)
            prev_gallery = gallery_dl_version(py_path)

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
            if pip_runner is None:
                try:
                    check_existing_venv(py_path)
                except UnsafeInterpreterError as exc:
                    return self._blocked_interpreter(str(exc))
            up_ok, up_err = runner(py_path, install_args())
            if up_ok:
                verify_ok, new_version, verify_err = checker(py_path)
                if verify_ok and smoke_checker is None and not gallery_dl_ok(py_path):
                    verify_ok = False
                    verify_err = "목록 도구를 실행할 수 없습니다."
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
                        restore_gallery_dl(runner, py_path, prev_gallery)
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
            process_locks.close()
            self._updating = False
            self._update_lock.release()

    def _blocked_interpreter(self, error: str) -> dict[str, Any]:
        status = "blocked: unsafe base interpreter"
        logger.warning("yt-dlp update blocked: unsafe base interpreter")
        now = self._record_check(status)
        return {
            "ok": False,
            "previous_version": None,
            "current_version": None,
            "updated": False,
            "rolled_back": False,
            "error": error,
            "last_checked_at": now,
            "last_update_status": status,
        }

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
                [select_base_python(), "-m", "venv", str(staging_dir)],
                capture_output=True,
                text=True,
                timeout=90,
            )
            if mk.returncode != 0:
                shutil.rmtree(staging_dir, ignore_errors=True)
                return None

            staged_py = staging_dir / "bin" / "python"
            up_ok, up_err = self._run_pip(staged_py, install_args())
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
            if verify_ok and checker is smoke_check_ytdlp and not gallery_dl_ok(staged_py):
                verify_ok = False
                verify_err = "목록 도구를 실행할 수 없습니다."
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

            # Scripts embed absolute paths; fix them before activating the new venv.
            relocate_venv(staging_dir, venv_dir)

            # Atomic directory swap: live -> backup, staging -> live, delete backup.
            os.rename(venv_dir, backup_dir)
            try:
                os.rename(staging_dir, venv_dir)
            except OSError:
                os.rename(backup_dir, venv_dir)
                raise

            # Verify the relocated entry points before discarding the previous venv.
            try:
                final_ok, final_version, final_err = checker(venv_dir / "bin" / "python")
                if final_ok and checker is smoke_check_ytdlp and not gallery_dl_ok(venv_dir / "bin" / "python"):
                    final_ok = False
                    final_err = "목록 도구를 실행할 수 없습니다."
                if final_ok:
                    for name in ("pip", "yt-dlp"):
                        script = venv_dir / "bin" / name
                        if script.exists():
                            probe = subprocess.run(
                                [str(script), "--version"],
                                capture_output=True,
                                text=True,
                                timeout=15,
                            )
                            if probe.returncode != 0:
                                final_ok = False
                                final_err = f"{name} 실행 파일을 확인할 수 없습니다."
                                break
            except Exception as exc:
                final_ok, final_version, final_err = False, "", type(exc).__name__

            if not final_ok:
                os.rename(venv_dir, staging_dir)
                os.rename(backup_dir, venv_dir)
                shutil.rmtree(staging_dir, ignore_errors=True)
                status_msg = f"kept:{prev_version}" if prev_ok else "failed"
                now = self._record_check(status_msg)
                return {
                    "ok": False,
                    "previous_version": prev_version or None,
                    "current_version": prev_version or None,
                    "updated": False,
                    "rolled_back": bool(prev_ok),
                    "error": f"이동 후 검증 실패 (기존 버전 복원): {final_err}",
                    "last_checked_at": now,
                    "last_update_status": status_msg,
                }
            new_version = final_version or new_version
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
    if host in ("instagram.com", "www.instagram.com"):
        from .instagram_listing import instagram_shortcode

        code = instagram_shortcode(raw)
        if code:
            return f"instagram:{code}"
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
        "batch_id": str(row["batch_id"]) if "batch_id" in row.keys() and row["batch_id"] else None,
        "queue_priority": int(row["queue_priority"] or 0) if "queue_priority" in row.keys() else 0,
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "wake_at": str(row["wake_at"]) if "wake_at" in row.keys() and row["wake_at"] else None,
        "pause_reason": str(row["pause_reason"]) if "pause_reason" in row.keys() and row["pause_reason"] else None,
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




# Public aliases for cross-module use
codec_filter_clause = _codec_filter_clause
collect_downloaded_files = _collect_downloaded_files
dir_size_bytes = _dir_size_bytes
find_duplicate_job = _find_duplicate_job
is_forbidden_ip = _is_forbidden_ip
is_rate_limit_error = _is_rate_limit_error
parse_retry_after = _parse_retry_after
sanitize_source_name = _sanitize_source_name
serialize_job = _serialize_job
sha256_file = _sha256_file
