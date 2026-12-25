"""Typed runtime configuration for VaultPlay."""

from __future__ import annotations

import os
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


def _clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, value))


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

    @property
    def session_cookie_name(self) -> str:
        """__Host- prefix requires Secure, Path=/, and no Domain."""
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

        return cls(
            db_path=db_path,
            inbox_dir=inbox_dir,
            vault_dir=vault_dir,
            key_file=key_file,
            key_b64=os.environ.get("VAULTPLAY_KEY_B64"),
            poll_interval_sec=_env_float("VAULTPLAY_POLL_INTERVAL_SEC", 5.0),
            stable_checks=_env_int("VAULTPLAY_STABLE_CHECKS", 2),
            cookie_secure=_env_bool("VAULTPLAY_COOKIE_SECURE", False),
            bind_host=os.environ.get("VAULTPLAY_BIND_HOST", "127.0.0.1"),
            bind_port=_env_int("VAULTPLAY_BIND_PORT", 8095),
            session_ttl_sec=_env_int("VAULTPLAY_SESSION_TTL_SEC", 7 * 24 * 3600),
            enable_worker=_env_bool("VAULTPLAY_ENABLE_WORKER", True),
            trust_cf_connecting_ip=_env_bool("VAULTPLAY_TRUST_CF_IP", False),
            argon2_max_concurrency=max(1, _env_int("VAULTPLAY_ARGON2_CONCURRENCY", 2)),
            ingest_workers=_clamp(_env_int("VAULTPLAY_INGEST_WORKERS", 4), 1, 16),
            edit_workers=_clamp(_env_int("VAULTPLAY_EDIT_WORKERS", 4), 1, 16),
            ffmpeg_threads=_clamp(_env_int("VAULTPLAY_FFMPEG_THREADS", 3), 1, 16),
            ffmpeg_encoder=os.environ.get("VAULTPLAY_FFMPEG_ENCODER", "auto").strip().lower() or "auto",
        )
