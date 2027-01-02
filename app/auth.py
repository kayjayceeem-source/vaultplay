"""Independent authentication, session, CSRF, lockout, and security headers."""

from __future__ import annotations

import hashlib
import ipaddress
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import HTTPException, Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from .db import db_conn

SESSION_COOKIE = "vp_session"
HOST_SESSION_COOKIE = "__Host-vp_session"
CSRF_HEADER = "x-csrf-token"
LOCKOUT_WINDOW_SEC = 15 * 60
LOCKOUT_MAX_FAILURES = 5
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_HASHER = PasswordHasher()
# Precomputed dummy hash so missing-user logins perform the same Argon2id work.
_DUMMY_HASH = _HASHER.hash("vaultplay-dummy-constant-time-sentinel")

# At most N Argon2id verifications run at once (each uses 64 MiB). Extra login
# attempts fail fast with 429 instead of queueing and exhausting RAM/CPU.
_VERIFY_SLOTS_LOCK = threading.Lock()
_verify_slots = threading.BoundedSemaphore(2)
_verify_slots_size = 2


def configure_verify_concurrency(limit: int) -> None:
    """Resize the Argon2id verification semaphore (called once at app startup)."""
    global _verify_slots, _verify_slots_size
    size = max(1, int(limit))
    with _VERIFY_SLOTS_LOCK:
        _verify_slots = threading.BoundedSemaphore(size)
        _verify_slots_size = size


def verify_concurrency() -> int:
    return _verify_slots_size


@dataclass(frozen=True)
class AuthenticatedUser:
    """Resolved session identity attached to authenticated requests."""

    id: int
    username: str
    is_admin: bool
    csrf_token: str
    token_hash: str


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    return _HASHER.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    slots = _verify_slots
    if not slots.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail="로그인 요청이 많습니다. 잠시 후 다시 시도해 주세요.",
        )
    try:
        return _HASHER.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
    finally:
        slots.release()


def create_user(
    db_path: Path,
    username: str,
    password: str,
    *,
    is_admin: bool = False,
) -> int:
    """Create a user with an Argon2id password hash."""
    clean_name = username.strip()
    if not clean_name or len(clean_name) > 64:
        raise ValueError("Username must be 1..64 characters")
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters")
    pw_hash = hash_password(password)
    now = utc_now_iso()
    with db_conn(db_path) as con:
        cur = con.execute(
            "INSERT INTO users (username, password_hash, is_admin, created_at) "
            "VALUES (?, ?, ?, ?)",
            (clean_name, pw_hash, 1 if is_admin else 0, now),
        )
        return int(cur.lastrowid)


def _parse_ip(raw: str) -> str | None:
    """Return a normalized IP string, or None if raw is not a valid address."""
    try:
        return str(ipaddress.ip_address(raw.strip()))
    except ValueError:
        return None


def _is_loopback(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    return bool(mapped is not None and mapped.is_loopback)


def _client_ip(request: Request) -> str:
    """Client IP for lockout keys.

    CF-Connecting-IP is trusted only when VAULTPLAY_TRUST_CF_IP is on AND the
    direct peer is loopback (cloudflared on the same host). Otherwise a client
    could spoof the header. Invalid header values are ignored.
    """
    peer = "unknown"
    if request.client and request.client.host:
        peer = request.client.host
    settings = request.app.state.settings
    if not getattr(settings, "trust_cf_connecting_ip", False):
        return peer
    if not _is_loopback(peer):
        return peer
    forwarded = request.headers.get("cf-connecting-ip", "")
    parsed = _parse_ip(forwarded) if forwarded else None
    if parsed is None:
        return peer
    return parsed


_LOCKOUT_SLEEP = time.sleep


def _lockout_key(ip: str, username: str) -> str:
    norm = username.strip().lower()
    return f"ip_user:{ip}:{norm}"


def _recent_failure_count(db_path: Path, ip: str, username: str) -> int:
    cutoff = time.time() - LOCKOUT_WINDOW_SEC
    key = _lockout_key(ip, username)
    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT COUNT(*) AS cnt FROM login_attempts "
            "WHERE key = ? AND attempted_at >= ? AND succeeded = 0",
            (key, cutoff),
        ).fetchone()
    return int(row["cnt"]) if row else 0


def progressive_lockout_delay_sec(failures: int) -> float:
    """N1 progressive delay for repeated failed logins from the same (ip, user)."""
    if failures < 2:
        return 0.0
    return min(2.0, 0.25 * (2 ** (failures - 2)))


def is_locked_out(db_path: Path, ip: str, username: str) -> bool:
    """Check whether (ip, username) exceeded failed login threshold (N1: per user+IP)."""
    return _recent_failure_count(db_path, ip, username) >= LOCKOUT_MAX_FAILURES


def record_login_attempt(
    db_path: Path,
    ip: str,
    username: str,
    *,
    succeeded: bool,
) -> None:
    now_ts = time.time()
    cutoff = now_ts - LOCKOUT_WINDOW_SEC * 2
    key = _lockout_key(ip, username)
    with db_conn(db_path) as con:
        con.execute("DELETE FROM login_attempts WHERE attempted_at < ?", (cutoff,))
        if succeeded:
            con.execute(
                "DELETE FROM login_attempts WHERE key = ? AND succeeded = 0",
                (key,),
            )
        else:
            con.execute(
                "INSERT INTO login_attempts (key, attempted_at, succeeded) VALUES (?, ?, 0)",
                (key, now_ts),
            )


def authenticate_user(
    db_path: Path,
    request: Request,
    username: str,
    password: str,
) -> tuple[int, str, bool]:
    """Verify credentials with constant-time dummy fallback and lockout."""
    ip = _client_ip(request)
    prior_fails = _recent_failure_count(db_path, ip, username)
    if prior_fails >= LOCKOUT_MAX_FAILURES:
        raise HTTPException(
            status_code=429,
            detail="로그인 시도가 너무 많습니다. 15분 후 다시 시도해 주세요.",
        )
    delay = progressive_lockout_delay_sec(prior_fails)
    if delay > 0:
        _LOCKOUT_SLEEP(delay)

    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT id, username, password_hash, is_admin, is_active FROM users WHERE username = ?",
            (username.strip(),),
        ).fetchone()

    if row is None:
        # Run dummy Argon2id verification to reduce timing side-channel.
        verify_password(_DUMMY_HASH, password)
        record_login_attempt(db_path, ip, username, succeeded=False)
        raise HTTPException(status_code=401, detail="아이디 또는 비밀번호가 올바르지 않습니다.")

    if not verify_password(row["password_hash"], password):
        record_login_attempt(db_path, ip, username, succeeded=False)
        raise HTTPException(status_code=401, detail="아이디 또는 비밀번호가 올바르지 않습니다.")

    if not bool(row["is_active"]):
        raise HTTPException(status_code=403, detail="비활성화된 계정입니다. 관리자에게 문의해 주세요.")

    record_login_attempt(db_path, ip, username, succeeded=True)
    return int(row["id"]), str(row["username"]), bool(row["is_admin"])


def create_session(
    db_path: Path,
    user_id: int,
    ttl_sec: int,
    user_agent: str,
) -> tuple[str, str]:
    """Create a new opaque session token and CSRF token, storing only token hash."""
    raw_token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(24)
    token_hash = hash_token(raw_token)
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat(timespec="seconds")
    exp_iso = (now_dt + timedelta(seconds=ttl_sec)).isoformat(timespec="seconds")
    with db_conn(db_path) as con:
        con.execute(
            "INSERT INTO sessions "
            "(token_hash, user_id, csrf_token, created_at, expires_at, last_seen_at, user_agent) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (token_hash, user_id, csrf_token, now_iso, exp_iso, now_iso, user_agent[:200]),
        )
    return raw_token, csrf_token


def delete_session(db_path: Path, token_hash: str) -> None:
    with db_conn(db_path) as con:
        con.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))


def revoke_user_sessions(db_path: Path, user_id: int) -> None:
    """Immediately invalidate every active session belonging to user_id."""
    with db_conn(db_path) as con:
        con.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def session_cookie_name(secure: bool) -> str:
    return HOST_SESSION_COOKIE if secure else SESSION_COOKIE


def is_request_secure(request: Request) -> bool:
    """True when the browser reached us over HTTPS.

    Direct TLS shows up as request.url.scheme == "https". A TLS-terminating
    proxy on this host (cloudflared on loopback) forwards plain HTTP with
    X-Forwarded-Proto: https; that header is honored ONLY when the direct peer
    is loopback, so a LAN client cannot spoof it.
    """
    if request.url.scheme == "https":
        return True
    peer = request.client.host if request.client else ""
    if peer not in ("127.0.0.1", "::1"):
        return False
    forwarded = request.headers.get("x-forwarded-proto", "")
    return forwarded.split(",", 1)[0].strip().lower() == "https"


def request_cookie_secure(request: Request) -> bool:
    """Whether this request's session cookie must carry Secure (and __Host-)."""
    settings = request.app.state.settings
    if settings.cookie_secure_mode == "auto":
        return is_request_secure(request)
    return bool(settings.cookie_secure)


def read_session_token(request: Request) -> str | None:
    """Read the session cookie that matches the active Secure setting."""
    name = session_cookie_name(request_cookie_secure(request))
    return request.cookies.get(name)


def set_session_cookie(
    response: Response,
    raw_token: str,
    *,
    max_age: int,
    secure: bool,
) -> None:
    response.set_cookie(
        key=session_cookie_name(secure),
        value=raw_token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )


def clear_session_cookies(response: Response) -> None:
    """Expire both session cookie names so neither scheme keeps a cookie.

    In "auto" mode one host can hold an HTTPS session (__Host-vp_session) and
    an HTTP session (vp_session) at the same time. A __Host- cookie is only
    accepted by browsers when it carries Secure, so its deletion does too.
    """
    response.delete_cookie(
        key=HOST_SESSION_COOKIE,
        httponly=True,
        samesite="lax",
        secure=True,
        path="/",
    )
    response.delete_cookie(
        key=SESSION_COOKIE,
        httponly=True,
        samesite="lax",
        secure=False,
        path="/",
    )


def session_token_hashes_in_cookies(request: Request) -> list[str]:
    """Hashes of every session token the request carries, under either name."""
    hashes: list[str] = []
    for name in (HOST_SESSION_COOKIE, SESSION_COOKIE):
        raw_token = request.cookies.get(name)
        if raw_token:
            hashes.append(hash_token(raw_token))
    return hashes


def _unauthorized(request: Request, detail: str) -> HTTPException:
    # Session checks and logout end the browser session: drop cached thumbnails.
    headers = None
    if request.url.path in ("/api/auth/me", "/api/auth/logout"):
        headers = {"Clear-Site-Data": '"cache"'}
    return HTTPException(status_code=401, detail=detail, headers=headers)


def require_user(request: Request) -> AuthenticatedUser:
    """FastAPI dependency enforcing valid session cookie and CSRF header."""
    raw_token = read_session_token(request)
    if not raw_token:
        raise _unauthorized(request, "로그인이 필요합니다.")

    db_path: Path = request.app.state.settings.db_path
    token_hash = hash_token(raw_token)
    now_iso = utc_now_iso()

    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT s.token_hash, s.user_id, s.csrf_token, s.expires_at, "
            "       u.username, u.is_admin, u.is_active "
            "FROM sessions s "
            "JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ?",
            (token_hash,),
        ).fetchone()
        if row is None:
            raise _unauthorized(request, "세션이 유효하지 않습니다.")
        if str(row["expires_at"]) <= now_iso:
            con.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            raise _unauthorized(request, "세션이 만료되었습니다.")
        if not bool(row["is_active"]):
            con.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            raise _unauthorized(request, "비활성화된 계정입니다.")

    user = AuthenticatedUser(
        id=int(row["user_id"]),
        username=str(row["username"]),
        is_admin=bool(row["is_admin"]),
        csrf_token=str(row["csrf_token"]),
        token_hash=str(row["token_hash"]),
    )

    if request.method.upper() in MUTATING_METHODS:
        supplied = request.headers.get(CSRF_HEADER, "")
        if not supplied or not secrets.compare_digest(supplied, user.csrf_token):
            raise HTTPException(status_code=403, detail="CSRF 토큰이 올바르지 않습니다.")

    return user


def require_admin(request: Request) -> AuthenticatedUser:
    """FastAPI dependency: authenticated session that belongs to an admin."""
    user = require_user(request)
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="관리자만 접근할 수 있습니다.")
    return user


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach hardened security headers to every HTTP response."""

    CSP_VALUE = (
        "default-src 'self'; "
        "img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'"
    )

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        response = await call_next(request)
        # v1.6.3: stop Cloudflare from rewriting HTML (Web Analytics beacon injection).
        ctype = response.headers.get("content-type", "")
        if ctype.lower().startswith("text/html"):
            cc = response.headers.get("Cache-Control", "")
            directives = [d.strip() for d in cc.split(",") if d.strip()]
            if not any(d.lower() == "no-transform" for d in directives):
                directives.append("no-transform")
            response.headers["Cache-Control"] = ", ".join(directives)
        path = request.url.path
        # Apply centrally so authentication and authorization errors are not cached either.
        if path == "/api/admin" or path.startswith("/api/admin/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Content-Security-Policy", self.CSP_VALUE)
        settings = getattr(request.app.state, "settings", None)
        # HSTS only on responses that are actually served securely, so a LAN
        # HTTP session in "auto" mode never pins the browser to HTTPS.
        if settings is not None and request_cookie_secure(request):
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
        return response


def require_destructive_confirm(request: Request) -> None:
    """L2: irreversible actions need an explicit confirmation from the caller."""
    header = (request.headers.get("x-confirm-destructive") or "").strip().lower()
    query = (request.query_params.get("confirm") or "").strip().lower()
    if header in ("1", "true", "yes") or query in ("1", "true", "yes"):
        return
    raise HTTPException(status_code=400, detail="확인이 필요한 작업입니다. 확인 후 다시 시도해 주세요.")


# Public aliases for cross-module use
client_ip = _client_ip
