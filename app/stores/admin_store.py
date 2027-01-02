"""Admin-only multi-user management, designated storage quotas, and yt-dlp engine control.

Privacy guarantee: admin endpoints expose numeric storage/count metrics ONLY —
never another user's media titles, filenames, URLs, or collections.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
from typing import Any, Literal, Optional, Union

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..auth import (
    AuthenticatedUser,
    hash_password,
    require_admin,
    revoke_user_sessions,
    utc_now_iso,
)
from ..db import db_conn
from ..quotas import (
    get_default_quota_mb,
    get_effective_quota_bytes,
    get_user_quota_override,
    get_user_used_bytes,
    get_ytdlp_auto_update_enabled,
    set_default_quota_mb,
    set_user_quota,
    set_ytdlp_auto_update_enabled,
)
from ..routes_media_helpers import NO_STORE_HEADERS

_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")
MAX_QUOTA_MB = 100_000_000  # ~100 TB upper bound (prevents SQLite 64-bit int overflow)


def validate_quota_mb_upper(v: Any) -> Any:
    if isinstance(v, int) and not isinstance(v, bool) and v > MAX_QUOTA_MB:
        raise ValueError(f"용량 한도는 최대 {MAX_QUOTA_MB:,} MB 이하이어야 합니다.")
    return v


class AdminUserCreate(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=8, max_length=256)
    is_admin: bool = False
    quota_mb: Optional[Union[int, Literal["unlimited"]]] = None

    @field_validator("quota_mb")
    @classmethod
    def _check_quota_mb(cls, v: Any) -> Any:
        return validate_quota_mb_upper(v)


class AdminUserPatch(BaseModel):
    is_active: Optional[bool] = None
    is_admin: Optional[bool] = None
    password: Optional[str] = Field(default=None, min_length=8, max_length=256)
    # Explicit quota update:
    #   quota_mode="default"   -> follow storage_quota_default_mb (quota_bytes = NULL)
    #   quota_mode="unlimited" -> explicit unlimited (quota_bytes = 0)
    #   quota_mode="limit"     -> explicit quota_mb > 0
    quota_mode: Optional[Literal["default", "unlimited", "limit"]] = None
    quota_mb: Optional[Union[int, Literal["unlimited"]]] = None

    @field_validator("quota_mb")
    @classmethod
    def _check_quota_mb(cls, v: Any) -> Any:
        return validate_quota_mb_upper(v)


class AdminSettingsPatch(BaseModel):
    storage_quota_default_mb: Optional[Union[int, Literal[""]]] = None
    ytdlp_auto_update: Optional[bool] = None

    @field_validator("storage_quota_default_mb")
    @classmethod
    def _check_default_quota_mb(cls, v: Any) -> Any:
        return validate_quota_mb_upper(v)


def _serialize_admin_user(con: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    uid = int(row["id"])
    used_bytes = get_user_used_bytes(con, uid)
    quota_bytes = get_user_quota_override(con, uid)
    effective = get_effective_quota_bytes(con, uid)
    cnt_row = con.execute(
        "SELECT COUNT(*) AS cnt FROM media_items WHERE owner_id = ?",
        (uid,),
    ).fetchone()
    return {
        "id": uid,
        "username": str(row["username"]),
        "is_admin": bool(row["is_admin"]),
        "is_active": bool(row["is_active"]),
        "used_bytes": used_bytes,
        "quota_bytes": quota_bytes,
        "effective_quota_bytes": effective,
        "item_count": int(cnt_row["cnt"]) if cnt_row else 0,
        "created_at": str(row["created_at"]),
    }


def admin_overview(
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    settings = request.app.state.settings
    usage = shutil.disk_usage(settings.vault_dir)
    with db_conn(settings.db_path) as con:
        rows = con.execute(
            "SELECT id, username, is_admin, is_active, created_at FROM users ORDER BY id ASC"
        ).fetchall()
        users = [_serialize_admin_user(con, r) for r in rows]
        total_used = sum(u["used_bytes"] for u in users)
        default_mb = get_default_quota_mb(con)
        auto_update = get_ytdlp_auto_update_enabled(con)

    response.headers.update(NO_STORE_HEADERS)
    return {
        "total_used_bytes": total_used,
        "disk_total_bytes": int(usage.total),
        "disk_used_bytes": int(usage.used),
        "disk_free_bytes": int(usage.free),
        "storage_quota_default_mb": default_mb,
        "ytdlp_auto_update": auto_update,
        "users": users,
    }


def admin_create_user(
    payload: AdminUserCreate,
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    settings = request.app.state.settings
    username = payload.username.strip()
    if not _USERNAME_RE.match(username):
        raise HTTPException(
            status_code=422,
            detail="사용자 이름은 영문·숫자·._- 2~64자로 입력해 주세요.",
        )
    if isinstance(payload.quota_mb, int) and (payload.quota_mb < 0 or payload.quota_mb > MAX_QUOTA_MB):
        raise HTTPException(status_code=422, detail=f"용량 한도는 0 이상 {MAX_QUOTA_MB:,} MB 이하이어야 합니다.")

    pw_hash = hash_password(payload.password)
    now = utc_now_iso()
    try:
        with db_conn(settings.db_path) as con:
            cur = con.execute(
                "INSERT INTO users (username, password_hash, is_admin, is_active, created_at) "
                "VALUES (?, ?, ?, 1, ?)",
                (username, pw_hash, 1 if payload.is_admin else 0, now),
            )
            uid = int(cur.lastrowid)
            if payload.quota_mb == "unlimited" or payload.quota_mb == 0:
                set_user_quota(con, uid, mode="unlimited")
            elif isinstance(payload.quota_mb, int) and 0 < payload.quota_mb <= MAX_QUOTA_MB:
                set_user_quota(con, uid, mode="limit", quota_mb=payload.quota_mb)
            row = con.execute(
                "SELECT id, username, is_admin, is_active, created_at FROM users WHERE id = ?",
                (uid,),
            ).fetchone()
            user_out = _serialize_admin_user(con, row)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="이미 존재하는 사용자 이름입니다.") from exc

    response.headers.update(NO_STORE_HEADERS)
    return {"user": user_out}


def admin_patch_user(
    uid: int,
    payload: AdminUserPatch,
    request: Request,
    response: Response,
    admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    settings = request.app.state.settings
    revoke_sessions = False

    user_out = _admin_patch_user_step(admin, payload, revoke_sessions, settings, uid)

    response.headers.update(NO_STORE_HEADERS)
    return {"user": user_out}


def admin_patch_settings(
    payload: AdminSettingsPatch,
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    settings = request.app.state.settings
    fields_set = payload.model_fields_set
    with db_conn(settings.db_path) as con:
        if "storage_quota_default_mb" in fields_set:
            val = payload.storage_quota_default_mb
            if val is None or val == "" or val == 0:
                set_default_quota_mb(con, None)
            elif isinstance(val, int) and 0 < val <= MAX_QUOTA_MB:
                set_default_quota_mb(con, val)
            else:
                raise HTTPException(status_code=422, detail="기본 용량 한도는 양의 정수(MB)여야 합니다.")
        if payload.ytdlp_auto_update is not None:
            set_ytdlp_auto_update_enabled(con, payload.ytdlp_auto_update)

        default_mb = get_default_quota_mb(con)
        auto_update = get_ytdlp_auto_update_enabled(con)

    response.headers.update(NO_STORE_HEADERS)
    return {
        "storage_quota_default_mb": default_mb,
        "ytdlp_auto_update": auto_update,
    }


async def admin_ytdlp_status(
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    worker = request.app.state.download_worker
    status = await anyio.to_thread.run_sync(worker.engine.get_status)
    response.headers.update(NO_STORE_HEADERS)
    return status


async def admin_ytdlp_update(
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    worker = request.app.state.download_worker
    result = await anyio.to_thread.run_sync(worker.engine.update)
    from ..routes_system import invalidate_system_info_cache
    invalidate_system_info_cache()
    response.headers.update(NO_STORE_HEADERS)
    return result


class ConcurrencySettingsPayload(BaseModel):
    download_max_concurrent_global: int = Field(ge=1, le=12)
    download_max_concurrent_per_user: int = Field(ge=1, le=6)
    ingest_max_concurrent: int = Field(ge=1, le=12)


def _read_concurrency_settings(request: Request) -> dict[str, int]:
    from ..downloader import (
        DEFAULT_DL_MAX_GLOBAL,
        DEFAULT_DL_MAX_PER_USER,
        DEFAULT_INGEST_MAX,
        SETTING_DL_MAX_GLOBAL,
        SETTING_DL_MAX_PER_USER,
        SETTING_INGEST_MAX,
    )
    from ..quotas import get_app_setting

    settings = request.app.state.settings
    with db_conn(settings.db_path) as con:
        g_raw = get_app_setting(con, SETTING_DL_MAX_GLOBAL, "")
        u_raw = get_app_setting(con, SETTING_DL_MAX_PER_USER, "")
        i_raw = get_app_setting(con, SETTING_INGEST_MAX, "")
    return {
        "download_max_concurrent_global": max(1, min(12, int(g_raw))) if g_raw else DEFAULT_DL_MAX_GLOBAL,
        "download_max_concurrent_per_user": max(1, min(6, int(u_raw))) if u_raw else DEFAULT_DL_MAX_PER_USER,
        "ingest_max_concurrent": max(1, min(12, int(i_raw))) if i_raw else DEFAULT_INGEST_MAX,
    }


def admin_get_concurrency(
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, int]:
    data = _read_concurrency_settings(request)
    response.headers.update(NO_STORE_HEADERS)
    return data


def admin_put_concurrency(
    payload: ConcurrencySettingsPayload,
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, int]:
    from ..downloader import (
        SETTING_DL_MAX_GLOBAL,
        SETTING_DL_MAX_PER_USER,
        SETTING_INGEST_MAX,
    )
    from ..quotas import set_app_setting

    settings = request.app.state.settings
    with db_conn(settings.db_path) as con:
        set_app_setting(con, SETTING_DL_MAX_GLOBAL, str(payload.download_max_concurrent_global))
        set_app_setting(con, SETTING_DL_MAX_PER_USER, str(payload.download_max_concurrent_per_user))
        set_app_setting(con, SETTING_INGEST_MAX, str(payload.ingest_max_concurrent))

    # Apply immediately to live workers without restart.
    dl_worker = getattr(request.app.state, "download_worker", None)
    if dl_worker is not None and hasattr(dl_worker, "update_concurrency"):
        dl_worker.update_concurrency(
            payload.download_max_concurrent_global,
            payload.download_max_concurrent_per_user,
        )
    ingest_worker = getattr(request.app.state, "ingest_worker", None)
    if ingest_worker is not None and hasattr(ingest_worker, "set_max_concurrent"):
        ingest_worker.set_max_concurrent(payload.ingest_max_concurrent)
    from ..routes_system import invalidate_system_info_cache
    invalidate_system_info_cache()

    response.headers.update(NO_STORE_HEADERS)
    return {
        "download_max_concurrent_global": payload.download_max_concurrent_global,
        "download_max_concurrent_per_user": payload.download_max_concurrent_per_user,
        "ingest_max_concurrent": payload.ingest_max_concurrent,
    }


def admin_semantic_reindex(
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    semantic = getattr(request.app.state, "semantic_service", None)
    if semantic is None or not semantic.enabled:
        response.headers.update(NO_STORE_HEADERS)
        return {"ok": False, "enabled": False, "cleared": 0, "detail": "의미 검색 서비스(VAULTPLAY_ML_SVC_URL)가 설정되지 않았습니다."}
    cleared = semantic.reindex_all()
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "enabled": True, "cleared": cleared, "status": semantic.get_status()}


def admin_download_scheduler_status(
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    """Read-only download scheduler state. Admin only."""
    worker = request.app.state.download_worker
    response.headers.update({"Cache-Control": "no-store"})
    return worker.scheduler_status()


class AdaptiveCeilingPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    overall: int | None = Field(default=None)
    jobs: dict[str, int | None] = Field(default_factory=dict)


def _adaptive_payload() -> dict[str, Any]:
    from ..adaptive_controller import CONTROLLER

    st = CONTROLLER.status()
    st["max_user_ceiling"] = None  # empty cap = unlimited
    return st


def admin_get_adaptive_concurrency(
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    return _adaptive_payload()


def admin_put_adaptive_concurrency(
    payload: AdaptiveCeilingPayload,
    request: Request,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    """Set optional overall and per-job caps. null or empty means unlimited. Applied live."""
    from ..adaptive_controller import (
        CONTROLLER,
        IMMICH_JOB_DEFAULTS,
        SETTING_JOB_PREFIX,
        SETTING_OVERALL,
        load_ceiling_overrides,
        validate_ceiling,
    )
    from ..quotas import set_app_setting

    try:
        overall = validate_ceiling(payload.overall)
        jobs_in = {}
        for job, val in payload.jobs.items():
            if job not in IMMICH_JOB_DEFAULTS:
                raise ValueError(f"unknown job: {job}")
            jobs_in[job] = validate_ceiling(val)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    db_path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        set_app_setting(con, SETTING_OVERALL, "" if overall is None else str(overall))
        for job, val in jobs_in.items():
            set_app_setting(con, SETTING_JOB_PREFIX + job, "" if val is None else str(val))
    overall_saved, jobs_saved = load_ceiling_overrides(db_path)
    CONTROLLER.apply_ceilings(overall_saved, jobs_saved)
    return _adaptive_payload()


def _admin_patch_user_step(admin, payload, revoke_sessions, settings, uid):
    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT id, username, is_admin, is_active, created_at FROM users WHERE id = ?",
            (uid,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="사용자를 찾을 수 없습니다.")

        if payload.is_active is False and uid == admin.id:
            raise HTTPException(status_code=400, detail="본인 계정은 비활성화할 수 없습니다.")

        if payload.is_admin is False or (payload.is_active is False and bool(row["is_admin"])):
            other_admins = int(
                con.execute(
                    "SELECT COUNT(*) FROM users WHERE is_admin = 1 AND is_active = 1 AND id != ?",
                    (uid,),
                ).fetchone()[0]
            )
            if other_admins == 0:
                raise HTTPException(
                    status_code=400,
                    detail="마지막 활성 관리자의 권한을 해제하거나 비활성화할 수 없습니다.",
                )

        if payload.is_active is not None:
            con.execute(
                "UPDATE users SET is_active = ? WHERE id = ?",
                (1 if payload.is_active else 0, uid),
            )
            if not payload.is_active:
                revoke_sessions = True

        if payload.is_admin is not None:
            con.execute(
                "UPDATE users SET is_admin = ? WHERE id = ?",
                (1 if payload.is_admin else 0, uid),
            )

        if payload.password is not None:
            pw_hash = hash_password(payload.password)
            con.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (pw_hash, uid),
            )
            revoke_sessions = True

        fields_set = payload.model_fields_set
        if payload.quota_mode is not None:
            if payload.quota_mode == "default":
                set_user_quota(con, uid, mode="default")
            elif payload.quota_mode == "unlimited":
                set_user_quota(con, uid, mode="unlimited")
            elif payload.quota_mode == "limit":
                if not isinstance(payload.quota_mb, int) or payload.quota_mb <= 0 or payload.quota_mb > MAX_QUOTA_MB:
                    raise HTTPException(status_code=422, detail=f"용량 한도(MB)는 1 이상 {MAX_QUOTA_MB:,} 이하의 정수여야 합니다.")
                set_user_quota(con, uid, mode="limit", quota_mb=payload.quota_mb)
        elif "quota_mb" in fields_set:
            if payload.quota_mb is None:
                set_user_quota(con, uid, mode="default")
            elif payload.quota_mb == "unlimited" or payload.quota_mb == 0:
                set_user_quota(con, uid, mode="unlimited")
            elif isinstance(payload.quota_mb, int) and payload.quota_mb > 0:
                set_user_quota(con, uid, mode="limit", quota_mb=payload.quota_mb)
            else:
                raise HTTPException(status_code=422, detail="올바른 용량 값을 입력해 주세요.")

        updated_row = con.execute(
            "SELECT id, username, is_admin, is_active, created_at FROM users WHERE id = ?",
            (uid,),
        ).fetchone()
        user_out = _serialize_admin_user(con, updated_row)

    if revoke_sessions:
        revoke_user_sessions(settings.db_path, uid)
    return user_out


def admin_get_counts(request: Request, response: Response, _admin: AuthenticatedUser) -> dict[str, Any]:
    """Read-only table counts for post-deploy verification without stopping the service."""
    response.headers.update(NO_STORE_HEADERS)
    settings = request.app.state.settings
    counts: dict[str, int] = {}
    with db_conn(settings.db_path) as con:
        for key, sql in (
            ("users", "SELECT COUNT(*) FROM users"),
            ("media_items", "SELECT COUNT(*) FROM media_items WHERE deleted_at IS NULL"),
            ("trash_items", "SELECT COUNT(*) FROM media_items WHERE deleted_at IS NOT NULL"),
            ("edited_items", "SELECT COUNT(*) FROM media_items WHERE deleted_at IS NULL AND (parent_media_id IS NOT NULL OR edited_at IS NOT NULL)"),
            ("people", "SELECT COUNT(*) FROM people"),
            ("downloads", "SELECT COUNT(*) FROM download_jobs"),
            ("collections", "SELECT COUNT(*) FROM collections"),
            ("studio_projects", "SELECT COUNT(*) FROM studio_projects"),
        ):
            try:
                counts[key] = int(con.execute(sql).fetchone()[0])
            except sqlite3.OperationalError:
                counts[key] = 0
    return {"counts": counts, "read_only": True}
