"""Per-user designated storage quotas and app_settings helpers.

Quota semantics in `user_quotas.quota_bytes`:
  - Row missing OR `quota_bytes IS NULL` -> follow `app_settings.storage_quota_default_mb`
    (which itself means unlimited when blank/unset).
  - `quota_bytes == 0` -> explicit unlimited override (ignores default quota).
  - `quota_bytes > 0` -> explicit per-user byte ceiling.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Literal

from fastapi import HTTPException

from .auth import utc_now_iso
from .db import db_conn

SETTING_DEFAULT_QUOTA_MB = "storage_quota_default_mb"
SETTING_YTDLP_AUTO_UPDATE = "ytdlp_auto_update"
SETTING_YTDLP_LAST_CHECKED = "ytdlp_last_checked_at"
SETTING_YTDLP_LAST_STATUS = "ytdlp_last_update_status"

BYTES_PER_MB = 1024 * 1024


def get_app_setting(con: sqlite3.Connection, key: str, default: str = "") -> str:
    row = con.execute(
        "SELECT value FROM app_settings WHERE key = ?",
        (key,),
    ).fetchone()
    if row is None or row["value"] is None:
        return default
    return str(row["value"])


def set_app_setting(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def get_default_quota_mb(con: sqlite3.Connection) -> int | None:
    raw = get_app_setting(con, SETTING_DEFAULT_QUOTA_MB, "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
    except ValueError:
        return None
    return val if val > 0 else None


def set_default_quota_mb(con: sqlite3.Connection, quota_mb: int | None) -> None:
    if quota_mb is None or quota_mb <= 0:
        set_app_setting(con, SETTING_DEFAULT_QUOTA_MB, "")
    else:
        set_app_setting(con, SETTING_DEFAULT_QUOTA_MB, str(int(quota_mb)))


def get_ytdlp_auto_update_enabled(con: sqlite3.Connection) -> bool:
    raw = get_app_setting(con, SETTING_YTDLP_AUTO_UPDATE, "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def set_ytdlp_auto_update_enabled(con: sqlite3.Connection, enabled: bool) -> None:
    set_app_setting(con, SETTING_YTDLP_AUTO_UPDATE, "1" if enabled else "0")


def get_user_used_bytes(con: sqlite3.Connection, user_id: int) -> int:
    """Return total stored media bytes for user_id (originals + edited + trash)."""
    row = con.execute(
        "SELECT COALESCE(SUM(plain_size), 0) AS total "
        "FROM media_items WHERE owner_id = ?",
        (user_id,),
    ).fetchone()
    return int(row["total"]) if row else 0


def get_user_quota_override(con: sqlite3.Connection, user_id: int) -> int | None:
    """Return raw user_quotas.quota_bytes: None (default), 0 (unlimited), or >0 (bytes)."""
    row = con.execute(
        "SELECT quota_bytes FROM user_quotas WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    if row is None or row["quota_bytes"] is None:
        return None
    return int(row["quota_bytes"])


def set_user_quota(
    con: sqlite3.Connection,
    user_id: int,
    *,
    mode: Literal["default", "unlimited", "limit"],
    quota_mb: int | None = None,
) -> int | None:
    """Persist explicit per-user quota setting and return stored quota_bytes."""
    now = utc_now_iso()
    if mode == "default":
        val: int | None = None
    elif mode == "unlimited":
        val = 0
    else:
        if quota_mb is None or quota_mb <= 0:
            raise ValueError("quota_mb must be a positive integer for limit mode")
        val = int(quota_mb) * BYTES_PER_MB

    con.execute(
        "INSERT INTO user_quotas (user_id, quota_bytes, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET quota_bytes = excluded.quota_bytes, "
        "updated_at = excluded.updated_at",
        (user_id, val, now),
    )
    return val


def get_effective_quota_bytes(con: sqlite3.Connection, user_id: int) -> int | None:
    """Resolve effective ceiling in bytes for user_id, or None when unlimited."""
    override = get_user_quota_override(con, user_id)
    if override == 0:
        return None
    if override is not None and override > 0:
        return override
    default_mb = get_default_quota_mb(con)
    if default_mb is None:
        return None
    return default_mb * BYTES_PER_MB


def format_bytes_ko(num_bytes: int) -> str:
    n = max(0, int(num_bytes))
    if n >= 1024**4:
        return f"{n / (1024**4):.2f} TB"
    if n >= 1024**3:
        return f"{n / (1024**3):.1f} GB"
    if n >= 1024**2:
        return f"{n / (1024**2):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


def enforce_user_quota(
    con: sqlite3.Connection,
    user_id: int,
    incoming_bytes: int = 0,
) -> None:
    """Raise HTTP 413 if adding incoming_bytes would exceed user_id's effective quota."""
    effective = get_effective_quota_bytes(con, user_id)
    if effective is None:
        return
    used = get_user_used_bytes(con, user_id)
    needed = max(0, int(incoming_bytes))
    if used + needed > effective:
        remaining = max(0, effective - used)
        raise HTTPException(
            status_code=413,
            detail=(
                f"저장 공간이 부족합니다. "
                f"(사용 {format_bytes_ko(used)} / 한도 {format_bytes_ko(effective)}, "
                f"남은 용량 {format_bytes_ko(remaining)})"
            ),
        )


_USER_QUOTA_LOCKS_GUARD = threading.Lock()
_USER_QUOTA_LOCKS: dict[int, threading.Lock] = {}


def get_user_quota_lock(user_id: int) -> threading.Lock:
    """Return a per-user lock to serialize final quota checks + media_items writes."""
    with _USER_QUOTA_LOCKS_GUARD:
        lock = _USER_QUOTA_LOCKS.get(user_id)
        if lock is None:
            lock = threading.Lock()
            _USER_QUOTA_LOCKS[user_id] = lock
        return lock


def get_remaining_quota_bytes(con: sqlite3.Connection, user_id: int) -> int | None:
    """Return remaining bytes available under user_id's effective quota, or None if unlimited."""
    effective = get_effective_quota_bytes(con, user_id)
    if effective is None:
        return None
    used = get_user_used_bytes(con, user_id)
    return max(0, effective - used)


@contextmanager
def serialized_quota_write(
    db_path: Path,
    user_id: int,
    incoming_bytes: int,
) -> Iterator[sqlite3.Connection]:
    """Serialize final quota enforcement + media_items INSERT per user with BEGIN IMMEDIATE."""
    with get_user_quota_lock(user_id):
        with db_conn(db_path) as con:
            con.execute("BEGIN IMMEDIATE")
            enforce_user_quota(con, user_id, incoming_bytes)
            yield con
