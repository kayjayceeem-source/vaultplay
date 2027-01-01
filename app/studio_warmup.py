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

from .config import Settings, auto_worker_defaults
from .ram_staging import select_studio_root, studio_ram_cap_bytes, cleanup_own_ram_root, cleanup_stale_ram_roots
from .crypto import VaultCryptoError, decrypt_range, read_header
from .ingest import asset_path
from .studio_render import MediaProbe, probe_media, render_studio_project

logger = logging.getLogger("vaultplay.studio_warmup")

MAX_ITEMS_PER_USER = 8
MAX_BYTES_PER_USER = 2 * 1024 * 1024 * 1024  # 2 GiB
IDLE_TTL_SEC = 20 * 60  # 20 minutes
MAX_CONCURRENT_WARMUPS = auto_worker_defaults()["studio_warmup_workers"]
STUDIO_PRERENDER_WORKERS = 3
MIN_FREE_DISK_BYTES = 256 * 1024 * 1024  # refuse new plaintext writes below this free space
SHM_MIN_FREE_BYTES = 512 * 1024 * 1024  # only prefer /dev/shm when it has room for the cache
SHM_CACHE_CAP_BYTES = 32 * 1024 * 1024 * 1024  # Kaycee: up to 32 GiB RAM cache
SHM_CACHE_MIN_CAP_BYTES = 256 * 1024 * 1024
SHM_HEADROOM_BYTES = 1024 * 1024 * 1024  # keep >= 1 GiB free on a large /dev/shm
SHM_SMALL_HEADROOM_BYTES = 512 * 1024 * 1024  # small containers
SHM_SMALL_TOTAL_BYTES = 4 * 1024 * 1024 * 1024


def compute_ffmpeg_threads(active_jobs: int) -> int:
    """Dynamic FFmpeg thread scaling: solo job gets max threads, concurrent jobs share fairly."""
    cpus = os.cpu_count() or 4
    return max(2, min(8, cpus // max(1, int(active_jobs))))


def media_version_token(row: dict[str, Any]) -> str:
    """Stable version fingerprint for a media row so edits/replacements invalidate cached segments."""
    return f"{row.get('video_asset_id') or ''}:{row.get('edited_at') or ''}"


@dataclass
class WarmupEntry:
    user_id: int
    media_id: str
    path: Path
    probe: MediaProbe
    size_bytes: int
    last_used: float
    media_version: str = ""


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
        "res": str(spec.get("resolution") or "auto"),
        "rot": int(spec.get("rotate") or 0) % 360,
        "fh": bool(spec.get("flip_h")),
        "fv": bool(spec.get("flip_v")),
        "crop": spec.get("crop") if isinstance(spec.get("crop"), dict) else None,
        "mv": str(spec.get("media_version") or ""),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]




def _is_shm_root(root: Path) -> bool:
    try:
        resolved = root.resolve()
    except OSError:
        resolved = root
    return str(resolved).startswith("/dev/shm/") or str(root).startswith("/dev/shm/")


def compute_warmup_max_bytes(root: Path) -> int:
    """Combined warm-up + pre-render byte cap.

    STUDIO_WARMUP_MAX_BYTES overrides everything when it is a positive integer.
    RAM-backed /dev/shm: min(32 GiB, 50% of shm total), floored at 256 MiB when that stays within half of shm.
    Disk fallback: 2 GiB.
    """
    override = os.environ.get("STUDIO_WARMUP_MAX_BYTES", "").strip()
    if override:
        try:
            value = int(override)
        except ValueError:
            value = 0
        if value > 0:
            return value
    if _is_shm_root(root):
        return max(1024, studio_ram_cap_bytes())
    return MAX_BYTES_PER_USER


def select_warmup_root(settings: Settings) -> Path:
    """Pick the Studio warm-up root via the shared RAM staging helper."""
    return select_studio_root(settings)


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
        self._root_dir = select_warmup_root(settings)
        if os.environ.get("STUDIO_WARMUP_MAX_BYTES", "").strip() or max_bytes_per_user == MAX_BYTES_PER_USER:
            self._max_bytes = max(1024, compute_warmup_max_bytes(self._root_dir))
        else:
            self._max_bytes = max(1024, int(max_bytes_per_user))
        self._idle_ttl = max(1.0, float(idle_ttl_sec))
        self._lock = threading.Lock()
        self._sem = threading.Semaphore(MAX_CONCURRENT_WARMUPS)
        self._entries: dict[int, OrderedDict[str, WarmupEntry]] = {}
        self._inflight: set[tuple[int, str]] = set()
        self._segments: dict[int, OrderedDict[str, tuple[Path, int, float]]] = {}
        self._seg_media: dict[tuple[int, str], str] = {}
        self._seg_version: dict[tuple[int, str], str] = {}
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
        # Per-user generation: bumped by clear_user/clear_all so in-flight decrypt/render
        # cannot re-register plaintext after logout or DELETE /api/studio/warmup.
        self._user_gen: dict[int, int] = {}
        self._warmup_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT_WARMUPS,
            thread_name_prefix="vp-studio-warm",
        )

    @property
    def root_dir(self) -> Path:
        return self._root_dir

    def _user_dir(self, user_id: int) -> Path:
        return self.root_dir / f"u_{int(user_id)}"

    def set_master_key(self, master_key: Optional[bytes]) -> None:
        with self._lock:
            self._master_key = master_key
        if master_key is None:
            self.clear_all()

    def start(self) -> None:
        cleanup_stale_ram_roots()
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
        try:
            self._warmup_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        if str(self.root_dir).startswith("/dev/shm/keepplay-ram-"):
            cleanup_own_ram_root()

    def _sweep_loop(self) -> None:
        while not self._stop_event.wait(60.0):
            try:
                self.sweep_expired()
            except Exception:
                logger.debug("studio warmup sweep error", exc_info=True)

    def get(self, user_id: int, media_id: str, expected_version: str = "") -> Optional[WarmupEntry]:
        now = time.monotonic()
        with self._lock:
            user_map = self._entries.get(user_id)
            if not user_map:
                return None
            entry = user_map.get(media_id)
            if entry is None:
                return None
            if (
                now - entry.last_used > self._idle_ttl
                or not entry.path.exists()
                or (expected_version and entry.media_version and entry.media_version != expected_version)
            ):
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
                row_ver = media_version_token(row)
                if (
                    existing
                    and existing.path.exists()
                    and (now - existing.last_used <= self._idle_ttl)
                    and (not existing.media_version or not row_ver or existing.media_version == row_ver)
                ):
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
                gen = self._user_gen.get(user_id, 0)
                try:
                    self._warmup_pool.submit(self._warm_one, user_id, dict(row), gen)
                except RuntimeError:
                    self._inflight.discard(key)
                    if mid in scheduled:
                        scheduled.remove(mid)
        return {"cached": cached, "scheduled": scheduled}

    def warm_sync(self, user_id: int, row: dict[str, Any]) -> Optional[WarmupEntry]:
        """Synchronous warm-up helper (useful for tests)."""
        mid = str(row["id"])
        key = (user_id, mid)
        with self._lock:
            if self._master_key is None:
                return None
            self._inflight.add(key)
        with self._lock:
            gen = self._user_gen.get(user_id, 0)
        self._warm_one(user_id, dict(row), gen)
        return self.get(user_id, mid)

    def _gen_matches(self, user_id: int, gen: int) -> bool:
        return self._user_gen.get(user_id, 0) == gen

    def _ensure_private_root(self) -> None:
        """Create the cache root as a private 0700 directory; refuse symlinks."""
        root = self.root_dir
        if root.is_symlink():
            raise OSError("studio warmup root must not be a symlink")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if root.is_symlink() or not root.is_dir():
            raise OSError("studio warmup root is not a private directory")
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass

    def _has_free_disk(self, need_bytes: int = 0) -> bool:
        probe_dir = self.root_dir if self.root_dir.exists() else self.root_dir.parent
        try:
            free = shutil.disk_usage(probe_dir).free
        except OSError:
            return False
        headroom = MIN_FREE_DISK_BYTES
        if _is_shm_root(self.root_dir):
            try:
                total = shutil.disk_usage("/dev/shm").total
            except OSError:
                total = 0
            headroom = SHM_SMALL_HEADROOM_BYTES if total < SHM_SMALL_TOTAL_BYTES else SHM_HEADROOM_BYTES
        return free >= headroom + max(0, int(need_bytes))

    def _warm_one(self, user_id: int, row: dict[str, Any], gen: int = 0) -> None:
        mid = str(row["id"])
        key = (user_id, mid)
        part_path: Optional[Path] = None
        acquired = False
        try:
            self._sem.acquire()
            acquired = True
            with self._lock:
                mk = self._master_key
                stale = not self._gen_matches(user_id, gen)
            if mk is None or self._stop_event.is_set() or stale:
                return
            udir = __warm_one_step(self, user_id)

            ext = _ext_for_meta(row)
            aid = str(row["video_asset_id"])
            src = asset_path(self.settings.vault_dir, aid)
            if not src.exists():
                return
            if not self._has_free_disk(src.stat().st_size):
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
            with self._lock:
                stale_after = not self._gen_matches(user_id, gen)
            if stale_after or self._stop_event.is_set():
                self._unlink_safe(dst)
                return

            entry = WarmupEntry(
                user_id=user_id,
                media_id=mid,
                path=dst,
                probe=probe,
                size_bytes=size_bytes,
                last_used=time.monotonic(),
                media_version=media_version_token(row),
            )
            with self._lock:
                if (
                    self._master_key is None
                    or self._stop_event.is_set()
                    or not self._gen_matches(user_id, gen)
                ):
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

    def _combined_bytes_locked(self, user_id: int) -> int:
        total = 0
        user_map = self._entries.get(user_id)
        if user_map:
            total += sum(e.size_bytes for e in user_map.values())
        smap = self._segments.get(user_id)
        if smap:
            total += sum(sz for _, sz, _ in smap.values())
        return total

    def _combined_all_users_bytes_locked(self) -> int:
        total = 0
        for user_map in self._entries.values():
            total += sum(e.size_bytes for e in user_map.values())
        for smap in self._segments.values():
            total += sum(sz for _, sz, _ in smap.values())
        return total

    def total_cached_bytes(self) -> int:
        """Total bytes currently held across all users (warmed sources + segments)."""
        with self._lock:
            return self._combined_all_users_bytes_locked()

    def _evict_user_locked(self, user_id: int) -> None:
        """Enforce per-user item caps AND global cross-user byte budget via LRU eviction."""
        user_map = self._entries.get(user_id)
        smap = self._segments.get(user_id)
        if user_map:
            while len(user_map) > self._max_items:
                _, oldest = user_map.popitem(last=False)
                self._unlink_safe(oldest.path)
        if smap:
            while len(smap) > self._max_items:
                old_sk, (old_p, _, _) = smap.popitem(last=False)
                self._seg_media.pop((user_id, old_sk), None)
                self._seg_version.pop((user_id, old_sk), None)
                self._unlink_safe(old_p)
        # Global cross-user byte cap (e.g. 32 GiB Studio RAM budget shared across all users)
        while self._combined_all_users_bytes_locked() > self._max_bytes:
            candidates: list[tuple[float, str, int, str]] = []
            for uid, umap in self._entries.items():
                for mid, e in umap.items():
                    candidates.append((e.last_used, "entry", uid, mid))
            for uid, sm in self._segments.items():
                for sk, (_p, _sz, ts) in sm.items():
                    candidates.append((ts, "seg", uid, sk))
            if not candidates:
                break
            candidates.sort(key=lambda item: item[0])
            _, kind, ev_uid, ev_key = candidates[0]
            if kind == "entry":
                umap = self._entries.get(ev_uid)
                oldest = umap.pop(ev_key, None) if umap is not None else None
                if oldest is not None:
                    self._unlink_safe(oldest.path)
            else:
                sm = self._segments.get(ev_uid)
                old = sm.pop(ev_key, None) if sm is not None else None
                self._seg_media.pop((ev_uid, ev_key), None)
                self._seg_version.pop((ev_uid, ev_key), None)
                if old is not None:
                    self._unlink_safe(old[0])

    def invalidate_media(self, media_id: str, user_id: Optional[int] = None) -> int:
        """Invalidate warmed source & pre-rendered segments when a media item changes or is deleted."""
        mid = str(media_id)
        removed = 0
        with self._lock:
            target_uids = [user_id] if user_id is not None else list(
                set(self._entries.keys()) | set(self._segments.keys()) | {u for u, _ in self._seg_cancel.keys()}
            )
            for uid in target_uids:
                ev = self._seg_cancel.pop((uid, mid), None)
                if ev is not None:
                    ev.set()
                umap = self._entries.get(uid)
                if umap and mid in umap:
                    old_e = umap.pop(mid)
                    self._unlink_safe(old_e.path)
                    removed += 1
                smap = self._segments.get(uid)
                if smap:
                    stale_keys = [sk for sk in list(smap.keys()) if self._seg_media.get((uid, sk)) == mid]
                    for sk in stale_keys:
                        old_seg = smap.pop(sk, None)
                        self._seg_media.pop((uid, sk), None)
                        self._seg_version.pop((uid, sk), None)
                        if old_seg is not None:
                            self._unlink_safe(old_seg[0])
                            removed += 1
        return removed


    def get_segment(self, user_id: int, seg_key: str, expected_version: str = "") -> Optional[Path]:
        now = time.monotonic()
        with self._lock:
            smap = self._segments.get(user_id)
            if not smap or seg_key not in smap:
                return None
            p, sz, ts = smap[seg_key]
            seg_ver = self._seg_version.get((user_id, seg_key), "")
            if (
                now - ts > self._idle_ttl
                or not p.exists()
                or (expected_version and seg_ver and seg_ver != expected_version)
            ):
                smap.pop(seg_key, None)
                self._seg_media.pop((user_id, seg_key), None)
                self._seg_version.pop((user_id, seg_key), None)
                self._unlink_safe(p)
                return None
            smap[seg_key] = (p, sz, now)
            smap.move_to_end(seg_key)
            return p

    def schedule_prerender(self, user_id: int, row: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
        """Supersede any previous pre-render for this user and render 1 clip segment in background."""
        mid = str(row["id"])
        seg_key = compute_segment_key(user_id, mid, spec)
        if self.get_segment(user_id, seg_key, expected_version=media_version_token(row)) is not None:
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
        with self._lock:
            gen = self._user_gen.get(user_id, 0)
        self._prerender_pool.submit(
            self._prerender_one,
            user_id,
            dict(row),
            dict(spec),
            seg_key,
            cancel_ev,
            gen,
        )
        return {"key": seg_key, "cached": False}

    def prerender_sync(self, user_id: int, row: dict[str, Any], spec: dict[str, Any]) -> Optional[Path]:
        mid = str(row["id"])
        seg_key = compute_segment_key(user_id, mid, spec)
        cancel_ev = threading.Event()
        with self._lock:
            gen = self._user_gen.get(user_id, 0)
        self._prerender_one(user_id, dict(row), dict(spec), seg_key, cancel_ev, gen)
        return self.get_segment(user_id, seg_key)

    def _prerender_one(
        self,
        user_id: int,
        row: dict[str, Any],
        spec: dict[str, Any],
        seg_key: str,
        cancel_ev: threading.Event,
        gen: int = 0,
    ) -> None:
        mid = str(row["id"])
        part_out: Optional[Path] = None
        seg_work: Optional[Path] = None
        acquired = False
        try:
            if cancel_ev.is_set() or self._stop_event.is_set():
                return
            with self._lock:
                if not self._gen_matches(user_id, gen):
                    return
            entry = self.get(user_id, mid, expected_version=media_version_token(row)) or self.warm_sync(user_id, row)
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
            if not self._has_free_disk(entry.size_bytes):
                return
            self._ensure_private_root()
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
                "rotate": int(spec.get("rotate") or 0),
                "flip_h": bool(spec.get("flip_h")),
                "flip_v": bool(spec.get("flip_v")),
                "crop": spec.get("crop"),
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
                resolution=str(spec.get("resolution") or "original"),
                work_dir=seg_work,
                out_path=part_out,
                threads=dyn_threads,
                should_cancel=lambda: cancel_ev.is_set() or self._stop_event.is_set(),
            )
            with self._lock:
                stale_after = not self._gen_matches(user_id, gen)
            if cancel_ev.is_set() or self._stop_event.is_set() or stale_after:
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
                if (
                    self._master_key is None
                    or self._stop_event.is_set()
                    or not self._gen_matches(user_id, gen)
                ):
                    self._unlink_safe(dst)
                    return
                smap = self._segments.setdefault(user_id, OrderedDict())
                smap[seg_key] = (dst, sz, time.monotonic())
                self._seg_media[(user_id, seg_key)] = mid
                self._seg_version[(user_id, seg_key)] = media_version_token(row)
                smap.move_to_end(seg_key)
                self._evict_user_locked(user_id)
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
            for uid in list(self._segments.keys()):
                smap = self._segments[uid]
                for sk in list(smap.keys()):
                    seg_path, _sz, ts = smap[sk]
                    if now - ts > self._idle_ttl or not seg_path.exists():
                        smap.pop(sk, None)
                        self._seg_media.pop((uid, sk), None)
                        self._seg_version.pop((uid, sk), None)
                        self._unlink_safe(seg_path)
                        removed += 1
                if not smap:
                    self._segments.pop(uid, None)
            live_users = set(self._entries) | set(self._segments)
            if self.root_dir.exists():
                for child in list(self.root_dir.iterdir()):
                    if not child.is_dir() or not child.name.startswith("u_"):
                        continue
                    try:
                        uid = int(child.name[2:])
                    except ValueError:
                        continue
                    if uid not in live_users:
                        shutil.rmtree(child, ignore_errors=True)
        return removed

    def clear_user(self, user_id: int) -> int:
        with self._lock:
            self._user_gen[user_id] = self._user_gen.get(user_id, 0) + 1
            for k in [k for k in self._seg_cancel if k[0] == user_id]:
                ev = self._seg_cancel.pop(k, None)
                if ev is not None:
                    ev.set()
            for k in [k for k in self._seg_media if k[0] == user_id]:
                self._seg_media.pop(k, None)
            for k in [k for k in self._seg_version if k[0] == user_id]:
                self._seg_version.pop(k, None)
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
            known = set(self._user_gen) | set(self._entries) | set(self._segments)
            known.update(uid for uid, _mid in self._inflight)
            known.update(uid for uid, _mid in self._seg_cancel)
            for uid in known:
                self._user_gen[uid] = self._user_gen.get(uid, 0) + 1
            for ev in self._seg_cancel.values():
                ev.set()
            self._seg_cancel.clear()
            for smap in self._segments.values():
                for p, _, _ in smap.values():
                    self._unlink_safe(p)
            self._segments.clear()
            self._seg_media.clear()
            self._seg_version.clear()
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


def __warm_one_step(self, user_id):
    self.settings.tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    self._ensure_private_root()
    udir = self._user_dir(user_id)
    udir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(self.root_dir, 0o700)
        os.chmod(udir, 0o700)
    except OSError:
        pass
    return udir

