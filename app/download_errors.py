"""Privacy-safe classification of download errors for server logs."""
from __future__ import annotations

_CLASSES = (
    ("rate_limit", ("429", "too many requests", "rate limit", "rate-limit", "속도 제한", "요청 제한")),
    ("private", ("private video", "non-public", "비공개")),
    ("format_unavailable", ("requested format", "no video formats", "format is not available", "형식 없음", "형식을 찾")),
    ("size_limit", ("too large", "max-filesize", "max_filesize", "file size", "quota", "용량", "저장 공간", "no space left", "disk space")),
    ("auth_required", ("sign in", "login", "members-only", "members only", "age-restricted", "로그인", "쿠키")),
    ("forbidden", ("403", "forbidden")),
    ("unavailable", ("video unavailable", "not available", "has been removed", "deleted", "404", "삭제된")),
    ("network", ("timed out", "timeout", "connection", "network", "name resolution", "네트워크", "연결")),
)


def classify_download_error(message: str) -> str:
    """Return a fixed category; never include the original message in logs."""
    low = (message or "").lower()
    for name, markers in _CLASSES:
        if any(marker in low for marker in markers):
            return name
    return "unknown"
