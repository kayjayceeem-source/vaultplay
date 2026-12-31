"""Instagram profile listing for KeepPlay batch downloads.

gallery-dl lists post shortcodes. Each video is still downloaded later by yt-dlp.
"""
from __future__ import annotations

import json
import selectors
import os
import re
import signal
import subprocess
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Iterator

from .download_errors import start_download_tool
from .instagram_limits import GATE, InstagramGate

_USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
_SHORTCODE_RE = re.compile(r"^[A-Za-z0-9_-]{5,64}$")
_RESERVED = {"p", "reel", "reels", "tv", "stories", "explore", "accounts", "about", "legal"}
_GUARD = Path(__file__).resolve().with_name("gallerydl_guard.py")
LISTING_IDLE_TIMEOUT_SEC = 120.0
MAX_LISTING_ITEMS = 5000
CHUNK_SIZE = 12

ERROR_MESSAGES = {
    "cookies_required": "인스타 로그인 쿠키가 필요해요. 쿠키 파일을 올려 주세요.",
    "login": "인스타그램 로그인이 만료되었습니다. 브라우저에서 쿠키를 다시 내보내 올려 주세요.",
    "challenge": "인스타그램에서 계정 확인을 요구합니다. 브라우저에서 확인한 뒤 다시 시도해 주세요.",
    "rate_limit": "인스타그램 요청 제한으로 인스타그램 다운로드를 잠시 멈췄습니다.",
    "not_found": "프로필을 찾을 수 없거나 접근 권한이 없습니다. 쿠키를 확인해 주세요.",
    "tool": "인스타그램 목록을 불러올 준비가 아직 안 됐어요. 관리자 화면에서 다운로드 도구를 업데이트해 주세요.",
    "unknown": "인스타그램 프로필 목록을 불러오지 못했습니다.",
}


class InstagramListingError(RuntimeError):
    def __init__(self, category: str, message: str | None = None) -> None:
        self.category = category
        super().__init__(message or ERROR_MESSAGES.get(category, ERROR_MESSAGES["unknown"]))


def parse_instagram_profile(url: str) -> dict[str, str] | None:
    """Return {username, section} for a profile or reels tab, else None."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host not in ("instagram.com", "www.instagram.com"):
        return None
    segs = [s for s in (parsed.path or "").split("/") if s]
    if len(segs) == 1 and segs[0].lower() not in _RESERVED and _USERNAME_RE.match(segs[0]):
        return {"username": segs[0], "section": "profile"}
    if (
        len(segs) == 2
        and segs[1].lower() == "reels"
        and segs[0].lower() not in _RESERVED
        and _USERNAME_RE.match(segs[0])
    ):
        return {"username": segs[0], "section": "reels"}
    if (
        len(segs) == 2
        and segs[1].lower() == "posts"
        and segs[0].lower() not in _RESERVED
        and _USERNAME_RE.match(segs[0])
    ):
        return {"username": segs[0], "section": "posts"}
    return None


def instagram_shortcode(url: str) -> str | None:
    """Extract the post shortcode from /p/, /reel/, /reels/, /tv/ links."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host not in ("instagram.com", "www.instagram.com"):
        return None
    segs = [s for s in (parsed.path or "").split("/") if s]
    code = ""
    if len(segs) >= 2 and segs[0].lower() in ("p", "reel", "reels", "tv"):
        code = segs[1]
    elif len(segs) >= 3 and segs[1].lower() in ("p", "reel", "reels", "tv"):
        code = segs[2]
    if _SHORTCODE_RE.match(code):
        return code
    return None


def canonical_post_url(code: str) -> str:
    return f"https://www.instagram.com/p/{code}/"


def sections_for(profile: dict[str, str]) -> list[str]:
    if profile["section"] == "reels":
        return ["reels"]
    if profile["section"] == "posts":
        return ["posts"]
    return ["reels", "posts"]


def filter_instagram_cookies(raw: bytes) -> bytes:
    """Keep Netscape cookie lines for instagram.com, including #HttpOnly_ lines."""
    kept = ["# Netscape HTTP Cookie File"]
    for line in raw.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") and not stripped.startswith("#HttpOnly_"):
            continue
        parts = stripped.split("\t")
        if len(parts) < 7:
            continue
        domain = parts[0]
        if domain.startswith("#HttpOnly_"):
            domain = domain[len("#HttpOnly_"):]
        domain = domain.lstrip(".").lower()
        if domain == "instagram.com" or domain.endswith(".instagram.com"):
            kept.append(stripped)
    return ("\n".join(kept) + "\n").encode("utf-8")


def cookies_have_sessionid(raw: bytes) -> bool:
    for line in raw.decode("utf-8", errors="replace").splitlines():
        parts = line.strip().split("\t")
        if len(parts) >= 7 and parts[5] == "sessionid" and parts[6]:
            return True
    return False


def build_listing_command(python_path: Path, section: str, username: str, cookie_path: Path | None) -> list[str]:
    url = f"https://www.instagram.com/{username}/"
    if section == "reels":
        url = f"https://www.instagram.com/{username}/reels/"
    elif section == "posts":
        url = f"https://www.instagram.com/{username}/posts/"
    cmd = [str(python_path), str(_GUARD), "--section", section, "--url", url]
    if cookie_path is not None:
        cmd.extend(["--cookies", str(cookie_path)])
    return cmd


def parse_listing_line(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line:
        return None
    try:
        data = json.loads(line)
    except ValueError:
        return None
    if isinstance(data, dict):
        return data
    return None


def iter_listing_process(
    cmd: list[str],
    *,
    env: dict[str, str],
    cancelled: Callable[[], bool] | None = None,
    idle_timeout: float = LISTING_IDLE_TIMEOUT_SEC,
    on_chunk: Callable[[], str] | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield listing records. After a chunk, on_chunk returns 'continue' or 'stop'."""
    proc = start_download_tool(
        subprocess.Popen,
        cmd,
        "instagram-list",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.PIPE,
        text=False,
        start_new_session=True,
        shell=False,
        env=env,
    )
    assert proc.stdout is not None
    saw_error: dict[str, Any] | None = None
    saw_done = False
    pending = b""
    stdout_fd = proc.stdout.fileno()
    try:
        while True:
            if cancelled is not None and cancelled():
                _stop_process(proc)
                return
            # Read raw bytes. A text wrapper can hide later lines in its buffer,
            # and select() would then wait until the idle timeout while the child
            # waits for "continue" on stdin.
            if b"\n" not in pending:
                ready = selectors.DefaultSelector()
                ready.register(stdout_fd, selectors.EVENT_READ)
                try:
                    if not ready.select(idle_timeout):
                        _stop_process(proc)
                        raise InstagramListingError("unknown", "인스타그램 목록을 불러오는 데 시간이 너무 오래 걸려 중단했습니다.")
                finally:
                    ready.close()
                chunk = os.read(stdout_fd, 65536)
                if not chunk:
                    if not pending:
                        break
                    line = pending.decode("utf-8", errors="replace")
                    pending = b""
                    record = parse_listing_line(line)
                    if record is not None:
                        kind = record.get("type")
                        if kind == "error":
                            saw_error = record
                        elif kind == "done":
                            saw_done = True
                            yield record
                        else:
                            yield record
                    break
                pending += chunk
                if b"\n" not in pending:
                    continue
            raw_line, pending = pending.split(b"\n", 1)
            line = raw_line.decode("utf-8", errors="replace")
            record = parse_listing_line(line)
            if record is None:
                continue
            kind = record.get("type")
            if kind == "error":
                saw_error = record
                continue
            if kind == "done":
                saw_done = True
                yield record
                continue
            yield record
            if kind == "chunk":
                decision = "continue" if on_chunk is None else on_chunk()
                if proc.stdin is not None:
                    proc.stdin.write((decision + "\n").encode("utf-8"))
                    proc.stdin.flush()
                if decision == "stop":
                    return
        code = proc.wait(timeout=5)
        stderr = ""
        if proc.stderr is not None:
            stderr_raw = proc.stderr.read() or b""
        stderr = stderr_raw.decode("utf-8", errors="replace") if isinstance(stderr_raw, bytes) else stderr_raw
        if saw_error is not None:
            category = str(saw_error.get("category") or "unknown")
            raise InstagramListingError(category)
        if code != 0 and not saw_done:
            category = _category_from_exit(code, stderr)
            raise InstagramListingError(category)
    finally:
        if proc.poll() is None:
            _stop_process(proc)


def _category_from_exit(code: int, stderr: str) -> str:
    mapping = {3: "rate_limit", 4: "login", 5: "challenge", 6: "not_found", 7: "tool"}
    if code in mapping:
        return mapping[code]
    low = stderr.lower()
    if "429" in low:
        return "rate_limit"
    if "login" in low:
        return "login"
    return "unknown"


def _stop_process(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=3)
    except Exception:
        pass


def listing_env(work_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    for key in ("HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "TMPDIR"):
        env[key] = str(work_dir)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def is_instagram_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host in ("instagram.com", "www.instagram.com")
