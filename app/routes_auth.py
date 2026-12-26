"""Authentication API routes (/api/auth/*)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from .auth import (
    request_cookie_secure,
    AuthenticatedUser,
    authenticate_user,
    clear_session_cookies,
    session_token_hashes_in_cookies,
    create_session,
    delete_session,
    require_user,
    set_session_cookie,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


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
    return {
        "user": {"id": user_id, "username": username, "is_admin": is_admin},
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
    clear_session_cookies(response)
    response.headers["Cache-Control"] = "private, no-store"
    return {"ok": True}


@router.get("/me")
def me(
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    return {
        "user": {
            "id": user.id,
            "username": user.username,
            "is_admin": user.is_admin,
        },
        "csrf_token": user.csrf_token,
    }
