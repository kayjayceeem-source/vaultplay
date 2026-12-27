"""KeepPlay v1.2.0 — Studio warm-up cache (per-user 0700 decrypt + ffprobe cache).

Design intent:
- When a user loads clips into Studio, asynchronously decrypt .lfme2 into a private
  per-user 0700 subdir under the vault's tmp_dir (NEVER /tmp) and cache ffprobe metadata
  so Export skips decrypt + probe (0ms).
- Strict bounds: per-user max items (8) & max bytes (2 GB) with LRU eviction, idle TTL
  (20 min), bounded global semaphore (2), deduplicated concurrent warm-ups.
- Leak-free cleanup: wiped on DELETE /api/studio/warmup, logout, vault lock, and shutdown.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import concurrent.futures
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Optional

from .config import Settings
from .crypto import VaultCryptoError, decrypt_range, read_header
from .ingest import asset_path, generate_thumb
from .studio_render import MediaProbe, probe_media, render_studio_project

logger = logging.getLogger("vaultplay.studio_warmup")

MAX_ITEMS_PER_USER = 8
MAX_BYTES_PER_USER = 2 * 1024 * 1024 * 1024  # 2 GiB
IDLE_TTL_SEC = 20 * 60  # 20 minutes
MAX_CONCURRENT_WARMUPS = 2
STUDIO_PRERENDER_WORKERS = 3


def compute_ffmpeg_threads(active_jobs: int) -> int:
    """Dynamic FFmpeg thread scaling: solo job gets max threads, concurrent jobs share fairly."""
    cpus = os.cpu_count() or 4
    return max(2, min(8, cpus // max(1, int(active_jobs))))


@dataclass
class WarmupEntry:
    user_id: int
    media_id: str
    path: Path
    probe: MediaProbe
    size_bytes: int
    last_used: float


def _ext_for_meta(meta: dict[str, Any]) -> str:
    ext = Path(str(meta.get("source_name") or "")).suffix.lower()
    if ext and len(ext) <= 8 and ext.startswith(".") and ext[1:].isalnum():
        return ext
    mime = str(meta.get("mime_type") or "")
    if mime.startswith("image/"):
        return ".jpg" if "jpeg" in mime else ".png"
    if mime.startswith("audio/"):
        return ".mp3" if "mpeg" in mime else ".m4a"
    return ".mp4"


def _decrypt_to_file(src: Path, dst: Path, master_key: bytes, owner_id: int, asset_id: str) -> None:
    hdr = read_header(src)
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            if hdr.plain_size > 0:
                for chunk in decrypt_range(src, 0, hdr.plain_size - 1, master_key, owner_id, asset_id):
                    out.write(chunk)
    except Exception:
        dst.unlink(missing_ok=True)
        raise




def compute_segment_key(user_id: int, media_id: str, spec: dict[str, Any]) -> str:
    """Deterministic SHA-256 cache key for a single normalized Studio clip segment."""
    sub = spec.get("subtitle") or {}
    cuts = spec.get("cut_ranges") or []
    norm_cuts = [
        [round(float(r.get("start", 0.0)), 3), round(float(r.get("end", 0.0)), 3)]
        for r in cuts
        if isinstance(r, dict)
    ]
    payload = {
        "u": int(user_id),
        "m": str(media_id),
        "in": round(float(spec.get("in_sec") or 0.0), 3),
        "out": round(float(spec.get("out_sec") or 0.0), 3),
        "sp": round(float(spec.get("speed") or 1.0), 3),
        "mu": bool(spec.get("muted")),
        "vol": round(float(spec.get("volume") if spec.get("volume") is not None else 1.0), 2),
        "st": str(sub.get("text") or ""),
        "spos": str(sub.get("position") or "bottom"),
        "ssz": str(sub.get("size") or "medium"),
        "cuts": norm_cuts,
        "ar": str(spec.get("aspect_ratio") or "16:9"),
        "fm": str(spec.get("fill_mode") or "blur"),
        "q": str(spec.get("quality") or "standard"),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


class StudioWarmupCache:
    """Thread-safe per-user Studio warm-up cache stored under vault tmp_dir."""

    def __init__(
        self,
        settings: Settings,
        master_key: Optional[bytes],
        *,
        max_items_per_user: int = MAX_ITEMS_PER_USER,
        max_bytes_per_user: int = MAX_BYTES_PER_USER,
        idle_ttl_sec: float = IDLE_TTL_SEC,
    ) -> None:
        self.settings = settings
        self._master_key: Optional[bytes] = master_key
        self._max_items = max(1, int(max_items_per_user))
        self._max_bytes = max(1024, int(max_bytes_per_user))
        self._idle_ttl = max(1.0, float(idle_ttl_sec))
        self._lock = threading.Lock()
        self._sem = threading.Semaphore(MAX_CONCURRENT_WARMUPS)
        self._entries: dict[int, OrderedDict[str, WarmupEntry]] = {}
        self._inflight: set[tuple[int, str]] = set()
        self._segments: dict[int, OrderedDict[str, tuple[Path, int, float]]] = {}
        self._seg_cancel: dict[tuple[int, str], threading.Event] = {}
        # Dedicated isolated Studio pre-render executor (separate from download/ingest/proxy/thumb pools)
        self._prerender_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=STUDIO_PRERENDER_WORKERS,
            thread_name_prefix="vp-studio-pre",
        )
        self._prerender_sem = threading.BoundedSemaphore(STUDIO_PRERENDER_WORKERS)
        self._priority_renders = 0
        self._priority_clear = threading.Event()
        self._priority_clear.set()
        self._active_prerenders = 0
        self._active_by_user: dict[int, int] = {}
        self._waiting_users: set[int] = set()
        self._stop_event = threading.Event()
        self._sweeper: Optional[threading.Thread] = None

    @property
    def root_dir(self) -> Path:
        return self.settings.tmp_dir / "studio-warmup"

    def _user_dir(self, user_id: int) -> Path:
        return self.root_dir / f"u_{int(user_id)}"

    def set_master_key(self, master_key: Optional[bytes]) -> None:
        with self._lock:
            self._master_key = master_key
        if master_key is None:
            self.clear_all()

    def start(self) -> None:
        self._stop_event.clear()
        if self._sweeper is not None and self._sweeper.is_alive():
            return
        self._sweeper = threading.Thread(
            target=self._sweep_loop,
            name="studio-warmup-sweeper",
            daemon=True,
        )
        self._sweeper.start()

    def begin_priority_render(self) -> None:
        """Give final Studio 저장 render immediate priority over background segment pre-renders."""
        with self._lock:
            self._priority_renders += 1
            self._priority_clear.clear()

    def end_priority_render(self) -> None:
        with self._lock:
            self._priority_renders = max(0, self._priority_renders - 1)
            if self._priority_renders == 0:
                self._priority_clear.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._priority_clear.set()
        self.clear_all()
        try:
            self._prerender_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    def _sweep_loop(self) -> None:
        while not self._stop_event.wait(60.0):
            try:
                self.sweep_expired()
            except Exception:
                logger.debug("studio warmup sweep error", exc_info=True)

    def get(self, user_id: int, media_id: str) -> Optional[WarmupEntry]:
        now = time.monotonic()
        with self._lock:
            user_map = self._entries.get(user_id)
            if not user_map:
                return None
            entry = user_map.get(media_id)
            if entry is None:
                return None
            if now - entry.last_used > self._idle_ttl or not entry.path.exists():
                user_map.pop(media_id, None)
                self._unlink_safe(entry.path)
                return None
            entry.last_used = now
            user_map.move_to_end(media_id)
            return entry

    def schedule(self, user_id: int, rows: list[dict[str, Any]]) -> dict[str, list[str]]:
        """Schedule async warm-up for owned media rows, deduplicating hits & inflight."""
        self.sweep_expired()
        cached: list[str] = []
        scheduled: list[str] = []
        with self._lock:
            if self._master_key is None:
                return {"cached": cached, "scheduled": scheduled}
            user_map = self._entries.setdefault(user_id, OrderedDict())
            now = time.monotonic()
            for row in rows[: self._max_items]:
                mid = str(row["id"])
                existing = user_map.get(mid)
                if existing and existing.path.exists() and (now - existing.last_used <= self._idle_ttl):
                    existing.last_used = now
                    user_map.move_to_end(mid)
                    cached.append(mid)
                    continue
                key = (user_id, mid)
                if key in self._inflight:
                    scheduled.append(mid)
                    continue
                self._inflight.add(key)
                scheduled.append(mid)
                t = threading.Thread(
                    target=self._warm_one,
                    args=(user_id, dict(row)),
                    name=f"studio-warm-{mid[:8]}",
                    daemon=True,
                )
                t.start()
        return {"cached": cached, "scheduled": scheduled}

    def warm_sync(self, user_id: int, row: dict[str, Any]) -> Optional[WarmupEntry]:
        """Synchronous warm-up helper (useful for tests)."""
        mid = str(row["id"])
        key = (user_id, mid)
        with self._lock:
            if self._master_key is None:
                return None
            self._inflight.add(key)
        self._warm_one(user_id, dict(row))
        return self.get(user_id, mid)

    def _warm_one(self, user_id: int, row: dict[str, Any]) -> None:
        mid = str(row["id"])
        key = (user_id, mid)
        part_path: Optional[Path] = None
        acquired = False
        try:
            self._sem.acquire()
            acquired = True
            with self._lock:
                mk = self._master_key
            if mk is None or self._stop_event.is_set():
                return
            self.settings.tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.root_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            udir = self._user_dir(user_id)
            udir.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(self.root_dir, 0o700)
                os.chmod(udir, 0o700)
            except OSError:
                pass

            ext = _ext_for_meta(row)
            aid = str(row["video_asset_id"])
            src = asset_path(self.settings.vault_dir, aid)
            if not src.exists():
                return
            dst = udir / f"w_{mid}{ext}"
            part_path = udir / f".w_{mid}_{os.getpid()}_{threading.get_ident()}.part"

            _decrypt_to_file(src, part_path, mk, user_id, aid)
            mime = str(row.get("mime_type") or "")
            probe = probe_media(part_path, is_image_hint=mime.startswith("image/"))
            size_bytes = part_path.stat().st_size

            # Atomic rename into final slot
            os.replace(part_path, dst)
            part_path = None
            try:
                os.chmod(dst, 0o600)
            except OSError:
                pass
            probe = replace(probe, path=dst)

            entry = WarmupEntry(
                user_id=user_id,
                media_id=mid,
                path=dst,
                probe=probe,
                size_bytes=size_bytes,
                last_used=time.monotonic(),
            )
            with self._lock:
                if self._master_key is None or self._stop_event.is_set():
                    self._unlink_safe(dst)
                    return
                user_map = self._entries.setdefault(user_id, OrderedDict())
                old = user_map.pop(mid, None)
                if old and old.path != dst:
                    self._unlink_safe(old.path)
                user_map[mid] = entry
                self._evict_user_locked(user_id)
        except (VaultCryptoError, Exception):
            logger.debug("studio warmup failed for user=%s media=%s", user_id, mid, exc_info=True)
            if part_path is not None:
                self._unlink_safe(part_path)
        finally:
            if acquired:
                self._sem.release()
            with self._lock:
                self._inflight.discard(key)

    def _evict_user_locked(self, user_id: int) -> None:
        user_map = self._entries.get(user_id)
        if not user_map:
            return
        total = sum(e.size_bytes for e in user_map.values())
        while len(user_map) > self._max_items or (total > self._max_bytes and len(user_map) > 1):
            _, oldest = user_map.popitem(last=False)
            total -= oldest.size_bytes
            self._unlink_safe(oldest.path)


    def get_segment(self, user_id: int, seg_key: str) -> Optional[Path]:
        now = time.monotonic()
        with self._lock:
            smap = self._segments.get(user_id)
            if not smap or seg_key not in smap:
                return None
            p, sz, ts = smap[seg_key]
            if now - ts > self._idle_ttl or not p.exists():
                smap.pop(seg_key, None)
                self._unlink_safe(p)
                return None
            smap[seg_key] = (p, sz, now)
            smap.move_to_end(seg_key)
            return p

    def schedule_prerender(self, user_id: int, row: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
        """Supersede any previous pre-render for this user and render 1 clip segment in background."""
        mid = str(row["id"])
        seg_key = compute_segment_key(user_id, mid, spec)
        if self.get_segment(user_id, seg_key) is not None:
            return {"key": seg_key, "cached": True}
        slot = (user_id, mid)
        with self._lock:
            if self._master_key is None:
                return {"key": seg_key, "cached": False}
            prev = self._seg_cancel.get(slot)
            if prev is not None:
                prev.set()
            cancel_ev = threading.Event()
            self._seg_cancel[slot] = cancel_ev
        self._prerender_pool.submit(
            self._prerender_one,
            user_id,
            dict(row),
            dict(spec),
            seg_key,
            cancel_ev,
        )
        return {"key": seg_key, "cached": False}

    def prerender_sync(self, user_id: int, row: dict[str, Any], spec: dict[str, Any]) -> Optional[Path]:
        mid = str(row["id"])
        seg_key = compute_segment_key(user_id, mid, spec)
        cancel_ev = threading.Event()
        self._prerender_one(user_id, dict(row), dict(spec), seg_key, cancel_ev)
        return self.get_segment(user_id, seg_key)

    def _prerender_one(
        self,
        user_id: int,
        row: dict[str, Any],
        spec: dict[str, Any],
        seg_key: str,
        cancel_ev: threading.Event,
    ) -> None:
        mid = str(row["id"])
        part_out: Optional[Path] = None
        seg_work: Optional[Path] = None
        acquired = False
        try:
            if cancel_ev.is_set() or self._stop_event.is_set():
                return
            entry = self.get(user_id, mid) or self.warm_sync(user_id, row)
            if entry is None or cancel_ev.is_set() or self._stop_event.is_set():
                return
            # Yield to final Studio 저장 render & fair multi-user soft-cap (solo uses all 3 slots!)
            with self._lock:
                self._waiting_users.add(user_id)
            try:
                while True:
                    if cancel_ev.is_set() or self._stop_event.is_set():
                        return
                    if not self._priority_clear.wait(timeout=0.5):
                        continue
                    with self._lock:
                        other_waiting = len(self._waiting_users - {user_id}) > 0
                        my_active = self._active_by_user.get(user_id, 0)
                    if other_waiting and my_active >= 1:
                        time.sleep(0.1)
                        continue
                    if self._prerender_sem.acquire(timeout=0.5):
                        acquired = True
                        break
            finally:
                with self._lock:
                    self._waiting_users.discard(user_id)
            with self._lock:
                self._active_prerenders += 1
                self._active_by_user[user_id] = self._active_by_user.get(user_id, 0) + 1
                dyn_threads = compute_ffmpeg_threads(self._active_prerenders + self._priority_renders)
            if cancel_ev.is_set() or self._stop_event.is_set():
                return
            udir = self._user_dir(user_id)
            udir.mkdir(parents=True, exist_ok=True, mode=0o700)
            seg_work = udir / f".segw_{seg_key}_{threading.get_ident()}"
            seg_work.mkdir(parents=True, exist_ok=True, mode=0o700)
            part_out = udir / f".seg_{seg_key}_{threading.get_ident()}.part.mp4"
            dst = udir / f"seg_{seg_key}.mp4"

            clip_dict = {
                "path": str(entry.path),
                "cached_probe": entry.probe,
                "is_image": entry.probe.is_image,
                "in_sec": float(spec.get("in_sec") or 0.0),
                "out_sec": float(spec.get("out_sec") or entry.probe.duration or 1.0),
                "speed": float(spec.get("speed") or 1.0),
                "volume": float(spec.get("volume") if spec.get("volume") is not None else 1.0),
                "muted": bool(spec.get("muted")),
                "transition": "cut",
                "transition_duration": 0.0,
                "subtitle": spec.get("subtitle"),
                "cut_ranges": spec.get("cut_ranges") or [],
            }
            render_studio_project(
                clips=[clip_dict],
                audio_clips=[],
                aspect_ratio=str(spec.get("aspect_ratio") or "16:9"),
                fill_mode=str(spec.get("fill_mode") or "blur"),
                bgm_ducking=False,
                original_volume=1.0,
                bgm_volume=0.8,
                quality=str(spec.get("quality") or "standard"),
                work_dir=seg_work,
                out_path=part_out,
                threads=dyn_threads,
                should_cancel=lambda: cancel_ev.is_set() or self._stop_event.is_set(),
            )
            if cancel_ev.is_set() or self._stop_event.is_set():
                self._unlink_safe(part_out)
                return
            sz = part_out.stat().st_size
            os.replace(part_out, dst)
            part_out = None
            try:
                os.chmod(dst, 0o600)
            except OSError:
                pass
            with self._lock:
                if self._master_key is None or self._stop_event.is_set():
                    self._unlink_safe(dst)
                    return
                smap = self._segments.setdefault(user_id, OrderedDict())
                smap[seg_key] = (dst, sz, time.monotonic())
                smap.move_to_end(seg_key)
                while len(smap) > self._max_items:
                    _, (old_p, _, _) = smap.popitem(last=False)
                    self._unlink_safe(old_p)
        except Exception:
            logger.debug("studio segment prerender skipped/failed key=%s", seg_key, exc_info=True)
            if part_out is not None:
                self._unlink_safe(part_out)
        finally:
            if seg_work is not None:
                shutil.rmtree(seg_work, ignore_errors=True)
            if acquired:
                with self._lock:
                    self._active_prerenders = max(0, self._active_prerenders - 1)
                    rem = self._active_by_user.get(user_id, 0) - 1
                    if rem <= 0:
                        self._active_by_user.pop(user_id, None)
                    else:
                        self._active_by_user[user_id] = rem
                self._prerender_sem.release()

    def sweep_expired(self) -> int:
        now = time.monotonic()
        removed = 0
        with self._lock:
            for uid in list(self._entries.keys()):
                user_map = self._entries[uid]
                for mid in list(user_map.keys()):
                    e = user_map[mid]
                    if now - e.last_used > self._idle_ttl or not e.path.exists():
                        user_map.pop(mid, None)
                        self._unlink_safe(e.path)
                        removed += 1
                if not user_map:
                    self._entries.pop(uid, None)
                    shutil.rmtree(self._user_dir(uid), ignore_errors=True)
        return removed

    def clear_user(self, user_id: int) -> int:
        with self._lock:
            for k in [k for k in self._seg_cancel if k[0] == user_id]:
                ev = self._seg_cancel.pop(k, None)
                if ev is not None:
                    ev.set()
            smap = self._segments.pop(user_id, None)
            if smap:
                for p, _, _ in smap.values():
                    self._unlink_safe(p)
            user_map = self._entries.pop(user_id, None)
            count = len(user_map) if user_map else 0
            if user_map:
                for e in user_map.values():
                    self._unlink_safe(e.path)
        shutil.rmtree(self._user_dir(user_id), ignore_errors=True)
        return count

    def clear_all(self) -> None:
        with self._lock:
            for ev in self._seg_cancel.values():
                ev.set()
            self._seg_cancel.clear()
            for smap in self._segments.values():
                for p, _, _ in smap.values():
                    self._unlink_safe(p)
            self._segments.clear()
            for user_map in self._entries.values():
                for e in user_map.values():
                    self._unlink_safe(e.path)
            self._entries.clear()
        shutil.rmtree(self.root_dir, ignore_errors=True)

    @staticmethod
    def _unlink_safe(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
