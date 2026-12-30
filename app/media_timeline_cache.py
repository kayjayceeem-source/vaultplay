"""KeepPlay v1.4.0 — Owner-scoped encrypted disk cache for Filmstrips, Audio Waveforms, and Keyframes.

Security invariants (해커-도로 P0):
- Strict UUID/hex validation on media_id (blocks all path traversal).
- Cache directory layout: <cache_root>/<owner_id>/<media_id_hex>/ (0700 dirs, 0600 files).
- Every path resolved & verified with Path.resolve().is_relative_to(cache_root.resolve()).
- Filmstrips are ALWAYS stored LFMEv2-encrypted (0600) bound to media_id — never plaintext on disk.
- Atomic write via temp file -> chmod 0600 -> os.replace.
- Invalidated synchronously on permanent delete, empty trash, and overwrite edits.

v1.4.0 performance & workflow improvements:
- Singleflight RAM staging via SharedMediaStager (concurrent filmstrip + waveform + keyframes
  decrypt the source ONCE instead of 3x).
- Proxy-first filmstrip generation (decodes small 720p proxy when available instead of 4K original).
- Adaptive filmstrip frame count (12 frames for short clips up to 36 frames for long videos).
- Supports pre-staged plaintext path (staged_src) for single-pass proactive preprocessing.
"""

from __future__ import annotations
from .ffmpeg_bin import ffmpeg_bin, ffprobe_bin

import array
import contextlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterator

from .crypto import VaultCryptoError, decrypt_all, encrypt_file
from .staging import choose_staging_base, get_media_stager, prepare_staging_workdir, release_staging_workdir

logger = logging.getLogger("vaultplay.timeline_cache")

MEDIA_ID_RE = re.compile(
    r"^(?:[0-9a-fA-F]{16,64}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)

FILMSTRIP_FRAMES = 12
FILMSTRIP_TILE_W = 160
FILMSTRIP_TILE_H = 90
WAVEFORM_BUCKETS = 200
MAX_KEYFRAMES = 5000

_LOCKS_GUARD = threading.Lock()

# Global cap on concurrent filmstrip builds (decrypt + FFmpeg) so many simultaneous
# timeline loads cannot spawn an unbounded number of FFmpeg processes.
FILMSTRIP_BUILD_CONCURRENCY = 2
_FILMSTRIP_BUILD_SLOTS = threading.BoundedSemaphore(FILMSTRIP_BUILD_CONCURRENCY)

# Filmstrips are stored LFMEv2-encrypted (same helper as face crops / hover previews).
FILMSTRIP_ENC_NAME = "filmstrip.jpg.enc"
LEGACY_FILMSTRIP_PLAIN_NAME = "filmstrip.jpg"
_ITEM_LOCKS: dict[tuple[int, str, str], threading.Lock] = {}
_LOCK_KINDS = ("filmstrip", "keyframes", "waveform")


def adaptive_filmstrip_frames(duration_sec: float) -> int:
    """Return adaptive tile count: denser strips for longer videos so scrubbing stays sharp."""
    dur = float(duration_sec or 0.0)
    if dur < 1.5:
        return max(1, min(6, int(round(max(1.0, dur * 2)))))
    if dur <= 30.0:
        return 12
    if dur <= 120.0:
        return 20
    if dur <= 600.0:
        return 28
    return 36


def _item_lock(owner_id: int, media_id: str, kind: str = "filmstrip") -> threading.Lock:
    key = (int(owner_id), str(media_id), str(kind))
    with _LOCKS_GUARD:
        lk = _ITEM_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _ITEM_LOCKS[key] = lk
        return lk


@contextlib.contextmanager
def _all_item_locks(owner_id: int, media_id: str) -> Iterator[None]:
    """Acquire per-kind locks in fixed canonical order for atomic invalidation."""
    locks = [_item_lock(owner_id, media_id, k) for k in _LOCK_KINDS]
    acquired: list[threading.Lock] = []
    try:
        for lk in locks:
            lk.acquire()
            acquired.append(lk)
        yield
    finally:
        for lk in reversed(acquired):
            lk.release()


def validate_media_id_strict(media_id: str) -> str:
    """Validate media_id against strict UUID/hex pattern; raises ValueError on traversal/invalid input."""
    s = str(media_id or "").strip()
    if not s or not MEDIA_ID_RE.match(s):
        raise ValueError("유효하지 않은 미디어 ID입니다.")
    return s.lower()


def timeline_cache_root(vault_dir: Path) -> Path:
    """Return the persistent timeline cache directory alongside the vault."""
    root = (vault_dir.parent / ".timeline_cache").resolve()
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def _media_cache_dir(cache_root: Path, owner_id: int, media_id: str) -> Path:
    clean_id = validate_media_id_strict(media_id)
    oid = int(owner_id)
    if oid < 0:
        raise ValueError("유효하지 않은 사용자 ID입니다.")
    root_res = cache_root.resolve()
    owner_dir = (root_res / str(oid)).resolve()
    if not owner_dir.is_relative_to(root_res):
        raise ValueError("잘못된 캐시 경로입니다.")
    target = (owner_dir / clean_id).resolve()
    if not target.is_relative_to(owner_dir):
        raise ValueError("잘못된 캐시 경로입니다.")
    return target


def has_complete_timeline_cache(vault_dir: Path, owner_id: int, media_id: str) -> bool:
    """Fast O(1) check whether filmstrip, waveform, and keyframes are already cached."""
    try:
        root = (Path(vault_dir).parent / ".timeline_cache").resolve()
        mdir = _media_cache_dir(root, owner_id, media_id)
    except (ValueError, OSError):
        return False
    return (
        (mdir / FILMSTRIP_ENC_NAME).is_file()
        and (mdir / "filmstrip.json").is_file()
        and (mdir / "waveform.json").is_file()
        and (mdir / "keyframes.json").is_file()
    )



def _staged_source_still_current(
    vault_dir: Path,
    owner_id: int,
    media_id: str,
    asset_id: str,
    db_path: Path | None = None,
) -> bool:
    """True when the media row still points at asset_id and is not trashed.

    If the database file cannot be found, keep the previous behavior and allow the write.
    """
    path = Path(db_path) if db_path is not None else Path(vault_dir).parent / "vaultplay.db"
    if not path.is_file():
        return True
    try:
        from .db import db_conn
        with db_conn(path) as con:
            row = con.execute(
                "SELECT video_asset_id, deleted_at FROM media_items WHERE id = ? AND owner_id = ?",
                (media_id, int(owner_id)),
            ).fetchone()
    except Exception:
        return False
    if row is None:
        return False
    if row["deleted_at"] is not None:
        return False
    return str(row["video_asset_id"] or "") == str(asset_id or "")


def _atomic_write_bytes(target: Path, data: bytes, cache_root: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent.parent, 0o700)
        os.chmod(target.parent, 0o700)
    except OSError:
        pass
    root_res = cache_root.resolve()
    if not target.resolve().is_relative_to(root_res):
        raise ValueError("잘못된 캐시 파일 경로입니다.")
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def invalidate_media_timeline_cache(vault_dir: Path, owner_id: int, media_id: str) -> None:
    """Remove all cached filmstrip, waveform, and keyframe artifacts for one media item."""
    try:
        clean_id = validate_media_id_strict(media_id)
        root = timeline_cache_root(vault_dir)
        mdir = _media_cache_dir(root, owner_id, clean_id)
    except ValueError:
        return
    with _all_item_locks(owner_id, clean_id):
        if mdir.exists():
            shutil.rmtree(mdir, ignore_errors=True)


def invalidate_owner_timeline_cache(vault_dir: Path, owner_id: int) -> None:
    """Remove all cached timeline artifacts for an entire user."""
    try:
        root = timeline_cache_root(vault_dir)
        odir = (root / str(int(owner_id))).resolve()
        if odir.is_relative_to(root) and odir.exists():
            shutil.rmtree(odir, ignore_errors=True)
    except Exception:
        pass


def _probe_duration_sec(src_path: Path) -> float:
    try:
        proc = subprocess.run(
            [
                ffprobe_bin(),
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(src_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        val = float((proc.stdout or "").strip() or "0")
        return val if math.isfinite(val) and val > 0 else 0.0
    except Exception:
        return 0.0


def remove_legacy_plaintext_filmstrip_for_media(vault_dir: Path, owner_id: int, media_id: str) -> None:
    """Delete a pre-fix plaintext filmstrip.jpg for one media item (e.g. when it moves to trash)."""
    try:
        root = (Path(vault_dir).parent / ".timeline_cache").resolve()
        mdir = _media_cache_dir(root, owner_id, media_id)
    except (ValueError, OSError):
        return
    if mdir.is_dir():
        _remove_legacy_plaintext_filmstrip(mdir)


def purge_legacy_plaintext_filmstrips(vault_dir: Path) -> int:
    """Startup sweep: delete every legacy plaintext filmstrip.jpg under the timeline cache."""
    root = (Path(vault_dir).parent / ".timeline_cache")
    if not root.is_dir() or root.is_symlink():
        return 0
    removed = 0
    try:
        owner_dirs = list(root.iterdir())
    except OSError:
        return 0
    for odir in owner_dirs:
        if odir.is_symlink() or not odir.is_dir():
            continue
        try:
            media_dirs = list(odir.iterdir())
        except OSError:
            continue
        for mdir in media_dirs:
            if mdir.is_symlink() or not mdir.is_dir():
                continue
            legacy = mdir / LEGACY_FILMSTRIP_PLAIN_NAME
            try:
                if legacy.is_file() or legacy.is_symlink():
                    legacy.unlink()
                    removed += 1
            except OSError:
                pass
    return removed


def _filmstrip_asset_id(clean_id: str) -> str:
    """Distinct LFMEv2 context so a filmstrip blob cannot be swapped with another asset."""
    return f"filmstrip_{clean_id}"


def _remove_legacy_plaintext_filmstrip(mdir: Path) -> None:
    """Delete any pre-fix plaintext filmstrip.jpg left by earlier builds."""
    try:
        (mdir / LEGACY_FILMSTRIP_PLAIN_NAME).unlink(missing_ok=True)
    except OSError:
        pass


def _write_encrypted_filmstrip(
    enc_target: Path,
    jpeg_bytes: bytes,
    work: Path,
    master_key: bytes,
    owner_id: int,
    clean_id: str,
) -> None:
    """Encrypt filmstrip JPEG bytes with LFMEv2 and store them atomically (0600)."""
    enc_target.parent.mkdir(parents=True, exist_ok=True)
    for d in (enc_target.parent.parent, enc_target.parent):
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    plain_tmp = work / "strip.stage.jpg"
    fd = os.open(plain_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(jpeg_bytes)
        encrypt_file(plain_tmp, enc_target, master_key, int(owner_id), _filmstrip_asset_id(clean_id))
    finally:
        plain_tmp.unlink(missing_ok=True)
    try:
        os.chmod(enc_target, 0o600)
    except OSError:
        pass


@contextlib.contextmanager
def _resolve_staged_source(
    *,
    staged_src: Path | None,
    enc_path: Path,
    asset_id: str,
    master_key: bytes,
    owner_id: int,
    tmp_base: Path | None,
    suffix: str = ".mp4",
) -> Iterator[Path]:
    if staged_src is not None and staged_src.is_file():
        yield staged_src
        return
    with get_media_stager().stage_asset(
        enc_path=enc_path,
        master_key=master_key,
        owner_id=owner_id,
        asset_id=asset_id,
        tmp_fallback=tmp_base,
        suffix=suffix,
    ) as path:
        yield path


def get_or_build_filmstrip(
    *,
    vault_dir: Path,
    owner_id: int,
    media_id: str,
    enc_path: Path,
    asset_id: str,
    master_key: bytes,
    duration_sec: float | None = None,
    tmp_base: Path | None = None,
    proxy_enc_path: Path | None = None,
    proxy_asset_id: str | None = None,
    staged_src: Path | None = None,
    db_path: Path | None = None,
) -> tuple[bytes, int, int, int]:
    """Return (jpeg_bytes, frame_count, tile_w, tile_h) for a video's continuous filmstrip."""
    clean_id = validate_media_id_strict(media_id)
    root = timeline_cache_root(vault_dir)
    mdir = _media_cache_dir(root, owner_id, clean_id)
    enc_path_fs = mdir / FILMSTRIP_ENC_NAME
    meta_path = mdir / "filmstrip.json"

    with _item_lock(owner_id, clean_id, "filmstrip"):
        _remove_legacy_plaintext_filmstrip(mdir)
        if enc_path_fs.is_file() and meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                data = decrypt_all(enc_path_fs, master_key, int(owner_id), _filmstrip_asset_id(clean_id))
                if data:
                    return (
                        data,
                        int(meta.get("frames", FILMSTRIP_FRAMES)),
                        int(meta.get("tile_w", FILMSTRIP_TILE_W)),
                        int(meta.get("tile_h", FILMSTRIP_TILE_H)),
                    )
            except (VaultCryptoError, OSError, ValueError):
                enc_path_fs.unlink(missing_ok=True)

        # Prefer lightweight 720p proxy over multi-GB 4K original when not already staged.
        use_enc = enc_path
        use_aid = asset_id
        if staged_src is None and proxy_enc_path is not None and proxy_asset_id and proxy_enc_path.is_file():
            use_enc = proxy_enc_path
            use_aid = proxy_asset_id

        with _adaptive_filmstrip_slots():
            return _build_filmstrip_locked(
                root=root,
                mdir=mdir,
                enc_path_fs=enc_path_fs,
                meta_path=meta_path,
                clean_id=clean_id,
                owner_id=owner_id,
                enc_path=use_enc,
                asset_id=use_aid,
                master_key=master_key,
                duration_sec=duration_sec,
                tmp_base=tmp_base,
                staged_src=staged_src,
                vault_dir=vault_dir,
                db_path=db_path,
                source_video_asset_id=asset_id,
            )


def _build_filmstrip_locked(
    *,
    root: Path,
    mdir: Path,
    enc_path_fs: Path,
    meta_path: Path,
    clean_id: str,
    owner_id: int,
    enc_path: Path,
    asset_id: str,
    master_key: bytes,
    duration_sec: float | None,
    tmp_base: Path | None,
    staged_src: Path | None = None,
    vault_dir: Path | None = None,
    db_path: Path | None = None,
    source_video_asset_id: str | None = None,
) -> tuple[bytes, int, int, int]:
    """Build, encrypt, and cache one filmstrip. Caller holds the item lock and a build slot."""
    work, _fs_token = prepare_staging_workdir(tmp_base, 4 * 1024 * 1024, "kp_fs_")
    try:
        try:
            os.chmod(work, 0o700)
        except OSError:
            pass
        with _resolve_staged_source(
            staged_src=staged_src,
            enc_path=enc_path,
            asset_id=asset_id,
            master_key=master_key,
            owner_id=owner_id,
            tmp_base=tmp_base,
            suffix=".mp4",
        ) as src:
            dur = float(duration_sec or 0.0)
            if dur <= 0.05:
                dur = _probe_duration_sec(src)
            frames = adaptive_filmstrip_frames(dur)
            out_jpg = work / "strip.jpg"

            # Shotcut / Kdenlive / DaVinci Resolve fast-seek filmstrip:
            # parallel keyframe input-seeks (-ss before -i) avoid decoding every frame
            # (accel-agi 180s 1080p: 6.26s 1-pass -> 0.88s par6 seek + tile, 7.1x faster).
            par_ok = False
            if dur > 0.5 and frames >= 2:
                tiles_dir = work / "tiles"
                tiles_dir.mkdir(exist_ok=True)
                scale_crop = (
                    f"scale={FILMSTRIP_TILE_W}:{FILMSTRIP_TILE_H}:force_original_aspect_ratio=increase,"
                    f"crop={FILMSTRIP_TILE_W}:{FILMSTRIP_TILE_H}"
                )
                ts_list = [max(0.0, min(dur - 0.05, dur * (i + 0.5) / frames)) for i in range(frames)]

                def _seek_tile(item: tuple[int, float]) -> bool:
                    idx, ts = item
                    t_out = tiles_dir / f"{idx:03d}.jpg"
                    p = subprocess.run(
                        [
                            ffmpeg_bin(), "-hide_banner", "-v", "error", "-y",
                            "-threads", "1",
                            "-ss", f"{ts:.3f}",
                            "-i", str(src),
                            "-frames:v", "1",
                            "-vf", scale_crop,
                            "-q:v", "5",
                            str(t_out),
                        ],
                        capture_output=True,
                        timeout=15,
                        check=False,
                    )
                    return p.returncode == 0 and t_out.is_file() and t_out.stat().st_size > 0

                workers = min(6, frames)
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    tile_ok = list(pool.map(_seek_tile, enumerate(ts_list)))
                if all(tile_ok):
                    st = subprocess.run(
                        [
                            ffmpeg_bin(), "-hide_banner", "-v", "error", "-y",
                            "-i", str(tiles_dir / "%03d.jpg"),
                            "-vf", f"tile={frames}x1",
                            "-frames:v", "1",
                            "-q:v", "5",
                            str(out_jpg),
                        ],
                        capture_output=True,
                        timeout=15,
                        check=False,
                    )
                    par_ok = st.returncode == 0 and out_jpg.is_file() and out_jpg.stat().st_size > 0

            if par_ok:
                proc = subprocess.CompletedProcess([], 0, "", "")
            else:
                fps_rate = max(0.02, frames / max(0.5, dur)) if dur > 0 else 1.0
                vf = (
                    f"fps={fps_rate:.5f},"
                    f"scale={FILMSTRIP_TILE_W}:{FILMSTRIP_TILE_H}:force_original_aspect_ratio=increase,"
                    f"crop={FILMSTRIP_TILE_W}:{FILMSTRIP_TILE_H},"
                    f"tile={frames}x1"
                )
                cmd = [
                    ffmpeg_bin(), "-hide_banner", "-v", "error", "-y",
                    "-i", str(src),
                    "-frames:v", "1",
                    "-vf", vf,
                    "-q:v", "5",
                    str(out_jpg),
                ]
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45, check=False)
            if proc.returncode != 0 or not out_jpg.is_file() or out_jpg.stat().st_size == 0:
                cmd_fb = [
                    ffmpeg_bin(), "-hide_banner", "-v", "error", "-y",
                    "-i", str(src),
                    "-frames:v", "1",
                    "-vf", f"scale={FILMSTRIP_TILE_W}:{FILMSTRIP_TILE_H}:force_original_aspect_ratio=increase,crop={FILMSTRIP_TILE_W}:{FILMSTRIP_TILE_H}",
                    "-q:v", "5",
                    str(out_jpg),
                ]
                proc2 = subprocess.run(cmd_fb, capture_output=True, text=True, timeout=20, check=False)
                if proc2.returncode != 0 or not out_jpg.is_file() or out_jpg.stat().st_size == 0:
                    raise RuntimeError("필름스트립 생성에 실패했습니다.")
                frames = 1

            data = out_jpg.read_bytes()
            meta = {"frames": frames, "tile_w": FILMSTRIP_TILE_W, "tile_h": FILMSTRIP_TILE_H}
            expected_asset = source_video_asset_id or asset_id
            if vault_dir is None or _staged_source_still_current(vault_dir, owner_id, clean_id, expected_asset, db_path):
                _write_encrypted_filmstrip(enc_path_fs, data, work, master_key, owner_id, clean_id)
                _atomic_write_bytes(meta_path, json.dumps(meta).encode("utf-8"), root)
            _remove_legacy_plaintext_filmstrip(mdir)
            return data, frames, FILMSTRIP_TILE_W, FILMSTRIP_TILE_H
    finally:
        shutil.rmtree(work, ignore_errors=True)
        release_staging_workdir(_fs_token)


def get_or_build_waveform(
    *,
    vault_dir: Path,
    owner_id: int,
    media_id: str,
    enc_path: Path,
    asset_id: str,
    master_key: bytes,
    duration_sec: float | None = None,
    buckets: int = WAVEFORM_BUCKETS,
    tmp_base: Path | None = None,
    staged_src: Path | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Return downsampled peak-amplitude waveform JSON for an audio or video item."""
    from .adaptive_controller import slot as _kp_slot
    with _kp_slot("waveform", interactive=True):
        clean_id = validate_media_id_strict(media_id)
        n_buckets = max(32, min(400, int(buckets)))
        root = timeline_cache_root(vault_dir)
        mdir = _media_cache_dir(root, owner_id, clean_id)
        wf_path = mdir / "waveform.json"

        with _item_lock(owner_id, clean_id, "waveform"):
            if wf_path.is_file():
                try:
                    cached = json.loads(wf_path.read_text(encoding="utf-8"))
                    if isinstance(cached, dict) and isinstance(cached.get("peaks"), list):
                        peaks_c = cached["peaks"]
                        if len(peaks_c) == n_buckets:
                            return cached
                        if len(peaks_c) > n_buckets and n_buckets > 0:
                            step_c = len(peaks_c) / float(n_buckets)
                            resampled = [
                                max(peaks_c[int(i * step_c) : max(int(i * step_c) + 1, int((i + 1) * step_c))])
                                for i in range(n_buckets)
                            ]
                            return {**cached, "peaks": resampled}
                except Exception:
                    pass

            with _resolve_staged_source(
                staged_src=staged_src,
                enc_path=enc_path,
                asset_id=asset_id,
                master_key=master_key,
                owner_id=owner_id,
                tmp_base=tmp_base,
                suffix=".bin",
            ) as src:
                dur = float(duration_sec or 0.0)
                if dur <= 0.05:
                    dur = _probe_duration_sec(src)

                cmd = [
                    ffmpeg_bin(), "-hide_banner", "-v", "error",
                    "-i", str(src),
                    "-vn", "-ac", "1", "-ar", "4000",
                    "-f", "s16le",
                    "-t", "3600",
                    "pipe:1",
                ]
                proc = subprocess.run(cmd, capture_output=True, timeout=30, check=False)
                raw = proc.stdout or b""
                if proc.returncode != 0 or len(raw) < 4:
                    result = {
                        "media_id": clean_id,
                        "duration_sec": round(dur, 3),
                        "has_audio": False,
                        "peaks": [0.0] * n_buckets,
                    }
                else:
                    usable = len(raw) - (len(raw) % 2)
                    total = usable // 2
                    peaks: list[float] = []
                    if total <= 0:
                        peaks = [0.0] * n_buckets
                    else:
                        step = total / float(n_buckets)
                        max_peak = 1.0
                        raw_peaks: list[float] = []
                        try:
                            import numpy as _np  # type: ignore[import-not-found]
                            arr = _np.frombuffer(raw[:usable], dtype=_np.int16)
                            if total >= n_buckets:
                                idx = _np.floor(_np.arange(n_buckets) * step).astype(_np.int64)
                                vals = _np.maximum.reduceat(_np.abs(arr.astype(_np.int32)), idx)
                                raw_peaks = vals.astype(_np.float64).tolist()
                            else:
                                abs_arr = _np.abs(arr.astype(_np.int32))
                                raw_peaks = [
                                    float(abs_arr[int(i * step) : min(total, max(int(i * step) + 1, int((i + 1) * step)))].max())
                                    if int(i * step) < total else 0.0
                                    for i in range(n_buckets)
                                ]
                            if raw_peaks:
                                max_peak = max(1.0, max(raw_peaks))
                        except Exception:
                            samples = array.array("h")
                            samples.frombytes(raw[:usable])
                            for i in range(n_buckets):
                                s_idx = int(i * step)
                                e_idx = min(total, max(s_idx + 1, int((i + 1) * step)))
                                pk = 0
                                for j in range(s_idx, e_idx):
                                    v = abs(samples[j])
                                    if v > pk:
                                        pk = v
                                raw_peaks.append(float(pk))
                                if pk > max_peak:
                                    max_peak = float(pk)
                        peaks = [round(p / max_peak, 4) for p in raw_peaks]
                    result = {
                        "media_id": clean_id,
                        "duration_sec": round(dur, 3),
                        "has_audio": any(p > 0.001 for p in peaks),
                        "peaks": peaks,
                    }

                if _staged_source_still_current(vault_dir, owner_id, clean_id, asset_id, db_path):
                    _atomic_write_bytes(wf_path, json.dumps(result).encode("utf-8"), root)
                return result


def get_or_build_keyframes(
    *,
    vault_dir: Path,
    owner_id: int,
    media_id: str,
    enc_path: Path,
    asset_id: str,
    master_key: bytes,
    duration_sec: float | None = None,
    tmp_base: Path | None = None,
    staged_src: Path | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Return sorted keyframe timestamps (seconds) for lossless keyframe snapping."""
    from .adaptive_controller import slot as _kp_slot
    with _kp_slot("keyframe", interactive=True):
        clean_id = validate_media_id_strict(media_id)
        root = timeline_cache_root(vault_dir)
        mdir = _media_cache_dir(root, owner_id, clean_id)
        kf_path = mdir / "keyframes.json"

        with _item_lock(owner_id, clean_id, "keyframes"):
            if kf_path.is_file():
                try:
                    cached = json.loads(kf_path.read_text(encoding="utf-8"))
                    if isinstance(cached, dict) and isinstance(cached.get("keyframes"), list):
                        return cached
                except Exception:
                    pass

            with _resolve_staged_source(
                staged_src=staged_src,
                enc_path=enc_path,
                asset_id=asset_id,
                master_key=master_key,
                owner_id=owner_id,
                tmp_base=tmp_base,
                suffix=".mp4",
            ) as src:
                dur = float(duration_sec or 0.0)
                if dur <= 0.05:
                    dur = _probe_duration_sec(src)

                # LosslessCut / Shotcut packet-index keyframe scan (no video frame decode):
                # accel-agi 180s 1080p: 0.593s frame-decode -> 0.103s packet-flags (5.8x faster).
                pkt_cmd = [
                    ffprobe_bin(),
                    "-v", "error",
                    "-select_streams", "v:0",
                    "-show_entries", "packet=pts_time,dts_time,flags",
                    "-of", "csv=p=0",
                    str(src),
                ]
                proc = subprocess.run(pkt_cmd, capture_output=True, text=True, timeout=30, check=False)
                seen: set[float] = set()
                if proc.returncode == 0:
                    for line in (proc.stdout or "").splitlines():
                        parts = [p.strip() for p in line.strip().split(",")]
                        if len(parts) < 3 or "K" not in parts[2]:
                            continue
                        for tok in (parts[0], parts[1]):
                            if not tok or tok == "N/A":
                                continue
                            try:
                                val = float(tok)
                            except ValueError:
                                continue
                            if math.isfinite(val) and val >= 0.0:
                                seen.add(round(val, 3))
                                break
                        if len(seen) >= MAX_KEYFRAMES:
                            break
                if not seen:
                    # Fallback for containers without packet keyframe flags.
                    cmd = [
                        ffprobe_bin(),
                        "-v", "error",
                        "-select_streams", "v:0",
                        "-skip_frame", "nokey",
                        "-show_entries", "frame=best_effort_timestamp_time,pkt_pts_time",
                        "-of", "csv=p=0",
                        str(src),
                    ]
                    proc2 = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
                    if proc2.returncode == 0:
                        for line in (proc2.stdout or "").splitlines():
                            for tok in line.strip().split(","):
                                tok = tok.strip()
                                if not tok:
                                    continue
                                try:
                                    val = float(tok)
                                except ValueError:
                                    continue
                                if math.isfinite(val) and val >= 0.0:
                                    seen.add(round(val, 3))
                                    break
                            if len(seen) >= MAX_KEYFRAMES:
                                break
                kfs = sorted(seen)
                if not kfs:
                    kfs = [0.0]
                result = {
                    "media_id": clean_id,
                    "duration_sec": round(dur, 3),
                    "keyframes": kfs,
                }
                if _staged_source_still_current(vault_dir, owner_id, clean_id, asset_id, db_path):
                    _atomic_write_bytes(kf_path, json.dumps(result).encode("utf-8"), root)
                return result


def _adaptive_filmstrip_slots():
    """v1.7.1: filmstrip builds share the adaptive background slots."""
    from .adaptive_controller import CONTROLLER

    CONTROLLER.notify_work()
    return CONTROLLER.filmstrip
