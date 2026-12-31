"""Choose stored cookies for a download without a per-download opt-in.

Uploaded cookies are used automatically. Only cookies for the request host
are written to the temporary file. Sites that usually work logged out are
tried without cookies first; Instagram uses matching cookies up front.
"""
from __future__ import annotations

import urllib.parse
from pathlib import Path

AUTH_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "login required",
    "log in",
    "please log in",
    "sign in",
    "cookies",
    "age-restricted",
    "age restricted",
    "confirm your age",
    "private video",
    "this video is private",
    "members-only",
    "members only",
    "only available for registered",
    "authentication",
    "use --cookies",
    "로그인",
    "비공개",
    "연령",
)


def request_host(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def cookie_domain_matches(cookie_domain: str, host: str) -> bool:
    domain = cookie_domain.strip().lower()
    if domain.startswith("#httponly_"):
        domain = domain[len("#httponly_"):]
    domain = domain.lstrip(".")
    if not domain or not host:
        return False
    return host == domain or host.endswith("." + domain)


def filter_cookies_for_url(raw: bytes, url: str) -> bytes:
    """Keep Netscape cookie lines whose domain matches the URL host."""
    host = request_host(url)
    kept = ["# Netscape HTTP Cookie File"]
    for line in raw.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#") and not stripped.startswith("#HttpOnly_"):
            continue
        parts = stripped.split("\t")
        if len(parts) < 7:
            continue
        if cookie_domain_matches(parts[0], host):
            kept.append(stripped)
    if len(kept) == 1:
        return b""
    return ("\n".join(kept) + "\n").encode("utf-8")


def prefers_cookies_up_front(url: str) -> bool:
    host = request_host(url)
    return host == "instagram.com" or host.endswith(".instagram.com")


def looks_like_auth_error(message: str) -> bool:
    low = (message or "").lower()
    return any(marker in low for marker in AUTH_MARKERS)


def write_matching_cookies(path: Path, raw: bytes, url: str) -> Path | None:
    filtered = filter_cookies_for_url(raw, url)
    if not filtered:
        path.unlink(missing_ok=True)
        return None
    path.write_bytes(filtered)
    path.chmod(0o600)
    return path
