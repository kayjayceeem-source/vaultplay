"""Hybrid AI Search Engine, Model Lifecycle Manager, and Background Indexer for KeepPlay v1.3.0 M2B.

Security & Resource Guardrails (해커-도로 P0):
1. Vault Lock Model: lock() immediately stops background worker, clears master_key, unloads all
   per-owner vector indices & ML sessions, and calls gc.collect(). All queries require unlocked vault.
2. Model Supply-Chain: ONNX / safetensors ONLY. Rejects pickle formats, NEVER trust_remote_code=True.
   SHA-256 checksum verification helper for pinned model weights; graceful fallback when weights absent.
3. GPU/VRAM Protection (accel-agi ComfyUI/Ollama co-tenancy):
   - Global GPU inference semaphore (default 1)
   - VRAM free-memory guard (< 2.5 GiB free -> CPU fallback / defer)
   - 5-minute idle auto-unload (idle_unload_seconds, default 300s) with gc.collect() + CUDA cache clear
   - Small-batch lock yielding so live search is never starved by bulk background indexing
4. Trash & Permanent Delete Sync:
   - Every query strictly joins media_items with m.owner_id = ? AND m.deleted_at IS NULL.
   - purge_media() atomically removes vectors, OCR, faces, encrypted face crops, keyframes, orphan people.
"""

from __future__ import annotations
from .ffmpeg_bin import ffmpeg_bin

import gc
import hashlib
import os
import shutil
import signal
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import weakref
from pathlib import Path
from typing import Any

import numpy as np

from .auth import utc_now_iso
from .config import Settings, ensure_tmp_dir
from .crypto import VaultCryptoError, decrypt_all, decrypt_range, read_header
from .db import db_conn
from .face_engine import (
    DEFAULT_FACE_MIN_AREA_RATIO,
    FaceBackend,
    OnnxFaceBackend,
    cluster_owner_faces,
    bump_face_reset_gen,
    detect_and_store_faces_for_frames,
    purge_media_faces,
    purge_owner_faces,
    purge_owner_faces_in_tx,
    unlink_face_crops,
    read_face_reset_gen,
)
from .ingest import asset_path
from .smart_ocr import (
    OcrBackend,
    RapidOcrBackend,
    purge_media_ocr,
    purge_owner_ocr,
    run_smart_ocr_on_image_bytes,
    search_ocr,
    should_auto_ocr,
    upsert_ocr_result,
)
from .vector_index import VectorIndexManager

ALLOWED_MODEL_EXTENSIONS = frozenset({".onnx", ".safetensors"})
MIN_FREE_VRAM_GIB = 2.5
MAX_KEYFRAMES_PER_VIDEO = 16
KEYFRAME_TIMEOUT_SEC = 30.0

DEFAULT_AI_SETTINGS: dict[str, Any] = {
    "face_min_score": 0.7,
    "face_max_distance": 0.5,
    "face_min_faces": 3,
    "face_min_area_ratio": DEFAULT_FACE_MIN_AREA_RATIO,
    "ocr_mode": "smart",
    "ocr_min_detection_score": 0.5,
    "ocr_min_recognition_score": 0.8,
    "ocr_max_resolution": 736,
    "duplicate_max_distance": 0.01,
    "idle_unload_seconds": 300,
}

# Global GPU inference semaphore (max 1 concurrent GPU inference across workers)
# v1.7.1: shared adaptive slots replace the single global GPU semaphore.
from .adaptive_controller import CONTROLLER as _ADAPTIVE
from .upload_priority import wait_for_uploads

# Bump when the video protagonist rule changes; older videos are rescanned.
VIDEO_FACE_RULE_VERSION = 1
# Give up rescanning a video after this many failed attempts (review L2).
VIDEO_FACE_MAX_FAILURES = 3
_GPU_SEMAPHORE = _ADAPTIVE.gpu


# Background drain tuning. Like Immich/BullMQ, keep processing while work exists;
# the adaptive controller slows or pauses jobs only when there is real pressure.
DRAIN_BATCH_SIZE = 10
DRAIN_PAUSE_SEC = 0.0

# Live AI engines, so ingest/edit code can wake the drain without importing app wiring.
_AI_ENGINES: "weakref.WeakSet[AISearchEngine]" = weakref.WeakSet()
_AI_ENGINES_LOCK = threading.Lock()


def notify_ai_media_changed(owner_id: int | None) -> None:
    """Wake the event-driven AI drain after a new upload, ingest, or edit (never raises)."""
    if owner_id is None:
        return
    with _AI_ENGINES_LOCK:
        engines = list(_AI_ENGINES)
    for engine in engines:
        try:
            engine.notify_owner(int(owner_id))
        except Exception:
            pass


def verify_model_artifact(path: Path, expected_sha256: str | None = None) -> bool:
    """Enforce ONNX/safetensors-only supply chain and optional pinned SHA-256 verification."""
    if not path.exists() or not path.is_file():
        return False
    if path.suffix.lower() not in ALLOWED_MODEL_EXTENSIONS:
        raise ValueError(f"Disallowed model format: {path.suffix} (only ONNX/safetensors permitted)")
    if expected_sha256:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        if h.hexdigest().lower() != expected_sha256.strip().lower():
            raise ValueError(f"Model SHA-256 mismatch for {path.name}")
    return True


def check_vram_available(min_free_gib: float = MIN_FREE_VRAM_GIB) -> bool:
    """Check whether GPU has enough free VRAM (protects shared hosts like accel-agi)."""
    try:
        import torch  # type: ignore[import-not-found]
        if torch.cuda.is_available():
            free_bytes, _total_bytes = torch.cuda.mem_get_info()
            return (free_bytes / (1024.0 ** 3)) >= float(min_free_gib)
    except Exception:
        pass
    return False


def release_gpu_memory() -> None:
    """Force Python GC and clear CUDA cache if torch is loaded."""
    gc.collect()
    try:
        import sys
        torch = sys.modules.get("torch")
        if torch is not None and torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def get_ai_settings(db_path: Path, owner_id: int) -> dict[str, Any]:
    """Read per-owner Immich-style AI & Face knobs, falling back to v4.0.1 defaults."""
    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT * FROM ai_settings WHERE owner_id = ?",
            (int(owner_id),),
        ).fetchone()
    if row is None:
        return dict(DEFAULT_AI_SETTINGS)
    keys = set(row.keys())
    return {
        "face_min_score": float(row["face_min_score"]),
        "face_max_distance": float(row["face_max_distance"]),
        "face_min_faces": int(row["face_min_faces"]),
        "face_min_area_ratio": float(row["face_min_area_ratio"]) if "face_min_area_ratio" in keys and row["face_min_area_ratio"] is not None else DEFAULT_FACE_MIN_AREA_RATIO,
        "ocr_mode": str(row["ocr_mode"]),
        "ocr_min_detection_score": float(row["ocr_min_detection_score"]),
        "ocr_min_recognition_score": float(row["ocr_min_recognition_score"]),
        "ocr_max_resolution": int(row["ocr_max_resolution"]),
        "duplicate_max_distance": float(row["duplicate_max_distance"]),
        "idle_unload_seconds": int(row["idle_unload_seconds"]),
    }


def save_ai_settings(db_path: Path, owner_id: int, updates: dict[str, Any]) -> dict[str, Any]:
    """Persist validated AI & Face knobs for owner_id."""
    cur = get_ai_settings(db_path, owner_id)
    cur.update(updates)
    now = utc_now_iso()
    with db_conn(db_path) as con:
        con.execute(
            "INSERT INTO ai_settings("
            "  owner_id, face_min_score, face_max_distance, face_min_faces, face_min_area_ratio, "
            "  ocr_mode, ocr_min_detection_score, ocr_min_recognition_score, "
            "  ocr_max_resolution, duplicate_max_distance, idle_unload_seconds, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(owner_id) DO UPDATE SET "
            "  face_min_score = excluded.face_min_score, "
            "  face_max_distance = excluded.face_max_distance, "
            "  face_min_faces = excluded.face_min_faces, "
            "  face_min_area_ratio = excluded.face_min_area_ratio, "
            "  ocr_mode = excluded.ocr_mode, "
            "  ocr_min_detection_score = excluded.ocr_min_detection_score, "
            "  ocr_min_recognition_score = excluded.ocr_min_recognition_score, "
            "  ocr_max_resolution = excluded.ocr_max_resolution, "
            "  duplicate_max_distance = excluded.duplicate_max_distance, "
            "  idle_unload_seconds = excluded.idle_unload_seconds, "
            "  updated_at = excluded.updated_at",
            (
                int(owner_id),
                float(cur["face_min_score"]),
                float(cur["face_max_distance"]),
                int(cur["face_min_faces"]),
                float(cur.get("face_min_area_ratio", DEFAULT_FACE_MIN_AREA_RATIO)),
                str(cur["ocr_mode"]),
                float(cur["ocr_min_detection_score"]),
                float(cur["ocr_min_recognition_score"]),
                int(cur["ocr_max_resolution"]),
                float(cur["duplicate_max_distance"]),
                int(cur["idle_unload_seconds"]),
                now,
            ),
        )
    return cur



def _missing_scan_limit(max_items: int, tried: set[str]) -> int:
    """Rows to read for one drain batch.

    Already-tried items can only hide inside the newest len(tried) missing rows,
    so reading max_items + len(tried) rows always yields up to max_items untried ones.
    """
    return max(0, int(max_items)) + len(tried)


class OcrDisabledError(RuntimeError):
    """Raised when manual OCR is requested while ocr_mode is 'off' (maps to HTTP 409)."""


# M2: plaintext video face-scan temps. Prefix starts with "vp-" so startup cleanup removes leftovers.
# Longest side limit for sampled video frames used for face detection.
VFACE_FRAME_MAX_WIDTH = 1280  # YuNet itself caps detection at 1280; 960 missed a 140px face in a 1920 frame.
VFACE_TEMP_PREFIX = "vp-vface-"
VFACE_DISK_MAX_BYTES = 4 * 1024 ** 3
VFACE_DISK_MIN_FREE_BYTES = 5 * 1024 ** 3


def _disk_fallback_allowed(work_dir: Path, plain_size: int) -> bool:
    """Disk fallback guard: cap the plaintext size and keep a free-space reserve."""
    if plain_size > VFACE_DISK_MAX_BYTES:
        return False
    try:
        free = shutil.disk_usage(work_dir).free
    except OSError:
        return False
    return free >= plain_size + VFACE_DISK_MIN_FREE_BYTES


def _ffmpeg_single_frame(src: Path, ts: float) -> bytes | None:
    """Decode one frame at ts as JPEG bytes through a pipe (no output file)."""
    cmd = [
        ffmpeg_bin(),
        "-nostdin",
        "-loglevel",
        "error",
        "-threads",
        "2",
        "-ss",
        f"{ts:.3f}",
        "-i",
        str(src),
        "-frames:v",
        "1",
        # v1.7.1: small downscaled frame is enough for face detection and cheaper.
        "-vf",
        f"scale='min({VFACE_FRAME_MAX_WIDTH},iw)':-2",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "-q:v",
        "2",
        "-",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=12.0)
        if proc.returncode == 0 and out and len(out) > 256:
            return out
    except Exception:
        # Covers timeouts and decode errors: always kill the whole process group.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.communicate(timeout=2.0)
        except Exception:
            pass
    return None


class AISearchEngine:
    """Coordinated hybrid search, Smart OCR, Face Engine, and idle-unloading lifecycle manager."""

    def __init__(
        self,
        settings: Settings,
        master_key: bytes | None,
        *,
        ocr_backend: OcrBackend | None = None,
        face_backend: FaceBackend | None = None,
    ) -> None:
        self.settings = settings
        self.master_key = master_key
        self._lock = threading.RLock()
        self.vector_manager = VectorIndexManager(settings.db_path.parent)
        self.ocr_backend: OcrBackend = ocr_backend or RapidOcrBackend()
        self.face_backend: FaceBackend = face_backend or OnnxFaceBackend(settings.db_path.parent / "models")
        self._last_use_ts: float = 0.0
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending_owners: set[int] = set()
        # Items tried during the current drain that stayed "missing" (no face found,
        # undecryptable preview). Remembering them stops the drain from re-selecting
        # the same unprocessable items forever. Cleared by a fresh external event.
        self._attempted_ocr: dict[int, set[str]] = {}
        self._attempted_faces: dict[int, set[str]] = {}
        # Lets a running face batch notice uploads that arrived after its snapshot.
        self._changes = threading.Condition(self._lock)
        self._change_seq: dict[int, int] = {}
        with _AI_ENGINES_LOCK:
            _AI_ENGINES.add(self)

    def set_ocr_backend(self, backend: OcrBackend) -> None:
        with self._lock:
            self.ocr_backend = backend

    def set_face_backend(self, backend: FaceBackend) -> None:
        with self._lock:
            self.face_backend = backend

    def set_master_key(self, key: bytes | None) -> None:
        with self._lock:
            self.master_key = key
        if key is None:
            self.lock()
            return
        # Unlock event: existing unscanned items are picked up without a manual scan.
        self.notify_all_owners()

    def lock(self) -> None:
        """Vault lock hook: immediately stop worker, clear key, unload indices & models."""
        self.stop()
        with self._lock:
            self.master_key = None
            self.vector_manager.unload_all()
            try:
                self.ocr_backend.unload()
            except Exception:
                pass
            try:
                self.face_backend.unload()
            except Exception:
                pass
        release_gpu_memory()

    def touch_model_activity(self) -> None:
        self._last_use_ts = time.monotonic()

    def maybe_idle_unload(self, idle_seconds: int = 300) -> bool:
        """Unload ML sessions & release GPU/RAM when idle longer than idle_seconds."""
        if self._last_use_ts <= 0:
            return False
        if (time.monotonic() - self._last_use_ts) >= max(30, int(idle_seconds)):
            with self._lock:
                try:
                    self.ocr_backend.unload()
                except Exception:
                    pass
                try:
                    self.face_backend.unload()
                except Exception:
                    pass
                self._last_use_ts = 0.0
            release_gpu_memory()
            return True
        return False

    def start(self) -> None:
        with self._lock:
            if self.master_key is None:
                return
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run_loop, name="keepplay-ai", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        self._thread = None

    def notify_owner(self, owner_id: int, *, reset_attempts: bool = True) -> None:
        """Queue owner_id for a background drain. External events retry earlier failures."""
        ext = getattr(self, "_external_worker", None)
        if ext is not None and ext.is_running():
            ext.notify_ai(int(owner_id))
            return
        oid = int(owner_id)
        with self._lock:
            if reset_attempts:
                self._attempted_ocr.pop(oid, None)
                self._attempted_faces.pop(oid, None)
            self._pending_owners.add(oid)
            self._change_seq[oid] = self._change_seq.get(oid, 0) + 1
            self._changes.notify_all()
        self._wake_event.set()

    def notify_all_owners(self) -> None:
        """Queue every account (startup/unlock backfill of existing unscanned items)."""
        ext = getattr(self, "_external_worker", None)
        if ext is not None and ext.is_running():
            ext.notify_ai_all()
            return
        if self.master_key is None:
            return
        try:
            with db_conn(self.settings.db_path) as con:
                rows = con.execute("SELECT id FROM users").fetchall()
        except Exception:
            return
        for r in rows:
            self.notify_owner(int(r["id"]))

    def _requeue_for_next_batch(self, owner_ids: list[int]) -> None:
        # Internal continuation must NOT reset attempts, or failed items would loop.
        for oid in owner_ids:
            self.notify_owner(oid, reset_attempts=False)

    def _run_loop(self) -> None:
        # Background priority so face/OCR backfill yields CPU to uploads and UI.
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        except (AttributeError, OSError):
            pass
        while not self._stop_event.is_set():
            self._wake_event.wait(timeout=600.0)
            self._wake_event.clear()
            if self._stop_event.is_set() or self.master_key is None:
                break
            with self._lock:
                owners = list(self._pending_owners)
                self._pending_owners.clear()
            continue_later: list[int] = []
            for oid in owners:
                if self._stop_event.is_set() or self.master_key is None:
                    break
                try:
                    batch = max(DRAIN_BATCH_SIZE, _ADAPTIVE.gates["face"].limit)
                    res = self.scan_missing_for_owner(oid, max_items=batch, follow_new=True)
                except Exception:
                    continue
                # attempted counts newly tried items; it drops to 0 once nothing
                # selectable remains, so the drain always terminates.
                if int(res.get("attempted", 0)) > 0:
                    continue_later.append(oid)
            # Backfill runs right away while there is work, not only at idle.
            for oid in owners:
                if self._stop_event.is_set() or self.master_key is None:
                    break
                try:
                    if self.backfill_video_faces(oid, max_items=DRAIN_BATCH_SIZE) >= DRAIN_BATCH_SIZE and oid not in continue_later:
                        continue_later.append(oid)
                except Exception:
                    continue
            if continue_later and self.master_key is not None:
                # Continue immediately unless a test or caller sets a pause.
                if DRAIN_PAUSE_SEC > 0 and self._stop_event.wait(DRAIN_PAUSE_SEC):
                    break
                self._requeue_for_next_batch(continue_later)
            elif owners:
                # Idle: the drain finished. Immich retries unassigned faces later;
                # do it once here instead of waking up on a timer.
                for oid in owners:
                    if self._stop_event.is_set() or self.master_key is None:
                        break
                    try:
                        self.retry_unassigned_faces(oid)
                    except Exception:
                        continue
            # Check idle unload
            self.maybe_idle_unload(300)

    @staticmethod
    def _mime_to_kind(mime_type: str | None) -> str:
        mt = (mime_type or "").lower()
        if mt.startswith("image/"):
            return "image"
        if mt.startswith("audio/"):
            return "audio"
        return "video"

    def _decrypt_media_preview(self, owner_id: int, row: Any) -> bytes | None:
        key = self.master_key
        if key is None:
            return None
        # Prefer original image for photos (better OCR/face detail), thumb for videos
        media_type = self._mime_to_kind(row["mime_type"])
        candidates = (
            [str(row["video_asset_id"]), str(row["thumb_asset_id"])]
            if media_type == "image"
            else [str(row["thumb_asset_id"])]
        )
        for aid in candidates:
            if not aid:
                continue
            p = asset_path(self.settings.vault_dir, aid)
            if p.exists():
                try:
                    return decrypt_all(p, key, owner_id, aid)
                except (VaultCryptoError, OSError):
                    continue
        return None

    def run_ocr_for_media(self, owner_id: int, media_id: str, *, force: bool = False) -> dict[str, Any]:
        """Run Smart OCR on a single media item (respects mode unless force=True for on-demand)."""
        if self.master_key is None:
            raise RuntimeError("Vault is locked")
        ai_cfg = get_ai_settings(self.settings.db_path, owner_id)
        with db_conn(self.settings.db_path) as con:
            row = con.execute(
                "SELECT id, owner_id, mime_type, video_asset_id, thumb_asset_id "
                "FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
                (media_id, int(owner_id)),
            ).fetchone()
        if row is None:
            raise LookupError("미디어를 찾을 수 없습니다.")
        # Remember which source file we are about to read; the write is dropped if it changes.
        expected_asset_id = str(row["video_asset_id"] or "")

        media_type = self._mime_to_kind(row["mime_type"])
        if str(ai_cfg.get("ocr_mode") or "smart").lower() == "off":
            if force:
                raise OcrDisabledError("스마트 OCR이 꺼져 있습니다. 설정에서 활성화한 뒤 다시 시도해 주세요.")
            return {
                "media_id": media_id,
                "status": "skipped",
                "text": "",
                "box_count": 0,
                "recognition_skipped": True,
            }
        if not force and not should_auto_ocr(media_type, ai_cfg["ocr_mode"]):
            upsert_ocr_result(
                self.settings.db_path,
                owner_id,
                media_id,
                "",
                box_count=0,
                status="skipped",
                expected_asset_id=expected_asset_id,
            )
            return {
                "media_id": media_id,
                "status": "skipped",
                "text": "",
                "box_count": 0,
                "recognition_skipped": True,
            }

        img_bytes = self._decrypt_media_preview(owner_id, row)
        if not img_bytes:
            return {"media_id": media_id, "status": "error", "text": "", "box_count": 0, "recognition_skipped": True}

        with _ADAPTIVE.gates["ocr"]:
            self.touch_model_activity()
            res = run_smart_ocr_on_image_bytes(
                img_bytes,
                self.ocr_backend,
                min_detection_score=float(ai_cfg["ocr_min_detection_score"]),
                min_recognition_score=float(ai_cfg["ocr_min_recognition_score"]),
                max_resolution=int(ai_cfg["ocr_max_resolution"]),
            )
        stored = upsert_ocr_result(
            self.settings.db_path,
            owner_id,
            media_id,
            res.text,
            box_count=res.box_count,
            status=res.status,
            expected_asset_id=expected_asset_id,
        )
        if not stored:
            # Overwritten or trashed while OCR ran: the result describes the old file.
            return {"media_id": media_id, "status": "stale", "text": "", "box_count": 0, "recognition_skipped": True}
        return {
            "media_id": media_id,
            "status": res.status,
            "text": res.text,
            "box_count": res.box_count,
            "recognition_skipped": res.recognition_skipped,
        }

    def _extract_video_face_frames(
        self, owner_id: int, row: Any, ratios: tuple[float, ...] | None = None,
        staged_path: Path | None = None,
    ) -> list[bytes]:
        """Decrypt original video to a private temp and extract the 4 protagonist sample frames via ffmpeg pipe.

        M2: the plaintext video goes to RAM staging (/dev/shm) when the shared RAM
        budget allows; otherwise to a disk vp-vface-* dir only if it is within the
        disk size cap and leaves enough free space. The temp dir is removed in
        finally, and startup cleanup removes leftovers after a crash.
        """
        key = self.master_key
        if key is None:
            return []
        vid_aid = str(row["video_asset_id"] or "")
        if not vid_aid:
            return []
        enc_path = asset_path(self.settings.vault_dir, vid_aid)
        if not enc_path.exists():
            return []

        from .video_protagonists import sample_ratios

        dur = float(row["duration_sec"] or 0.0)
        # v1.7.1 video protagonist rule: 4 points, 8 for long videos, 1 for very short.
        if ratios is None:
            ratios = sample_ratios(dur)

        try:
            plain_size = int(read_header(enc_path).plain_size)
        except (VaultCryptoError, OSError):
            return []

        from .staging import prepare_staging_workdir, release_staging_workdir

        if staged_path is not None:
            # Retry pass: reuse the plaintext staged by the first pass.
            return self._grab_frames(staged_path, dur, ratios)
        try:
            work_dir, token = prepare_staging_workdir(
                ensure_tmp_dir(self.settings), plain_size, VFACE_TEMP_PREFIX
            )
        except OSError:
            return []
        frames: list[bytes] = []
        try:
            in_ram = bool(token and token[0])
            if not in_ram and not _disk_fallback_allowed(work_dir, plain_size):
                return []
            tmp_path = work_dir / "source.mp4"
            fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            written = 0
            with os.fdopen(fd, "wb") as out_fh:
                if plain_size > 0:
                    for chunk in decrypt_range(enc_path, 0, plain_size - 1, key, int(owner_id), vid_aid):
                        written += len(chunk)
                        if not in_ram and written > VFACE_DISK_MAX_BYTES:
                            return []
                        out_fh.write(chunk)
            frames = self._grab_frames(tmp_path, dur, ratios)
        except (VaultCryptoError, OSError):
            return []
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            release_staging_workdir(token)
        return frames

    @staticmethod
    def _grab_frames(tmp_path: Path, dur: float, ratios: tuple[float, ...]) -> list[bytes]:
        """Extract one frame per ratio. Keeps one slot per sample point; b"" marks a failure."""
        # Kdenlive/MLT parallel frame decode: parallel CPU seeks cut extraction time.
        if len(ratios) <= 1:
            return [(_ffmpeg_single_frame(tmp_path, max(0.0, dur * r)) or b"") for r in ratios]
        workers = max(1, min(len(ratios), os.cpu_count() or 1))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(lambda r: _ffmpeg_single_frame(tmp_path, max(0.0, dur * r)) or b"", ratios))

    def run_faces_for_media(
        self, owner_id: int, media_id: str, *, auto_cluster: bool = True, only_if_unscanned: bool = False,
    ) -> list[dict[str, Any]]:
        """Detect & encrypt face crops for a media item (multi-point full-res for videos), then cluster."""
        key = self.master_key
        if key is None:
            raise RuntimeError("Vault is locked")
        ai_cfg = get_ai_settings(self.settings.db_path, owner_id)
        with db_conn(self.settings.db_path) as con:
            captured_reset_gen = read_face_reset_gen(con, int(owner_id))
            row = con.execute(
                "SELECT id, owner_id, mime_type, duration_sec, video_asset_id, thumb_asset_id, face_scanned_at "
                "FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
                (media_id, int(owner_id)),
            ).fetchone()
        if row is None:
            raise LookupError("미디어를 찾을 수 없습니다.")
        if only_if_unscanned and row["face_scanned_at"] is not None:
            return []
        expected_asset_id = str(row["video_asset_id"] or "")
        media_type = self._mime_to_kind(row["mime_type"])

        is_video = media_type == "video"
        staged_cm = None
        staged_path: Path | None = None
        if is_video and key is not None and expected_asset_id:
            # Stage (decrypt) the video ONCE for the sample pass and every retry
            # pass. The shared stager also reuses a plaintext that the proxy
            # worker is still holding for the same asset.
            from .staging import get_media_stager

            enc_src = asset_path(self.settings.vault_dir, expected_asset_id)
            if enc_src.is_file():
                try:
                    staged_cm = get_media_stager().stage_asset(
                        enc_path=enc_src,
                        master_key=key,
                        owner_id=int(owner_id),
                        asset_id=expected_asset_id,
                        tmp_fallback=ensure_tmp_dir(self.settings),
                        suffix=".mp4",
                    )
                    staged_path = staged_cm.__enter__()
                except Exception:
                    staged_cm = None
                    staged_path = None
        try:
            faces = self._detect_faces_with_frames(
                owner_id, media_id, row, ai_cfg, key, expected_asset_id, captured_reset_gen,
                is_video, staged_path, auto_cluster, only_if_unscanned,
            )
        finally:
            if staged_cm is not None:
                staged_cm.__exit__(None, None, None)
        return faces

    def _detect_faces_with_frames(
        self, owner_id, media_id, row, ai_cfg, key, expected_asset_id, captured_reset_gen,
        is_video, staged_path, auto_cluster, only_if_unscanned,
    ):
        frames: list[bytes] = []
        # Review H1: for videos the face slot is held from frame extraction (up to
        # min(points, cpu) ffmpeg) through detection, so face workers cannot multiply
        # ffmpeg outside admission. The inner detection slot is re-entrant.
        face_slot_held = False
        if is_video:
            _GPU_SEMAPHORE.acquire()
            face_slot_held = True
        try:
            return self._detect_faces_slotted(
                owner_id, media_id, row, ai_cfg, key, expected_asset_id, captured_reset_gen,
                is_video, staged_path, auto_cluster, only_if_unscanned,
            )
        finally:
            if face_slot_held:
                _GPU_SEMAPHORE.release()

    def _detect_faces_slotted(
        self, owner_id, media_id, row, ai_cfg, key, expected_asset_id, captured_reset_gen,
        is_video, staged_path, auto_cluster, only_if_unscanned,
    ):
        frames: list[bytes] = []
        if is_video:
            frames = self._extract_video_face_frames(owner_id, row, staged_path=staged_path)
        # A video never falls back to its preview image: the protagonist rule needs the 4 samples.
        if not frames and not is_video:
            img_bytes = self._decrypt_media_preview(owner_id, row)
            if img_bytes:
                frames = [img_bytes]
        if not frames and not is_video:
            return []
        if is_video and not frames:
            return []

        max_dist = float(ai_cfg["face_max_distance"])
        retry_missing_frame = None
        if is_video:
            from .video_protagonists import retry_ratio, sample_ratios

            dur = float(row["duration_sec"] or 0.0)
            ratios = sample_ratios(dur)

            # A sample point with no face is retried once at a neighbour point.
            def retry_missing_frame(slot: int) -> bytes:
                if slot >= len(ratios):
                    return b""
                got = self._extract_video_face_frames(
                    owner_id, row, ratios=(retry_ratio(ratios[slot]),), staged_path=staged_path,
                )
                return got[0] if got else b""

            def retry_missing_frames(slots: list[int]) -> dict[int, bytes]:
                """Retry several empty sample points at once from the same staged plaintext."""
                valid = [s for s in slots if s < len(ratios)]
                if not valid:
                    return {}
                got = self._extract_video_face_frames(
                    owner_id, row, ratios=tuple(retry_ratio(ratios[s]) for s in valid), staged_path=staged_path,
                )
                return {s: (got[i] if i < len(got) else b"") for i, s in enumerate(valid)}

            retry_missing_frame.batch = retry_missing_frames  # type: ignore[attr-defined]
        with _GPU_SEMAPHORE:
            self.touch_model_activity()
            faces = detect_and_store_faces_for_frames(
                self.settings.db_path,
                self.settings.vault_dir,
                ensure_tmp_dir(self.settings),
                key,
                owner_id,
                media_id,
                frames,
                self.face_backend,
                min_score=float(ai_cfg["face_min_score"]),
                min_area_ratio=float(ai_cfg.get("face_min_area_ratio", DEFAULT_FACE_MIN_AREA_RATIO)),
                dedup_max_distance=max_dist * 0.85,
                expected_asset_id=expected_asset_id,
                expected_reset_gen=captured_reset_gen,
                only_if_unscanned=only_if_unscanned,
                video_rule=is_video,
                                video_max_distance=max_dist,
                video_retry_frame=retry_missing_frame,
            )

        if is_video:
            with db_conn(self.settings.db_path) as con:
                con.execute(
                    "UPDATE media_items SET video_face_rule = ? WHERE id = ? AND owner_id = ?",
                    (VIDEO_FACE_RULE_VERSION, media_id, int(owner_id)),
                )
        if auto_cluster and faces:
            cluster_owner_faces(
                self.settings.db_path,
                owner_id,
                min_score=float(ai_cfg["face_min_score"]),
                max_distance=max_dist,
                min_faces=int(ai_cfg["face_min_faces"]),
            )
        return faces

    def backfill_video_faces(self, owner_id: int, *, max_items: int = 25) -> int:
        """Rescan videos still on the old face rule. Manual faces and named people are kept.

        Pauses briefly while UI p95 latency is over budget so UI requests keep priority.
        Returns the number of videos rescanned.
        """
        from .adaptive_controller import UI_LATENCY, UI_P95_BUDGET_MS
        from .video_face_backup import prune_old_backups

        oid = int(owner_id)
        try:
            prune_old_backups(self.settings.db_path)
        except Exception:
            pass
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT id FROM media_items WHERE owner_id = ? AND deleted_at IS NULL "
                "AND mime_type LIKE 'video/%' AND COALESCE(video_face_rule, 0) < ? "
                # Never-scanned uploads belong to the parallel first-scan queue.
                "AND face_scanned_at IS NOT NULL "
                "ORDER BY ingested_at DESC LIMIT ?",
                (oid, VIDEO_FACE_RULE_VERSION, int(max_items)),
            ).fetchall()
        done = 0
        for r in rows:
            if not wait_for_uploads(self._stop_event):
                break
            if self._stop_event.is_set() or self.master_key is None:
                break
            p95 = UI_LATENCY.p95()
            while p95 is not None and p95 > UI_P95_BUDGET_MS:
                if self._stop_event.wait(0.5):
                    return done
                p95 = UI_LATENCY.p95()
            mid = str(r["id"])
            try:
                self._rescan_video_preserving_manual(oid, mid)
                done += 1
            except Exception:
                # Review L2: a failed rescan keeps the old rule so it is retried later,
                # until the per-video failure cap is reached.
                with db_conn(self.settings.db_path) as con:
                    con.execute(
                        "UPDATE media_items SET video_face_failures = COALESCE(video_face_failures, 0) + 1 "
                        "WHERE id = ? AND owner_id = ?",
                        (mid, oid),
                    )
                    con.execute(
                        "UPDATE media_items SET video_face_rule = ? "
                        "WHERE id = ? AND owner_id = ? AND COALESCE(video_face_failures, 0) >= ?",
                        (VIDEO_FACE_RULE_VERSION, mid, oid, VIDEO_FACE_MAX_FAILURES),
                    )
        if done:
            ai_cfg = get_ai_settings(self.settings.db_path, oid)
            cluster_owner_faces(
                self.settings.db_path, oid,
                min_score=float(ai_cfg["face_min_score"]),
                max_distance=float(ai_cfg["face_max_distance"]),
                min_faces=int(ai_cfg["face_min_faces"]),
            )
        return done

    def _rescan_video_preserving_manual(self, owner_id: int, media_id: str) -> None:
        """Rescan one video after backing up its faces; keep named-person links.

        Old faces stay visible until the new detection commits. Named people are
        reattached to the matching new face by embedding. On failure the backup is restored.
        """
        from .video_face_backup import backup_video_faces, reattach_named_faces, restore_video_faces

        oid = int(owner_id)
        backup_video_faces(self.settings.db_path, oid, media_id)
        try:
            self.run_faces_for_media(oid, media_id, auto_cluster=False)
        except Exception:
            restore_video_faces(self.settings.db_path, oid, media_id)
            raise
        ai_cfg = get_ai_settings(self.settings.db_path, oid)
        reattach_named_faces(
            self.settings.db_path, oid, media_id, float(ai_cfg["face_max_distance"])
        )

    def retry_unassigned_faces(self, owner_id: int) -> dict[str, int]:
        """Idle retry (Immich deferred pass): attach unassigned faces to existing people,
        or start a person when the face is a core point. Never moves assigned faces."""
        if self.master_key is None:
            return {"created_people": 0, "assigned_faces": 0}
        ai_cfg = get_ai_settings(self.settings.db_path, owner_id)
        return cluster_owner_faces(
            self.settings.db_path,
            owner_id,
            min_score=float(ai_cfg["face_min_score"]),
            max_distance=float(ai_cfg["face_max_distance"]),
            min_faces=int(ai_cfg["face_min_faces"]),
            deferred=True,
        )

    def scan_missing_for_owner(
        self, owner_id: int, *, max_items: int = 25, follow_new: bool = False
    ) -> dict[str, int]:
        """Process unindexed items in small batches, yielding locks between items."""
        empty = {
            "ocr_processed": 0, "ocr_skipped": 0, "faces_detected": 0,
            "attempted": 0, "ocr_attempted": 0, "faces_attempted": 0,
        }
        if self.master_key is None:
            return empty
        ai_cfg = get_ai_settings(self.settings.db_path, owner_id)
        ocr_processed = 0
        ocr_skipped = 0
        faces_detected = 0
        ocr_attempted = 0
        faces_attempted = 0
        oid = int(owner_id)

        # Skip work that cannot make progress: OCR off / engine missing.
        avail = self.engine_availability()
        ocr_mode = str(ai_cfg.get("ocr_mode") or "smart").lower()
        do_ocr = bool(avail.get("ocr_engine_available")) and ocr_mode != "off"
        do_faces = bool(avail.get("face_engine_available"))
        with self._lock:
            tried_ocr = set(self._attempted_ocr.get(oid, set()))
            tried_faces = set(self._attempted_faces.get(oid, set()))

        missing_ocr: list[Any] = []
        if do_ocr:
            with db_conn(self.settings.db_path) as con:
                rows = con.execute(
                    "SELECT m.id, m.mime_type FROM media_items m "
                    "LEFT JOIN media_ocr o ON o.media_id = m.id "
                    "WHERE m.owner_id = ? AND m.deleted_at IS NULL AND o.media_id IS NULL "
                    "ORDER BY m.ingested_at DESC LIMIT ?",
                    (oid, _missing_scan_limit(max_items, tried_ocr)),
                ).fetchall()
            missing_ocr = [r for r in rows if str(r["id"]) not in tried_ocr][: int(max_items)]

        for r in missing_ocr:
            if follow_new and not wait_for_uploads(self._stop_event):
                break
            if self.master_key is None:
                break
            mid = str(r["id"])
            with self._lock:
                self._attempted_ocr.setdefault(oid, set()).add(mid)
            ocr_attempted += 1
            try:
                res = self.run_ocr_for_media(owner_id, mid, force=False)
            except Exception:
                continue
            if res["status"] == "skipped":
                ocr_skipped += 1
            else:
                ocr_processed += 1
            # Yield briefly between items so live search is never starved
            time.sleep(0.005)

        def _claim_missing_faces() -> list[str]:
            with self._lock:
                tried = set(self._attempted_faces.get(oid, set()))
            with db_conn(self.settings.db_path) as con:
                rows = con.execute(
                    "SELECT m.id FROM media_items m "
                    "WHERE m.owner_id = ? AND m.deleted_at IS NULL "
                    "  AND (m.mime_type LIKE 'image/%' OR m.mime_type LIKE 'video/%') "
                    "  AND m.face_scanned_at IS NULL "
                    "ORDER BY m.ingested_at DESC LIMIT ?",
                    (oid, _missing_scan_limit(max_items, tried)),
                ).fetchall()
            # Photos with no detectable face never get a media_faces row, so exclude
            # items already tried in this drain.
            claimed = [str(r["id"]) for r in rows if str(r["id"]) not in tried][: int(max_items)]
            with self._lock:
                self._attempted_faces.setdefault(oid, set()).update(claimed)
            return claimed

        with self._lock:
            seen_seq = self._change_seq.get(oid, 0)
        face_ids = _claim_missing_faces() if do_faces else []
        claimed_all = set(face_ids)
        faces_attempted += len(face_ids)

        def _scan_one(mid: str) -> int:
            if follow_new and not wait_for_uploads(self._stop_event):
                return 0
            if self.master_key is None or self._stop_event.is_set():
                return 0
            try:
                # The queue is a snapshot; another scan may have finished this item meanwhile.
                # run_faces_for_media takes the adaptive face slot itself.
                return len(self.run_faces_for_media(owner_id, mid, auto_cluster=False, only_if_unscanned=True))
            except Exception:
                return 0

        # Background drain: when more media arrives, start it on free workers
        # instead of waiting for the whole current batch (rolling worker queue,
        # as in Immich/BullMQ). Manual scans keep their fixed snapshot.
        if follow_new and face_ids:
            from collections import deque

            queue = deque(face_ids)
            workers = max(1, _ADAPTIVE.gates["face"].limit)
            running: set[Any] = set()

            def wake_dispatcher(_future: Any) -> None:
                # Called after the future is marked done, so the dispatcher sees it.
                with self._changes:
                    self._changes.notify_all()

            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="vp-face-scan") as pool:
                with self._changes:
                    while True:
                        finished = {f for f in running if f.done()}
                        for f in finished:
                            faces_detected += f.result()
                        running.difference_update(finished)

                        stopping = self._stop_event.is_set() or self.master_key is None
                        seq = self._change_seq.get(oid, 0)
                        if not stopping and seq != seen_seq:
                            seen_seq = seq
                            # Repeat claims so a burst larger than one batch is included.
                            while not stopping:
                                # Notify resets attempted items on external events.
                                # Never scan the same item twice within this batch.
                                extra = [m for m in _claim_missing_faces() if m not in claimed_all]
                                claimed_all.update(extra)
                                faces_attempted += len(extra)
                                queue.extend(extra)
                                if len(extra) < int(max_items):
                                    break

                        if stopping:
                            queue.clear()
                        while queue and len(running) < workers:
                            future = pool.submit(_scan_one, queue.popleft())
                            future.add_done_callback(wake_dispatcher)
                            running.add(future)
                        if not running:
                            break
                        self._changes.wait(timeout=0.5)

        # Items are independent; run them together and let the adaptive face gate
        # decide how many run at once (it starts at the hardware ceiling).
        elif len(face_ids) <= 1:
            faces_detected += sum(_scan_one(m) for m in face_ids)
        else:
            workers = max(1, min(len(face_ids), _ADAPTIVE.gates["face"].limit))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="vp-face-scan") as pool:
                faces_detected += sum(pool.map(_scan_one, face_ids))

        if faces_detected > 0:
            cluster_owner_faces(
                self.settings.db_path,
                owner_id,
                min_score=float(ai_cfg["face_min_score"]),
                max_distance=float(ai_cfg["face_max_distance"]),
                min_faces=int(ai_cfg["face_min_faces"]),
            )

        return {
            "ocr_processed": ocr_processed,
            "ocr_skipped": ocr_skipped,
            "faces_detected": faces_detected,
            "attempted": ocr_attempted + faces_attempted,
            "ocr_attempted": ocr_attempted,
            "faces_attempted": faces_attempted,
        }

    def hybrid_search(
        self,
        owner_id: int,
        *,
        query: str = "",
        person_ids: list[str] | None = None,
        similar_to: str | None = None,
        limit: int = 40,
        offset: int = 0,
        semantic_service: Any = None,
    ) -> dict[str, Any]:
        """Hybrid RRF search combining semantic, visual similarity, Smart OCR FTS5,
        video keyframe timestamps, lexical title/tags, and multi-person intersection.

        Strictly enforces m.owner_id = ? AND m.deleted_at IS NULL across every signal.
        """
        clean_q = (query or "").strip()
        clean_pids = list(dict.fromkeys(str(p).strip() for p in (person_ids or []) if str(p).strip()))

        # 1. Verify all requested person_ids belong to owner_id and build allowed media intersection
        person_media_filter: set[str] | None = None
        if clean_pids:
            with db_conn(self.settings.db_path) as con:
                for pid in clean_pids:
                    owned = con.execute(
                        "SELECT id FROM people WHERE id = ? AND owner_id = ?",
                        (pid, int(owner_id)),
                    ).fetchone()
                    if owned is None:
                        return {"items": [], "total": 0, "query": clean_q, "person_ids": clean_pids}
                    rows = con.execute(
                        "SELECT DISTINCT f.media_id FROM media_faces f "
                        "JOIN media_items m ON m.id = f.media_id "
                        "WHERE f.person_id = ? AND f.owner_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL",
                        (pid, int(owner_id), int(owner_id)),
                    ).fetchall()
                    mset = {str(r["media_id"]) for r in rows}
                    if person_media_filter is None:
                        person_media_filter = mset
                    else:
                        person_media_filter &= mset
                if not person_media_filter:
                    return {"items": [], "total": 0, "query": clean_q, "person_ids": clean_pids}

        # RRF accumulator: media_id -> {score, sources, ocr_snippet, matched_at_sec}
        rrf: dict[str, dict[str, Any]] = {}

        def _add_hit(
            mid: str,
            rank: int,
            weight: float,
            source: str,
            *,
            ocr_snippet: str | None = None,
            matched_at_sec: float | None = None,
        ) -> None:
            if person_media_filter is not None and mid not in person_media_filter:
                return
            slot = rrf.setdefault(mid, {
                "score": 0.0,
                "sources": [],
                "ocr_snippet": None,
                "matched_at_sec": None,
            })
            slot["score"] += weight / (60.0 + float(rank))
            if source not in slot["sources"]:
                slot["sources"].append(source)
            if ocr_snippet and not slot["ocr_snippet"]:
                slot["ocr_snippet"] = ocr_snippet
            if matched_at_sec is not None and slot["matched_at_sec"] is None:
                slot["matched_at_sec"] = float(matched_at_sec)

        # 2. Smart OCR FTS5 search (2-char Korean bigrams)
        if clean_q:
            ocr_hits = search_ocr(self.settings.db_path, owner_id, clean_q, limit=max(40, limit * 2))
            for idx, hit in enumerate(ocr_hits):
                _add_hit(hit["media_id"], idx, 1.35, "ocr", ocr_snippet=hit["snippet"])

            # 3. Video keyframes OCR / scene match (returns matched_at_sec for direct scene jump!)
            with db_conn(self.settings.db_path) as con:
                like_esc = clean_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                kf_rows = con.execute(
                    "SELECT k.media_id, k.at_sec, k.ocr_text "
                    "FROM media_keyframes k "
                    "JOIN media_items m ON m.id = k.media_id "
                    "WHERE k.owner_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL "
                    "  AND k.ocr_text LIKE ? ESCAPE '\\' "
                    "ORDER BY k.at_sec ASC LIMIT 40",
                    (int(owner_id), int(owner_id), f"%{like_esc}%"),
                ).fetchall()
            for idx, kr in enumerate(kf_rows):
                _add_hit(
                    str(kr["media_id"]),
                    idx,
                    1.2,
                    "keyframe",
                    ocr_snippet=str(kr["ocr_text"] or "")[:160] or None,
                    matched_at_sec=float(kr["at_sec"]),
                )

            # 4. Existing semantic search service (if enabled & healthy)
            if semantic_service is not None:
                try:
                    sem_hits = semantic_service.search(owner_id, clean_q, limit=max(40, limit * 2))
                    for idx, sh in enumerate(sem_hits or []):
                        mid = str(sh.get("media_id") or sh.get("id") or "")
                        if mid:
                            _add_hit(mid, idx, 1.25, "semantic")
                except Exception:
                    pass

            # 5. Lexical title / filename / tag fallback (always available offline!)
            with db_conn(self.settings.db_path) as con:
                like_esc = clean_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                lex_rows = con.execute(
                    "SELECT m.id FROM media_items m "
                    "WHERE m.owner_id = ? AND m.deleted_at IS NULL "
                    "  AND (m.title LIKE ? ESCAPE '\\' OR m.source_name LIKE ? ESCAPE '\\' "
                    "       OR m.id IN ("
                    "         SELECT mt.media_id FROM media_tags mt JOIN tags t ON t.id = mt.tag_id "
                    "         WHERE t.owner_id = ? AND t.name LIKE ? ESCAPE '\\'"
                    "       )) "
                    "ORDER BY m.ingested_at DESC LIMIT ?",
                    (int(owner_id), f"%{like_esc}%", f"%{like_esc}%", int(owner_id), f"%{like_esc}%", max(40, limit * 2)),
                ).fetchall()
            for idx, lr in enumerate(lex_rows):
                _add_hit(str(lr["id"]), idx, 1.0, "title")

        # 6. Visual similarity (similar_to) via per-owner VectorIndex + media_visual_features
        if similar_to:
            with db_conn(self.settings.db_path) as con:
                src = con.execute(
                    "SELECT f.vector FROM media_visual_features f "
                    "JOIN media_items m ON m.id = f.media_id "
                    "WHERE f.media_id = ? AND f.owner_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL",
                    (similar_to, int(owner_id), int(owner_id)),
                ).fetchone()
            if src and src["vector"]:
                qvec = np.frombuffer(src["vector"], dtype=np.float32)
                vidx = self.vector_manager.get(owner_id, namespace="visual", dim=int(qvec.size))
                hits = vidx.search(qvec, limit=max(40, limit * 2))
                for idx, (mid, _sim) in enumerate(hits):
                    if mid != similar_to:
                        _add_hit(mid, idx, 1.3, "visual")

        # 7. Person-only browse (when person_ids provided without text query or similar_to)
        if person_media_filter is not None and not clean_q and not similar_to:
            for idx, mid in enumerate(sorted(person_media_filter)):
                _add_hit(mid, idx, 1.0, "face")

        if not rrf:
            return {"items": [], "total": 0, "query": clean_q, "person_ids": clean_pids}

        # Re-verify every candidate media_id is still owned & non-trashed and hydrate metadata
        ranked_ids = sorted(rrf.keys(), key=lambda m: rrf[m]["score"], reverse=True)
        placeholders = ",".join("?" for _ in ranked_ids)
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                f"SELECT id, title, source_name, mime_type, width, height, duration_sec, "
                f"       favorite, ingested_at, taken_at, camera_model "
                f"FROM media_items "
                f"WHERE owner_id = ? AND deleted_at IS NULL AND id IN ({placeholders})",
                [int(owner_id)] + ranked_ids,
            ).fetchall()
        row_map = {str(r["id"]): dict(r) for r in rows}

        hydrated: list[dict[str, Any]] = []
        for mid in ranked_ids:
            meta = row_map.get(mid)
            if meta is None:
                continue
            info = rrf[mid]
            meta["score"] = round(float(info["score"]), 6)
            meta["match_sources"] = info["sources"]
            meta["ocr_snippet"] = info["ocr_snippet"]
            meta["matched_at_sec"] = info["matched_at_sec"]
            hydrated.append(meta)

        total = len(hydrated)
        page = hydrated[offset : offset + limit]
        return {
            "items": page,
            "total": total,
            "query": clean_q,
            "person_ids": clean_pids,
        }

    def remove_media_from_index(self, owner_id: int, media_id: str) -> None:
        """Called on soft trash: remove from vector index immediately."""
        self.vector_manager.remove_media(owner_id, media_id)

    def purge_media(self, owner_id: int, media_id: str) -> None:
        """Called on permanent delete: atomically purge vectors, OCR, faces, crops, keyframes, orphans."""
        self.vector_manager.remove_media(owner_id, media_id)
        purge_media_ocr(self.settings.db_path, owner_id, media_id)
        purge_media_faces(self.settings.db_path, self.settings.vault_dir, owner_id, media_id)
        from .video_face_backup import delete_backup_for_media

        with db_conn(self.settings.db_path) as con:
            delete_backup_for_media(con, int(owner_id), media_id)
            con.execute(
                "DELETE FROM media_keyframes WHERE media_id = ? AND owner_id = ?",
                (media_id, int(owner_id)),
            )
            con.execute(
                "UPDATE media_items SET face_scanned_at = NULL WHERE id = ? AND owner_id = ?",
                (media_id, int(owner_id)),
            )

    def reset_owner_faces(self, owner_id: int) -> dict[str, int]:
        """Strictly per-user reset: atomically bump gen, wipe faces/people, and clear face_scanned_at in one transaction."""
        oid = int(owner_id)
        from .db import db_write_conn
        with db_write_conn(self.settings.db_path) as con:
            bump_face_reset_gen(con, oid)
            thumb_assets = purge_owner_faces_in_tx(con, oid)
            from .video_face_backup import delete_backups_for_owner

            delete_backups_for_owner(con, oid)
            cur = con.execute(
                "UPDATE media_items SET face_scanned_at = NULL WHERE owner_id = ?",
                (oid,),
            )
            reset_media = int(cur.rowcount or 0)
        purged_crops = unlink_face_crops(self.settings.vault_dir, thumb_assets)
        with self._lock:
            self._attempted_faces.pop(oid, None)
        self.notify_owner(oid)
        return {"purged_crops": purged_crops, "reset_media": reset_media}

    def purge_owner(self, owner_id: int) -> None:
        """Called on account deletion: purge all AI artifacts for owner_id."""
        self.vector_manager.purge_owner(owner_id)
        purge_owner_ocr(self.settings.db_path, owner_id)
        purge_owner_faces(self.settings.db_path, self.settings.vault_dir, owner_id)
        from .video_face_backup import delete_backups_for_owner

        with db_conn(self.settings.db_path) as con:
            delete_backups_for_owner(con, int(owner_id))
            con.execute("DELETE FROM media_keyframes WHERE owner_id = ?", (int(owner_id),))
            con.execute("DELETE FROM ai_settings WHERE owner_id = ?", (int(owner_id),))

    def get_status(self, owner_id: int) -> dict[str, Any]:
        """Return per-owner AI indexing status and runtime capabilities."""
        ai_cfg = get_ai_settings(self.settings.db_path, owner_id)
        with db_conn(self.settings.db_path) as con:
            total_media = int(
                con.execute(
                    "SELECT COUNT(*) AS c FROM media_items WHERE owner_id = ? AND deleted_at IS NULL",
                    (int(owner_id),),
                ).fetchone()["c"]
            )
            ocr_done = int(
                con.execute(
                    "SELECT COUNT(*) AS c FROM media_ocr o "
                    "JOIN media_items m ON m.id = o.media_id "
                    "WHERE o.owner_id = ? AND m.deleted_at IS NULL AND o.status = 'done'",
                    (int(owner_id),),
                ).fetchone()["c"]
            )
            faces_count = int(
                con.execute(
                    "SELECT COUNT(*) AS c FROM media_faces f "
                    "JOIN media_items m ON m.id = f.media_id "
                    "WHERE f.owner_id = ? AND m.deleted_at IS NULL",
                    (int(owner_id),),
                ).fetchone()["c"]
            )
            people_count = int(
                con.execute(
                    "SELECT COUNT(*) AS c FROM people WHERE owner_id = ? AND is_hidden = 0",
                    (int(owner_id),),
                ).fetchone()["c"]
            )
            keyframes_count = int(
                con.execute(
                    "SELECT COUNT(*) AS c FROM media_keyframes k "
                    "JOIN media_items m ON m.id = k.media_id "
                    "WHERE k.owner_id = ? AND m.deleted_at IS NULL",
                    (int(owner_id),),
                ).fetchone()["c"]
            )
        from .vector_index import HAS_USEARCH
        return {
            "vault_locked": self.master_key is None,
            "total_media": total_media,
            "ocr_indexed": ocr_done,
            "faces_detected": faces_count,
            "people_count": people_count,
            "keyframes_indexed": keyframes_count,
            "vector_backend": "usearch-f16-mmap" if HAS_USEARCH else "numpy-f16-atomic",
            "vector_count": self.vector_manager.get(owner_id, namespace="visual").count(),
            "gpu_available": check_vram_available(),
            "idle_unload_seconds": int(ai_cfg["idle_unload_seconds"]),
            "ocr_mode": str(ai_cfg["ocr_mode"]),
            **self.engine_availability(),
        }

    def engine_availability(self) -> dict[str, Any]:
        """Report whether optional face/OCR engines can run, with Korean guidance when not."""
        face_reason = getattr(self.face_backend, "unavailable_reason", None)
        if face_reason is None and not hasattr(self.face_backend, "unavailable_reason"):
            face_ok = True
        else:
            face_ok = face_reason is None
        ocr_ok = bool(getattr(self.ocr_backend, "available", True))
        messages: list[str] = []
        if not face_ok:
            messages.append(f"얼굴 스캔을 사용할 수 없습니다: {face_reason} 설치 방법: python tools/install_ai.py")
        if not ocr_ok:
            messages.append("텍스트 인식(OCR)을 사용할 수 없습니다: rapidocr-onnxruntime가 설치되어 있지 않습니다. 설치 방법: python tools/install_ai.py")
        return {
            "face_engine_available": bool(face_ok),
            "ocr_engine_available": ocr_ok,
            "engine_messages": messages,
        }


from .hooks import add_listener as _add_listener
_add_listener("ai_media_changed", notify_ai_media_changed)
