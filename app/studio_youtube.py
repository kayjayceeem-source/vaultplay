"""KeepPlay v1.1.0 — Strict YouTube URL → Library Importer for Editing Studio.

Security controls:
  - HTTPS-only YouTube URLs (allowlisted YouTube hostnames only, no credentials/ports).
  - Pre-flight DNS + IP check using ytdlp_guard.is_forbidden_ip (unwraps IPv4-mapped IPv6,
    blocks not ip.is_global including loopback, private LAN, Tailscale/CGNAT 100.64.0.0/10).
  - Child-process socket.getaddrinfo monkey-patch via app/ytdlp_guard.py (list args, shell=False).
  - Passes --proto -all,http,https when supported by yt-dlp, --no-playlist, bounded file size & timeout.
  - Per-user concurrency cap (HTTP 429) and 0700 temp dir cleaned in finally.
  - Encrypts downloaded media into KeepPlay Library via serialized_quota_write.
"""

from __future__ import annotations

import hashlib
import logging
import socket
import subprocess
import tempfile
import threading
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from .auth import utc_now_iso
from .config import Settings
from .crypto import encrypt_file
from .downloader import resolve_ytdlp_python
from .ingest import asset_path, generate_thumb
from .studio_render import probe_media
from .quotas import serialized_quota_write
from .routes_media import _load_collections_map, _load_tags_map, _serialize_media
from .ytdlp_guard import is_forbidden_ip

logger = logging.getLogger("vaultplay.studio_youtube")

ALLOWED_YOUTUBE_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
})

_YTDLP_GUARD_SCRIPT = Path(__file__).resolve().with_name("ytdlp_guard.py")
MAX_PER_USER_YT_IMPORTS = 2
STUDIO_YT_TIMEOUT_SEC = 240
STUDIO_YT_MAX_FILESIZE = "300M"

_YT_LOCK = threading.Lock()
_YT_INFLIGHT: dict[int, int] = {}
_PROTO_SUPPORTED: Optional[bool] = None


class StudioYouTubeError(ValueError):
    """Raised on invalid/blocked YouTube URL or download failure."""


class StudioYouTubeQueueFull(RuntimeError):
    """Raised when user exceeds concurrent Studio YouTube import limit (429)."""


def validate_youtube_url(
    raw_url: str,
    *,
    resolver: Optional[Callable[..., list[Any]]] = None,
) -> str:
    """Validate an HTTPS-only YouTube URL and block any non-global resolved IP (SSRF)."""
    url = (raw_url or "").strip()
    if not url or len(url) > 2048:
        raise StudioYouTubeError("올바른 유튜브 링크를 입력해 주세요.")
    if any(ch in url for ch in ("\r", "\n", "\x00")):
        raise StudioYouTubeError("허용되지 않는 문자가 포함된 링크입니다.")

    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme or "").lower() != "https":
        raise StudioYouTubeError("보안을 위해 https:// 유튜브 링크만 지원합니다.")
    if parsed.username is not None or parsed.password is not None:
        raise StudioYouTubeError("인증 정보가 포함된 링크는 허용되지 않습니다.")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if host not in ALLOWED_YOUTUBE_HOSTS:
        raise StudioYouTubeError("YouTube(youtube.com / youtu.be) 링크만 가져올 수 있습니다.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise StudioYouTubeError("URL 포트 번호가 올바르지 않습니다.") from exc
    if port is not None and port != 443:
        raise StudioYouTubeError("표준 HTTPS 포트(443)만 허용됩니다.")

    resolve_fn = resolver or socket.getaddrinfo
    try:
        infos = resolve_fn(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise StudioYouTubeError("유튜브 주소를 확인할 수 없습니다.") from exc
    if not infos:
        raise StudioYouTubeError("유튜브 주소를 확인할 수 없습니다.")

    for info in infos:
        sockaddr = info[4]
        ip_str = str(sockaddr[0]) if sockaddr else ""
        if not ip_str or is_forbidden_ip(ip_str):
            raise StudioYouTubeError("내부 또는 허용되지 않는 네트워크 주소는 차단됩니다.")

    return url


def _ytdlp_supports_proto(py_exe: Path) -> bool:
    global _PROTO_SUPPORTED
    if _PROTO_SUPPORTED is not None:
        return _PROTO_SUPPORTED
    try:
        proc = subprocess.run(
            [str(py_exe), str(_YTDLP_GUARD_SCRIPT), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        _PROTO_SUPPORTED = "--proto" in (proc.stdout or "")
    except Exception:
        _PROTO_SUPPORTED = False
    return _PROTO_SUPPORTED


def _acquire_user_slot(owner_id: int) -> None:
    with _YT_LOCK:
        cur = _YT_INFLIGHT.get(owner_id, 0)
        if cur >= MAX_PER_USER_YT_IMPORTS:
            raise StudioYouTubeQueueFull("동시에 가져올 수 있는 유튜브 요청 한도를 초과했습니다.")
        _YT_INFLIGHT[owner_id] = cur + 1


def _release_user_slot(owner_id: int) -> None:
    with _YT_LOCK:
        cur = _YT_INFLIGHT.get(owner_id, 0)
        if cur <= 1:
            _YT_INFLIGHT.pop(owner_id, None)
        else:
            _YT_INFLIGHT[owner_id] = cur - 1


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def import_youtube_to_library(
    *,
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    url: str,
    kind: str = "audio",
) -> dict[str, Any]:
    """Download a YouTube audio or video item safely via ytdlp_guard and save into KeepPlay Library."""
    clean_url = validate_youtube_url(url)
    if kind not in ("audio", "video"):
        raise StudioYouTubeError("kind는 audio 또는 video여야 합니다.")

    _acquire_user_slot(owner_id)
    try:
        settings.tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        py_exe, _ = resolve_ytdlp_python(settings)

        with tempfile.TemporaryDirectory(dir=settings.tmp_dir, prefix="vp-styt-") as td:
            td_path = Path(td)
            out_tpl = str(td_path / "%(title).100s.%(ext)s")
            cmd = [
                str(py_exe),
                str(_YTDLP_GUARD_SCRIPT),
                "--no-playlist",
                "--no-warnings",
                "--max-filesize", STUDIO_YT_MAX_FILESIZE,
                "-o", out_tpl,
            ]
            if _ytdlp_supports_proto(py_exe):
                cmd.extend(["--proto", "-all,http,https"])

            if kind == "audio":
                cmd.extend([
                    "-f", "bestaudio/best",
                    "-x",
                    "--audio-format", "mp3",
                    "--audio-quality", "192K",
                ])
            else:
                cmd.extend([
                    "-f", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best[height<=1080]",
                    "--merge-output-format", "mp4",
                ])

            cmd.append("--")
            cmd.append(clean_url)

            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=STUDIO_YT_TIMEOUT_SEC,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise StudioYouTubeError("유튜브 다운로드 시간이 초과되었습니다.") from exc

            if proc.returncode != 0:
                err_tail = (proc.stderr or proc.stdout or "").strip()[-240:]
                raise StudioYouTubeError(f"유튜브 가져오기에 실패했습니다: {err_tail}")

            files = sorted(
                (p for p in td_path.iterdir() if p.is_file() and not p.name.endswith(".part")),
                key=lambda p: p.stat().st_size,
                reverse=True,
            )
            if not files:
                raise StudioYouTubeError("다운로드된 미디어 파일을 찾을 수 없습니다.")
            dl_file = files[0]
            plain_size = dl_file.stat().st_size
            if plain_size <= 0:
                raise StudioYouTubeError("다운로드된 파일이 비어 있습니다.")

            probe = probe_media(dl_file)
            title = dl_file.stem.strip()[:120] or ("YouTube 오디오" if kind == "audio" else "YouTube 영상")
            mime_type = "audio/mpeg" if kind == "audio" else "video/mp4"
            sha256_hex = _sha256_file(dl_file)

            new_id = uuid.uuid4().hex
            new_aid = uuid.uuid4().hex
            new_dst = asset_path(settings.vault_dir, new_aid)
            new_thumb_aid = ""
            thumb_size = 0

            written: list[Path] = []
            try:
                encrypt_file(dl_file, new_dst, master_key, owner_id, new_aid)
                written.append(new_dst)

                if kind == "video":
                    thumb_jpg = td_path / "thumb.jpg"
                    try:
                        generate_thumb(
                            dl_file,
                            thumb_jpg,
                            probe.duration,
                            at_sec=min(1.0, max(0.0, probe.duration * 0.15)),
                            threads=settings.ffmpeg_threads,
                        )
                        if thumb_jpg.is_file() and thumb_jpg.stat().st_size > 0:
                            new_thumb_aid = f"thb_{uuid.uuid4().hex}"
                            thumb_dst = asset_path(settings.vault_dir, new_thumb_aid)
                            encrypt_file(thumb_jpg, thumb_dst, master_key, owner_id, new_thumb_aid)
                            written.append(thumb_dst)
                            thumb_size = thumb_jpg.stat().st_size
                    except Exception:
                        new_thumb_aid = ""
                        thumb_size = 0

                now = utc_now_iso()
                with serialized_quota_write(settings.db_path, owner_id, plain_size + thumb_size) as con:
                    con.execute(
                        "INSERT INTO media_items "
                        "(id, owner_id, title, channel, description, duration_sec, width, height, "
                        " fps, codec, mime_type, plain_size, video_asset_id, thumb_asset_id, "
                        " preview_asset_id, source_name, source_sha256, parent_media_id, edited_at, "
                        " deleted_at, favorite, created_at, ingested_at) "
                        "VALUES (?, ?, ?, 'YouTube', '', ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, NULL, NULL, NULL, 0, ?, ?)",
                        (
                            new_id,
                            owner_id,
                            title,
                            probe.duration,
                            probe.width if kind == "video" else 0,
                            probe.height if kind == "video" else 0,
                            30.0 if kind == "video" else 0.0,
                            "mp3" if kind == "audio" else "h264",
                            mime_type,
                            plain_size,
                            new_aid,
                            new_thumb_aid,
                            dl_file.name,
                            sha256_hex,
                            now,
                            now,
                        ),
                    )
                    row = con.execute(
                        "SELECT m.*, mp.title AS parent_title, wp.position_sec, wp.updated_at AS progress_updated_at "
                        "FROM media_items m "
                        "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
                        "LEFT JOIN media_items mp ON mp.id = m.parent_media_id "
                        "WHERE m.id = ? AND m.owner_id = ?",
                        (owner_id, new_id, owner_id),
                    ).fetchone()
                    tags = _load_tags_map(con, [new_id]).get(new_id, [])
                    cols = _load_collections_map(con, [new_id]).get(new_id, [])
                written.clear()
                return _serialize_media(row, tags, cols)
            except Exception:
                for p in written:
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise
    finally:
        _release_user_slot(owner_id)
