"""Smart on-demand RAM staging for Studio warm-up and download plaintext.

On Linux, prefer a private 0700 directory under /dev/shm when it is writable and
both /dev/shm free space and MemAvailable leave healthy headroom. Otherwise fall
back to the vault tmp_dir (macOS, Windows, containers, low-memory hosts).
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from .config import Settings

GIB = 1024 ** 3
MIB = 1024 ** 2

COMBINED_RAM_CAP_BYTES = 48 * GIB
STUDIO_RAM_CAP_BYTES = 32 * GIB
DOWNLOAD_RAM_CAP_BYTES = 16 * GIB
SHM_FRACTION_CAP = 0.75
LARGE_RAM_BYTES = 32 * GIB
LARGE_MEM_HEADROOM_BYTES = 16 * GIB
SMALL_MEM_HEADROOM_MIN_BYTES = 512 * MIB
SHM_MIN_FREE_BYTES = 512 * MIB


def _uid() -> int:
    return os.getuid() if hasattr(os, "getuid") else 0


def ram_root() -> Path:
    return Path("/dev/shm") / f"keepplay-ram-{_uid()}-{os.getpid()}"


def _read_meminfo() -> tuple[int, int] | None:
    path = Path("/proc/meminfo")
    if not path.is_file():
        return None
    total = available = None
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("MemTotal:"):
                total = int(line.split()[1]) * 1024
            elif line.startswith("MemAvailable:"):
                available = int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    if total is None or available is None:
        return None
    return total, available


def mem_headroom_bytes(mem_total: int) -> int:
    if mem_total >= LARGE_RAM_BYTES:
        return LARGE_MEM_HEADROOM_BYTES
    return min(LARGE_MEM_HEADROOM_BYTES, max(SMALL_MEM_HEADROOM_MIN_BYTES, int(mem_total * 0.20)))


def shm_is_usable() -> bool:
    shm = Path("/dev/shm")
    try:
        return shm.is_dir() and not shm.is_symlink() and os.access(shm, os.W_OK | os.X_OK)
    except OSError:
        return False


def ram_headroom_ok(need_bytes: int = 0) -> bool:
    """True when /dev/shm and MemAvailable can absorb need_bytes without starving the OS."""
    if not shm_is_usable():
        return False
    try:
        shm_free = shutil.disk_usage("/dev/shm").free
    except OSError:
        return False
    if shm_free < SHM_MIN_FREE_BYTES + max(0, int(need_bytes)):
        return False
    mem = _read_meminfo()
    if mem is None:
        # No /proc/meminfo: still require shm free space, but do not invent memory stats.
        return True
    mem_total, mem_available = mem
    return mem_available >= mem_headroom_bytes(mem_total) + max(0, int(need_bytes))


def _env_bytes(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def shared_ram_budget_bytes() -> int:
    try:
        total = shutil.disk_usage("/dev/shm").total
    except OSError:
        return 0
    return min(COMBINED_RAM_CAP_BYTES, int(total * SHM_FRACTION_CAP))


def studio_ram_cap_bytes() -> int:
    override = _env_bytes("STUDIO_WARMUP_MAX_BYTES")
    if override is not None:
        return override
    shared = shared_ram_budget_bytes()
    return min(STUDIO_RAM_CAP_BYTES, int(shared * STUDIO_RAM_CAP_BYTES / COMBINED_RAM_CAP_BYTES))


def download_ram_cap_bytes() -> int:
    override = _env_bytes("DOWNLOAD_RAM_MAX_BYTES")
    if override is not None:
        return override
    shared = shared_ram_budget_bytes()
    studio = min(STUDIO_RAM_CAP_BYTES, int(shared * STUDIO_RAM_CAP_BYTES / COMBINED_RAM_CAP_BYTES))
    return min(DOWNLOAD_RAM_CAP_BYTES, max(0, shared - studio))


def ensure_private_dir(path: Path) -> Path:
    if path.is_symlink():
        raise OSError("RAM staging path must not be a symlink")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or not path.is_dir():
        raise OSError("RAM staging path is not a private directory")
    if os.name == "posix":
        try:
            owner = path.stat().st_uid
        except OSError as exc:
            raise OSError("RAM staging path could not be inspected") from exc
        if owner != os.geteuid():
            raise OSError("RAM staging path is owned by another user")
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def select_studio_root(settings: Settings) -> Path:
    explicit = os.environ.get("STUDIO_WARMUP_DIR", "").strip()
    if explicit:
        return Path(explicit)
    if ram_headroom_ok():
        return ram_root() / "studio"
    return settings.tmp_dir / "studio-warmup"



def _dir_bytes(path: Path) -> int:
    total = 0
    if not path.is_dir() or path.is_symlink():
        return 0
    for child in path.rglob("*"):
        try:
            if child.is_file() and not child.is_symlink():
                total += child.stat().st_size
        except OSError:
            continue
    return total


def _download_ram_usage_bytes() -> int:
    return _dir_bytes(ram_root() / "downloads")


def _studio_ram_usage_bytes() -> int:
    root = ram_root()
    return _dir_bytes(root / "studio") + _dir_bytes(root / "studio-exports")


def make_studio_export_staging_dir(settings: Settings, prefix: str = "vp-studio-") -> Path:
    """Create a 0700 Studio export temp dir, preferring /dev/shm RAM when headroom allows.

    Falls back cleanly to settings.tmp_dir (0700) on macOS/Windows or low-memory hosts.
    """
    import tempfile

    disk = settings.tmp_dir
    disk.mkdir(parents=True, exist_ok=True, mode=0o700)
    if shm_is_usable() and ram_headroom_ok() and _studio_ram_usage_bytes() < studio_ram_cap_bytes():
        try:
            root = ensure_private_dir(ram_root())
            exports = ensure_private_dir(root / "studio-exports")
            path = Path(tempfile.mkdtemp(prefix=prefix, dir=str(exports)))
            os.chmod(path, 0o700)
            return path
        except OSError:
            pass
    path = Path(tempfile.mkdtemp(prefix=prefix, dir=str(disk)))
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def make_download_staging_dir(settings: Settings, prefix: str = "vp-dl-") -> Path:
    """Create a 0700 download staging dir, preferring RAM when the smart guard allows."""
    import tempfile

    disk = settings.tmp_dir
    disk.mkdir(parents=True, exist_ok=True, mode=0o700)
    if ram_headroom_ok() and _download_ram_usage_bytes() < download_ram_cap_bytes():
        try:
            root = ensure_private_dir(ram_root())
            downloads = ensure_private_dir(root / "downloads")
            path = Path(tempfile.mkdtemp(prefix=prefix, dir=str(downloads)))
            os.chmod(path, 0o700)
            return path
        except OSError:
            pass
    path = Path(tempfile.mkdtemp(prefix=prefix, dir=str(disk)))
    os.chmod(path, 0o700)
    return path


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def cleanup_stale_ram_roots() -> int:
    """Remove leftover keepplay RAM dirs owned by this uid whose pid is gone."""
    shm = Path("/dev/shm")
    if not shm.is_dir():
        return 0
    uid = _uid()
    removed = 0
    prefixes = (f"keepplay-ram-{uid}-", f"keepplay-warmup-{uid}-")
    try:
        children = list(shm.iterdir())
    except OSError:
        return 0
    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        if not child.name.startswith(prefixes):
            continue
        try:
            if child.stat().st_uid != uid:
                continue
        except OSError:
            continue
        pid_text = child.name.rsplit("-", 1)[-1]
        try:
            pid = int(pid_text)
        except ValueError:
            continue
        if pid != os.getpid() and _pid_alive(pid):
            continue
        if pid == os.getpid():
            continue
        shutil.rmtree(child, ignore_errors=True)
        removed += 1
    return removed


def cleanup_own_ram_root() -> None:
    root = ram_root()
    if root.is_symlink():
        return
    shutil.rmtree(root, ignore_errors=True)
