"""Privacy-safe classification of download errors for server logs."""
from __future__ import annotations

import logging
import signal
from typing import Any

logger = logging.getLogger("vaultplay.downloader")

DOWNLOAD_TOOL_ERROR = "다운로드 도구를 실행할 수 없어요 (관리자 확인 필요)"
GUARD_FAILURE_EXIT_CODE = 78
GUARD_FAILURE_MARKER = "KEEPPLAY_DOWNLOAD_TOOL_UNAVAILABLE"
_CRASH_SIGNALS = {
    int(getattr(signal, name))
    for name in ("SIGSEGV", "SIGABRT", "SIGILL", "SIGBUS", "SIGFPE")
    if hasattr(signal, name)
}


class DownloadToolUnavailable(RuntimeError):
    '''The yt-dlp interpreter or its guard could not run.'''

    def __init__(self) -> None:
        super().__init__(DOWNLOAD_TOOL_ERROR)


def tool_unavailable(source: str, detail: str = "") -> DownloadToolUnavailable:
    logger.warning(
        "download tool failed reason=download_tool_unavailable source=%s detail=%s",
        source, detail,
    )
    return DownloadToolUnavailable()


def start_download_tool(popen: Any, cmd: list[str], source: str, **kwargs: Any) -> Any:
    try:
        return popen(cmd, **kwargs)
    except OSError as exc:
        raise tool_unavailable(source, type(exc).__name__) from exc


def contains_tool_failure(line: str) -> bool:
    line = line.strip()
    if line == GUARD_FAILURE_MARKER:
        return True
    if line.startswith("Fatal Python error:"):
        return True
    if line in (
        "ModuleNotFoundError: No module named 'yt_dlp'",
        "ModuleNotFoundError: No module named 'yt_dlp.__main__'",
    ):
        return True
    if "can't open file" in line and "ytdlp_guard.py" in line:
        return True
    return "error while loading shared libraries" in line


def is_tool_process_failure(returncode: int | None, output: str = "") -> bool:
    if not returncode:
        return False
    if returncode == GUARD_FAILURE_EXIT_CODE or -returncode in _CRASH_SIGNALS:
        return True
    return any(contains_tool_failure(line) for line in output.splitlines())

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
    if DOWNLOAD_TOOL_ERROR in (message or "") or any(
        contains_tool_failure(line) for line in (message or "").splitlines()
    ):
        return "download_tool_unavailable"
    for name, markers in _CLASSES:
        if any(marker in low for marker in markers):
            return name
    return "unknown"
