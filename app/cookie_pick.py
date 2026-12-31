"""Choose stored cookies for a download without a per-download opt-in.

Uploaded cookies are used automatically. Only cookies for the request host
are written to the temporary file. Sites that usually work logged out are
tried without cookies first; Instagram uses matching cookies up front.
"""
from __future__ import annotations

import ipaddress
import urllib.parse
from functools import lru_cache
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


def _normalize_domain(domain: str) -> str:
    domain = domain.lower().rstrip(".")
    if domain.isascii():
        return domain
    labels = []
    for label in domain.split("."):
        labels.append("xn--" + label.encode("punycode").decode("ascii") if not label.isascii() else label)
    return ".".join(labels)


@lru_cache(maxsize=1)
def _public_suffix_rules() -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Load the bundled Mozilla Public Suffix List once; never fetch at runtime."""
    exact, wildcards, exceptions = set(), set(), set()
    path = Path(__file__).with_name("public_suffix_list.dat")
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        rule = line.split()[0]
        if rule.startswith("!"):
            exceptions.add(_normalize_domain(rule[1:]))
        elif rule.startswith("*."):
            wildcards.add(_normalize_domain(rule[2:]))
        else:
            exact.add(_normalize_domain(rule))
    return frozenset(exact), frozenset(wildcards), frozenset(exceptions)


def _is_public_suffix(domain: str) -> bool:
    exact, wildcards, exceptions = _public_suffix_rules()
    labels = domain.split(".")
    suffix_length = 1  # Default rule: every top-level domain is a public suffix.
    for i in range(len(labels)):
        candidate = ".".join(labels[i:])
        if candidate in exceptions:
            # An exception makes this name registrable; its parent is the suffix.
            return i > 0
        length = len(labels) - i
        if candidate in exact:
            suffix_length = max(suffix_length, length)
        if i > 0 and candidate in wildcards:
            suffix_length = max(suffix_length, length + 1)
    return len(labels) <= suffix_length


def cookie_domain_matches(cookie_domain: str, host: str) -> bool:
    domain = cookie_domain.strip().lower()
    if domain.startswith("#httponly_"):
        domain = domain[len("#httponly_"):]
    domain = domain.lstrip(".")
    if not domain or not host:
        return False
    try:
        domain = _normalize_domain(domain)
        host = _normalize_domain(host)
    except UnicodeError:
        return False

    # Local hosts and IP addresses never extend cookies to other hosts.
    if host == domain:
        if domain == "localhost":
            return True
        try:
            ipaddress.ip_address(domain)
            return True
        except ValueError:
            pass
    for literal in (domain, host):
        try:
            ipaddress.ip_address(literal)
            return False
        except ValueError:
            pass

    if "." not in domain or any(not label for label in domain.split(".")):
        return False
    if any(c.isspace() or c in "/\\:*" for c in domain):
        return False
    if host != domain and not host.endswith("." + domain):
        return False
    return not _is_public_suffix(domain)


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
