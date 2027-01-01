"""Hardware detection and resource-budget sizing.

Detects CPU cores, RAM, and NVIDIA GPU/NVENC availability once and caches
the profile. Sizes background worker pools to keep UI cores free and uses
NVENC only when clip length makes GPU encode faster than software x264.
"""
from __future__ import annotations

import functools
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class HardwareProfile:
    cpu_cores: int
    ram_gb: float
    has_nvidia_gpu: bool
    has_nvenc: bool
    io_buffer_bytes: int
    ui_reserved_cores: int
    bg_worker_threads: int
    face_scan_workers: int
    proxy_workers: int
    ram_cache_entries: int


def _read_ram_gb() -> float:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                kb = int(line.split()[1])
                return round(kb / (1024 * 1024), 1)
    except OSError:
        pass
    return 8.0


def _detect_nvidia_gpu() -> bool:
    if not shutil.which("nvidia-smi"):
        return False
    try:
        r = subprocess.run(
            ["nvidia-smi", "-L"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            check=False,
        )
        return r.returncode == 0 and b"GPU " in r.stdout
    except Exception:
        return False


@functools.lru_cache(maxsize=1)
def detect_hardware() -> HardwareProfile:
    cores = max(1, os.cpu_count() or 4)
    ram_gb = _read_ram_gb()
    has_gpu = _detect_nvidia_gpu()
    ui_reserved = 2 if cores >= 6 else 1
    bg_threads = max(1, cores - ui_reserved)
    face_workers = max(1, min(bg_threads // 2 or 1, 6))
    proxy_workers = max(1, min(max(1, cores // 4), 4))
    # NVMe-friendly 256 KB buffer; larger RAM cache on 32GB+ machines
    cache_entries = 2048 if ram_gb >= 32.0 else 512
    return HardwareProfile(
        cpu_cores=cores,
        ram_gb=ram_gb,
        has_nvidia_gpu=has_gpu,
        has_nvenc=has_gpu,
        io_buffer_bytes=256 * 1024,
        ui_reserved_cores=ui_reserved,
        bg_worker_threads=bg_threads,
        face_scan_workers=face_workers,
        proxy_workers=proxy_workers,
        ram_cache_entries=cache_entries,
    )


def choose_video_encoder(duration_sec: float, configured: str = "auto") -> str:
    """Pick hardware NVENC only when available and clip length justifies GPU init cost."""
    cfg = (configured or "auto").strip().lower()
    if cfg and cfg != "auto":
        return cfg
    hw = detect_hardware()
    if hw.has_nvenc and duration_sec >= 8.0:
        return "h264_nvenc"
    return "libx264"
