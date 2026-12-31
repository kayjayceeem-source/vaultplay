"""MeTube inbox watcher, direct upload helper, and concurrent LFMEv2 ingest pipeline.

Strictly preserves the original plaintext file in inbox/ on any failure;
deletes the plaintext file ONLY after LFMEv2 read-back verification AND
database commit succeed (or after confirming an exact source_sha256 duplicate).
"""

from __future__ import annotations
from .ffmpeg_bin import ffmpeg_bin, ffprobe_bin

import concurrent.futures
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

from .auth import utc_now_iso
from .background_priority import background_ingest
from .config import Settings
from .crypto import VaultCryptoError, encrypt_file, encrypt_file_with_sha256, open_regular_nofollow
from .db import db_conn
from .duplicates import extract_bracket_video_id
from .media_metadata import extract_photo_exif, extract_video_metadata, format_camera_model
from .quotas import serialized_quota_write

logger = logging.getLogger("vaultplay.ingest")

VIDEO_EXTS = frozenset({".mp4", ".mkv", ".webm", ".mov", ".m4v"})
IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
AUDIO_EXTS = frozenset({".mp3", ".m4a", ".opus", ".flac", ".wav", ".ogg"})
ALLOWED_EXTS = VIDEO_EXTS | IMAGE_EXTS | AUDIO_EXTS
IGNORED_SUFFIXES = (".part", ".ytdl", ".temp", ".tmp", ".aria2", ".crdownload")

MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".opus": "audio/opus",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
}


def is_image_ext(ext: str) -> bool:
    return ext.lower() in IMAGE_EXTS


def is_audio_ext(ext: str) -> bool:
    return ext.lower() in AUDIO_EXTS

_AV1_DECODER_LOCK = threading.Lock()
_AV1_DECODER_NAME: str | None = None


def detect_av1_decoder() -> str:
    """Return software AV1 decoder ('libdav1d' or 'libaom-av1' or '') to avoid broken hwaccel."""
    global _AV1_DECODER_NAME
    with _AV1_DECODER_LOCK:
        if _AV1_DECODER_NAME is not None:
            return _AV1_DECODER_NAME
        try:
            proc = subprocess.run(
                [ffmpeg_bin(), "-hide_banner", "-decoders"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            out = proc.stdout or ""
            if "libdav1d" in out:
                _AV1_DECODER_NAME = "libdav1d"
            elif "libaom-av1" in out:
                _AV1_DECODER_NAME = "libaom-av1"
            else:
                _AV1_DECODER_NAME = ""
        except Exception:
            _AV1_DECODER_NAME = ""
        return _AV1_DECODER_NAME


def av1_input_decoder_args(codec: str | None) -> list[str]:
    """Return ['-c:v', 'libdav1d'] before -i for AV1 streams."""
    if (codec or "").strip().lower() != "av1":
        return []
    dec = detect_av1_decoder()
    return ["-c:v", dec] if dec else []


@dataclass(frozen=True)
class MediaProbe:
    """Extracted video stream metadata from ffprobe (display-oriented dimensions)."""

    duration_sec: float
    width: int
    height: int
    fps: float
    codec: str
    rotation: int = 0
    has_audio: bool = False
    audio_codec: str = ""


# One path segment never crosses a separator a human would write around a path:
# whitespace, quotes, brackets, braces, angle brackets, backticks, comma, semicolon.
# Excluding whitespace is what keeps prose BETWEEN two paths on one line intact.
_PATH_SEG = r"""[^/\n\s'"\[\]{}<>`,;]+"""

# A path may begin the text or follow a delimiter, including the "file://" scheme.
_PATH_START = r"""(?:^|(?<=[\s'"\[\]{}<>`(=:,])|(?<=file://))"""

# Absolute path WITH a trailing directory slash: "/mnt/vault/inbox/" + "clip.mp4".
# The base filename is deliberately left in place.
_ABS_PATH_RE = re.compile(_PATH_START + r"/(?:" + _PATH_SEG + r"/)+")

# Directory-only absolute paths (no trailing slash), e.g. "Permission denied: '/mnt/x/inbox'".
_ABS_DIR_RE = re.compile(
    _PATH_START
    + r"/(?:tmp|var|mnt|home|root|srv|opt|media|run|data|Users)(?:/"
    + _PATH_SEG
    + r")+"
)


def sanitize_ingest_error(message: str) -> str:
    """Remove absolute server directories from an ingest/edit error message.

    Keeps the base filename and the failure reason so the UI never exposes
    server layout such as /tmp/..., /mnt/..., or /home/.... Also handles
    file:///..., {/...}, </...>, and backtick-delimited paths.
    """
    text = _ABS_PATH_RE.sub("", message or "")
    text = _ABS_DIR_RE.sub("[서버 경로]", text)
    return text.strip()


def _is_candidate_file(inbox_root: Path, entry: os.DirEntry[str]) -> bool:
    """Return True iff entry is a regular, non-dot, completed video inside inbox."""
    name = entry.name
    if name.startswith("."):
        return False
    lower = name.lower()
    if any(lower.endswith(sfx) for sfx in IGNORED_SUFFIXES):
        return False
    if entry.is_symlink():
        return False
    if not entry.is_file(follow_symlinks=False):
        return False
    ext = Path(name).suffix.lower()
    if ext not in ALLOWED_EXTS:
        return False
    try:
        resolved = Path(entry.path).resolve(strict=True)
        resolved.relative_to(inbox_root)
    except (OSError, ValueError):
        return False
    return True


def _parse_fps(raw_rate: str) -> float:
    if not raw_rate or raw_rate == "0/0":
        return 0.0
    if "/" in raw_rate:
        num, den = raw_rate.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 2) if d > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(raw_rate), 2)
    except ValueError:
        return 0.0


def _extract_rotation(v_stream: dict) -> int:
    """Read display rotation (degrees) from side_data_list or stream tags."""
    for sd in v_stream.get("side_data_list") or []:
        if isinstance(sd, dict) and "rotation" in sd:
            try:
                return int(round(float(sd["rotation"])))
            except (TypeError, ValueError):
                pass
    tags = v_stream.get("tags") or {}
    if isinstance(tags, dict) and "rotate" in tags:
        try:
            return int(round(float(tags["rotate"])))
        except (TypeError, ValueError):
            pass
    return 0


def _fd_proc_path(fd: int) -> str:
    return f"/proc/self/fd/{fd}"


def probe_video(src_path: Path) -> MediaProbe:
    """Run ffprobe to extract duration, display dimensions, fps, codec, rotation, and audio."""
    fd, _st = open_regular_nofollow(src_path)
    try:
        return _probe_video_fd(fd, src_path)
    finally:
        os.close(fd)


def _probe_video_fd(fd: int, src_path: Path) -> MediaProbe:
    cmd = [
        ffprobe_bin(),
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        _fd_proc_path(fd),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, pass_fds=(fd,))
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()[:300]
        err = err.replace(_fd_proc_path(fd), str(src_path))
        raise RuntimeError(f"ffprobe failed: {err or 'invalid media file'}")

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("ffprobe returned invalid JSON") from exc

    streams = payload.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if v_stream is None:
        raise RuntimeError("No video stream found in file")
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    has_audio = audio_stream is not None
    audio_codec = str((audio_stream or {}).get("codec_name") or "").strip().lower()

    fmt = payload.get("format") or {}
    dur_raw = v_stream.get("duration") or fmt.get("duration") or "0"
    try:
        duration_sec = max(0.0, float(dur_raw))
    except (TypeError, ValueError):
        duration_sec = 0.0

    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)
    rotation = _extract_rotation(v_stream)
    if abs(rotation) % 180 == 90:
        width, height = height, width
    fps = _parse_fps(str(v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or ""))
    codec = str(v_stream.get("codec_name") or "")
    if width <= 0 or height <= 0:
        raise RuntimeError("Invalid video dimensions from ffprobe")
    return MediaProbe(
        duration_sec=round(duration_sec, 2),
        width=width,
        height=height,
        fps=fps,
        codec=codec,
        rotation=rotation,
        has_audio=has_audio,
        audio_codec=audio_codec,
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    fd, _st = open_regular_nofollow(path)
    with os.fdopen(fd, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


# Marker written to ingest_jobs.error when the media row committed (or duplicate
# skipped) but the plaintext source could not be removed from inbox/.
UNLINK_PENDING_MARK = "원본 삭제 대기"
DUPLICATE_SKIP_MARK = "중복 원본 건너뜀"


def generate_thumb(
    src_path: Path,
    out_jpg: Path,
    duration_sec: float,
    *,
    input_arg: str | None = None,
    pass_fds: tuple[int, ...] = (),
    at_sec: float | None = None,
    threads: int = 2,
    codec: str = "",
) -> None:

        from .adaptive_controller import slot as _kp_slot
        with _kp_slot("thumbnail", interactive=True):
            """Extract a JPEG poster frame at at_sec (or 25% into the clip)."""
            source = input_arg or str(src_path)
            dec_args = av1_input_decoder_args(codec)
            if at_sec is not None:
                seek = max(0.0, min(at_sec, max(0.0, duration_sec - 0.05))) if duration_sec > 0.1 else 0.0
            else:
                seek = min(max(duration_sec * 0.25, 0.0), 3.0) if duration_sec > 0.5 else 0.0
            cmd = [
                ffmpeg_bin(),
                "-y",
                "-v", "error",
                "-threads", str(max(1, threads)),
                "-ss", f"{seek:.3f}",
                *dec_args,
                "-i", source,
                "-frames:v", "1",
                "-vf", "scale='min(640,iw)':-2",
                "-q:v", "5",
                str(out_jpg),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, pass_fds=pass_fds)
            if proc.returncode != 0 or not out_jpg.exists() or out_jpg.stat().st_size == 0:
                fallback = [
                    ffmpeg_bin(), "-y", "-v", "error",
                    "-threads", str(max(1, threads)),
                    *dec_args,
                    "-i", source,
                    "-frames:v", "1",
                    "-vf", "scale='min(640,iw)':-2",
                    "-q:v", "5",
                    str(out_jpg),
                ]
                proc2 = subprocess.run(
                    fallback, capture_output=True, text=True, timeout=60, pass_fds=pass_fds
                )
                if proc2.returncode != 0 or not out_jpg.exists() or out_jpg.stat().st_size == 0:
                    err = (proc2.stderr or proc.stderr or "").strip()[:240]
                    raise RuntimeError(f"thumbnail generation failed: {err}")


# Keep private alias for internal callers/tests.
_generate_thumb = generate_thumb


def generate_preview(
    src_path: Path,
    out_mp4: Path,
    duration_sec: float,
    *,
    input_arg: str | None = None,
    pass_fds: tuple[int, ...] = (),
    threads: int = 2,
    codec: str = "",
) -> None:
    """Generate the muted summary-style sm hover preview (short edge 360, v0.2.3)."""
    from .preview_clip import build_summary_preview_command

    source = input_arg or str(src_path)
    cmd = build_summary_preview_command(
        source, out_mp4, duration_sec, quality="sm", codec=codec, threads=threads,
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, pass_fds=pass_fds)
    if proc.returncode != 0 or not out_mp4.exists() or out_mp4.stat().st_size == 0:
        err = (proc.stderr or "").strip()[:240]
        raise RuntimeError(f"preview generation failed: {err}")


_generate_preview = generate_preview


def generate_thumb_and_preview(
    src_path: Path,
    out_jpg: Path,
    out_mp4: Path,
    duration_sec: float,
    *,
    input_arg: str | None = None,
    pass_fds: tuple[int, ...] = (),
    threads: int = 2,
    codec: str = "",
) -> tuple[bool, bool]:

        from .adaptive_controller import slot as _kp_slot
        with _kp_slot("preview", interactive=True):
            """Generate poster JPEG and muted sm summary preview in ONE ffmpeg invocation (Opt 3).

            Automatically falls back to separate generate_thumb / generate_preview calls if the
            combined command fails or leaves either output missing, so thumbnail/preview errors
            never block encryption.
            """
            from .preview_clip import PREVIEW_FPS, compute_preview_segments, short_edge_scale

            source = input_arg or str(src_path)
            dec_args = av1_input_decoder_args(codec)
            thumb_seek = min(max(duration_sec * 0.25, 0.0), 3.0) if duration_sec > 0.5 else 0.0
            segments = compute_preview_segments(duration_sec)

            cmd = [ffmpeg_bin(), "-y", "-v", "error", "-threads", str(max(1, threads))]
            for start, length in segments:
                cmd += ["-ss", f"{start:.3f}", "-t", f"{length:.3f}", *dec_args, "-i", source]
            thumb_idx = len(segments)
            cmd += ["-ss", f"{thumb_seek:.3f}", *dec_args, "-i", source]

            # Output 1: poster JPEG thumbnail
            cmd += [
                "-map", f"{thumb_idx}:v:0",
                "-frames:v", "1",
                "-vf", "scale='min(640,iw)':-2",
                "-q:v", "5",
                str(out_jpg),
            ]

            # Output 2: muted faststart summary preview MP4
            chain = f"{short_edge_scale('sm')},fps={PREVIEW_FPS},setsar=1,format=yuv420p"
            if len(segments) == 1:
                cmd += ["-map", "0:v:0", "-vf", chain]
            else:
                parts = [f"[{i}:v:0]{chain}[v{i}]" for i in range(len(segments))]
                joined = "".join(f"[v{i}]" for i in range(len(segments)))
                graph = ";".join(parts) + f";{joined}concat=n={len(segments)}:v=1:a=0[v]"
                cmd += ["-filter_complex", graph, "-map", "[v]"]
            cmd += [
                "-an",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                str(out_mp4),
            ]

            try:
                subprocess.run(cmd, capture_output=True, text=True, timeout=180, pass_fds=pass_fds)
            except Exception:
                pass

            has_thumb = out_jpg.exists() and out_jpg.stat().st_size > 0
            has_preview = out_mp4.exists() and out_mp4.stat().st_size > 0

            if not has_thumb:
                try:
                    generate_thumb(
                        src_path, out_jpg, duration_sec,
                        input_arg=input_arg, pass_fds=pass_fds,
                        threads=threads, codec=codec,
                    )
                    has_thumb = out_jpg.exists() and out_jpg.stat().st_size > 0
                except Exception as thumb_exc:
                    logger.warning(
                        "Thumbnail generation skipped for %s (continuing ingest): %s",
                        src_path.name, sanitize_ingest_error(str(thumb_exc)),
                    )
            if not has_preview:
                try:
                    generate_preview(
                        src_path, out_mp4, duration_sec,
                        input_arg=input_arg, pass_fds=pass_fds,
                        threads=threads, codec=codec,
                    )
                    has_preview = out_mp4.exists() and out_mp4.stat().st_size > 0
                except Exception as prev_exc:
                    logger.warning(
                        "Preview generation skipped for %s (continuing ingest): %s",
                        src_path.name, sanitize_ingest_error(str(prev_exc)),
                    )
            return has_thumb, has_preview



def _walk_inbox_candidates(
    inbox_root: Path,
    max_depth: int = 16,
) -> list[tuple[str, Path, int, int]]:
    """Recursively scan inbox_root for completed regular video files.

    Skips symlinks, hidden dot-files/dot-directories (e.g. .temp), and partial
    download extensions. Returns (relative_posix_name, path, size, mtime_ns).
    """
    candidates: list[tuple[str, Path, int, int]] = []

    def _visit(dir_path: Path, depth: int) -> None:
        try:
            with os.scandir(dir_path) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith("."):
                        continue
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        try:
                            resolved_dir = Path(entry.path).resolve(strict=True)
                            resolved_dir.relative_to(inbox_root)
                        except (OSError, ValueError):
                            continue
                        # I2: bound recursion so a pathological tree cannot stall scans.
                        if depth < max_depth:
                            _visit(resolved_dir, depth + 1)
                        continue
                    if not _is_candidate_file(inbox_root, entry):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_size <= 0:
                        continue
                    try:
                        resolved_file = Path(entry.path).resolve(strict=True)
                        rel_name = resolved_file.relative_to(inbox_root).as_posix()
                    except (OSError, ValueError):
                        continue
                    candidates.append((rel_name, Path(entry.path), st.st_size, st.st_mtime_ns))
        except OSError:
            return

    _visit(inbox_root, 0)
    return candidates


def _cleanup_empty_parents(dir_path: Path, inbox_root: Path) -> None:
    """Remove empty subdirectories up to (but never including) inbox_root or dot-dirs."""
    cur = dir_path
    try:
        root_resolved = inbox_root.resolve()
    except OSError:
        return
    while True:
        try:
            cur_resolved = cur.resolve()
        except OSError:
            break
        if cur_resolved == root_resolved:
            break
        try:
            cur_resolved.relative_to(root_resolved)
        except ValueError:
            break
        if cur_resolved.name.startswith("."):
            break
        try:
            os.rmdir(cur_resolved)
        except OSError:
            break
        cur = cur_resolved.parent

def _parse_title_and_channel(filename: str, default_channel: str = "MeTube") -> tuple[str, str]:
    p = Path(filename)
    stem = p.stem.strip()
    if " - " in stem:
        left, right = stem.split(" - ", 1)
        if left.strip() and right.strip():
            # F124: keep the whole stem as the title so text before " - " is not lost.
            # The left part is still used as the channel hint.
            return stem, left.strip()
    parent_name = p.parent.name.strip()
    if parent_name and parent_name not in (".", "/"):
        return stem or "제목 없음", parent_name[:120]
    return stem or "제목 없음", default_channel


def asset_path(vault_dir: Path, asset_id: str) -> Path:
    return vault_dir / f"{asset_id}.lfme2"


def find_duplicate_by_source_sha256(
    db_path: Path,
    owner_id: int,
    sha256_hex: str,
) -> str | None:
    """Return existing media_id if (owner_id, source_sha256) already exists in media_items.

    Matches both active and trashed items. Once an item is permanently deleted
    from media_items, its row is gone and re-ingest is allowed. Edited copies
    have source_sha256 = NULL so they never collide with original downloads.
    """
    if not sha256_hex:
        return None
    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT id FROM media_items "
            "WHERE owner_id = ? AND source_sha256 = ? AND source_sha256 != '' "
            "LIMIT 1",
            (owner_id, sha256_hex),
        ).fetchone()
        return str(row["id"]) if row else None


@background_ingest
def encrypt_and_register_video(
    *,
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    src_path: Path,
    source_name: str,
    file_size: int,
    sha256_hex: str | None = None,
    default_channel: str = "MeTube",
    job_id: str | None = None,
) -> str:
    """Probe, generate thumb/preview, LFMEv2-encrypt all 3 assets, and commit media_items."""
    ext = Path(source_name).suffix.lower()
    if is_image_ext(ext):
        return _encrypt_and_register_image(
            settings=settings,
            master_key=master_key,
            owner_id=owner_id,
            src_path=src_path,
            source_name=source_name,
            file_size=file_size,
            sha256_hex=sha256_hex,
            default_channel=default_channel,
            job_id=job_id,
        )
    if is_audio_ext(ext):
        return _encrypt_and_register_audio(
            settings=settings,
            master_key=master_key,
            owner_id=owner_id,
            src_path=src_path,
            source_name=source_name,
            file_size=file_size,
            sha256_hex=sha256_hex,
            default_channel=default_channel,
            job_id=job_id,
        )

    written_assets: list[Path] = []
    try:
        probe = probe_video(src_path)
        media_id = uuid.uuid4().hex
        video_asset_id = f"vid_{uuid.uuid4().hex}"
        thumb_asset_id = f"thb_{uuid.uuid4().hex}"
        preview_asset_id = f"prv_{uuid.uuid4().hex}"

        vault_dir = settings.vault_dir
        vault_dir.mkdir(parents=True, exist_ok=True)
        video_dst = asset_path(vault_dir, video_asset_id)
        thumb_dst = asset_path(vault_dir, thumb_asset_id)
        preview_dst = asset_path(vault_dir, preview_asset_id)

        has_thumb = False
        has_preview = False
        with tempfile.TemporaryDirectory(prefix="vp-ingest-") as tmpdir:
            os.chmod(tmpdir, 0o700)
            tmp_root = Path(tmpdir)
            thumb_tmp = tmp_root / "thumb.jpg"
            preview_tmp = tmp_root / "preview.mp4"
            src_fd, _st = open_regular_nofollow(src_path)
            try:
                fd_arg = _fd_proc_path(src_fd)
                has_thumb, has_preview = generate_thumb_and_preview(
                    src_path, thumb_tmp, preview_tmp, probe.duration_sec,
                    input_arg=fd_arg, pass_fds=(src_fd,),
                    threads=settings.ffmpeg_threads,
                    codec=probe.codec,
                )
            finally:
                os.close(src_fd)

            if sha256_hex:
                encrypt_file(src_path, video_dst, master_key, owner_id, video_asset_id)
            else:
                _, sha256_hex = encrypt_file_with_sha256(src_path, video_dst, master_key, owner_id, video_asset_id)
            written_assets.append(video_dst)
            if has_thumb:
                encrypt_file(thumb_tmp, thumb_dst, master_key, owner_id, thumb_asset_id)
                written_assets.append(thumb_dst)
            else:
                thumb_asset_id = ""
            if has_preview:
                encrypt_file(preview_tmp, preview_dst, master_key, owner_id, preview_asset_id)
                written_assets.append(preview_dst)
            else:
                preview_asset_id = ""

        title, channel = _parse_title_and_channel(source_name, default_channel=default_channel)
        mime_type = MIME_BY_EXT.get(Path(source_name).suffix.lower(), "video/mp4")
        done_at = utc_now_iso()

        dup_existing = find_duplicate_by_source_sha256(settings.db_path, owner_id, sha256_hex) if sha256_hex else None
        if dup_existing is not None:
            for p in written_assets:
                p.unlink(missing_ok=True)
            return dup_existing

        v_meta = extract_video_metadata(src_path)
        v_taken = v_meta.get("taken_at")
        v_cam = format_camera_model(v_meta.get("camera_make", ""), v_meta.get("camera_model", ""))
        v_exif_json = json.dumps(v_meta if v_meta else {"_probed": True}, ensure_ascii=False, separators=(",", ":"))
        raced_dup: str | None = None
        with serialized_quota_write(settings.db_path, owner_id, file_size) as con:
            # Re-check inside the per-user BEGIN IMMEDIATE section so concurrent identical
            # downloads cannot both pass the earlier check and hit the UNIQUE index.
            if sha256_hex:
                row = con.execute(
                    "SELECT id FROM media_items WHERE owner_id = ? AND source_sha256 = ? AND source_sha256 != '' LIMIT 1",
                    (owner_id, sha256_hex),
                ).fetchone()
                if row is not None:
                    raced_dup = str(row["id"])
            if raced_dup is None:
                con.execute(
                  "INSERT INTO media_items "
                  "(id, owner_id, title, channel, description, duration_sec, width, height, "
                  " fps, codec, mime_type, plain_size, video_asset_id, thumb_asset_id, "
                  " preview_asset_id, source_name, source_sha256, parent_media_id, deleted_at, "
                  " favorite, created_at, ingested_at, preview_summary, taken_at, exif_json, camera_model, source_video_id) "
                  "VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, ?, ?, ?, ?, ?, ?, ?)",
                  (
                      media_id, owner_id, title, channel,
                      probe.duration_sec, probe.width, probe.height,
                      probe.fps, probe.codec, mime_type, file_size,
                      video_asset_id, thumb_asset_id, preview_asset_id,
                      source_name, sha256_hex, done_at, done_at,
                      1 if has_preview else 0, v_taken, v_exif_json, v_cam,
                      extract_bracket_video_id(source_name) or "",
                  ),
                )
                if job_id is not None:
                  con.execute(
                      "UPDATE ingest_jobs SET status = 'done', media_id = ?, error = '', updated_at = ? "
                      "WHERE id = ?",
                      (media_id, done_at, job_id),
                  )
        if raced_dup is not None:
            for p in written_assets:
                p.unlink(missing_ok=True)
            return raced_dup
        from .proxy import notify_proxy_workers  # lazy: proxy imports ingest

        notify_proxy_workers(media_id)
        from .ai_search import notify_ai_media_changed  # lazy: ai_search imports ingest
        notify_ai_media_changed(owner_id)
        return media_id
    except Exception:
        for p in written_assets:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        raise



def _encrypt_and_register_image(
    *,
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    src_path: Path,
    source_name: str,
    file_size: int,
    sha256_hex: str | None = None,
    default_channel: str = "Direct Upload",
    job_id: str | None = None,
) -> str:
    """EXIF-safe probe, JPEG thumb, LFMEv2-encrypt, and register a photo item."""
    from .config import ensure_tmp_dir
    from .photo_edit import probe_and_thumb_photo

    written_assets: list[Path] = []
    try:
        media_id = uuid.uuid4().hex
        video_asset_id = f"vid_{uuid.uuid4().hex}"
        thumb_asset_id = f"thb_{uuid.uuid4().hex}"
        vault_dir = settings.vault_dir
        vault_dir.mkdir(parents=True, exist_ok=True)
        asset_dst = asset_path(vault_dir, video_asset_id)
        thumb_dst = asset_path(vault_dir, thumb_asset_id)

        tmp_base = ensure_tmp_dir(settings)
        with tempfile.TemporaryDirectory(prefix="vp-img-", dir=str(tmp_base)) as tmpdir:
            os.chmod(tmpdir, 0o700)
            thumb_tmp = Path(tmpdir) / "thumb.jpg"
            probe = probe_and_thumb_photo(src_path, thumb_tmp)
            if sha256_hex:
                encrypt_file(src_path, asset_dst, master_key, owner_id, video_asset_id)
            else:
                _, sha256_hex = encrypt_file_with_sha256(src_path, asset_dst, master_key, owner_id, video_asset_id)
            written_assets.append(asset_dst)
            if thumb_tmp.exists() and thumb_tmp.stat().st_size > 0:
                encrypt_file(thumb_tmp, thumb_dst, master_key, owner_id, thumb_asset_id)
                written_assets.append(thumb_dst)
            else:
                thumb_asset_id = ""

        title, channel = _parse_title_and_channel(source_name, default_channel=default_channel)
        mime_type = MIME_BY_EXT.get(Path(source_name).suffix.lower(), "image/jpeg")
        done_at = utc_now_iso()

        dup_existing = find_duplicate_by_source_sha256(settings.db_path, owner_id, sha256_hex) if sha256_hex else None
        if dup_existing is not None:
            for p in written_assets:
                p.unlink(missing_ok=True)
            return dup_existing

        raced_dup: str | None = None
        with serialized_quota_write(settings.db_path, owner_id, file_size) as con:
            # Re-check inside the per-user BEGIN IMMEDIATE section so concurrent identical
            # downloads cannot both pass the earlier check and hit the UNIQUE index.
            if sha256_hex:
                row = con.execute(
                    "SELECT id FROM media_items WHERE owner_id = ? AND source_sha256 = ? AND source_sha256 != '' LIMIT 1",
                    (owner_id, sha256_hex),
                ).fetchone()
                if row is not None:
                    raced_dup = str(row["id"])
            if raced_dup is None:
                p_meta = extract_photo_exif(src_path)
                p_taken = p_meta.get("taken_at")
                p_cam = format_camera_model(p_meta.get("camera_make", ""), p_meta.get("camera_model", ""))
                p_exif_json = json.dumps(p_meta if p_meta else {"_probed": True}, ensure_ascii=False, separators=(",", ":"))
                con.execute(
                  "INSERT INTO media_items "
                  "(id, owner_id, title, channel, description, duration_sec, width, height, "
                  " fps, codec, mime_type, plain_size, video_asset_id, thumb_asset_id, "
                  " preview_asset_id, source_name, source_sha256, parent_media_id, deleted_at, "
                  " favorite, created_at, ingested_at, preview_summary, taken_at, exif_json, camera_model) "
                  "VALUES (?, ?, ?, ?, '', 0.0, ?, ?, 0.0, ?, ?, ?, ?, ?, '', ?, ?, NULL, NULL, 0, ?, ?, 0, ?, ?, ?)",
                  (
                      media_id, owner_id, title, channel,
                      probe.width, probe.height,
                      probe.codec, mime_type, file_size,
                      video_asset_id, thumb_asset_id,
                      source_name, sha256_hex, done_at, done_at,
                      p_taken, p_exif_json, p_cam,
                  ),
                )
                if job_id is not None:
                  con.execute(
                      "UPDATE ingest_jobs SET status = 'done', media_id = ?, error = '', updated_at = ? "
                      "WHERE id = ?",
                      (media_id, done_at, job_id),
                  )
        if raced_dup is not None:
            for p in written_assets:
                p.unlink(missing_ok=True)
            return raced_dup
        from .ai_search import notify_ai_media_changed  # lazy: ai_search imports ingest
        notify_ai_media_changed(owner_id)
        return media_id
    except Exception:
        for p in written_assets:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        raise



def probe_audio(src_path: Path) -> MediaProbe:
    """Probe an audio file with ffprobe; require a valid audio stream."""
    proc = subprocess.run(
        [
            ffprobe_bin(),
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(src_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise ValueError(f"ffprobe audio failed: {(proc.stderr or '').strip()[:200]}")
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams") or []
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if audio_stream is None:
        raise ValueError("오디오 스트림을 찾을 수 없습니다.")
    fmt = data.get("format") or {}
    dur_raw = audio_stream.get("duration") or fmt.get("duration") or 0
    try:
        duration_sec = max(0.0, float(dur_raw))
    except (TypeError, ValueError):
        duration_sec = 0.0
    codec = str(audio_stream.get("codec_name") or "").strip().lower()
    return MediaProbe(
        duration_sec=duration_sec,
        width=0,
        height=0,
        fps=0.0,
        codec=codec,
        rotation=0,
        has_audio=True,
    )


def _extract_audio_cover(src_path: Path, dst_jpg: Path) -> bool:
    """Extract embedded cover art from an audio file if present; return True on success."""
    try:
        proc = subprocess.run(
            [
                ffmpeg_bin(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(src_path),
                "-an",
                "-vframes",
                "1",
                "-vf",
                "scale='min(640,iw)':-2",
                "-q:v",
                "4",
                str(dst_jpg),
            ],
            capture_output=True,
            timeout=20,
        )
        return proc.returncode == 0 and dst_jpg.exists() and dst_jpg.stat().st_size > 0
    except Exception:
        return False


def _encrypt_and_register_audio(
    *,
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    src_path: Path,
    source_name: str,
    file_size: int,
    sha256_hex: str | None = None,
    default_channel: str = "직접 업로드",
    job_id: str | None = None,
) -> str:
    """Probe audio, extract optional cover art, LFMEv2-encrypt, and register media_items."""
    from .config import ensure_tmp_dir

    written_assets: list[Path] = []
    try:
        probe = probe_audio(src_path)
        media_id = uuid.uuid4().hex
        audio_asset_id = f"aud_{uuid.uuid4().hex}"
        thumb_asset_id = f"thb_{uuid.uuid4().hex}"
        vault_dir = settings.vault_dir
        vault_dir.mkdir(parents=True, exist_ok=True)
        audio_dst = asset_path(vault_dir, audio_asset_id)
        thumb_dst = asset_path(vault_dir, thumb_asset_id)

        tmp_base = ensure_tmp_dir(settings)
        with tempfile.TemporaryDirectory(prefix="vp-audio-", dir=str(tmp_base)) as tmpdir:
            os.chmod(tmpdir, 0o700)
            cover_tmp = Path(tmpdir) / "cover.jpg"
            if sha256_hex:
                encrypt_file(src_path, audio_dst, master_key, owner_id, audio_asset_id)
            else:
                _, sha256_hex = encrypt_file_with_sha256(src_path, audio_dst, master_key, owner_id, audio_asset_id)
            written_assets.append(audio_dst)
            if _extract_audio_cover(src_path, cover_tmp):
                encrypt_file(cover_tmp, thumb_dst, master_key, owner_id, thumb_asset_id)
                written_assets.append(thumb_dst)
            else:
                thumb_asset_id = ""

        title, channel = _parse_title_and_channel(source_name, default_channel=default_channel)
        mime_type = MIME_BY_EXT.get(Path(source_name).suffix.lower(), "audio/mpeg")
        done_at = utc_now_iso()

        dup_existing = find_duplicate_by_source_sha256(settings.db_path, owner_id, sha256_hex) if sha256_hex else None
        if dup_existing is not None:
            for p in written_assets:
                p.unlink(missing_ok=True)
            return dup_existing

        raced_dup: str | None = None
        with serialized_quota_write(settings.db_path, owner_id, file_size) as con:
            # Re-check inside the per-user BEGIN IMMEDIATE section so concurrent identical
            # downloads cannot both pass the earlier check and hit the UNIQUE index.
            if sha256_hex:
                row = con.execute(
                    "SELECT id FROM media_items WHERE owner_id = ? AND source_sha256 = ? AND source_sha256 != '' LIMIT 1",
                    (owner_id, sha256_hex),
                ).fetchone()
                if row is not None:
                    raced_dup = str(row["id"])
            if raced_dup is None:
                con.execute(
                  "INSERT INTO media_items "
                  "(id, owner_id, title, channel, description, duration_sec, width, height, "
                  " fps, codec, mime_type, plain_size, video_asset_id, thumb_asset_id, "
                  " preview_asset_id, source_name, source_sha256, parent_media_id, deleted_at, "
                  " favorite, created_at, ingested_at, preview_summary) "
                  "VALUES (?, ?, ?, ?, '', ?, 0, 0, 0.0, ?, ?, ?, ?, ?, '', ?, ?, NULL, NULL, 0, ?, ?, 0)",
                  (
                      media_id,
                      owner_id,
                      title,
                      channel,
                      probe.duration_sec,
                      probe.codec,
                      mime_type,
                      file_size,
                      audio_asset_id,
                      thumb_asset_id,
                      source_name,
                      sha256_hex,
                      done_at,
                      done_at,
                  ),
                )
                if job_id is not None:
                  con.execute(
                      "UPDATE ingest_jobs SET status = 'done', media_id = ?, error = '', updated_at = ? "
                      "WHERE id = ?",
                      (media_id, done_at, job_id),
                  )
        if raced_dup is not None:
            for p in written_assets:
                p.unlink(missing_ok=True)
            return raced_dup
        from .ai_search import notify_ai_media_changed  # lazy: ai_search imports ingest
        notify_ai_media_changed(owner_id)
        return media_id
    except Exception:
        for p in written_assets:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        raise

class IngestWorker:
    """Concurrent background worker watching inbox_dir for completed MeTube downloads."""

    def __init__(self, settings: Settings, master_key: bytes) -> None:
        self.settings = settings
        self.master_key = master_key
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, settings.ingest_workers),
            thread_name_prefix="vp-ingest",
        )
        # Maps filename -> (size, mtime_ns, consecutive_stable_count)
        self._seen: dict[str, tuple[int, int, int]] = {}
        # Maps filename -> (size, mtime_ns) that already failed or is awaiting cleanup.
        self._failed_sigs: dict[str, tuple[int, int]] = {}
        # Filenames currently being processed in the worker pool.
        self._in_flight: set[str] = set()

    def _ingest_limited(self, *args):
        """v1.7.1: ingest runs inside the adaptive background slots."""
        from .adaptive_controller import CONTROLLER

        CONTROLLER.notify_work()
        with CONTROLLER.ingest:
            return self._ingest_single(*args)

    def set_master_key(self, master_key: bytes) -> None:
        self.master_key = master_key

    def set_max_concurrent(self, n: int) -> None:
        self._max_concurrent = max(1, min(12, int(n)))

    def get_max_concurrent(self) -> int:
        return getattr(self, "_max_concurrent", max(1, min(12, int(self.settings.ingest_workers))))

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="vaultplay-ingest",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._pool.shutdown(wait=True, cancel_futures=True)

    def wake(self) -> None:
        self._wake_event.set()

    def clear_failed(self, filename: str) -> None:
        with self._lock:
            self._failed_sigs.pop(filename, None)
            self._seen.pop(filename, None)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.scan_once()
            except Exception:
                logger.exception("Unhandled error in ingest scan")
            self._wake_event.wait(timeout=self.settings.poll_interval_sec)
            self._wake_event.clear()

    def _resolve_owner_id(self) -> int | None:
        with db_conn(self.settings.db_path) as con:
            row = con.execute(
                "SELECT id FROM users ORDER BY is_admin DESC, id ASC LIMIT 1"
            ).fetchone()
            return int(row["id"]) if row else None

    def scan_once(self) -> list[str]:
        """Run one deterministic scan pass; dispatches ready files across the worker pool.

        Performs zero DB queries/writes when inbox_dir has no candidate files.
        """
        with self._lock:
            inbox_dir = self.settings.inbox_dir
            if not inbox_dir.exists():
                return []
            inbox_root = inbox_dir.resolve()

            candidates = _walk_inbox_candidates(inbox_root)

            present_names = {c[0] for c in candidates}
            for stale in list(self._seen):
                if stale not in present_names:
                    self._seen.pop(stale, None)
            for stale in list(self._failed_sigs):
                if stale not in present_names:
                    self._failed_sigs.pop(stale, None)

            if not candidates:
                return []

            ready: list[tuple[str, Path, int, int]] = []
            required = max(1, self.settings.stable_checks)
            for name, path, size, mtime_ns in sorted(candidates, key=lambda c: c[0]):
                if name in self._in_flight:
                    continue
                sig = (size, mtime_ns)
                if self._failed_sigs.get(name) == sig:
                    continue
                prev = self._seen.get(name)
                if prev is not None and prev[0] == size and prev[1] == mtime_ns:
                    count = prev[2] + 1
                else:
                    count = 1
                self._seen[name] = (size, mtime_ns, count)
                if count >= required:
                    ready.append((name, path, size, mtime_ns))

            if not ready:
                return []

            owner_id = self._resolve_owner_id()
            if owner_id is None:
                logger.warning("Inbox has ready files, but no VaultPlay user exists yet")
                return []

            dispatch: list[tuple[str, Path, int, int]] = []
            for name, path, size, mtime_ns in ready:
                if self._is_unlink_pending_leftover(owner_id, name, path, size):
                    logger.info("Skipping leftover source awaiting manual cleanup: %s", name)
                    self._failed_sigs[name] = (size, mtime_ns)
                    continue
                self._in_flight.add(name)
                dispatch.append((name, path, size, mtime_ns))

        if not dispatch:
            return []

        futures: dict[concurrent.futures.Future[str | None], tuple[str, Path, int, int]] = {}
        for item in dispatch:
            name, path, size, mtime_ns = item
            fut = self._pool.submit(self._ingest_limited, owner_id, name, path, size, mtime_ns)
            futures[fut] = item

        ingested_ids: list[str] = []
        for fut in concurrent.futures.as_completed(futures):
            name, path, size, mtime_ns = futures[fut]
            media_id: str | None = None
            try:
                media_id = fut.result()
            except Exception:
                logger.exception("Unexpected worker error for %s", name)
            with self._lock:
                self._in_flight.discard(name)
                if media_id:
                    ingested_ids.append(media_id)
                    self._seen.pop(name, None)
                    self._failed_sigs.pop(name, None)
                    if path.exists() or path.is_symlink():
                        self._failed_sigs[name] = (size, mtime_ns)
                else:
                    self._seen.pop(name, None)
                    if path.exists() or path.is_symlink():
                        self._failed_sigs[name] = (size, mtime_ns)
        return ingested_ids

    def _is_unlink_pending_leftover(
        self,
        owner_id: int,
        filename: str,
        src_path: Path,
        file_size: int,
    ) -> bool:
        """True if src_path is the plaintext left behind by an earlier ingest/skip."""
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT m.source_sha256 FROM ingest_jobs j "
                "JOIN media_items m ON m.id = j.media_id "
                "WHERE j.status IN ('done', 'skipped') AND j.filename = ? AND j.file_size = ? "
                "AND m.owner_id = ?",
                (filename, file_size, owner_id),
            ).fetchall()
        if not rows:
            return False
        try:
            digest = _sha256_file(src_path)
        except (OSError, VaultCryptoError):
            return False
        return any(row["source_sha256"] == digest for row in rows)

    def _ingest_single(
        self,
        owner_id: int,
        filename: str,
        src_path: Path,
        file_size: int,
        mtime_ns: int = 0,
    ) -> str | None:
        job_id = uuid.uuid4().hex
        now = utc_now_iso()
        with db_conn(self.settings.db_path) as con:
            con.execute(
                "INSERT INTO ingest_jobs "
                "(id, filename, status, media_id, error, file_size, updated_at, created_at) "
                "VALUES (?, ?, 'processing', NULL, '', ?, ?, ?)",
                (job_id, filename, file_size, now, now),
            )

        try:
            sha256_hex = _sha256_file(src_path)
            existing_id = find_duplicate_by_source_sha256(
                self.settings.db_path, owner_id, sha256_hex
            )
            if existing_id is not None:
                note = DUPLICATE_SKIP_MARK
                try:
                    os.unlink(src_path)
                    _cleanup_empty_parents(src_path.parent, self.settings.inbox_dir)
                except OSError as unlink_exc:
                    reason = unlink_exc.strerror or str(unlink_exc)
                    note = sanitize_ingest_error(
                        f"{DUPLICATE_SKIP_MARK}, {UNLINK_PENDING_MARK}(수동 정리 필요): {filename}: {reason}"
                    )[:400]
                with db_conn(self.settings.db_path) as con:
                    con.execute(
                        "UPDATE ingest_jobs SET status = 'skipped', media_id = ?, error = ?, updated_at = ? "
                        "WHERE id = ?",
                        (existing_id, note, utc_now_iso(), job_id),
                    )
                logger.info(
                    "Skipped duplicate original %s (matches media_id=%s)",
                    filename, existing_id,
                )
                return None

            media_id = encrypt_and_register_video(
                settings=self.settings,
                master_key=self.master_key,
                owner_id=owner_id,
                src_path=src_path,
                source_name=filename,
                file_size=file_size,
                sha256_hex=sha256_hex,
                default_channel="MeTube",
                job_id=job_id,
            )

            # Delete plaintext source ONLY after verified encryption AND committed DB row.
            try:
                os.unlink(src_path)
                _cleanup_empty_parents(src_path.parent, self.settings.inbox_dir)
            except OSError as unlink_exc:
                reason = unlink_exc.strerror or str(unlink_exc)
                note = sanitize_ingest_error(
                    f"암호화 완료, {UNLINK_PENDING_MARK}(수동 정리 필요): {filename}: {reason}"
                )[:400]
                logger.warning(
                    "Ingested %s -> media_id=%s but source unlink failed: %s",
                    filename, media_id, note,
                )
                with db_conn(self.settings.db_path) as con:
                    con.execute(
                        "UPDATE ingest_jobs SET status = 'done', error = ?, updated_at = ? "
                        "WHERE id = ?",
                        (note, utc_now_iso(), job_id),
                    )
                try:
                    left = os.stat(src_path, follow_symlinks=False)
                    with self._lock:
                        self._failed_sigs[filename] = (left.st_size, left.st_mtime_ns)
                except OSError:
                    pass
                return media_id
            logger.info("Ingested %s -> media_id=%s", filename, media_id)
            return media_id

        except Exception as exc:
            err_msg = sanitize_ingest_error(str(exc))[:400]
            logger.warning("Ingest failed for %s (original preserved): %s", filename, err_msg)
            with db_conn(self.settings.db_path) as con:
                con.execute(
                    "UPDATE ingest_jobs SET status = 'failed', error = ?, updated_at = ? "
                    "WHERE id = ?",
                    (err_msg, utc_now_iso(), job_id),
                )
            return None

