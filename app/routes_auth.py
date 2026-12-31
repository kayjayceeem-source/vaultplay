"""Authentication endpoints: login, logout, and current session info."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from .auth import (
    AuthenticatedUser,
    authenticate_user,
    clear_session_cookies,
    create_session,
    delete_session,
    request_cookie_secure,
    require_user,
    session_token_hashes_in_cookies,
    set_session_cookie,
)
from .config import APP_NAME
from .db import db_conn
from .thumb_urls import CLEAR_BROWSER_CACHE
from .quotas import get_effective_quota_bytes, get_user_used_bytes

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


def _user_payload(db_path, user_id: int, username: str, is_admin: bool) -> dict:
    with db_conn(db_path) as con:
        row = con.execute("SELECT seq FROM sqlite_sequence WHERE name = 'user_events'").fetchone()
        event_cursor = int(row[0]) if row else 0
        used_bytes = get_user_used_bytes(con, user_id)
        effective_quota_bytes = get_effective_quota_bytes(con, user_id)
    return {
        "id": user_id,
        "username": username,
        "is_admin": is_admin,
        "event_cursor": event_cursor,
        "used_bytes": used_bytes,
        "effective_quota_bytes": effective_quota_bytes,
    }


@router.post("/login")
def login(payload: LoginRequest, request: Request, response: Response) -> dict:
    settings = request.app.state.settings
    user_id, username, is_admin = authenticate_user(
        settings.db_path, request, payload.username, payload.password
    )
    user_agent = request.headers.get("user-agent", "")
    raw_token, csrf_token = create_session(
        settings.db_path, user_id, settings.session_ttl_sec, user_agent
    )
    set_session_cookie(
        response,
        raw_token,
        max_age=settings.session_ttl_sec,
        secure=request_cookie_secure(request),
    )
    response.headers["Cache-Control"] = "private, no-store"
    # A new login may follow an expired session or another account in a different tab.
    response.headers["Clear-Site-Data"] = CLEAR_BROWSER_CACHE
    return {
        "app_name": APP_NAME,
        "user": _user_payload(settings.db_path, user_id, username, is_admin),
        "csrf_token": csrf_token,
    }


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    settings = request.app.state.settings
    # Revoke the authenticated session and any session held under the other
    # cookie name, so logging out on one scheme also ends the other.
    delete_session(settings.db_path, user.token_hash)
    for token_hash in session_token_hashes_in_cookies(request):
        delete_session(settings.db_path, token_hash)
    warmup = getattr(request.app.state, "studio_warmup", None)
    if warmup is not None:
        warmup.clear_user(user.id)
    clear_session_cookies(response)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Clear-Site-Data"] = CLEAR_BROWSER_CACHE
    return {"ok": True}


@router.get("/me")
def me(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    settings = request.app.state.settings
    response.headers["Cache-Control"] = "private, no-store"
    return {
        "app_name": APP_NAME,
        "user": _user_payload(settings.db_path, user.id, user.username, user.is_admin),
        "csrf_token": user.csrf_token,
    }
