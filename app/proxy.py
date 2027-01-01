"""Encrypted, frame-accurate streaming proxies (v0.2.2).

A proxy is a lightweight 720p H.264/AAC faststart MP4 made from the ORIGINAL
video with every frame kept (-fps_mode passthrough), so playback and editor
scrubbing start instantly while trim points stay frame-accurate. Proxies are
stored LFMEv2-encrypted in vault/ like every other asset. Downloads and edit
renders always use the original, never the proxy.
"""

from __future__ import annotations
from .ffmpeg_bin import ffmpeg_bin, ffprobe_bin, nvenc_gpu_args

import collections
import logging
import os
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
import uuid
from pathlib import Path

from .config import Settings
from .crypto import encrypt_file
from .db import db_conn
from .ingest import asset_path, av1_input_decoder_args, probe_video
from .media_timeline_cache import (
    get_or_build_filmstrip,
    get_or_build_keyframes,
    get_or_build_waveform,
    has_complete_timeline_cache,
)
from .staging import encrypted_plain_bytes, get_media_stager, prepare_staging_workdir, release_staging_workdir

logger = logging.getLogger("vaultplay.proxy")

# proxy_relpath sentinel: checked, original already streams well, no proxy needed.
PROXY_SKIPPED = "-"
SMALL_PROXY_MAX_BYTES = 25 * 1024 * 1024
PROXY_MAX_HEIGHT = 720


def _decrypt_to_file(enc_path: Path, dst: Path, master_key: bytes, owner_id: int, asset_id: str) -> None:
    from .crypto import decrypt_range, read_header

    hdr = read_header(enc_path)
    fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as out:
        if hdr.plain_size > 0:
            for chunk in decrypt_range(enc_path, 0, hdr.plain_size - 1, master_key, owner_id, asset_id):
                out.write(chunk)


def is_faststart_mp4(path: Path) -> bool:
    """True when the moov atom precedes mdat (browser can start before full download)."""
    moov = mdat = -1
    with open(path, "rb") as fh:
        offset = 0
        while True:
            head = fh.read(8)
            if len(head) < 8:
                break
            size = int.from_bytes(head[:4], "big")
            kind = head[4:8]
            header_len = 8
            if size == 1:
                ext = fh.read(8)
                if len(ext) < 8:
                    break
                size = int.from_bytes(ext, "big")
                header_len = 16
            if kind == b"moov" and moov < 0:
                moov = offset
            if kind == b"mdat" and mdat < 0:
                mdat = offset
            if size < header_len:
                break
            offset += size
            fh.seek(offset)
    return moov >= 0 and (mdat < 0 or moov < mdat)


def is_faststart_mp4_bytes(buf: bytes) -> bool | None:
    """Inspect top-level MP4 atoms from an in-memory prefix buffer.

    Returns True if moov precedes mdat, False if mdat precedes moov,
    or None if neither atom was encountered within buf (caller should fall back).
    """
    n = len(buf)
    offset = 0
    while offset + 8 <= n:
        size = int.from_bytes(buf[offset : offset + 4], "big")
        kind = buf[offset + 4 : offset + 8]
        header_len = 8
        if size == 1:
            if offset + 16 > n:
                break
            size = int.from_bytes(buf[offset + 8 : offset + 16], "big")
            header_len = 16
        elif size == 0:
            size = n - offset
        if kind == b"moov":
            return True
        if kind == b"mdat":
            return False
        if size < header_len:
            break
        offset += size
    return None


def _can_skip_proxy_without_full_decrypt(
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    video_aid: str,
    *,
    source_name: str,
    plain_size: int,
    codec: str,
    height: int,
    mime_type: str,
) -> bool:
    """Fast pre-check using DB metadata + at most 64 KiB header decrypt (Opt 1)."""
    if mime_type.startswith(("audio/", "image/")):
        return True
    if 0 < height < PROXY_MAX_HEIGHT:
        return True
    if height == PROXY_MAX_HEIGHT:
        ext = Path(source_name or "").suffix.lower()
        low_codec = (codec or "").lower()
        browser_ok = (
            (ext in (".mp4", ".m4v") and low_codec in ("h264", "av1", "vp9"))
            or (ext == ".webm" and low_codec in ("vp8", "vp9", "av1"))
        )
        if browser_ok and 0 < plain_size <= SMALL_PROXY_MAX_BYTES:
            if ext == ".webm":
                return True
            from .crypto import decrypt_range

            enc_path = asset_path(settings.vault_dir, video_aid)
            if enc_path.exists():
                head_end = min(plain_size, 65536) - 1
                header_buf = b"".join(
                    decrypt_range(enc_path, 0, head_end, master_key, owner_id, video_aid)
                )
                if is_faststart_mp4_bytes(header_buf) is True:
                    return True
    return False


def proxy_needed(plain_path: Path, probe, source_name: str, plain_size: int) -> bool:
    """Decide whether a 720p streaming proxy is worth building.

    Rules (Kaycee, v0.2.2):
    - Display height < 720 (e.g. 480p): never; the original is already light.
    - Height <= 720 and already a small, browser-playable faststart MP4/WebM
      (H.264/VP9/AV1 video): never.
    - Anything above 720p (1080p/1440p/4K), or a 720p file that is large,
      non-faststart, or in a container/codec browsers struggle with: yes.
    """
    height = int(getattr(probe, "height", 0) or 0)
    if 0 < height < PROXY_MAX_HEIGHT:
        return False
    if height == PROXY_MAX_HEIGHT:
        ext = Path(source_name or "").suffix.lower()
        codec = (getattr(probe, "codec", "") or "").lower()
        browser_ok = (
            (ext in (".mp4", ".m4v") and codec in ("h264", "av1", "vp9"))
            or (ext == ".webm" and codec in ("vp8", "vp9", "av1"))
        )
        if browser_ok and plain_size <= SMALL_PROXY_MAX_BYTES:
            if ext == ".webm" or is_faststart_mp4(plain_path):
                return False
    return True


def build_proxy_command(
    src: Path,
    out: Path,
    codec: str,
    threads: int,
    encoder: str = "libx264",
    *,
    copy_audio: bool = False,
    cuda_decode: bool = False,
) -> list[str]:
    """Frame-preserving 720p proxy encode: short GOP, no B-frames, faststart.

    encoder is "h264_nvenc" or "libx264"; both keep -fps_mode passthrough so the
    frame count and timestamps match the original exactly.
    """
    use_cuda = cuda_decode and encoder == "h264_nvenc"
    gpu_args = nvenc_gpu_args() if encoder == "h264_nvenc" else []
    cmd = [
        ffmpeg_bin(), "-y", "-v", "error",
        *av1_input_decoder_args(codec),
    ]
    if use_cuda:
        # NVDEC + scale_cuda keeps 1080p decode off the CPU. Alone this is slower
        # than software decode, but when background jobs already fill the CPU it
        # finishes sooner (accel-agi, 180s 1080p under load: 66.9s -> 10.5s).
        idx = gpu_args[1] if len(gpu_args) == 2 else "0"
        cmd += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-hwaccel_device", idx]
    cmd += [
        "-i", str(src),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-fps_mode", "passthrough",
    ]
    if use_cuda:
        cmd += ["-vf", f"scale_cuda=-2:{PROXY_MAX_HEIGHT}"]
    else:
        cmd += ["-vf", f"scale=-2:'min({PROXY_MAX_HEIGHT},ih)',format=yuv420p"]
    if encoder == "h264_nvenc":
        cmd += ["-c:v", "h264_nvenc", *gpu_args, "-preset", "p1", "-cq", "24", "-g", "30", "-bf", "0"]
    else:
        cmd += [
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
            "-g", "30", "-bf", "0",
            "-threads", str(max(1, threads)),
        ]
    cmd += [
        *([] if use_cuda else ["-pix_fmt", "yuv420p"]),
        *(["-c:a", "copy"] if copy_audio else ["-c:a", "aac", "-b:a", "128k"]),
        "-movflags", "+faststart",
        str(out),
    ]
    return cmd


def count_video_frames(path: Path, codec: str = "") -> int:
    """Decoded video frame count via ffprobe (used by tests and verification)."""
    proc = subprocess.run(
        [
            ffprobe_bin(), "-v", "error", *av1_input_decoder_args(codec),
            "-select_streams", "v:0", "-count_frames",
            "-show_entries", "stream=nb_read_frames",
            "-of", "default=nokey=1:noprint_wrappers=1", str(path),
        ],
        capture_output=True, text=True, timeout=600,
    )
    try:
        return int((proc.stdout or "0").strip().splitlines()[0])
    except (ValueError, IndexError):
        return 0


def _low_priority_prefix() -> list[str]:
    """Run proxy ffmpeg at background priority 10 without adding increments twice."""
    if os.name != "nt" and shutil.which("nice"):
        try:
            current = os.getpriority(os.PRIO_PROCESS, threading.get_native_id())
        except (AttributeError, OSError):
            current = 0
        # nice -n is relative: the proxy worker thread is already at 10.
        increment = 10 - current
        return ["nice", "-n", str(increment)] if increment > 0 else []
    return []


def _build_timeline_derivatives_from_staged(
    *,
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    media_id: str,
    enc_path: Path,
    video_aid: str,
    mime_type: str,
    duration_sec: float,
    staged_orig: Path,
    staged_proxy: Path | None = None,
) -> None:
    """Proactively build encrypted filmstrip, waveform, and keyframes from an already-staged file.

    The three derivatives are independent (separate per-kind item locks and cache
    files), so they run concurrently from the same staged plaintext instead of
    one after another. Each still goes through its own adaptive slot.
    """
    common = dict(
        vault_dir=settings.vault_dir,
        owner_id=owner_id,
        media_id=media_id,
        enc_path=enc_path,
        asset_id=video_aid,
        master_key=master_key,
        duration_sec=duration_sec,
        tmp_base=settings.tmp_dir,
        db_path=settings.db_path,
    )
    jobs: list[tuple[str, object, Path]] = []
    if mime_type.startswith("video/"):
        film_src = staged_proxy if (staged_proxy is not None and staged_proxy.is_file()) else staged_orig
        jobs.append(("filmstrip", get_or_build_filmstrip, film_src))
    if mime_type.startswith(("video/", "audio/")):
        jobs.append(("waveform", get_or_build_waveform, staged_orig))
    if mime_type.startswith("video/"):
        jobs.append(("keyframes", get_or_build_keyframes, staged_orig))

    def _run(job: tuple[str, object, Path]) -> None:
        name, fn, src = job
        try:
            fn(**common, staged_src=src)  # type: ignore[operator]
        except Exception as exc:
            logger.debug("Proactive %s skipped for %s: %s", name, media_id, type(exc).__name__)

    if len(jobs) <= 1:
        for job in jobs:
            _run(job)
        return
    with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="vp-timeline") as pool:
        list(pool.map(_run, jobs))




_proxy_active = 0
_proxy_active_lock = threading.Lock()


def _proxy_encode_contended() -> bool:
    """True when another proxy encode is already running.

    A single proxy is faster with software decode. Concurrent proxies share a
    saturated CPU, so later overlapping encodes decode on the GPU instead.
    """
    with _proxy_active_lock:
        return _proxy_active > 1


def _encode_and_store_proxy(
    settings: Settings,
    master_key: bytes,
    media_id: str,
    owner_id: int,
    plain_in: Path,
    plain_out: Path,
    dst: Path,
    proxy_aid: str,
    probe,
    video_aid: str,
) -> str:
    """Encode the proxy from staged plaintext, encrypt and record it."""
    from .hooks import call_hook
    resolve_video_encoder = call_hook("get_resolve_video_encoder") or (lambda _s: "libx264")

    threads = max(1, settings.ffmpeg_threads)
    timeout = max(1, settings.ffmpeg_timeout_sec)
    encoder = resolve_video_encoder(settings.ffmpeg_encoder)
    prefix = _low_priority_prefix()
    # Jellyfin / Plex audio direct-stream: stream-copy AAC audio without re-encoding.
    copy_audio = (getattr(probe, "audio_codec", "") or "").lower() == "aac"
    cuda_decode = encoder == "h264_nvenc" and _proxy_encode_contended()
    cmd = build_proxy_command(
        plain_in, plain_out, probe.codec, threads, encoder,
        copy_audio=copy_audio, cuda_decode=cuda_decode,
    )
    proc = subprocess.run(
        [*prefix, *cmd], capture_output=True, text=True, timeout=timeout,
    )
    if cuda_decode and (
        proc.returncode != 0 or not plain_out.exists() or plain_out.stat().st_size == 0
    ):
        # CUDA decode is optional. Retry the normal NVENC path before CPU fallback.
        plain_out.unlink(missing_ok=True)
        cmd = build_proxy_command(
            plain_in, plain_out, probe.codec, threads, encoder, copy_audio=copy_audio,
        )
        proc = subprocess.run(
            [*prefix, *cmd], capture_output=True, text=True, timeout=timeout,
        )
    if encoder == "h264_nvenc" and (
        proc.returncode != 0 or not plain_out.exists() or plain_out.stat().st_size == 0
    ):
        plain_out.unlink(missing_ok=True)
        cmd = build_proxy_command(
            plain_in, plain_out, probe.codec, threads, "libx264", copy_audio=copy_audio,
        )
        proc = subprocess.run(
            [*prefix, *cmd], capture_output=True, text=True, timeout=timeout,
        )
    if proc.returncode != 0 or not plain_out.exists() or plain_out.stat().st_size == 0:
        logger.warning("Proxy encode failed for media %s", media_id)
        return "failed"
    encrypt_file(plain_out, dst, master_key, owner_id, proxy_aid)
    size = plain_out.stat().st_size
    if not _store_proxy(settings, media_id, video_aid, f"{proxy_aid}.lfme2", size):
        dst.unlink(missing_ok=True)  # source was replaced/deleted meanwhile
        return "failed"
    return "done"


def generate_proxy_for_media(
    settings: Settings,
    master_key: bytes,
    media_id: str,
    *,
    build_timeline: bool = True,
) -> str:
    """Single-pass proactive preprocessing: decrypt ONCE in RAM -> proxy + filmstrip + waveform + keyframes.

    Returns 'done', 'skipped', or 'failed' (reflecting proxy status; timeline derivatives
    are still built proactively in the same single RAM pass whenever missing).
    """
    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT owner_id, video_asset_id, proxy_relpath, source_name, plain_size, codec, height, mime_type, duration_sec "
            "FROM media_items WHERE id = ? AND deleted_at IS NULL",
            (media_id,),
        ).fetchone()
    if row is None:
        return "failed"
    owner_id = int(row["owner_id"])
    video_aid = str(row["video_asset_id"])
    mime_type = str(row["mime_type"] or "")
    duration_sec = float(row["duration_sec"] or 0.0)
    existing_proxy = row["proxy_relpath"]
    enc_src = asset_path(settings.vault_dir, video_aid)
    if not enc_src.is_file():
        return "failed"

    need_timeline = bool(
        build_timeline
        and mime_type.startswith(("video/", "audio/"))
        and not has_complete_timeline_cache(settings.vault_dir, owner_id, media_id)
    )

    # Fast check: can we skip proxy encoding?
    skip_proxy = existing_proxy is not None
    if not skip_proxy:
        try:
            if _can_skip_proxy_without_full_decrypt(
                settings,
                master_key,
                owner_id,
                video_aid,
                source_name=str(row["source_name"] or ""),
                plain_size=int(row["plain_size"] or 0),
                codec=str(row["codec"] or ""),
                height=int(row["height"] or 0),
                mime_type=mime_type,
            ):
                _store_proxy(settings, media_id, video_aid, PROXY_SKIPPED, None)
                skip_proxy = True
        except Exception:
            pass

    if skip_proxy and not need_timeline:
        return "skipped"

    src_ext = Path(str(row["source_name"] or "in.bin")).suffix.lower() or ".bin"
    if len(src_ext) > 10 or not src_ext.startswith("."):
        src_ext = ".bin"

    # Single-pass RAM staging: decrypt ONCE, build proxy (if needed) + timeline derivatives, then delete immediately.
    plain_need = int(row["plain_size"] or 0)
    if plain_need <= 0:
        plain_need = encrypted_plain_bytes(enc_src)
    # Source plaintext plus proxy output.
    proxy_need = max(plain_need * 2, 8 * 1024 * 1024)
    tmpdir, _proxy_token = prepare_staging_workdir(settings.tmp_dir, proxy_need, "vp-proxy-")
    proxy_aid = f"prx_{uuid.uuid4().hex}"
    dst = asset_path(settings.vault_dir, proxy_aid)
    try:
        with get_media_stager().stage_asset(
            enc_path=enc_src,
            master_key=master_key,
            owner_id=owner_id,
            asset_id=video_aid,
            tmp_fallback=settings.tmp_dir,
            suffix=src_ext,
        ) as plain_in:
            if skip_proxy:
                if need_timeline:
                    _build_timeline_derivatives_from_staged(
                        settings=settings,
                        master_key=master_key,
                        owner_id=owner_id,
                        media_id=media_id,
                        enc_path=enc_src,
                        video_aid=video_aid,
                        mime_type=mime_type,
                        duration_sec=duration_sec,
                        staged_orig=plain_in,
                    )
                return "skipped"

            probe = probe_video(plain_in)
            eff_dur = duration_sec if duration_sec > 0.05 else float(probe.duration_sec or 0.0)
            if not proxy_needed(plain_in, probe, str(row["source_name"] or ""), int(row["plain_size"] or 0)):
                _store_proxy(settings, media_id, video_aid, PROXY_SKIPPED, None)
                if need_timeline:
                    _build_timeline_derivatives_from_staged(
                        settings=settings,
                        master_key=master_key,
                        owner_id=owner_id,
                        media_id=media_id,
                        enc_path=enc_src,
                        video_aid=video_aid,
                        mime_type=mime_type,
                        duration_sec=eff_dur,
                        staged_orig=plain_in,
                    )
                return "skipped"

            plain_out = tmpdir / "proxy.mp4"
            # Timeline derivatives only read the staged original, so build them
            # while the proxy encodes instead of after it (Immich runs its
            # thumbnail/preview jobs as independent queue jobs too).
            timeline_pool = None
            timeline_future = None
            if need_timeline:
                timeline_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vp-timeline-item")
                timeline_future = timeline_pool.submit(
                    _build_timeline_derivatives_from_staged,
                    settings=settings,
                    master_key=master_key,
                    owner_id=owner_id,
                    media_id=media_id,
                    enc_path=enc_src,
                    video_aid=video_aid,
                    mime_type=mime_type,
                    duration_sec=eff_dur,
                    staged_orig=plain_in,
                )
            global _proxy_active
            with _proxy_active_lock:
                _proxy_active += 1
            try:
                proxy_result = _encode_and_store_proxy(
                    settings, master_key, media_id, owner_id, plain_in, plain_out, dst, proxy_aid, probe,
                    video_aid,
                )
            finally:
                with _proxy_active_lock:
                    _proxy_active -= 1
                if timeline_future is not None:
                    timeline_future.result()
                    timeline_pool.shutdown(wait=True)
            return proxy_result
    except subprocess.TimeoutExpired:
        logger.warning("Proxy encode timed out for media %s", media_id)
        return "failed"
    except Exception as exc:  # never crash the worker thread
        logger.warning("Proxy generation error for media %s: %s", media_id, type(exc).__name__)
        dst.unlink(missing_ok=True)
        return "failed"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        release_staging_workdir(_proxy_token)


def _store_proxy(settings: Settings, media_id: str, video_aid: str, relpath: str, size: int | None) -> bool:
    """Record proxy only if the item still points at the same original asset."""
    with db_conn(settings.db_path) as con:
        cur = con.execute(
            "UPDATE media_items SET proxy_relpath = ?, proxy_size_bytes = ? "
            "WHERE id = ? AND video_asset_id = ?",
            (relpath, size, media_id, video_aid),
        )
        return cur.rowcount > 0


def proxy_asset_id(proxy_relpath: str | None) -> str | None:
    """Return the proxy asset id, or None when missing/skipped."""
    if not proxy_relpath or proxy_relpath == PROXY_SKIPPED:
        return None
    return Path(proxy_relpath).name.removesuffix(".lfme2")


class ProxyWorker:
    """Low-priority background pool that backfills proxies for media lacking one."""

    def __init__(self, settings: Settings, master_key: bytes) -> None:
        self.settings = settings
        self.master_key = master_key
        # Threads only wait on the adaptive proxy gate; the gate (not this pool size)
        # decides how many proxies run at once, so size the pool to the CPU.
        self.workers = max(1, settings.proxy_workers, os.cpu_count() or 1)
        self._wake = threading.Event()
        self._db_scan_needed = True
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._failed: set[str] = set()
        self._prep_queue: collections.deque[str] = collections.deque()

    def start(self) -> None:
        if any(t.is_alive() for t in self._threads):
            return
        with _active_lock:
            if self not in _active_workers:
                _active_workers.append(self)
        self._stop.clear()
        self._threads = [
            threading.Thread(target=self._loop, name=f"vp-proxy-{i}", daemon=True)
            for i in range(self.workers)
        ]
        for t in self._threads:
            t.start()
        self._db_scan_needed = True
        self._wake.set()

    def stop(self) -> None:
        with _active_lock:
            if self in _active_workers:
                _active_workers.remove(self)
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(timeout=10)

    def notify(self, media_id: str | None = None) -> None:
        ext = getattr(self, "_external_worker", None)
        if ext is not None and ext.is_running():
            ext.notify_proxy(media_id)
            return
        if media_id:
            with self._lock:
                self._failed.discard(media_id)
                if media_id not in self._in_flight and media_id not in self._prep_queue:
                    self._prep_queue.append(media_id)
        self._wake.set()

    def enqueue_preprocess(self, media_id: str) -> None:
        self.notify(media_id)

    def _claim_next(self) -> str | None:
        with self._lock:
            while self._prep_queue:
                mid = self._prep_queue.popleft()
                if mid in self._in_flight or mid in self._failed:
                    continue
                self._in_flight.add(mid)
                return mid
        with self._lock:
            if not self._db_scan_needed:
                return None
        with self._lock, db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT id FROM media_items WHERE proxy_relpath IS NULL AND deleted_at IS NULL AND mime_type NOT LIKE 'image/%' "
                "ORDER BY ingested_at DESC LIMIT 200"
            ).fetchall()
            for r in rows:
                mid = str(r["id"])
                if mid in self._in_flight or mid in self._failed:
                    continue
                self._in_flight.add(mid)
                return mid
            self._db_scan_needed = False
        return None

    def _prefer_longest_queued(self, mid: str) -> str:
        """Start the longest pending conversion first (longest-processing-time scheduling).

        Uploads can leave several conversions queued together. Starting the longest
        ones first shortens the time until the whole backlog is finished.
        """
        with self._lock:
            queued = [q for q in self._prep_queue if q not in self._in_flight and q not in self._failed]
            if not queued:
                return mid
            ids = [mid, *queued]
            marks = ",".join("?" for _ in ids)
            with db_conn(self.settings.db_path) as con:
                rows = con.execute(
                    f"SELECT id, duration_sec, height, plain_size, mime_type FROM media_items "
                    f"WHERE id IN ({marks}) AND deleted_at IS NULL",
                    ids,
                ).fetchall()

            def estimated_cost(row) -> float:
                height = int(row["height"] or 0)
                if not str(row["mime_type"] or "").startswith("video/") or height < PROXY_MAX_HEIGHT:
                    return 0.0
                if height == PROXY_MAX_HEIGHT and int(row["plain_size"] or 0) <= SMALL_PROXY_MAX_BYTES:
                    return 0.0
                return float(row["duration_sec"] or 0.0)

            if not rows:
                return mid
            by_id = {str(r["id"]): r for r in rows}
            # Keep queue order when estimated conversion times are equal.
            best = max((item for item in ids if item in by_id), key=lambda item: estimated_cost(by_id[item]))
            if best != mid:
                self._prep_queue.remove(best)
                self._prep_queue.appendleft(mid)
                self._in_flight.discard(mid)
                self._in_flight.add(best)
            return best

    def _loop(self) -> None:
        # Background priority (same as the proxy ffmpeg "nice -n 10"): uploads and
        # UI requests keep the CPU when they compete with preprocessing.
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        except (AttributeError, OSError):
            pass
        while not self._stop.is_set():
            mid = self._claim_next()
            if mid is None:
                self._wake.wait(timeout=600.0)
                self._wake.clear()
                continue
            try:
                from .adaptive_controller import slot as _kp_slot
                from .upload_priority import wait_for_uploads

                if not wait_for_uploads(self._stop):
                    continue
                mid = self._prefer_longest_queued(mid)
                with _kp_slot("proxy"):
                    result = generate_proxy_for_media(self.settings, self.master_key, mid)
            finally:
                with self._lock:
                    self._in_flight.discard(mid)
            if result == "failed":
                with self._lock:
                    self._failed.add(mid)


# Active worker registry so ingest/upload/edit/restore can wake the proxy pool
# immediately instead of waiting for the 30s idle poll.
_active_workers: list["ProxyWorker"] = []
_active_lock = threading.Lock()


def notify_proxy_workers(media_id: str | None = None) -> None:
    """Wake every running proxy worker (optionally prioritizing media_id for single-pass prep)."""
    with _active_lock:
        workers = list(_active_workers)
    for w in workers:
        w.notify(media_id)


from .hooks import add_listener as _add_listener
_add_listener("proxy_notify", notify_proxy_workers)


# Public aliases for cross-module use
decrypt_to_file = _decrypt_to_file
