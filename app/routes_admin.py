"""Admin-only multi-user management, designated storage quotas, and yt-dlp engine control.

Privacy guarantee: admin endpoints expose numeric storage/count metrics ONLY —
never another user's media titles, filenames, URLs, or collections.
"""

from __future__ import annotations
from .stores import admin_store as store

import re
import shutil
import sqlite3
from typing import Any, Literal, Optional, Union

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .auth import (
    AuthenticatedUser,
    hash_password,
    require_admin,
    revoke_user_sessions,
    utc_now_iso,
)
from .quotas import (
    get_default_quota_mb,
    get_effective_quota_bytes,
    get_user_quota_override,
    get_user_used_bytes,
    get_ytdlp_auto_update_enabled,
    set_default_quota_mb,
    set_user_quota,
    set_ytdlp_auto_update_enabled,
)
from .routes_media_helpers import NO_STORE_HEADERS

router = APIRouter(prefix="/api/admin", tags=["admin"])

_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")
MAX_QUOTA_MB = 100_000_000  # ~100 TB upper bound (prevents SQLite 64-bit int overflow)


class AdminUserCreate(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=8, max_length=256)
    is_admin: bool = False
    quota_mb: Optional[Union[int, Literal["unlimited"]]] = None

    @field_validator("quota_mb")
    @classmethod
    def _check_quota_mb(cls, v: Any) -> Any:
        return store.validate_quota_mb_upper(v)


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
        return store.validate_quota_mb_upper(v)


class AdminSettingsPatch(BaseModel):
    storage_quota_default_mb: Optional[Union[int, Literal[""]]] = None
    ytdlp_auto_update: Optional[bool] = None

    @field_validator("storage_quota_default_mb")
    @classmethod
    def _check_default_quota_mb(cls, v: Any) -> Any:
        return store.validate_quota_mb_upper(v)


@router.get("/overview")
def admin_overview(
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    return store.admin_overview(request=request, response=response, _admin=_admin)


@router.post("/users", status_code=201)
def admin_create_user(
    payload: AdminUserCreate,
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    return store.admin_create_user(payload=payload, request=request, response=response, _admin=_admin)


@router.patch("/users/{uid}")
def admin_patch_user(
    uid: int,
    payload: AdminUserPatch,
    request: Request,
    response: Response,
    admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    return store.admin_patch_user(uid=uid, payload=payload, request=request, response=response, admin=admin)


@router.patch("/settings")
def admin_patch_settings(
    payload: AdminSettingsPatch,
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    return store.admin_patch_settings(payload=payload, request=request, response=response, _admin=_admin)


@router.get("/ytdlp")
async def admin_ytdlp_status(
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    return await store.admin_ytdlp_status(request=request, response=response, _admin=_admin)


@router.post("/ytdlp/update")
async def admin_ytdlp_update(
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    return await store.admin_ytdlp_update(request=request, response=response, _admin=_admin)


class ConcurrencySettingsPayload(BaseModel):
    download_max_concurrent_global: int = Field(ge=1, le=12)
    download_max_concurrent_per_user: int = Field(ge=1, le=6)
    ingest_max_concurrent: int = Field(ge=1, le=12)


@router.get("/settings/concurrency")
def admin_get_concurrency(
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, int]:
    return store.admin_get_concurrency(request=request, response=response, _admin=_admin)


@router.put("/settings/concurrency")
def admin_put_concurrency(
    payload: ConcurrencySettingsPayload,
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, int]:
    return store.admin_put_concurrency(payload=payload, request=request, response=response, _admin=_admin)


@router.post("/semantic/reindex")
def admin_semantic_reindex(
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    return store.admin_semantic_reindex(request=request, response=response, _admin=_admin)


@router.get("/downloads/scheduler")
@router.get("/v1/downloads/scheduler")
def admin_download_scheduler_status(
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    return store.admin_download_scheduler_status(request=request, response=response, _admin=_admin)


class AdaptiveCeilingPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    overall: int | None = Field(default=None)
    jobs: dict[str, int | None] = Field(default_factory=dict)


@router.get("/settings/adaptive-concurrency")
def admin_get_adaptive_concurrency(
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    return store.admin_get_adaptive_concurrency(_admin=_admin)


@router.put("/settings/adaptive-concurrency")
def admin_put_adaptive_concurrency(
    payload: AdaptiveCeilingPayload,
    request: Request,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    return store.admin_put_adaptive_concurrency(payload=payload, request=request, _admin=_admin)


@router.get("/counts")
def admin_get_counts(
    request: Request,
    response: Response,
    _admin: AuthenticatedUser = Depends(require_admin),
) -> dict[str, Any]:
    return store.admin_get_counts(request=request, response=response, _admin=_admin)
