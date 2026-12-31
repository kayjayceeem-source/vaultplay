"""List Instagram post shortcodes through gallery-dl without downloading media.

Usage:
    <ytdlp-venv python> app/gallerydl_guard.py --section reels|posts --url URL [--cookies FILE]

The process installs the same socket SSRF guard used by yt-dlp, then asks
gallery-dl only for profile listing pages. It reads each reel or post code from
the listing response and does not call the per-item media detail endpoint.

Output is one JSON object per line:
    {"type":"item","code":"...","section":"reels","pinned":false,"kind":"video"}
    {"type":"chunk","count":12}
    {"type":"error","category":"rate_limit","message":"..."}
    {"type":"done","count":3}

gallery-dl can exit 0 after an error, so callers must read the error record.
Between chunks the process waits for one stdin line ("continue" or "stop")
so the parent can let a download use the Instagram request slot.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

CHUNK_SIZE = 12
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_RATE_LIMIT = 3
EXIT_LOGIN = 4
EXIT_CHALLENGE = 5
EXIT_NOT_FOUND = 6
EXIT_TOOL = 7
EXIT_UNKNOWN = 8

_EXIT_BY_CATEGORY = {
    "rate_limit": EXIT_RATE_LIMIT,
    "login": EXIT_LOGIN,
    "challenge": EXIT_CHALLENGE,
    "not_found": EXIT_NOT_FOUND,
    "tool": EXIT_TOOL,
    "unknown": EXIT_UNKNOWN,
}


def _load_ssrf_guard() -> None:
    guard_path = Path(__file__).resolve().with_name("ytdlp_guard.py")
    spec = importlib.util.spec_from_file_location("keepplay_ytdlp_guard", guard_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("guard missing")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.install_socket_ssrf_guard()


def emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def classify_listing_error(exc: BaseException) -> str:
    text = f"{exc.__class__.__name__} {exc}".lower()
    if "429" in text or "too many requests" in text or "rate limit" in text:
        return "rate_limit"
    if "challenge" in text:
        return "challenge"
    if (
        "login" in text
        or "authrequired" in text
        or "authenticated cookies" in text
        or "redirect to login" in text
    ):
        return "login"
    if "notfound" in text or "could not be found" in text or "not found" in text:
        return "not_found"
    if isinstance(exc, ImportError) or "no module named" in text:
        return "tool"
    return "unknown"


def _code_ok(code: str) -> bool:
    if not code or len(code) > 64:
        return False
    return all(ch.isalnum() or ch in "-_" for ch in code)


def _pinned(node: dict[str, Any], media: dict[str, Any]) -> bool:
    for source in (node, media):
        for key in (
            "clips_tab_pinned_user_ids",
            "timeline_pinned_user_ids",
            "pinned",
        ):
            value = source.get(key)
            if value:
                return True
    return False


def _kind(node: dict[str, Any], media: dict[str, Any]) -> str:
    product = str(media.get("product_type") or node.get("product_type") or "")
    if product == "clips":
        return "video"
    media_type = media.get("media_type", node.get("media_type"))
    if media_type == 1:
        return "photo"
    if media_type == 2:
        return "video"
    if media_type == 8:
        return "carousel"
    if media.get("video_versions") or node.get("video_versions"):
        return "video"
    return "unknown"


def _reel_code(node: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    media = node.get("media") if isinstance(node.get("media"), dict) else node
    code = str(media.get("code") or node.get("code") or "").strip()
    return code, media


def iter_listing(extractor: Any, section: str) -> Iterable[dict[str, Any]]:
    handle = extractor.item
    if section == "reels":
        nodes = extractor.api.user_reels(handle)
    else:
        nodes = extractor.api.user_feed(handle)
    for node in nodes:
        if not isinstance(node, dict):
            continue
        code, media = _reel_code(node)
        if not _code_ok(code):
            continue
        yield {
            "type": "item",
            "code": code,
            "section": section,
            "pinned": _pinned(node, media),
            "kind": _kind(node, media),
        }


def _configure_gallery_dl(cookies: str | None) -> None:
    from gallery_dl import config

    config.clear()
    config.set(("cache",), "file", None)
    config.set(("extractor", "instagram"), "user-cache", "memory")
    config.set(("extractor",), "cookies-update", False)
    config.set(("extractor",), "retries", 0)
    if cookies:
        config.set(("extractor",), "cookies", cookies)


def _instagram_url(url: str) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or host not in ("instagram.com", "www.instagram.com"):
        raise ValueError("unsupported url")
    return url


def run(section: str, url: str, cookies: str | None) -> int:
    try:
        _load_ssrf_guard()
    except Exception as exc:
        emit({"type": "error", "category": "tool", "message": type(exc).__name__})
        return EXIT_TOOL

    try:
        _instagram_url(url)
        _configure_gallery_dl(cookies)
        from gallery_dl import extractor
    except ImportError as exc:
        emit({"type": "error", "category": "tool", "message": type(exc).__name__})
        return EXIT_TOOL
    except ValueError:
        emit({"type": "error", "category": "unknown", "message": "unsupported url"})
        return EXIT_USAGE

    try:
        extr = extractor.find(url)
        if extr is None:
            emit({"type": "error", "category": "not_found", "message": "no extractor"})
            return EXIT_NOT_FOUND
        extr.initialize()
        extr.login()
        if not getattr(extr, "_logged_in", False):
            emit({"type": "error", "category": "login", "message": "login required"})
            return EXIT_LOGIN

        count = 0
        in_chunk = 0
        for item in iter_listing(extr, section):
            emit(item)
            count += 1
            in_chunk += 1
            if in_chunk >= CHUNK_SIZE:
                emit({"type": "chunk", "count": in_chunk})
                line = sys.stdin.readline()
                if line.strip() == "stop":
                    emit({"type": "done", "count": count, "stopped": True})
                    return EXIT_OK
                in_chunk = 0
        emit({"type": "done", "count": count})
        return EXIT_OK
    except Exception as exc:
        category = classify_listing_error(exc)
        emit({"type": "error", "category": category, "message": exc.__class__.__name__})
        return _EXIT_BY_CATEGORY.get(category, EXIT_UNKNOWN)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--section", choices=("reels", "posts"), required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--cookies")
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args(argv)
    if args.self_check:
        try:
            import gallery_dl  # noqa: F401
        except ImportError:
            emit({"type": "error", "category": "tool", "message": "gallery_dl missing"})
            return EXIT_TOOL
        emit({"type": "done", "count": 0})
        return EXIT_OK
    return run(args.section, args.url, args.cookies)


if __name__ == "__main__":
    raise SystemExit(main())
