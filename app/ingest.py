"""MeTube inbox watcher and LFMEv2 encryption ingest pipeline.

Strictly preserves the original plaintext file in inbox/ on any failure;
deletes the plaintext file ONLY after LFMEv2 read-back verification AND
database commit succeed.
"""

from __future__ import annotations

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
from .config import Settings
from .crypto import encrypt_file, open_regular_nofollow
from .db import db_conn

logger = logging.getLogger("vaultplay.ingest")

ALLOWED_EXTS = frozenset({".mp4", ".mkv", ".webm", ".mov", ".m4v"})
IGNORED_SUFFIXES = (".part", ".ytdl", ".temp", ".tmp", ".aria2", ".crdownload")

MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
}


@dataclass(frozen=True)
class MediaProbe:
    """Extracted video stream metadata from ffprobe."""

    duration_sec: float
    width: int
    height: int
    fps: float
    codec: str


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
    """Remove absolute server directories from an ingest error message.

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


def _fd_proc_path(fd: int) -> str:
    return f"/proc/self/fd/{fd}"


def probe_video(src_path: Path) -> MediaProbe:
    """Run ffprobe to extract duration, dimensions, fps, and codec."""
    fd, _st = open_regular_nofollow(src_path)
    try:
        return _probe_video_fd(fd, src_path)
    finally:
        os.close(fd)


def _probe_video_fd(fd: int, src_path: Path) -> MediaProbe:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        _fd_proc_path(fd),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, pass_fds=(fd,))
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()[:300]
        # ffprobe names the fd path; show the real file path so the stored
        # error keeps the filename after directory sanitization.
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

    fmt = payload.get("format") or {}
    dur_raw = v_stream.get("duration") or fmt.get("duration") or "0"
    try:
        duration_sec = max(0.0, float(dur_raw))
    except (TypeError, ValueError):
        duration_sec = 0.0

    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)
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


# Marker written to ingest_jobs.error when the media row committed but the
# plaintext source could not be removed from inbox/.
UNLINK_PENDING_MARK = "원본 삭제 대기"


def _generate_thumb(
    src_path: Path,
    out_jpg: Path,
    duration_sec: float,
    *,
    input_arg: str | None = None,
    pass_fds: tuple[int, ...] = (),
) -> None:
    source = input_arg or str(src_path)
    seek = min(max(duration_sec * 0.25, 0.0), 3.0) if duration_sec > 0.5 else 0.0
    cmd = [
        "ffmpeg",
        "-y",
        "-v", "error",
        "-ss", f"{seek:.2f}",
        "-i", source,
        "-frames:v", "1",
        "-vf", "scale='min(640,iw)':-2",
        "-q:v", "3",
        str(out_jpg),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, pass_fds=pass_fds)
    if proc.returncode != 0 or not out_jpg.exists() or out_jpg.stat().st_size == 0:
        # Fallback to frame 0 for ultra-short clips where seek overshoots.
        fallback = [
            "ffmpeg", "-y", "-v", "error",
            "-i", source,
            "-frames:v", "1",
            "-vf", "scale='min(640,iw)':-2",
            "-q:v", "3",
            str(out_jpg),
        ]
        proc2 = subprocess.run(
            fallback, capture_output=True, text=True, timeout=60, pass_fds=pass_fds
        )
        if proc2.returncode != 0 or not out_jpg.exists() or out_jpg.stat().st_size == 0:
            err = (proc2.stderr or proc.stderr or "").strip()[:240]
            raise RuntimeError(f"thumbnail generation failed: {err}")


def _generate_preview(
    src_path: Path,
    out_mp4: Path,
    duration_sec: float,
    *,
    input_arg: str | None = None,
    pass_fds: tuple[int, ...] = (),
) -> None:
    source = input_arg or str(src_path)
    clip_len = min(3.5, max(1.0, duration_sec)) if duration_sec > 0 else 2.0
    start = min(max(duration_sec * 0.15, 0.0), 2.0) if duration_sec > 4.0 else 0.0
    cmd = [
        "ffmpeg",
        "-y",
        "-v", "error",
        "-ss", f"{start:.2f}",
        "-t", f"{clip_len:.2f}",
        "-i", source,
        "-an",
        "-vf", "scale='min(320,iw)':-2,fps=15",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "30",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        str(out_mp4),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, pass_fds=pass_fds)
    if proc.returncode != 0 or not out_mp4.exists() or out_mp4.stat().st_size == 0:
        err = (proc.stderr or "").strip()[:240]
        raise RuntimeError(f"preview generation failed: {err}")


def _parse_title_and_channel(filename: str) -> tuple[str, str]:
    stem = Path(filename).stem.strip()
    if " - " in stem:
        left, right = stem.split(" - ", 1)
        if left.strip() and right.strip():
            return right.strip(), left.strip()
    return stem or "제목 없음", "MeTube"


def asset_path(vault_dir: Path, asset_id: str) -> Path:
    return vault_dir / f"{asset_id}.lfme2"


class IngestWorker:
    """Background worker watching inbox_dir for completed MeTube downloads."""

    def __init__(self, settings: Settings, master_key: bytes) -> None:
        self.settings = settings
        self.master_key = master_key
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        # Maps filename -> (size, mtime_ns, consecutive_stable_count)
        self._seen: dict[str, tuple[int, int, int]] = {}
        # Maps filename -> (size, mtime_ns) that already failed so we don't spin.
        self._failed_sigs: dict[str, tuple[int, int]] = {}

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
        """Run one deterministic scan pass; returns list of newly ingested media_ids.

        Performs zero DB queries/writes when inbox_dir has no candidate files.
        """
        with self._lock:
            inbox_dir = self.settings.inbox_dir
            if not inbox_dir.exists():
                return []
            inbox_root = inbox_dir.resolve()

            candidates: list[tuple[str, Path, int, int]] = []
            with os.scandir(inbox_root) as it:
                for entry in it:
                    if not _is_candidate_file(inbox_root, entry):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_size <= 0:
                        continue
                    candidates.append((entry.name, Path(entry.path), st.st_size, st.st_mtime_ns))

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

            ingested_ids: list[str] = []
            for name, path, size, mtime_ns in ready:
                if self._is_unlink_pending_leftover(owner_id, name, path, size):
                    # Already in the vault; leave the leftover and its cleanup note alone.
                    logger.info("Skipping leftover source awaiting manual cleanup: %s", name)
                    self._failed_sigs[name] = (size, mtime_ns)
                    continue
                media_id = self._ingest_single(owner_id, name, path, size)
                if media_id:
                    ingested_ids.append(media_id)
                    self._seen.pop(name, None)
                    self._failed_sigs.pop(name, None)
                    if path.exists() or path.is_symlink():
                        # Committed, but plaintext unlink failed: do not ingest it again.
                        self._failed_sigs[name] = (size, mtime_ns)
                else:
                    self._failed_sigs[name] = (size, mtime_ns)
            return ingested_ids

    def _is_unlink_pending_leftover(
        self,
        owner_id: int,
        filename: str,
        src_path: Path,
        file_size: int,
    ) -> bool:
        """True if src_path is the plaintext left behind by an earlier ingest.

        The in-memory _failed_sigs map is lost on restart, so the decision is
        made from SQLite: a 'done' job whose media row still exists and whose
        filename and size match. This also covers a crash between the commit
        and the unlink, where no cleanup note was written yet. The SHA-256 is
        compared last so a different file that reuses the same name and size
        is still ingested. If the user deleted that media row, media_id is
        NULL and the file is ingested again.
        """
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT m.source_sha256 FROM ingest_jobs j "
                "JOIN media_items m ON m.id = j.media_id "
                "WHERE j.status = 'done' AND j.filename = ? AND j.file_size = ? "
                "AND m.owner_id = ?",
                (filename, file_size, owner_id),
            ).fetchall()
        if not rows:
            return False
        try:
            digest = _sha256_file(src_path)
        except OSError:
            return False
        return any(row["source_sha256"] == digest for row in rows)

    def _ingest_single(
        self,
        owner_id: int,
        filename: str,
        src_path: Path,
        file_size: int,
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

        written_assets: list[Path] = []
        try:
            probe = probe_video(src_path)
            sha256_hex = _sha256_file(src_path)
            media_id = uuid.uuid4().hex
            video_asset_id = f"vid_{uuid.uuid4().hex}"
            thumb_asset_id = f"thb_{uuid.uuid4().hex}"
            preview_asset_id = f"prv_{uuid.uuid4().hex}"

            vault_dir = self.settings.vault_dir
            vault_dir.mkdir(parents=True, exist_ok=True)
            video_dst = asset_path(vault_dir, video_asset_id)
            thumb_dst = asset_path(vault_dir, thumb_asset_id)
            preview_dst = asset_path(vault_dir, preview_asset_id)

            with tempfile.TemporaryDirectory(prefix="vp-ingest-") as tmpdir:
                tmp_root = Path(tmpdir)
                thumb_tmp = tmp_root / "thumb.jpg"
                preview_tmp = tmp_root / "preview.mp4"
                src_fd, _st = open_regular_nofollow(src_path)
                try:
                    fd_arg = _fd_proc_path(src_fd)
                    _generate_thumb(
                        src_path, thumb_tmp, probe.duration_sec,
                        input_arg=fd_arg, pass_fds=(src_fd,),
                    )
                    _generate_preview(
                        src_path, preview_tmp, probe.duration_sec,
                        input_arg=fd_arg, pass_fds=(src_fd,),
                    )
                finally:
                    os.close(src_fd)

                # Encrypt and verify all 3 assets before any DB commit or unlink.
                encrypt_file(src_path, video_dst, self.master_key, owner_id, video_asset_id)
                written_assets.append(video_dst)
                encrypt_file(thumb_tmp, thumb_dst, self.master_key, owner_id, thumb_asset_id)
                written_assets.append(thumb_dst)
                encrypt_file(preview_tmp, preview_dst, self.master_key, owner_id, preview_asset_id)
                written_assets.append(preview_dst)

            title, channel = _parse_title_and_channel(filename)
            mime_type = MIME_BY_EXT.get(src_path.suffix.lower(), "video/mp4")
            done_at = utc_now_iso()

            with db_conn(self.settings.db_path) as con:
                con.execute(
                    "INSERT INTO media_items "
                    "(id, owner_id, title, channel, description, duration_sec, width, height, "
                    " fps, codec, mime_type, plain_size, video_asset_id, thumb_asset_id, "
                    " preview_asset_id, source_name, source_sha256, favorite, created_at, ingested_at) "
                    "VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                    (
                        media_id, owner_id, title, channel,
                        probe.duration_sec, probe.width, probe.height,
                        probe.fps, probe.codec, mime_type, file_size,
                        video_asset_id, thumb_asset_id, preview_asset_id,
                        filename, sha256_hex, done_at, done_at,
                    ),
                )
                con.execute(
                    "UPDATE ingest_jobs SET status = 'done', media_id = ?, error = '', updated_at = ? "
                    "WHERE id = ?",
                    (media_id, done_at, job_id),
                )

            # Delete plaintext source ONLY after verified encryption AND committed DB row.
            # The media row is already committed, so an unlink failure must not roll it
            # back or delete vault assets: keep status 'done' and record a cleanup note.
            try:
                os.unlink(src_path)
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
                # Remember this file so the watcher does not ingest the leftover again.
                try:
                    left = os.stat(src_path, follow_symlinks=False)
                    self._failed_sigs[filename] = (left.st_size, left.st_mtime_ns)
                except OSError:
                    pass
                return media_id
            logger.info("Ingested %s -> media_id=%s", filename, media_id)
            return media_id

        except Exception as exc:
            # Preserve original plaintext file in inbox/; clean up any partial vault files.
            for p in written_assets:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            # Store only the filename + reason; never persist absolute server paths.
            err_msg = sanitize_ingest_error(str(exc))[:400]
            logger.warning("Ingest failed for %s (original preserved): %s", filename, err_msg)
            with db_conn(self.settings.db_path) as con:
                con.execute(
                    "UPDATE ingest_jobs SET status = 'failed', error = ?, updated_at = ? "
                    "WHERE id = ?",
                    (err_msg, utc_now_iso(), job_id),
                )
            return None
