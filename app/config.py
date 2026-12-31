"""Typed runtime configuration for VaultPlay."""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


APP_NAME = "KeepPlay"
APP_MARK = "KP"

COOKIE_SECURE_MODES = ("true", "false", "auto")
_TRUE_WORDS = ("1", "true", "yes", "on")
_FALSE_WORDS = ("0", "false", "no", "off")


def normalize_cookie_secure_mode(raw: str | None) -> str | None:
    """Map a VAULTPLAY_COOKIE_SECURE / --cookie-secure value to true|false|auto.

    Returns None when unset/blank. Unknown values keep the historical
    _env_bool behavior (treated as false).
    """
    if raw is None or not raw.strip():
        return None
    value = raw.strip().lower()
    if value == "auto":
        return "auto"
    if value in _TRUE_WORDS:
        return "true"
    return "false"


def _clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, value))


def auto_worker_defaults(cpu_count: int | None = None) -> dict[str, int]:
    """Cross-platform CPU-aware worker concurrency defaults (Linux, macOS, Windows).

    Scales up on workstation/server hosts (e.g. 24-thread Ryzen 9) while keeping
    strict upper caps so memory stays predictable and idle overhead stays zero.
    """
    cpus = max(1, int(cpu_count if cpu_count is not None else (os.cpu_count() or 4)))
    return {
        "ingest_workers": _clamp(max(4, cpus // 2), 2, 12),
        "edit_workers": _clamp(max(4, cpus // 3), 2, 12),
        "ffmpeg_threads": _clamp(max(2, cpus // 6), 2, 6),
        "proxy_workers": _clamp(max(2, cpus // 4), 2, 8),
        "download_workers": _clamp(max(4, cpus // 3), 2, 12),
        "max_user_download_jobs": _clamp(max(2, cpus // 6), 2, 6),
        "photo_edit_slots": _clamp(max(2, cpus // 4), 2, 8),
        "frame_extract_slots": _clamp(max(2, cpus // 4), 2, 8),
        "audio_extract_slots": _clamp(max(2, cpus // 4), 2, 8),
        "preview_hd_workers": _clamp(max(2, cpus // 6), 2, 4),
        "studio_workers": _clamp(max(2, cpus // 6), 2, 6),
        "studio_warmup_workers": _clamp(max(2, cpus // 6), 2, 4),
    }


@dataclass(frozen=True)
class Settings:
    """Immutable application settings loaded from environment variables."""

    db_path: Path
    inbox_dir: Path
    vault_dir: Path
    key_file: Path | None = None
    key_b64: str | None = None
    poll_interval_sec: float = 5.0
    stable_checks: int = 2
    cookie_secure: bool = False
    # v0.2.5: "true" | "false" | "auto". Empty derives from cookie_secure so
    # existing Settings(cookie_secure=...) callers keep their behavior.
    # "auto" decides per request (see auth.request_cookie_secure).
    cookie_secure_mode: str = ""
    bind_host: str = "127.0.0.1"
    bind_port: int = 8095
    session_ttl_sec: int = 7 * 24 * 3600
    enable_worker: bool = True
    # Honor CF-Connecting-IP only behind Cloudflare Tunnel + Access (loopback peer).
    trust_cf_connecting_ip: bool = False
    argon2_max_concurrency: int = 2
    # Separate high-concurrency worker pools for ingest and video editing.
    ingest_workers: int = 4
    edit_workers: int = 4
    ffmpeg_threads: int = 3
    ffmpeg_encoder: str = "auto"  # auto | nvenc | libx264
    # Direct-upload ceiling (M1). Larger bodies are rejected with HTTP 413.
    max_upload_bytes: int = 5 * 1024**3
    # Private scratch space for plaintext working copies (M1/L2). None means
    # "<vault_dir.parent>/.tmp" so it lives on the same (2nd NVMe) volume.
    tmp_dir: Path | None = None
    # Per-user cap on queued + running edit jobs (L1); exceeding it returns 429.
    max_user_edit_jobs: int = 16
    # Wall-clock limit for one ffmpeg edit run (L1); on expiry the job fails.
    ffmpeg_timeout_sec: int = 1800
    # Low-priority background streaming-proxy builders (v0.2.2).
    proxy_workers: int = 2
    # v1.0.0: isolated yt-dlp download engine & seamless auto-updater.
    ytdlp_python: Path | None = None
    download_workers: int = 4
    max_user_download_jobs: int = 2
    download_timeout_sec: int = 3600
    ytdlp_auto_update_interval_sec: int = 86400
    # v1.0.0 Phase 2: OS-portable encryption key modes & decoupled ml-svc semantic search.
    key_mode: str = "auto"  # auto | file | passphrase
    master_passphrase: str | None = None
    auto_generate_key: bool = True
    ml_svc_url: str = ""
    ml_svc_token: str = ""

    def __post_init__(self) -> None:
        if self.tmp_dir is None:
            object.__setattr__(self, "tmp_dir", self.vault_dir.parent / ".tmp")
        mode = normalize_cookie_secure_mode(self.cookie_secure_mode)
        if mode is None:
            mode = "true" if self.cookie_secure else "false"
        object.__setattr__(self, "cookie_secure_mode", mode)
        # cookie_secure stays the static answer; "auto" is resolved per request.
        object.__setattr__(self, "cookie_secure", mode == "true")

    @property
    def session_cookie_name(self) -> str:
        """__Host- prefix requires Secure, Path=/, and no Domain.

        In "auto" mode the name depends on the request; use
        auth.request_cookie_secure(request) instead of this property.
        """
        if self.cookie_secure:
            return "__Host-vp_session"
        return "vp_session"

    @classmethod
    def from_env(cls, base_dir: Path | None = None) -> "Settings":
        root = base_dir or Path(os.environ.get("VAULTPLAY_DATA_DIR", "data"))
        db_path = Path(os.environ.get("VAULTPLAY_DB", str(root / "vaultplay.db")))
        inbox_dir = Path(os.environ.get("VAULTPLAY_INBOX_DIR", str(root / "inbox")))
        vault_dir = Path(os.environ.get("VAULTPLAY_VAULT_DIR", str(root / "vault")))

        key_file_env = os.environ.get("VAULTPLAY_KEY_FILE")
        key_file: Path | None = Path(key_file_env) if key_file_env else None
        if key_file is None:
            cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
            if cred_dir:
                candidate = Path(cred_dir) / "vaultplay_master_key"
                if candidate.exists():
                    key_file = candidate

        auto = auto_worker_defaults()
        return cls(
            db_path=db_path,
            inbox_dir=inbox_dir,
            vault_dir=vault_dir,
            key_file=key_file,
            key_b64=os.environ.get("VAULTPLAY_KEY_B64"),
            poll_interval_sec=_env_float("VAULTPLAY_POLL_INTERVAL_SEC", 5.0),
            stable_checks=_env_int("VAULTPLAY_STABLE_CHECKS", 2),
            cookie_secure=_env_bool("VAULTPLAY_COOKIE_SECURE", False),
            cookie_secure_mode=normalize_cookie_secure_mode(
                os.environ.get("VAULTPLAY_COOKIE_SECURE")
            ) or "",
            bind_host=os.environ.get("VAULTPLAY_BIND_HOST", "127.0.0.1"),
            bind_port=_env_int("VAULTPLAY_BIND_PORT", 8095),
            session_ttl_sec=_env_int("VAULTPLAY_SESSION_TTL_SEC", 7 * 24 * 3600),
            enable_worker=_env_bool("VAULTPLAY_ENABLE_WORKER", True),
            trust_cf_connecting_ip=_env_bool("VAULTPLAY_TRUST_CF_IP", False),
            argon2_max_concurrency=max(1, _env_int("VAULTPLAY_ARGON2_CONCURRENCY", 2)),
            ingest_workers=_clamp(_env_int("VAULTPLAY_INGEST_WORKERS", auto["ingest_workers"]), 1, 16),
            edit_workers=_clamp(_env_int("VAULTPLAY_EDIT_WORKERS", auto["edit_workers"]), 1, 16),
            ffmpeg_threads=_clamp(_env_int("VAULTPLAY_FFMPEG_THREADS", auto["ffmpeg_threads"]), 1, 16),
            ffmpeg_encoder=os.environ.get("VAULTPLAY_FFMPEG_ENCODER", "auto").strip().lower() or "auto",
            max_upload_bytes=max(1, _env_int("VAULTPLAY_MAX_UPLOAD_BYTES", 5 * 1024**3)),
            tmp_dir=Path(tmp_env) if (tmp_env := os.environ.get("VAULTPLAY_TMP_DIR", "").strip()) else None,
            max_user_edit_jobs=max(1, _env_int("VAULTPLAY_MAX_USER_EDIT_JOBS", 16)),
            ffmpeg_timeout_sec=max(1, _env_int("VAULTPLAY_FFMPEG_TIMEOUT_SEC", 1800)),
            proxy_workers=_clamp(_env_int("VAULTPLAY_PROXY_WORKERS", auto["proxy_workers"]), 1, 8),
            ytdlp_python=Path(yp) if (yp := os.environ.get("VAULTPLAY_YTDLP_PYTHON", "").strip()) else None,
            download_workers=_clamp(_env_int("VAULTPLAY_DOWNLOAD_WORKERS", auto["download_workers"]), 1, 12),
            max_user_download_jobs=_clamp(_env_int("VAULTPLAY_MAX_USER_DOWNLOAD_JOBS", auto["max_user_download_jobs"]), 1, 8),
            download_timeout_sec=max(30, _env_int("VAULTPLAY_DOWNLOAD_TIMEOUT_SEC", 3600)),
            ytdlp_auto_update_interval_sec=max(0, _env_int("VAULTPLAY_YTDLP_AUTO_UPDATE_INTERVAL_SEC", 86400)),
            key_mode=(os.environ.get("VAULTPLAY_KEY_MODE", "auto").strip().lower() or "auto"),
            master_passphrase=os.environ.get("VAULTPLAY_MASTER_PASSPHRASE") or None,
            auto_generate_key=_env_bool("VAULTPLAY_AUTO_GENERATE_KEY", True),
            ml_svc_url=os.environ.get("VAULTPLAY_ML_SVC_URL", "").strip().rstrip("/"),
            ml_svc_token=os.environ.get("VAULTPLAY_ML_SVC_TOKEN", "").strip(),
        )


def ensure_tmp_dir(settings: Settings) -> Path:
    """Return settings.tmp_dir, creating it private (0700) when missing."""
    tmp_dir = settings.tmp_dir
    assert tmp_dir is not None  # __post_init__ always fills it.
    tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not tmp_dir.is_symlink():
        os.chmod(tmp_dir, 0o700)
    return tmp_dir


def make_private_tempdir(settings: Settings, prefix: str) -> str:
    """Create a 0700 vp-* work directory inside settings.tmp_dir (never /tmp)."""
    path = tempfile.mkdtemp(prefix=prefix, dir=str(ensure_tmp_dir(settings)))
    os.chmod(path, 0o700)
    return path


def purge_stale_temp(settings: Settings) -> int:
    """Remove leftover vp-* (incl. vp-vface-*) and legacy .vface-* entries in settings.tmp_dir at startup; skip symlinks.

    Only called before workers start, so nothing live is deleted. Returns the
    number of removed entries.
    """
    tmp_dir = ensure_tmp_dir(settings)
    if tmp_dir.is_symlink():
        return 0
    removed = 0
    for child in tmp_dir.iterdir():
        # M2: also drop legacy plaintext video face-scan temps (".vface-*").
        if not child.name.startswith(("vp-", ".vface-", "kp-bck-")) or child.is_symlink():
            continue
        try:
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
            removed += 1
        except OSError:
            continue
    return removed


_FACE_TEMP_PREFIXES = ("vp-vface-", ".vface-")


def purge_stale_face_ram_temp() -> int:
    """M2: remove leftover plaintext face-scan temps (.vface-* / vp-vface-*) in RAM staging.

    Sweeps /dev/shm itself, this process's keepplay RAM root, and keepplay RAM
    roots whose owning pid is gone. Live roots of other running processes are
    left alone. Only called at startup before workers run.
    """
    shm = Path("/dev/shm")
    if not shm.is_dir() or shm.is_symlink():
        return 0
    uid = os.getuid() if hasattr(os, "getuid") else 0
    roots: list[Path] = [shm]
    try:
        children = list(shm.iterdir())
    except OSError:
        return 0
    own_root = f"keepplay-ram-{uid}-{os.getpid()}"
    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        name = child.name
        if not name.startswith((f"keepplay-ram-{uid}-", f"keepplay-warmup-{uid}-")):
            continue
        try:
            if child.stat().st_uid != uid:
                continue
            pid = int(name.rsplit("-", 1)[-1])
        except (OSError, ValueError):
            continue
        if name != own_root and _pid_is_alive(pid):
            continue
        roots.append(child)

    removed = 0
    for root in roots:
        try:
            candidates = list(root.rglob("*")) if root != shm else list(root.iterdir())
        except OSError:
            continue
        # Delete deepest paths first so directories are empty when removed.
        for cand in sorted(candidates, key=lambda c: len(c.parts), reverse=True):
            if not cand.name.startswith(_FACE_TEMP_PREFIXES) or cand.is_symlink():
                continue
            try:
                if cand.is_dir():
                    shutil.rmtree(cand)
                else:
                    cand.unlink()
                removed += 1
            except OSError:
                continue
    return removed


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True
