"""Lazily generated, encrypted hover-preview variants (v0.2.3).

Two moving-thumbnail qualities, both summary-style muted H.264 MP4 clips
(see preview_clip.compute_preview_segments), stored LFMEv2-encrypted in vault/:

- sm: short edge 360. New ingests/edits write it directly (preview_summary = 1).
  Items ingested before v0.2.3 have a legacy short clip (preview_summary = 0);
  their summary sm is built on first request into smv3_<preview_asset_id>.lfme2.
- hd: short edge 480, built on first hd request into hdprv_<preview_asset_id>.lfme2.
  Skipped when the source short edge is < 480 (no upscaling); sm is served.

Cache files are keyed by the CURRENT sm preview asset id, so an edit that
replaces the preview automatically orphans the old cache; deletion paths call
preview_cache_paths() to remove them.

Requests never block on encoding: while a variant is being built, or when it
does not apply, the best ready variant (upgraded sm, else stored sm) is served.
"""

from __future__ import annotations

import logging
import queue
import re
import shutil
import subprocess
import time
import threading
from pathlib import Path

from .config import Settings, auto_worker_defaults, make_private_tempdir
from .crypto import encrypt_file
from .db import db_conn
from .ingest import asset_path
from .preview_clip import SHORT_EDGE, build_summary_preview_command
from .proxy import decrypt_to_file as _decrypt_to_file

logger = logging.getLogger("vaultplay.preview_hd")

HD_SHORT_EDGE = SHORT_EDGE["hd"]
_CACHE_PREFIX = {"sm": "smv3_", "hd": "hdprv_"}
_SAFE_ASSET_ID = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
_MAX_CONCURRENT_ENCODES = auto_worker_defaults()["preview_hd_workers"]
_ENCODE_TIMEOUT_SEC = 600

_state_lock = threading.Lock()
_in_flight: set[str] = set()  # cache asset ids queued or generating (per-item dedupe)
_failed: set[str] = set()  # cache asset ids that failed; avoids retry storms
# Security review L1: a fixed pool of 2 daemon workers plus a queue capped at 16.
# Requests never spawn threads, and the source is decrypted only inside a worker,
# so at most 2 plaintext temp dirs exist at once. When the queue is full the
# request simply keeps serving sm and a later request may try again.
_MAX_QUEUED = 16
_jobs: queue.Queue = queue.Queue(maxsize=_MAX_QUEUED)
_workers: list[threading.Thread] = []
_outstanding = 0  # queued + running jobs, for wait_for_preview_jobs()
_done = threading.Condition(_state_lock)


def _cache_path(vault_dir: Path, kind: str, preview_asset_id: str) -> Path | None:
    """Encrypted cache path directly inside vault_dir, or None if the id is unsafe."""
    if not preview_asset_id or not _SAFE_ASSET_ID.match(preview_asset_id):
        return None
    path = asset_path(vault_dir, _CACHE_PREFIX[kind] + preview_asset_id)
    if path.parent.resolve() != vault_dir.resolve():
        return None
    return path


def preview_cache_paths(vault_dir: Path, preview_asset_id: str) -> list[Path]:
    """All cached preview variants that belong to one sm preview asset."""
    paths = [_cache_path(vault_dir, kind, preview_asset_id) for kind in ("sm", "hd")]
    return [p for p in paths if p is not None]


def _short_edge(width: int, height: int) -> int:
    dims = [d for d in (width, height) if d > 0]
    return min(dims) if dims else 0


def _run_encode(cmd: list[str], out: Path) -> bool:
    try:
        proc = subprocess.run(
            ["nice", "-n", "10", *cmd], capture_output=True, text=True, timeout=_ENCODE_TIMEOUT_SEC
        )
    except subprocess.TimeoutExpired:
        return False
    return proc.returncode == 0 and out.exists() and out.stat().st_size > 0


def _generate(settings: Settings, master_key: bytes, media_id: str, preview_aid: str, kind: str) -> None:
    dst = _cache_path(settings.vault_dir, kind, preview_aid)
    cache_aid = _CACHE_PREFIX[kind] + preview_aid
    tmpdir: Path | None = None
    ok = False
    try:
        if dst is None:
            return
        with db_conn(settings.db_path) as con:
            row = con.execute(
                "SELECT owner_id, video_asset_id, preview_asset_id, codec, duration_sec, width, height "
                "FROM media_items WHERE id = ?",
                (media_id,),
            ).fetchone()
        if row is None or str(row["preview_asset_id"]) != preview_aid:
            return
        owner_id = int(row["owner_id"])
        video_aid = str(row["video_asset_id"])
        tmpdir = Path(make_private_tempdir(settings, "vp-prevvar-"))
        plain_in = tmpdir / "in.bin"
        plain_out = tmpdir / f"{kind}.mp4"
        _decrypt_to_file(
            asset_path(settings.vault_dir, video_aid), plain_in, master_key, owner_id, video_aid
        )
        # Short summary moving thumbnails (<=12.5s @ 360p/480p) are faster on CPU
        # libx264 (0.83s vs 1.22s NVENC on accel-agi; +40% 4x parallel throughput)
        # and keep NVENC sessions free for full-length proxies and exports.
        encoder = "libx264"
        threads = min(2, settings.ffmpeg_threads)
        args = dict(quality=kind, codec=str(row["codec"] or ""), threads=threads)
        duration = float(row["duration_sec"] or 0.0)
        # Runs only on one of the 2 pool workers, after the source was decrypted here.
        done = _run_encode(
            build_summary_preview_command(str(plain_in), plain_out, duration, encoder=encoder, **args),
            plain_out,
        )
        if not done and encoder == "h264_nvenc":
            # NVENC unavailable or failed: clean libx264 fallback.
            plain_out.unlink(missing_ok=True)
            done = _run_encode(
                build_summary_preview_command(
                    str(plain_in), plain_out, duration, encoder="libx264", **args
                ),
                plain_out,
            )
        if not done:
            logger.warning("%s preview encode failed for media %s", kind, media_id)
            return
        # Encrypt beside the destination, then publish atomically.
        staging = dst.with_name(dst.name + ".part")
        encrypt_file(plain_out, staging, master_key, owner_id, cache_aid)
        with db_conn(settings.db_path) as con:
            still = con.execute(
                "SELECT 1 FROM media_items WHERE id = ? AND preview_asset_id = ?",
                (media_id, preview_aid),
            ).fetchone()
        if still is None:
            staging.unlink(missing_ok=True)
            return
        staging.replace(dst)
        ok = True
    except Exception as exc:  # never crash the background thread
        logger.warning("%s preview error for media %s: %s", kind, media_id, type(exc).__name__)
    finally:
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)
        if dst is not None:
            dst.with_name(dst.name + ".part").unlink(missing_ok=True)
        with _state_lock:
            _in_flight.discard(cache_aid)
            if not ok:
                _failed.add(cache_aid)


def _ensure_cached(
    settings: Settings, master_key: bytes, media_id: str, preview_aid: str, kind: str
) -> tuple[Path, str] | None:
    """Return (path, cache asset id) if the variant is ready; else start building it."""
    dst = _cache_path(settings.vault_dir, kind, preview_aid)
    if dst is None:
        return None
    cache_aid = _CACHE_PREFIX[kind] + preview_aid
    if dst.exists():
        return dst, cache_aid
    with _state_lock:
        if cache_aid in _in_flight or cache_aid in _failed:
            return None
        if _jobs.full():
            return None  # queue saturated: serve sm, retry on a later request
        _ensure_workers_locked()
        _in_flight.add(cache_aid)
        global _outstanding
        _outstanding += 1
        _jobs.put_nowait((settings, master_key, media_id, preview_aid, kind))
    return None


def _worker_loop() -> None:
    while True:
        job = _jobs.get()
        try:
            from .adaptive_controller import slot as _kp_slot
            with _kp_slot("preview_hd"):
                _generate(*job)
        except Exception as exc:  # _generate already guards; belt and braces
            logger.warning("preview worker error: %s", type(exc).__name__)
        finally:
            global _outstanding
            with _done:
                _outstanding -= 1
                _done.notify_all()
            _jobs.task_done()


def _ensure_workers_locked() -> None:
    """Start the 2 daemon workers on first use (caller holds _state_lock)."""
    if _workers:
        return
    for i in range(_MAX_CONCURRENT_ENCODES):
        t = threading.Thread(target=_worker_loop, name=f"vp-prev-{i}", daemon=True)
        t.start()
        _workers.append(t)


def resolve_preview_variant(
    settings: Settings,
    master_key: bytes,
    row,
    media_id: str,
    quality: str,
) -> tuple[Path, str, str]:
    """Pick the encrypted preview to serve. Returns (path, asset id, served quality).

    Never blocks: if the requested variant is not ready yet, falls back to the
    best ready sm variant.
    """
    preview_aid = str(row["preview_asset_id"])
    stored = (asset_path(settings.vault_dir, preview_aid), preview_aid, "sm")

    sm_ready = stored
    if not int(row["preview_summary"] or 0):
        upgraded = _ensure_cached(settings, master_key, media_id, preview_aid, "sm")
        if upgraded is not None:
            sm_ready = (upgraded[0], upgraded[1], "sm")

    if quality != "hd":
        return sm_ready
    short_edge = _short_edge(int(row["width"] or 0), int(row["height"] or 0))
    if 0 < short_edge < HD_SHORT_EDGE:
        return sm_ready  # never upscale
    hd = _ensure_cached(settings, master_key, media_id, preview_aid, "hd")
    if hd is None:
        return sm_ready
    return hd[0], hd[1], "hd"


def wait_for_preview_jobs(timeout: float = 120.0) -> None:
    """Block until queued and running preview generations finish (tests/shutdown)."""
    deadline = time.monotonic() + timeout
    with _done:
        while _outstanding > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            _done.wait(timeout=remaining)
