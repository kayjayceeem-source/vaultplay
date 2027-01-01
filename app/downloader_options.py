"""High-ceiling download presets, URL detection, safe yt-dlp flag allowlist, and LFME2 cookies.

Single-responsibility helper module used by app.downloader and app.routes_downloads.
"""

from __future__ import annotations

import json

import hashlib
from .cookie_pick import looks_like_auth_error, prefers_cookies_up_front, write_matching_cookies  # noqa: F401

import math
import os
import re
import shlex
import urllib.parse
from pathlib import Path
from typing import Any

from .config import Settings
from .crypto import VaultCryptoError, decrypt_all, encrypt_file
from .naming import validate_display_name

VALID_PRESETS = (
    "best",
    "2160p",
    "1440p",
    "1080p",
    "720p",
    "480p",
    "360p",
    "audio_best",
    "mp3",
)
HEIGHT_BY_PRESET = {
    "2160p": 2160,
    "1440p": 1440,
    "1080p": 1080,
    "720p": 720,
    "480p": 480,
    "360p": 360,
}
VALID_AUDIO_BITRATES = ("320k", "256k", "192k", "128k")
VALID_CONTAINERS = ("auto", "mp4", "mkv", "webm")
VALID_VIDEO_CODECS = ("auto", "h264", "vp9", "av1")
VALID_SPONSORBLOCK = ("none", "sponsor", "all")

MAX_PLAYLIST_ITEMS = 1000
DEFAULT_PLAYLIST_ITEMS = 20
MAX_COOKIE_BYTES = 512 * 1024  # 512 KiB

_SUB_LANGS_RE = re.compile(r"^[a-zA-Z0-9,._-]{1,64}$")
_PLAYLIST_ITEMS_RE = re.compile(r"^[0-9,: -]{1,64}$")
_LIMIT_RATE_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?[KMGkmg]?$")
_DATE_RE = re.compile(r"^[0-9]{8}$|^today(?:-[0-9]+(?:days?|weeks?|months?|years?))?$")
_INT_RE = re.compile(r"^[0-9]{1,5}$")
_FLOAT_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")

# Strictly allowlisted yt-dlp flags. Anything outside these sets is rejected with HTTP 400.
SAFE_BOOL_FLAGS = frozenset(
    {
        "--playlist-reverse",
        "--no-overwrites",
        "--geo-bypass",
        "--force-ipv4",
        "--prefer-free-formats",
        "--embed-chapters",
        "--audio-multistreams",
        "--video-multistreams",
        "--embed-subs",
        "--write-subs",
        "--embed-thumbnail",
        "--embed-metadata",
        "--add-metadata",
    }
)

SAFE_VALUE_FLAGS = frozenset(
    {
        "--match-filter",
        "--age-limit",
        "--dateafter",
        "--datebefore",
        "--limit-rate",
        "--sub-langs",
        "--sponsorblock-remove",
        "--sleep-interval",
        "--max-sleep-interval",
        "--sleep-requests",
    }
)

_YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
    }
)


def is_youtube_url(url: str) -> bool:
    """Return True if the URL points to YouTube or youtu.be."""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return False
    return host in _YOUTUBE_HOSTS or host.endswith(".youtube.com")


def detect_url_kind(url: str) -> dict[str, Any]:
    """Inspect a pasted URL to detect single video, playlist, or YouTube channel/user."""
    yt = is_youtube_url(url)
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return {"kind": "single", "is_youtube": yt, "suggested_batch": False}

    path = (parsed.path or "").strip()
    qs = urllib.parse.parse_qs(parsed.query or "")

    if yt:
        lower_path = path.lower()
        if (
            lower_path.startswith("/@")
            or lower_path.startswith("/channel/")
            or lower_path.startswith("/user/")
            or lower_path.startswith("/c/")
        ):
            return {"kind": "channel", "is_youtube": True, "suggested_batch": True}
        if lower_path.startswith("/playlist") and "list" in qs:
            return {"kind": "playlist", "is_youtube": True, "suggested_batch": True}
        if "list" in qs and qs["list"]:
            return {"kind": "playlist", "is_youtube": True, "suggested_batch": True}

    host = (parsed.hostname or "").lower()
    lower_path = path.lower().rstrip("/")
    # TikTok user profiles: https://www.tiktok.com/@username (not individual /video/ or /photo/)
    if host in ("tiktok.com", "www.tiktok.com", "m.tiktok.com"):
        if lower_path.startswith("/@") and "/video/" not in lower_path and "/photo/" not in lower_path:
            return {"kind": "channel", "is_youtube": False, "suggested_batch": True}
    # Instagram user/reels profiles (not single /p/ or /reel/ post)
    if host in ("instagram.com", "www.instagram.com"):
        segs = [s for s in lower_path.split("/") if s]
        if len(segs) == 1 and segs[0] not in ("p", "reel", "reels", "stories", "explore", "tv"):
            return {"kind": "channel", "is_youtube": False, "suggested_batch": True}
        if len(segs) == 2 and segs[1] == "reels" and segs[0] not in ("p", "reel", "explore"):
            return {"kind": "channel", "is_youtube": False, "suggested_batch": True}
    # SoundCloud sets or Vimeo channels/albums
    if host in ("soundcloud.com", "www.soundcloud.com") and "/sets/" in lower_path:
        return {"kind": "playlist", "is_youtube": False, "suggested_batch": True}
    if host in ("vimeo.com", "www.vimeo.com") and (lower_path.startswith("/channels/") or lower_path.startswith("/showcase/")):
        return {"kind": "channel", "is_youtube": False, "suggested_batch": True}

    if "playlist" in lower_path or ("list" in qs and qs["list"]):
        return {"kind": "playlist", "is_youtube": yt, "suggested_batch": True}

    return {"kind": "single", "is_youtube": yt, "suggested_batch": False}


def _validate_flag_value(flag: str, val: str) -> str:
    v = val.strip()
    if not v or len(v) > 200 or any(ch in v for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"플래그 {flag} 값이 올바르지 않습니다.")
    if flag == "--sub-langs" and not _SUB_LANGS_RE.match(v):
        raise ValueError("--sub-langs 형식이 올바르지 않습니다 (예: ko,en).")
    elif flag == "--limit-rate" and not _LIMIT_RATE_RE.match(v):
        raise ValueError("--limit-rate 형식이 올바르지 않습니다 (예: 2M, 500K).")
    elif flag in ("--dateafter", "--datebefore") and not _DATE_RE.match(v):
        raise ValueError(f"{flag} 형식이 올바르지 않습니다 (예: 20250101 또는 today-7days).")
    elif flag == "--age-limit" and not _INT_RE.match(v):
        raise ValueError("--age-limit 값은 숫자여야 합니다.")
    elif flag in ("--sleep-interval", "--max-sleep-interval", "--sleep-requests"):
        if not _FLOAT_RE.match(v) or float(v) > 300.0:
            raise ValueError(f"{flag} 값은 0~300 사이의 숫자여야 합니다.")
    elif flag == "--sponsorblock-remove":
        if not re.match(r"^[a-zA-Z0-9,_-]{1,80}$", v):
            raise ValueError("--sponsorblock-remove 값이 올바르지 않습니다.")
    return v


def parse_safe_extra_flags(raw: str | None) -> list[str]:
    """Parse and strictly validate extra yt-dlp flags against the safe allowlist.

    Raises ValueError naming the blocked flag on any disallowed or unknown flag.
    """
    text = (raw or "").strip()
    if not text:
        return []
    if len(text) > 512:
        raise ValueError("추가 다운로드 옵션은 최대 512자까지 입력할 수 있습니다.")
    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        raise ValueError("추가 다운로드 옵션의 따옴표가 닫히지 않았습니다.") from exc

    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok.startswith("-"):
            raise ValueError(f"허용되지 않는 인자({tok})가 포함되어 있습니다.")

        if "=" in tok:
            flag, inline_val = tok.split("=", 1)
            if flag in SAFE_VALUE_FLAGS:
                clean_val = _validate_flag_value(flag, inline_val)
                out.extend([flag, clean_val])
                i += 1
                continue
            raise ValueError(f"보안상 허용되지 않는 다운로드 옵션입니다: {flag}")

        if tok in SAFE_BOOL_FLAGS:
            out.append(tok)
            i += 1
            continue

        if tok in SAFE_VALUE_FLAGS:
            if i + 1 >= len(tokens):
                raise ValueError(f"플래그 {tok} 뒤에 값이 필요합니다.")
            clean_val = _validate_flag_value(tok, tokens[i + 1])
            out.extend([tok, clean_val])
            i += 2
            continue

        raise ValueError(f"보안상 허용되지 않는 다운로드 옵션입니다: {tok}")

    return out


def normalize_options(preset: str, options: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize high-ceiling download options."""
    opts = dict(options or {})

    bitrate = str(opts.get("audio_bitrate", "192k")).strip().lower()
    if bitrate not in VALID_AUDIO_BITRATES:
        bitrate = "192k"

    container = str(opts.get("container", "auto")).strip().lower()
    if container not in VALID_CONTAINERS:
        container = "auto"

    video_codec = str(opts.get("video_codec", "auto")).strip().lower()
    if video_codec not in VALID_VIDEO_CODECS:
        video_codec = "auto"

    sponsorblock = str(opts.get("sponsorblock", "none")).strip().lower()
    if sponsorblock not in VALID_SPONSORBLOCK:
        sponsorblock = "none"

    allow_playlist = bool(opts.get("allow_playlist", False))

    # None/unset/0 = unlimited playlist (no --playlist-end). No hardcoded ceiling.
    raw_max = opts.get("max_items")
    if raw_max in (None, "", 0, "0"):
        max_items = None
    else:
        try:
            max_items = max(1, int(raw_max))
        except (TypeError, ValueError):
            max_items = None
        if max_items is not None and max_items > 1_000_000:
            raise ValueError("재생목록 최대 항목 수가 너무 큽니다.")

    playlist_items = str(opts.get("playlist_items") or "").strip()
    if playlist_items and not _PLAYLIST_ITEMS_RE.match(playlist_items):
        raise ValueError("재생목록 범위 형식이 올바르지 않습니다 (예: 1-10).")

    filename_prefix = str(opts.get("filename_prefix") or "").strip()
    if filename_prefix:
        filename_prefix = validate_display_name(filename_prefix, field_label="파일명 접두어")

    embed_subs = bool(opts.get("embed_subs", False))
    sub_langs = str(opts.get("sub_langs") or "ko,en").strip()
    if embed_subs and sub_langs and not _SUB_LANGS_RE.match(sub_langs):
        raise ValueError("자막 언어 코드 형식이 올바르지 않습니다 (예: ko,en).")

    embed_metadata = bool(opts.get("embed_metadata", True))
    smart_pacing = bool(opts.get("smart_pacing", True))

    extra_flags_raw = str(opts.get("extra_flags") or "").strip()
    extra_flags_list = parse_safe_extra_flags(extra_flags_raw) if extra_flags_raw else []

    return {
        "audio_bitrate": bitrate if preset == "mp3" else "192k",
        "container": container if preset not in ("mp3", "audio_best") else "auto",
        "video_codec": video_codec if preset not in ("mp3", "audio_best") else "auto",
        "allow_playlist": allow_playlist,
        "max_items": max_items,
        "playlist_items": playlist_items,
        "filename_prefix": filename_prefix,
        "embed_subs": embed_subs,
        "sub_langs": sub_langs if embed_subs else "",
        "embed_metadata": embed_metadata,
        "sponsorblock": sponsorblock,
        "smart_pacing": smart_pacing,
        "extra_flags": extra_flags_raw,
        "extra_flags_list": extra_flags_list,
    }


def format_label_for(preset: str, options: dict[str, Any]) -> str:
    if preset == "mp3":
        return f"MP3 {options.get('audio_bitrate', '192k')}"
    if preset == "audio_best":
        return "오디오 최고"
    c = options.get("container", "auto")
    c_lbl = f" {c.upper()}" if c and c != "auto" else ""
    labels = {
        "best": "최고 화질",
        "2160p": "4K 2160p",
        "1440p": "QHD 1440p",
        "1080p": "1080p",
        "720p": "720p",
        "480p": "480p",
        "360p": "360p",
    }
    return f"{labels.get(preset, preset)}{c_lbl}"


# ---------------------------------------------------------------------------
# Per-user LFME2-encrypted cookies.txt storage
# ---------------------------------------------------------------------------

def user_cookies_path(settings: Settings, owner_id: int) -> Path:
    return settings.vault_dir / "_cookies" / f"user-{owner_id}.lfme2"


# Latest timestamp representable by datetime (9999-12-31).
MAX_COOKIE_EXPIRY = 253402300799


def validate_cookies_bytes(raw: bytes) -> bytes:
    """Validate Netscape cookies.txt payload (size <= 512 KiB, UTF-8 text, basic sanity)."""
    if not raw or not raw.strip():
        raise ValueError("쿠키 파일이 비어 있습니다.")
    if len(raw) > MAX_COOKIE_BYTES:
        raise ValueError("쿠키 파일은 최대 512 KB까지 업로드할 수 있습니다.")
    if b"\x00" in raw:
        raise ValueError("올바른 텍스트 cookies.txt 파일이 아닙니다.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("쿠키 파일은 UTF-8 텍스트 형식이어야 합니다.") from exc

    def is_cookie(line: str) -> bool:
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            return False
        parts = line.split("\t")
        return len(parts) >= 7 and bool(parts[0].strip())

    lines = [ln.strip() for ln in text.lstrip("\ufeff").splitlines() if ln.strip()]
    has_header = any(ln.startswith("#") and ("netscape http cookie file" in ln.lower() or "http cookie file" in ln.lower()) for ln in lines[:5])
    if not any(is_cookie(ln) for ln in lines):
        if has_header:
            raise ValueError("파일에 저장된 쿠키가 없습니다. 쿠키가 포함된 cookies.txt를 다시 올려 주세요. 기존 쿠키는 그대로 유지됩니다.")
        raise ValueError("Netscape 형식의 cookies.txt 파일만 업로드할 수 있습니다.")
    for line in lines:
        if is_cookie(line):
            expiry = line.split("\t")[4].strip()
            if expiry:
                try:
                    value = float(expiry)
                except ValueError:
                    continue  # Previously accepted nonnumeric expiry values are treated as session cookies.
                if not math.isfinite(value) or abs(value) > MAX_COOKIE_EXPIRY:
                    raise ValueError("쿠키 만료 시간이 올바르지 않습니다. 기존 쿠키는 그대로 유지됩니다.")
    return raw


def save_user_cookies(
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    raw: bytes,
    tmp_dir: Path,
) -> dict[str, Any]:
    """Encrypt and store per-user cookies.txt using LFME2 (never plaintext at rest)."""
    clean = validate_cookies_bytes(raw)
    dst = user_cookies_path(settings, owner_id)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(dst.parent, 0o700)
        except OSError:
            pass
    tmp_plain = tmp_dir / "cookies-upload.txt"
    try:
        tmp_plain.write_bytes(clean)
        if os.name != "nt":
            os.chmod(tmp_plain, 0o600)
        encrypt_file(tmp_plain, dst, master_key, owner_id, f"cookies-{owner_id}")
    finally:
        tmp_plain.unlink(missing_ok=True)
    return get_user_cookies_status(settings, owner_id)


def get_user_cookies_status(settings: Settings, owner_id: int) -> dict[str, Any]:
    dst = user_cookies_path(settings, owner_id)
    if not dst.exists():
        return {"has_cookies": False, "size_bytes": 0, "updated_at": None}
    st = dst.stat()
    from datetime import datetime, timezone
    updated = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
    return {"has_cookies": True, "size_bytes": int(st.st_size), "updated_at": updated}


_COOKIE_SITE_LABELS = (
    ("youtube.com", "YouTube"),
    ("youtu.be", "YouTube"),
    ("instagram.com", "Instagram"),
    ("tiktok.com", "TikTok"),
    ("twitter.com", "X"),
    ("x.com", "X"),
    ("facebook.com", "Facebook"),
    ("reddit.com", "Reddit"),
    ("twitch.tv", "Twitch"),
    ("vimeo.com", "Vimeo"),
)


def summarize_cookie_sites(raw: bytes) -> list[dict[str, Any]]:
    """Return which sites a Netscape cookies.txt covers and their expiry.

    Only domain names and expiry times are read. Cookie names and values are
    never returned or logged.
    """
    sites: dict[str, dict[str, Any]] = {}
    text = raw.decode("utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain = parts[0].strip().lower().lstrip(".")
        try:
            value = float(parts[4].strip() or 0)
            # Previously stored files may contain invalid expiry values.
            expiry = int(value) if math.isfinite(value) and abs(value) <= MAX_COOKIE_EXPIRY else 0
        except (ValueError, OverflowError):
            expiry = 0
        label = None
        for suffix, name in _COOKIE_SITE_LABELS:
            if domain == suffix or domain.endswith("." + suffix):
                label = name
                break
        if label is None:
            label = domain
        site = sites.setdefault(label, {"site": label, "count": 0, "expires_at": None, "session_only": True})
        site["count"] += 1
        if expiry > 0:
            site["session_only"] = False
            # The site stays usable while its longest-lived cookie is valid.
            if site["expires_at"] is None or expiry > site["expires_at"]:
                site["expires_at"] = expiry
    return sorted(sites.values(), key=lambda s: s["site"])


def cookies_status_with_sites(settings: Settings, master_key: bytes | None, owner_id: int) -> dict[str, Any]:
    status = get_user_cookies_status(settings, owner_id)
    status["sites"] = []
    if not status.get("has_cookies") or master_key is None:
        return status
    src = user_cookies_path(settings, owner_id)
    try:
        plain = decrypt_all(src, master_key, owner_id, f"cookies-{owner_id}")
    except (VaultCryptoError, OSError):
        return status
    status["sites"] = summarize_cookie_sites(plain)
    return status


def delete_user_cookies(settings: Settings, owner_id: int) -> bool:
    dst = user_cookies_path(settings, owner_id)
    existed = dst.exists()
    dst.unlink(missing_ok=True)
    return existed


def materialize_user_cookies(
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    job_tmpdir: Path,
) -> Path | None:
    """Decrypt user's LFME2 cookies into a 0600 file inside job_tmpdir (caller MUST unlink)."""
    src = user_cookies_path(settings, owner_id)
    if not src.exists():
        return None
    out_path = job_tmpdir / "cookies.txt"
    try:
        plain = decrypt_all(src, master_key, owner_id, f"cookies-{owner_id}")
        out_path.write_bytes(plain)
        if os.name != "nt":
            os.chmod(out_path, 0o600)
        return out_path
    except VaultCryptoError:
        out_path.unlink(missing_ok=True)
        return None


_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
_TRACKING_PARAMS = {"si", "feature", "pp", "ab_channel", "themeRefresh"}

def make_dedup_key(url: str, preset: str, options_json: str | dict[str, Any]) -> str:
    """Precomputed duplicate key stored on download_jobs.dedup_key."""
    if isinstance(options_json, dict):
        opts = options_json
    else:
        try:
            opts = json.loads(options_json or "{}")
        except json.JSONDecodeError:
            opts = {}
    if not isinstance(opts, dict):
        opts = {}
    url_key = canonical_download_url(url, bool(opts.get("allow_playlist")))
    return url_key + "\x1f" + download_quality_key(preset, opts)


def canonical_download_url(url: str, allow_playlist: bool = False) -> str:
    """Canonical key for duplicate detection.

    YouTube watch / youtu.be / shorts / embed / live links for the same video map to
    one key. When playlist mode is on and a list id is present, the playlist id is
    part of the key. Other sites keep scheme/host/path and query minus tracking params.
    """
    raw = (url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw
    host = (parsed.hostname or "").lower().rstrip(".")
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    if is_youtube_url(raw):
        parts = [p for p in parsed.path.split("/") if p]
        video_id = ""
        if host == "youtu.be" and parts:
            video_id = parts[0]
        elif parts and parts[0] == "watch":
            video_id = (query.get("v") or [""])[0]
        elif len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
            video_id = parts[1]
        list_id = (query.get("list") or [""])[0]
        if allow_playlist and list_id:
            return f"youtube:list:{list_id}"
        if video_id and _YT_ID_RE.match(video_id):
            return f"youtube:{video_id}"
        if list_id:
            return f"youtube:list:{list_id}"
    if host in ("instagram.com", "www.instagram.com"):
        from .instagram_listing import instagram_shortcode

        code = instagram_shortcode(raw)
        if code:
            return f"instagram:{code}"
    kept = sorted(
        (k, v)
        for k, vals in query.items()
        if k not in _TRACKING_PARAMS and not k.lower().startswith("utm_")
        for v in vals
    )
    path = parsed.path.rstrip("/") or "/"
    scheme = (parsed.scheme or "https").lower()
    return urllib.parse.urlunsplit((scheme, host, path, urllib.parse.urlencode(kept), ""))


def download_quality_key(preset: str, opts: dict[str, Any]) -> str:
    """Preset/resolution identity: same URL with a different preset or quality is not a duplicate."""
    preset = str(preset or "best")
    bits = [preset]
    if preset in ("mp3", "audio_best"):
        bits.append(str(opts.get("audio_bitrate") or "192k") if preset == "mp3" else "")
    else:
        bits.append(str(opts.get("container") or "auto"))
        bits.append(str(opts.get("video_codec") or "auto"))
    bits.append("playlist" if opts.get("allow_playlist") else "single")
    if opts.get("allow_playlist"):
        bits.append(str(opts.get("max_items") or "all"))
        bits.append(str(opts.get("playlist_items") or ""))
    return "|".join(bits)


def serialize_job(row: Any) -> dict[str, Any]:
    try:
        options = json.loads(row["options_json"] or "{}")
    except json.JSONDecodeError:
        options = {}
    try:
        media_ids = json.loads(row["media_ids_json"] or "[]")
    except json.JSONDecodeError:
        media_ids = []
    return {
        "id": str(row["id"]),
        "url": str(row["url"]),
        "preset": str(row["preset"]),
        "options": options,
        "collection_id": row["collection_id"],
        "status": str(row["status"]),
        "progress_pct": float(row["progress_pct"] or 0.0),
        "speed_text": str(row["speed_text"] or ""),
        "eta_text": str(row["eta_text"] or ""),
        "title": str(row["title"] or ""),
        "format_label": str(row["format_label"] or ""),
        "media_ids": media_ids,
        "error_message": str(row["error_message"] or ""),
        "batch_id": str(row["batch_id"]) if "batch_id" in row.keys() and row["batch_id"] else None,
        "queue_priority": int(row["queue_priority"] or 0) if "queue_priority" in row.keys() else 0,
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "wake_at": str(row["wake_at"]) if "wake_at" in row.keys() and row["wake_at"] else None,
        "pause_reason": str(row["pause_reason"]) if "pause_reason" in row.keys() and row["pause_reason"] else None,
    }

