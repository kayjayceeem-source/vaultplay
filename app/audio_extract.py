"""Extract full or trimmed audio (MP3 / M4A) from an encrypted video or audio item."""

from __future__ import annotations
from .ffmpeg_bin import ffmpeg_bin, ffprobe_bin

from contextlib import contextmanager
import math
import os
import shutil
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional

from .auth import utc_now_iso
from .config import Settings, auto_worker_defaults
from .crypto import VaultCryptoError, decrypt_all, decrypt_range, encrypt_file, read_header
from .ingest import asset_path
from .db import db_conn
from .naming import sanitize_export_filename, validate_display_name
from .quotas import serialized_quota_write
from .routes_media import _load_collections_map, _load_tags_map, _serialize_media

AUDIO_EXTRACT_SLOTS = threading.BoundedSemaphore(auto_worker_defaults()["audio_extract_slots"])
AUDIO_EXTRACT_TIMEOUT_SEC = 180
AUDIO_EXTRACT_SLOT_TIMEOUT_SEC = float(os.environ.get("VAULTPLAY_AUDIO_EXTRACT_WAIT_SEC", "5.0"))
MAX_PER_USER_EXTRACTS = 2


@contextmanager
def _acquire_global_extract_slot():
    """Acquire a global audio extraction slot with bounded wait, else raise 429."""
    acquired = AUDIO_EXTRACT_SLOTS.acquire(timeout=max(0.0, AUDIO_EXTRACT_SLOT_TIMEOUT_SEC))
    if not acquired:
        raise AudioExtractQueueFull("오디오 추출 대기열이 가득 찼습니다. 잠시 후 다시 시도해 주세요.")
    try:
        yield
    finally:
        AUDIO_EXTRACT_SLOTS.release()

_USER_LOCK = threading.Lock()
_USER_INFLIGHT: dict[int, int] = {}


class AudioExtractQueueFull(RuntimeError):
    """Raised when the caller already has too many concurrent audio extractions."""


class NoAudioTrackError(ValueError):
    """Raised when the source media has no audio stream to extract."""


@dataclass(frozen=True)
class ExtractedAudioDownload:
    temp_dir: Path
    file_path: Path
    filename: str
    media_type: str
    size_bytes: int


def _stream_decrypt_to_file(
    enc_path: Path,
    dst_path: Path,
    master_key: bytes,
    owner_id: int,
    asset_id: str,
) -> None:
    hdr = read_header(enc_path)
    with dst_path.open("wb") as out:
        if hdr.plain_size > 0:
            for chunk in decrypt_range(enc_path, 0, hdr.plain_size - 1, master_key, owner_id, asset_id):
                out.write(chunk)


def _fmt_mmss(sec: float) -> str:
    total = max(0, int(round(sec)))
    mins, secs = divmod(total, 60)
    return f"{mins}m{secs:02d}s"


def _acquire_user_slot(owner_id: int) -> None:
    with _USER_LOCK:
        cur = _USER_INFLIGHT.get(owner_id, 0)
        if cur >= MAX_PER_USER_EXTRACTS:
            raise AudioExtractQueueFull("동시에 진행할 수 있는 오디오 추출 한도를 초과했습니다. 잠시 후 다시 시도해 주세요.")
        _USER_INFLIGHT[owner_id] = cur + 1


def _release_user_slot(owner_id: int) -> None:
    with _USER_LOCK:
        cur = _USER_INFLIGHT.get(owner_id, 0)
        if cur <= 1:
            _USER_INFLIGHT.pop(owner_id, None)
        else:
            _USER_INFLIGHT[owner_id] = cur - 1


def _probe_audio_stream(src_path: Path) -> tuple[bool, str, float]:
    """Return (has_audio, audio_codec, duration_sec) via ffprobe."""
    proc = subprocess.run(
        [
            ffprobe_bin(),
            "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=codec_name:format=duration",
            "-of", "default=nw=1:nk=0",
            str(src_path),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    codec = ""
    duration = 0.0
    for line in (proc.stdout or "").splitlines():
        if line.startswith("codec_name=") and not codec:
            codec = line.split("=", 1)[1].strip().lower()
        elif line.startswith("duration=") and duration <= 0.0:
            raw = line.split("=", 1)[1].strip()
            try:
                val = float(raw)
                if math.isfinite(val) and val > 0:
                    duration = val
            except ValueError:
                pass
    return bool(codec), codec, duration


def _probe_duration(path: Path, fallback: float) -> float:
    proc = subprocess.run(
        [
            ffprobe_bin(),
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    try:
        val = float((proc.stdout or "").strip())
        if math.isfinite(val) and val > 0:
            return round(val, 3)
    except ValueError:
        pass
    return round(max(0.0, fallback), 3)


def _validate_range(
    start_sec: Optional[float],
    end_sec: Optional[float],
    duration_sec: float,
) -> tuple[float, Optional[float], bool]:
    """Validate optional start/end bounds and return (start, end, is_trimmed)."""
    start = 0.0 if start_sec is None else float(start_sec)
    if not math.isfinite(start) or start < 0.0:
        raise ValueError("시작 시간은 0 이상의 유한한 값이어야 합니다.")

    end: Optional[float] = None
    if end_sec is not None:
        end = float(end_sec)
        if not math.isfinite(end) or end <= 0.0:
            raise ValueError("종료 시간은 0보다 큰 유한한 값이어야 합니다.")
        if end <= start + 0.05:
            raise ValueError("종료 시간은 시작 시간보다 커야 합니다.")

    if duration_sec > 0.0:
        if start >= duration_sec - 0.05:
            raise ValueError("시작 시간이 미디어 전체 길이를 초과합니다.")
        if end is not None and end > duration_sec + 0.5:
            end = duration_sec

    is_trimmed = start > 0.05 or (
        end is not None and (duration_sec <= 0.0 or end < duration_sec - 0.15)
    )
    return start, end, is_trimmed



_MP3_FFMPEG_BIN: Optional[str] = None
_MP3_FFMPEG_LOCK = threading.Lock()


def resolve_mp3_ffmpeg() -> str:
    """Return an ffmpeg binary path that supports libmp3lame (handles custom PATH builds)."""
    global _MP3_FFMPEG_BIN
    with _MP3_FFMPEG_LOCK:
        if _MP3_FFMPEG_BIN is not None:
            return _MP3_FFMPEG_BIN
        candidates: list[str] = []
        cfg_ff = ffmpeg_bin()
        primary = cfg_ff if cfg_ff != "ffmpeg" else shutil.which("ffmpeg")
        if primary:
            candidates.append(primary)
        import os as _os
        for d in _os.environ.get("PATH", "").split(_os.pathsep):
            if not d:
                continue
            cand = str(Path(d) / ("ffmpeg.exe" if _os.name == "nt" else "ffmpeg"))
            if cand not in candidates and Path(cand).is_file():
                candidates.append(cand)
        if _os.name != "nt" and "/usr/bin/ffmpeg" not in candidates and Path("/usr/bin/ffmpeg").is_file():
            candidates.append("/usr/bin/ffmpeg")
        for cand in candidates:
            try:
                p = subprocess.run(
                    [cand, "-hide_banner", "-encoders"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if p.returncode == 0 and "libmp3lame" in (p.stdout or ""):
                    _MP3_FFMPEG_BIN = cand
                    return cand
            except Exception:
                continue
        _MP3_FFMPEG_BIN = primary or ffmpeg_bin()
        return _MP3_FFMPEG_BIN


def _run_ffmpeg_extract(
    src_path: Path,
    out_path: Path,
    *,
    fmt: Literal["mp3", "m4a"],
    src_audio_codec: str,
    start_sec: float,
    end_sec: Optional[float],
    is_trimmed: bool,
) -> None:
    """Run bounded ffmpeg audio extraction into out_path."""
    seek_args: list[str] = []
    if start_sec > 0.0:
        seek_args += ["-ss", f"{start_sec:.3f}"]
    dur_args: list[str] = []
    if end_sec is not None:
        span = max(0.1, end_sec - start_sec)
        dur_args += ["-t", f"{span:.3f}"]

    if fmt == "mp3":
        cmd = [
            resolve_mp3_ffmpeg(), "-y", "-v", "error",
            "-threads", "2",
            *seek_args,
            "-i", str(src_path),
            *dur_args,
            "-vn", "-map", "0:a:0",
            "-c:a", "libmp3lame", "-b:a", "192k",
            "-f", "mp3",
            str(out_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=AUDIO_EXTRACT_TIMEOUT_SEC)
        if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
            err = (proc.stderr or "").strip()[:240]
            raise RuntimeError(f"MP3 오디오 추출에 실패했습니다: {err}")
        return

    if not is_trimmed and src_audio_codec == "aac":
        copy_cmd = [
            ffmpeg_bin(), "-y", "-v", "error",
            "-threads", "2",
            "-i", str(src_path),
            "-vn", "-map", "0:a:0",
            "-c:a", "copy",
            "-movflags", "+faststart",
            "-f", "ipod",
            str(out_path),
        ]
        proc = subprocess.run(copy_cmd, capture_output=True, text=True, timeout=AUDIO_EXTRACT_TIMEOUT_SEC)
        if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
            return
        out_path.unlink(missing_ok=True)

    aac_cmd = [
        ffmpeg_bin(), "-y", "-v", "error",
        "-threads", "2",
        *seek_args,
        "-i", str(src_path),
        *dur_args,
        "-vn", "-map", "0:a:0",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        "-f", "ipod",
        str(out_path),
    ]
    proc2 = subprocess.run(aac_cmd, capture_output=True, text=True, timeout=AUDIO_EXTRACT_TIMEOUT_SEC)
    if proc2.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        err = (proc2.stderr or "").strip()[:240]
        raise RuntimeError(f"M4A 오디오 추출에 실패했습니다: {err}")


def _build_title(
    src_title: str,
    custom_title: Optional[str],
    start_sec: float,
    end_sec: Optional[float],
    is_trimmed: bool,
) -> str:
    if custom_title is not None and custom_title.strip():
        return validate_display_name(custom_title.strip(), field_label="제목")
    suffix = (
        f" (오디오 {_fmt_mmss(start_sec)}-{_fmt_mmss(end_sec)})"
        if is_trimmed and end_sec is not None
        else " (오디오)"
    )
    return validate_display_name(f"{src_title}{suffix}"[:200], field_label="제목")


def extract_audio_save(
    *,
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    media_id: str,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    fmt: Literal["mp3", "m4a"] = "mp3",
    title: Optional[str] = None,
) -> dict[str, Any]:
    """Extract audio (full or trimmed) and save as a new encrypted audio item in the library."""
    from .adaptive_controller import slot as _kp_slot
    with _kp_slot("waveform", interactive=True):
        _acquire_user_slot(owner_id)
        written: list[Path] = []
        try:
            with db_conn(settings.db_path) as con:
                src = con.execute(
                    "SELECT * FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
                    (media_id, owner_id),
                ).fetchone()
            if src is None:
                raise LookupError("미디어를 찾을 수 없습니다.")
            if str(src["mime_type"]).startswith("image/"):
                raise ValueError("이미지 파일에서는 오디오를 추출할 수 없습니다.")

            src_duration = float(src["duration_sec"] or 0.0)
            start, end, is_trimmed = _validate_range(start_sec, end_sec, src_duration)
            new_title = _build_title(str(src["title"]), title, start, end, is_trimmed)

            ext = ".mp3" if fmt == "mp3" else ".m4a"
            mime_type = "audio/mpeg" if fmt == "mp3" else "audio/mp4"
            out_codec = "mp3" if fmt == "mp3" else "aac"

            settings.tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            new_id = uuid.uuid4().hex
            new_audio_aid = uuid.uuid4().hex
            new_audio_dst = asset_path(settings.vault_dir, new_audio_aid)
            new_thumb_aid = ""
            thumb_size = 0

            with _acquire_global_extract_slot(), tempfile.TemporaryDirectory(
                dir=settings.tmp_dir, prefix="vp-aext-"
            ) as td:
                td_path = Path(td)
                src_plain = td_path / "source.media"
                out_plain = td_path / f"extracted{ext}"
                try:
                    _stream_decrypt_to_file(
                        asset_path(settings.vault_dir, str(src["video_asset_id"])),
                        src_plain,
                        master_key,
                        owner_id,
                        str(src["video_asset_id"]),
                    )
                except VaultCryptoError as exc:
                    raise LookupError("원본 미디어를 복호화할 수 없습니다.") from exc

                has_audio, src_audio_codec, probed_dur = _probe_audio_stream(src_plain)
                if not has_audio:
                    raise NoAudioTrackError("이 영상에는 오디오 트랙이 없습니다.")

                eff_dur = probed_dur if probed_dur > 0 else src_duration
                start, end, is_trimmed = _validate_range(start_sec, end_sec, eff_dur)
                new_title = _build_title(str(src["title"]), title, start, end, is_trimmed)

                _run_ffmpeg_extract(
                    src_plain,
                    out_plain,
                    fmt=fmt,
                    src_audio_codec=src_audio_codec,
                    start_sec=start,
                    end_sec=end,
                    is_trimmed=is_trimmed,
                )

                out_size = out_plain.stat().st_size
                expected_dur = (end - start) if end is not None else max(0.0, eff_dur - start)
                out_duration = _probe_duration(out_plain, expected_dur)

                settings.vault_dir.mkdir(parents=True, exist_ok=True)
                encrypt_file(out_plain, new_audio_dst, master_key, owner_id, new_audio_aid)
                written.append(new_audio_dst)

                src_thumb_aid = str(src["thumb_asset_id"] or "")
                if src_thumb_aid:
                    try:
                        thumb_bytes = decrypt_all(
                            asset_path(settings.vault_dir, src_thumb_aid),
                            master_key,
                            owner_id,
                            src_thumb_aid,
                        )
                        if thumb_bytes:
                            thumb_plain = td_path / "cover.jpg"
                            thumb_plain.write_bytes(thumb_bytes)
                            new_thumb_aid = uuid.uuid4().hex
                            new_thumb_dst = asset_path(settings.vault_dir, new_thumb_aid)
                            encrypt_file(thumb_plain, new_thumb_dst, master_key, owner_id, new_thumb_aid)
                            written.append(new_thumb_dst)
                            thumb_size = len(thumb_bytes)
                    except (VaultCryptoError, OSError):
                        new_thumb_aid = ""
                        thumb_size = 0

            now = utc_now_iso()
            src_name = sanitize_export_filename(new_title, ext)
            with serialized_quota_write(settings.db_path, owner_id, out_size + thumb_size) as con:
                con.execute(
                    "INSERT INTO media_items "
                    "(id, owner_id, title, channel, description, duration_sec, width, height, "
                    " fps, codec, mime_type, plain_size, video_asset_id, thumb_asset_id, "
                    " preview_asset_id, source_name, source_sha256, parent_media_id, edited_at, "
                    " deleted_at, favorite, created_at, ingested_at, preview_summary) "
                    "VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0.0, ?, ?, ?, ?, ?, '', ?, NULL, ?, ?, NULL, 0, ?, ?, 0)",
                    (
                        new_id,
                        owner_id,
                        new_title,
                        str(src["channel"]),
                        str(src["description"]),
                        out_duration,
                        out_codec,
                        mime_type,
                        out_size,
                        new_audio_aid,
                        new_thumb_aid,
                        src_name,
                        media_id,
                        now,
                        now,
                        now,
                    ),
                )
                con.execute(
                    "INSERT OR IGNORE INTO media_tags (media_id, tag_id) "
                    "SELECT ?, tag_id FROM media_tags WHERE media_id = ?",
                    (new_id, media_id),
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
            from .ai_search import notify_ai_media_changed  # lazy: ai_search imports ingest
            notify_ai_media_changed(owner_id)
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


def extract_audio_download(
    *,
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    media_id: str,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    fmt: Literal["mp3", "m4a"] = "mp3",
    title: Optional[str] = None,
) -> ExtractedAudioDownload:
    """Extract audio to a 0700 temp directory for direct streaming download.

    Caller MUST remove result.temp_dir (e.g. via BackgroundTask) after sending.
    """
    _acquire_user_slot(owner_id)
    td_path: Optional[Path] = None
    try:
        with db_conn(settings.db_path) as con:
            src = con.execute(
                "SELECT * FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
                (media_id, owner_id),
            ).fetchone()
        if src is None:
            raise LookupError("미디어를 찾을 수 없습니다.")
        if str(src["mime_type"]).startswith("image/"):
            raise ValueError("이미지 파일에서는 오디오를 추출할 수 없습니다.")

        src_duration = float(src["duration_sec"] or 0.0)
        start, end, is_trimmed = _validate_range(start_sec, end_sec, src_duration)

        ext = ".mp3" if fmt == "mp3" else ".m4a"
        media_type = "audio/mpeg" if fmt == "mp3" else "audio/mp4"

        settings.tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        td_path = Path(tempfile.mkdtemp(dir=settings.tmp_dir, prefix="vp-aext-dl-"))
        src_plain = td_path / "source.media"
        out_plain = td_path / f"extracted{ext}"

        with _acquire_global_extract_slot():
            try:
                _stream_decrypt_to_file(
                    asset_path(settings.vault_dir, str(src["video_asset_id"])),
                    src_plain,
                    master_key,
                    owner_id,
                    str(src["video_asset_id"]),
                )
            except VaultCryptoError as exc:
                raise LookupError("원본 미디어를 복호화할 수 없습니다.") from exc

            has_audio, src_audio_codec, probed_dur = _probe_audio_stream(src_plain)
            if not has_audio:
                raise NoAudioTrackError("이 영상에는 오디오 트랙이 없습니다.")

            eff_dur = probed_dur if probed_dur > 0 else src_duration
            start, end, is_trimmed = _validate_range(start_sec, end_sec, eff_dur)
            clean_title = _build_title(str(src["title"]), title, start, end, is_trimmed)

            _run_ffmpeg_extract(
                src_plain,
                out_plain,
                fmt=fmt,
                src_audio_codec=src_audio_codec,
                start_sec=start,
                end_sec=end,
                is_trimmed=is_trimmed,
            )
            src_plain.unlink(missing_ok=True)

        filename = sanitize_export_filename(clean_title, ext)
        return ExtractedAudioDownload(
            temp_dir=td_path,
            file_path=out_plain,
            filename=filename,
            media_type=media_type,
            size_bytes=out_plain.stat().st_size,
        )
    except Exception:
        if td_path is not None:
            shutil.rmtree(td_path, ignore_errors=True)
        raise
    finally:
        _release_user_slot(owner_id)




