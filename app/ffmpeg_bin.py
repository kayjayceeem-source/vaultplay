"""Central FFmpeg/FFprobe binary and NVENC GPU resolution.

Honors VAULTPLAY_FFMPEG_BIN (and optional VAULTPLAY_FFPROBE_BIN) everywhere so
deployments with multiple ffmpeg builds in PATH (e.g. /usr/local/bin without
CUDA ahead of /usr/bin/ffmpeg with CUDA/NVENC) always invoke the configured
binary.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

_GPU_LOCK = threading.Lock()
_GPU_CACHE_AT = 0.0
_GPU_CACHE_VAL: int | None = None
_GPU_CACHE_TTL_SEC = 15.0
_MIN_FREE_VRAM_MIB = 2048


def ffmpeg_bin() -> str:
    """Return the configured ffmpeg executable path or 'ffmpeg'."""
    val = (os.environ.get("VAULTPLAY_FFMPEG_BIN") or "").strip()
    return val or "ffmpeg"


def ffprobe_bin() -> str:
    """Return the configured ffprobe executable path.

    Order:
    1. VAULTPLAY_FFPROBE_BIN if set.
    2. Sibling 'ffprobe' (or 'ffprobe.exe') next to VAULTPLAY_FFMPEG_BIN if it exists.
    3. Bare 'ffprobe' via PATH.
    """
    explicit = (os.environ.get("VAULTPLAY_FFPROBE_BIN") or "").strip()
    if explicit:
        return explicit
    ff = (os.environ.get("VAULTPLAY_FFMPEG_BIN") or "").strip()
    if ff:
        p = Path(ff)
        sib_name = "ffprobe.exe" if p.name.lower().endswith(".exe") else "ffprobe"
        sib = p.parent / sib_name
        if sib.is_file():
            return str(sib)
    return "ffprobe"


def _query_nvidia_gpus() -> list[tuple[int, int, int]]:
    """Return [(index, used_mib, free_mib), ...] from nvidia-smi, or []."""
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,memory.used,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        if proc.returncode != 0:
            return []
        rows: list[tuple[int, int, int]] = []
        for line in (proc.stdout or "").splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3:
                continue
            try:
                rows.append((int(parts[0]), int(parts[1]), int(parts[2])))
            except ValueError:
                continue
        return rows
    except Exception:
        return []


def select_nvenc_gpu(min_free_mib: int = _MIN_FREE_VRAM_MIB) -> int | None:
    """Pick the least-contested NVIDIA GPU with enough free VRAM.

    Honors VAULTPLAY_NVENC_GPU if explicitly set. Otherwise queries nvidia-smi
    (cached briefly) and among GPUs with >= min_free_mib free VRAM picks the
    one with the lowest used VRAM (so a dedicated/idle GPU like RTX 3060 is
    preferred over a GPU shared with ComfyUI).
    """
    explicit = (os.environ.get("VAULTPLAY_NVENC_GPU") or "").strip()
    if explicit:
        try:
            idx = int(explicit)
            if idx >= 0:
                return idx
        except ValueError:
            pass

    now = time.monotonic()
    with _GPU_LOCK:
        global _GPU_CACHE_AT, _GPU_CACHE_VAL
        if _GPU_CACHE_AT > 0 and (now - _GPU_CACHE_AT) < _GPU_CACHE_TTL_SEC:
            return _GPU_CACHE_VAL

    rows = _query_nvidia_gpus()
    picked: int | None = None
    if rows:
        eligible = [r for r in rows if r[2] >= min_free_mib]
        if eligible:
            # Lowest used VRAM first; tie-break by highest free VRAM, then index.
            eligible.sort(key=lambda r: (r[1], -r[2], r[0]))
            picked = eligible[0][0]
        else:
            # Fallback to whichever GPU has the most free VRAM.
            rows.sort(key=lambda r: (-r[2], r[0]))
            picked = rows[0][0]

    with _GPU_LOCK:
        _GPU_CACHE_AT = time.monotonic()
        _GPU_CACHE_VAL = picked
    return picked


def nvenc_gpu_args() -> list[str]:
    """Return ['-gpu', '<idx>'] when a preferred NVENC GPU is detected, else []."""
    gpu = select_nvenc_gpu()
    return ["-gpu", str(gpu)] if gpu is not None else []


def reset_nvenc_gpu_cache() -> None:
    """Clear the cached GPU selection (for tests)."""
    global _GPU_CACHE_AT, _GPU_CACHE_VAL
    with _GPU_LOCK:
        _GPU_CACHE_AT = 0.0
        _GPU_CACHE_VAL = None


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
