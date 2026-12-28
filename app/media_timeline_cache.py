"""KeepPlay v1.3.0 M2C — Owner-scoped disk cache for Filmstrips, Audio Waveforms, and Keyframes.

Security invariants (해커-도로 P0):
- Strict UUID/hex validation on media_id (blocks all path traversal).
- Cache directory layout: <cache_root>/<owner_id>/<media_id_hex>/ (0700 dirs, 0600 files).
- Every path resolved & verified with Path.resolve().is_relative_to(cache_root.resolve()).
- Atomic write via temp file -> chmod 0600 -> os.replace.
- Invalidated synchronously on permanent delete, empty trash, and overwrite edits.
"""

from __future__ import annotations

import array
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from .crypto import VaultCryptoError, decrypt_all, decrypt_range, encrypt_file, read_header


def _decrypt_asset_to_file(
    enc_path: Path,
    dst_path: Path,
    master_key: bytes,
    owner_id: int,
    asset_id: str,
) -> None:
    hdr = read_header(enc_path)
    with open(dst_path, "wb") as out:
        if hdr.plain_size > 0:
            for chunk in decrypt_range(enc_path, 0, hdr.plain_size - 1, master_key, owner_id, asset_id):
                out.write(chunk)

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
_ITEM_LOCKS: dict[tuple[int, str], threading.Lock] = {}


def _item_lock(owner_id: int, media_id: str) -> threading.Lock:
    key = (int(owner_id), str(media_id))
    with _LOCKS_GUARD:
        lk = _ITEM_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _ITEM_LOCKS[key] = lk
        return lk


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
        root = timeline_cache_root(vault_dir)
        mdir = _media_cache_dir(root, owner_id, media_id)
    except ValueError:
        return
    with _item_lock(owner_id, media_id):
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
                "ffprobe",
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
    """Startup sweep: delete every legacy plaintext filmstrip.jpg under the timeline cache.

    Only walks <vault parent>/.timeline_cache/<owner>/<media>/ and never follows symlinks.
    Returns the number of files removed.
    """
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
                if legacy.is_file() and not legacy.is_symlink():
                    legacy.unlink()
                    removed += 1
                elif legacy.is_symlink():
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
    """Encrypt filmstrip JPEG bytes with LFMEv2 and store them atomically (0600).

    The plaintext staging file lives only in the private 0700 work dir, which the
    caller removes in its finally block, so no plaintext JPEG reaches the cache.
    """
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
) -> tuple[bytes, int, int, int]:
    """Return (jpeg_bytes, frame_count, tile_w, tile_h) for a video's continuous filmstrip."""
    clean_id = validate_media_id_strict(media_id)
    root = timeline_cache_root(vault_dir)
    mdir = _media_cache_dir(root, owner_id, clean_id)
    enc_path_fs = mdir / FILMSTRIP_ENC_NAME
    meta_path = mdir / "filmstrip.json"

    with _item_lock(owner_id, clean_id):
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

        # Cache miss: bound concurrent decrypt + FFmpeg work across all items.
        with _FILMSTRIP_BUILD_SLOTS:
            return _build_filmstrip_locked(
                root=root,
                mdir=mdir,
                enc_path_fs=enc_path_fs,
                meta_path=meta_path,
                clean_id=clean_id,
                owner_id=owner_id,
                enc_path=enc_path,
                asset_id=asset_id,
                master_key=master_key,
                duration_sec=duration_sec,
                tmp_base=tmp_base,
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
) -> tuple[bytes, int, int, int]:
    """Build, encrypt, and cache one filmstrip. Caller holds the item lock and a build slot."""
    work = Path(tempfile.mkdtemp(prefix="kp_fs_", dir=str(tmp_base) if tmp_base and tmp_base.is_dir() else None))
    try:
        os.chmod(work, 0o700)
        src = work / "src.mp4"
        _decrypt_asset_to_file(enc_path, src, master_key, owner_id, asset_id)
        dur = float(duration_sec or 0.0)
        if dur <= 0.05:
            dur = _probe_duration_sec(src)
        frames = FILMSTRIP_FRAMES if dur >= 1.5 else max(1, min(6, int(round(max(1.0, dur * 2)))))
        fps_rate = max(0.05, frames / max(0.5, dur)) if dur > 0 else 1.0
        out_jpg = work / "strip.jpg"
        vf = (
            f"fps={fps_rate:.5f},"
            f"scale={FILMSTRIP_TILE_W}:{FILMSTRIP_TILE_H}:force_original_aspect_ratio=increase,"
            f"crop={FILMSTRIP_TILE_W}:{FILMSTRIP_TILE_H},"
            f"tile={frames}x1"
        )
        cmd = [
            "ffmpeg", "-hide_banner", "-v", "error", "-y",
            "-i", str(src),
            "-frames:v", "1",
            "-vf", vf,
            "-q:v", "5",
            str(out_jpg),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        if proc.returncode != 0 or not out_jpg.is_file() or out_jpg.stat().st_size == 0:
            # Fallback: single frame thumbnail
            cmd_fb = [
                "ffmpeg", "-hide_banner", "-v", "error", "-y",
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
        _write_encrypted_filmstrip(enc_path_fs, data, work, master_key, owner_id, clean_id)
        _atomic_write_bytes(meta_path, json.dumps(meta).encode("utf-8"), root)
        _remove_legacy_plaintext_filmstrip(mdir)
        return data, frames, FILMSTRIP_TILE_W, FILMSTRIP_TILE_H
    finally:
        shutil.rmtree(work, ignore_errors=True)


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
) -> dict[str, Any]:
    """Return downsampled peak-amplitude waveform JSON for an audio or video item."""
    clean_id = validate_media_id_strict(media_id)
    n_buckets = max(32, min(400, int(buckets)))
    root = timeline_cache_root(vault_dir)
    mdir = _media_cache_dir(root, owner_id, clean_id)
    wf_path = mdir / "waveform.json"

    with _item_lock(owner_id, clean_id):
        if wf_path.is_file():
            try:
                cached = json.loads(wf_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and isinstance(cached.get("peaks"), list):
                    return cached
            except Exception:
                pass

        work = Path(tempfile.mkdtemp(prefix="kp_wf_", dir=str(tmp_base) if tmp_base and tmp_base.is_dir() else None))
        try:
            os.chmod(work, 0o700)
            src = work / "src.bin"
            _decrypt_asset_to_file(enc_path, src, master_key, owner_id, asset_id)
            dur = float(duration_sec or 0.0)
            if dur <= 0.05:
                dur = _probe_duration_sec(src)

            # Decode mono 4kHz 16-bit signed PCM directly to stdout (very fast & bounded)
            cmd = [
                "ffmpeg", "-hide_banner", "-v", "error",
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
                samples = array.array("h")
                samples.frombytes(raw[:usable])
                total = len(samples)
                peaks: list[float] = []
                if total <= 0:
                    peaks = [0.0] * n_buckets
                else:
                    step = total / float(n_buckets)
                    max_peak = 1.0
                    raw_peaks: list[float] = []
                    for i in range(n_buckets):
                        lo = int(i * step)
                        hi = max(lo + 1, min(total, int((i + 1) * step)))
                        # Stride for long clips to stay O(1) CPU
                        stride = max(1, (hi - lo) // 64)
                        pk = 0
                        for idx in range(lo, hi, stride):
                            v = abs(samples[idx])
                            if v > pk:
                                pk = v
                        raw_peaks.append(float(pk))
                        if pk > max_peak:
                            max_peak = float(pk)
                    norm = max(max_peak, 1024.0)
                    peaks = [round(min(1.0, p / norm), 4) for p in raw_peaks]
                result = {
                    "media_id": clean_id,
                    "duration_sec": round(dur, 3),
                    "has_audio": True,
                    "peaks": peaks,
                }
            _atomic_write_bytes(wf_path, json.dumps(result).encode("utf-8"), root)
            return result
        finally:
            shutil.rmtree(work, ignore_errors=True)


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
) -> dict[str, Any]:
    """Return sorted video keyframe timestamps (seconds) for LosslessCut-style keyframe snapping."""
    clean_id = validate_media_id_strict(media_id)
    root = timeline_cache_root(vault_dir)
    mdir = _media_cache_dir(root, owner_id, clean_id)
    kf_path = mdir / "keyframes.json"

    with _item_lock(owner_id, clean_id):
        if kf_path.is_file():
            try:
                cached = json.loads(kf_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and isinstance(cached.get("keyframes"), list):
                    return cached
            except Exception:
                pass

        work = Path(tempfile.mkdtemp(prefix="kp_kf_", dir=str(tmp_base) if tmp_base and tmp_base.is_dir() else None))
        try:
            os.chmod(work, 0o700)
            src = work / "src.mp4"
            _decrypt_asset_to_file(enc_path, src, master_key, owner_id, asset_id)
            dur = float(duration_sec or 0.0)
            if dur <= 0.05:
                dur = _probe_duration_sec(src)

            cmd = [
                "ffprobe",
                "-v", "error",
                "-select_streams", "v:0",
                "-skip_frame", "nokey",
                "-show_entries", "frame=best_effort_timestamp_time,pkt_pts_time",
                "-of", "csv=p=0",
                str(src),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
            seen: set[float] = set()
            if proc.returncode == 0:
                for line in (proc.stdout or "").splitlines():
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
            _atomic_write_bytes(kf_path, json.dumps(result).encode("utf-8"), root)
            return result
        finally:
            shutil.rmtree(work, ignore_errors=True)
