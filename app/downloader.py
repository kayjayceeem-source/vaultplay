"""Plug-and-replace yt-dlp download engine, SSRF guard, and verify-before-activate updater.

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
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from fastapi import HTTPException

from .auth import utc_now_iso
from .config import Settings, make_private_tempdir
from .db import db_conn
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
    get_app_setting,
    get_ytdlp_auto_update_enabled,
    set_app_setting,
)
from .upload_collections import (
    ensure_named_collection,
    find_owned_collection,
    link_media_to_collection,
)

logger = logging.getLogger("vaultplay.downloader")

DEFAULT_ISOLATED_YTDLP_PYTHON = Path("/opt/vaultplay/ytdlp-venv/bin/python")
DOWNLOAD_COLLECTION_NAME = "다운로드"

VALID_PRESETS = ("best", "1080p", "720p", "mp3")
VALID_AUDIO_BITRATES = ("320k", "192k", "128k")
VALID_CONTAINERS = ("auto", "mp4")

_PROGRESS_RE = re.compile(
    r"[download]s+(d+(?:.d+)?)%"
    r"(?:.*?sats+(S+))?"
    r"(?:.*?sETAs+(S+))?"
)
_DEST_RE = re.compile(r"[(?:download|ExtractAudio|Merger)]s+Destination:s+(.+)")

_FORBIDDEN_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})


class URLValidationError(ValueError):
    """Raised when a download URL fails scheme, syntax, or SSRF checks."""


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    )


def validate_download_url(
    raw_url: str,
    *,
    resolver: Callable[..., list[Any]] | None = None,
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

    # Direct IP literal check before DNS lookup.
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        if _is_forbidden_ip(host):
            raise URLValidationError("내부 네트워크 IP 주소는 다운로드할 수 없습니다.")
        return url

    port = parsed.port or (443 if scheme == "https" else 80)
    resolve_fn = resolver or socket.getaddrinfo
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
    return url


def normalize_options(preset: str, options: dict[str, Any] | None) -> dict[str, Any]:
    raw = options or {}
    audio_bitrate = str(raw.get("audio_bitrate") or "192k").strip().lower()
    if audio_bitrate not in VALID_AUDIO_BITRATES:
        audio_bitrate = "192k"
    container = str(raw.get("container") or "auto").strip().lower()
    if container not in VALID_CONTAINERS:
        container = "auto"
    allow_playlist = bool(raw.get("allow_playlist", False))
    return {
        "audio_bitrate": audio_bitrate,
        "container": container,
        "allow_playlist": allow_playlist,
    }


def format_label_for(preset: str, options: dict[str, Any]) -> str:
    if preset == "mp3":
        return f"MP3 {options.get('audio_bitrate', '192k')}"
    c = " MP4" if options.get("container") == "mp4" else ""
    if preset == "1080p":
        return f"1080p{c or ' 영상'}"
    if preset == "720p":
        return f"720p{c or ' 영상'}"
    return f"최고 화질{c}"


def resolve_ytdlp_python(settings: Settings) -> tuple[Path, bool]:
    """Return (python_executable, is_isolated_venv) for running yt-dlp."""
    app_py = Path(sys.executable).resolve()
    if settings.ytdlp_python is not None:
        candidate = settings.ytdlp_python
        try:
            isolated = candidate.resolve() != app_py
        except OSError:
            isolated = True
        return candidate, isolated
    if DEFAULT_ISOLATED_YTDLP_PYTHON.exists():
        return DEFAULT_ISOLATED_YTDLP_PYTHON, True
    return Path(sys.executable), False


def build_ytdlp_command(
    python_path: Path,
    url: str,
    out_dir: Path,
    preset: str,
    options: dict[str, Any],
) -> list[str]:
    """Build hardened yt-dlp argv list (shell=False, no --download-archive)."""
    opts = normalize_options(preset, options)
    out_tpl = str(out_dir / "%(title).120B [%(id)s].%(ext)s")
    cmd = [
        str(python_path),
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--no-exec",
        "--restrict-filenames",
        "--no-write-playlist-metafiles",
        "--newline",
        "--progress",
        "--no-overwrites",
        "-o",
        out_tpl,
    ]
    if opts["allow_playlist"]:
        cmd.extend(["--yes-playlist", "--playlist-end", "50"])
    else:
        cmd.append("--no-playlist")

    if preset == "mp3":
        cmd.extend([
            "-x",
            "--audio-format",
            "mp3",
            "--audio-quality",
            opts["audio_bitrate"],
            "--add-metadata",
        ])
    else:
        if preset == "1080p":
            fmt = "bv*[height<=1080]+ba/b[height<=1080]/best"
        elif preset == "720p":
            fmt = "bv*[height<=720]+ba/b[height<=720]/best"
        else:
            fmt = "bv*+ba/b"
        cmd.extend(["-f", fmt])
        if opts["container"] == "mp4":
            cmd.extend(["--merge-output-format", "mp4"])

    cmd.extend(["--", url])
    return cmd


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

        h_proc = subprocess.run(
            [str(python_path), "-m", "yt_dlp", "--ignore-config", "--no-exec", "--help"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if h_proc.returncode != 0:
            err = (h_proc.stderr or "CLI 플래그 점검 실패").strip()[:200]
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


def _collect_downloaded_files(out_dir: Path) -> list[Path]:
    files: list[Path] = []
    for child in sorted(out_dir.rglob("*")):
        if child.is_symlink() or not child.is_file():
            continue
        if child.name.startswith("."):
            continue
        if child.name.lower().endswith(IGNORED_SUFFIXES):
            continue
        if child.suffix.lower() in ALLOWED_EXTS:
            files.append(child)
    return files


class DownloadWorker:
    """Concurrent yt-dlp download runner with quota enforcement and seamless idle auto-update."""

    def __init__(
        self,
        settings: Settings,
        master_key: bytes,
        *,
        runner: Callable[..., None] | None = None,
        url_resolver: Callable[..., list[Any]] | None = None,
    ) -> None:
        self.settings = settings
        self.master_key = master_key
        self.engine = YtdlpEngineManager(settings)
        self._custom_runner = runner
        self._url_resolver = url_resolver
        self._lock = threading.Lock()
        self._procs: dict[str, subprocess.Popen] = {}
        self._canceled: set[str] = set()
        self._active_by_user: dict[int, set[str]] = {}
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, settings.download_workers),
            thread_name_prefix="kp-dl",
        )
        self._stop_event = threading.Event()
        self._auto_thread: threading.Thread | None = None

    def set_runner(self, runner: Callable[..., None] | None) -> None:
        self._custom_runner = runner

    def set_url_resolver(self, resolver: Callable[..., list[Any]] | None) -> None:
        self._url_resolver = resolver

    def start(self) -> None:
        self._stop_event.clear()
        # Only run background auto-update when enable_worker is True and interval > 0.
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
        with self._lock:
            procs = list(self._procs.values())
        for proc in procs:
            self._terminate_proc(proc)
        if self._auto_thread is not None and self._auto_thread.is_alive():
            self._auto_thread.join(timeout=timeout)
        self._pool.shutdown(wait=False, cancel_futures=True)

    def active_count(self) -> int:
        with self._lock:
            return sum(len(s) for s in self._active_by_user.values())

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
        """Run a seamless yt-dlp update if enabled, idle (0 active jobs), and interval elapsed."""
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
    ) -> dict[str, Any]:
        if preset not in VALID_PRESETS:
            raise HTTPException(status_code=422, detail="지원하지 않는 다운로드 프리셋입니다.")
        try:
            clean_url = validate_download_url(url, resolver=self._url_resolver)
        except URLValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        opts = normalize_options(preset, options)
        target_col = (collection_id or "").strip() or None

        with db_conn(self.settings.db_path) as con:
            if target_col is not None:
                if find_owned_collection(con, owner_id, target_col) is None:
                    raise HTTPException(status_code=404, detail="컬렉션을 찾을 수 없습니다.")
            enforce_user_quota(con, owner_id, 0)

        job_id = uuid.uuid4().hex
        with self._lock:
            user_active = self._active_by_user.setdefault(owner_id, set())
            if len(user_active) >= self.settings.max_user_download_jobs:
                raise HTTPException(
                    status_code=429,
                    detail=f"동시 다운로드는 최대 {self.settings.max_user_download_jobs}개까지 가능합니다.",
                )
            user_active.add(job_id)

        now = utc_now_iso()
        fmt_label = format_label_for(preset, opts)
        try:
            with db_conn(self.settings.db_path) as con:
                con.execute(
                    "INSERT INTO download_jobs "
                    "(id, owner_id, url, preset, options_json, collection_id, status, "
                    " progress_pct, speed_text, eta_text, title, format_label, "
                    " media_ids_json, error_message, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'queued', 0, '', '', '', ?, '[]', '', ?, ?)",
                    (
                        job_id,
                        owner_id,
                        clean_url,
                        preset,
                        json.dumps(opts, ensure_ascii=False),
                        target_col,
                        fmt_label,
                        now,
                        now,
                    ),
                )
                row = con.execute("SELECT * FROM download_jobs WHERE id = ?", (job_id,)).fetchone()
            self._pool.submit(self._run_job, job_id, owner_id, clean_url, preset, opts, target_col)
            return _serialize_job(row)
        except Exception:
            with self._lock:
                self._active_by_user.get(owner_id, set()).discard(job_id)
            raise

    def list_jobs(self, owner_id: int, limit: int = 100) -> list[dict[str, Any]]:
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT * FROM download_jobs WHERE owner_id = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (owner_id, max(1, min(limit, 200))),
            ).fetchall()
        return [_serialize_job(r) for r in rows]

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

        with self._lock:
            self._canceled.add(job_id)
            proc = self._procs.get(job_id)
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

    def _run_subprocess_download(
        self,
        job_id: str,
        url: str,
        preset: str,
        options: dict[str, Any],
        out_dir: Path,
    ) -> None:
        py_path, _ = resolve_ytdlp_python(self.settings)
        cmd = build_ytdlp_command(py_path, url, out_dir, preset, options)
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

        started = time.monotonic()
        last_push = 0.0
        last_err_line = ""
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if self._is_canceled(job_id) or self._stop_event.is_set():
                    self._terminate_proc(proc)
                    return
                if time.monotonic() - started > self.settings.download_timeout_sec:
                    self._terminate_proc(proc)
                    raise TimeoutError("다운로드 제한 시간을 초과했습니다.")
                line = raw_line.strip()
                if not line:
                    continue
                if "ERROR:" in line:
                    last_err_line = line
                m_dest = _DEST_RE.search(line)
                if m_dest:
                    title_guess = Path(m_dest.group(1).strip()).stem
                    if title_guess:
                        self._update_job(job_id, title=title_guess[:200])
                m_prog = _PROGRESS_RE.search(line)
                if m_prog:
                    now_t = time.monotonic()
                    if now_t - last_push >= 0.4:
                        last_push = now_t
                        pct = min(99.0, max(0.0, float(m_prog.group(1))))
                        spd = m_prog.group(2) or ""
                        eta = m_prog.group(3) or ""
                        self._update_job(
                            job_id,
                            progress_pct=pct,
                            speed_text=spd[:40],
                            eta_text=eta[:40],
                        )
            rc = proc.wait(timeout=30)
            if self._is_canceled(job_id):
                return
            if rc != 0:
                detail = sanitize_ingest_error(last_err_line or f"yt-dlp 종료 코드 {rc}")[:240]
                raise RuntimeError(detail)
        finally:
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
    ) -> None:
        job_tmpdir = make_private_tempdir(self.settings, "vp-dl-")
        out_dir = Path(job_tmpdir)
        try:
            if self._is_canceled(job_id):
                return
            self._update_job(job_id, status="downloading", progress_pct=1.0)

            if self._custom_runner is not None:
                def _report(pct: float, title: str = "", speed: str = "", eta: str = "") -> None:
                    upd: dict[str, Any] = {"progress_pct": min(99.0, max(0.0, float(pct)))}
                    if title:
                        upd["title"] = title[:200]
                    if speed:
                        upd["speed_text"] = speed[:40]
                    if eta:
                        upd["eta_text"] = eta[:40]
                    self._update_job(job_id, **upd)

                self._custom_runner(
                    job_id=job_id,
                    url=url,
                    preset=preset,
                    options=options,
                    out_dir=out_dir,
                    is_canceled=lambda: self._is_canceled(job_id),
                    report_progress=_report,
                )
            else:
                self._run_subprocess_download(job_id, url, preset, options, out_dir)

            if self._is_canceled(job_id):
                return

            files = _collect_downloaded_files(out_dir)
            if not files:
                raise RuntimeError("다운로드된 미디어 파일이 없습니다.")

            self._update_job(job_id, status="ingesting", progress_pct=96.0, speed_text="", eta_text="")
            media_ids: list[str] = []
            first_title = ""

            for src_file in files:
                if self._is_canceled(job_id):
                    return
                fsize = src_file.stat().st_size
                if fsize <= 0:
                    continue
                sha256_hex = _sha256_file(src_file)
                existing_id = find_duplicate_by_source_sha256(
                    self.settings.db_path, owner_id, sha256_hex
                )
                if existing_id is not None:
                    mid = existing_id
                else:
                    with db_conn(self.settings.db_path) as con:
                        enforce_user_quota(con, owner_id, fsize)
                    mid = encrypt_and_register_video(
                        settings=self.settings,
                        master_key=self.master_key,
                        owner_id=owner_id,
                        src_path=src_file,
                        source_name=src_file.name,
                        file_size=fsize,
                        sha256_hex=sha256_hex,
                        default_channel="다운로드",
                        job_id=None,
                    )
                if not first_title:
                    first_title = src_file.stem[:200]
                media_ids.append(mid)
                with db_conn(self.settings.db_path) as con:
                    con.execute("BEGIN IMMEDIATE")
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
            if not self._is_canceled(job_id):
                self._update_job(
                    job_id,
                    status="failed",
                    speed_text="",
                    eta_text="",
                    error_message=str(exc.detail)[:240],
                )
        except Exception as exc:
            if not self._is_canceled(job_id):
                self._update_job(
                    job_id,
                    status="failed",
                    speed_text="",
                    eta_text="",
                    error_message=sanitize_ingest_error(str(exc))[:240],
                )
        finally:
            shutil.rmtree(job_tmpdir, ignore_errors=True)
            with self._lock:
                self._canceled.discard(job_id)
                self._active_by_user.get(owner_id, set()).discard(job_id)
