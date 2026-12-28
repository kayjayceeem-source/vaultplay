"""Cross-platform shared RAM staging with singleflight decryption deduplication.

Design goals (KeepPlay v1.4.0):
- Decrypt each LFMEv2 asset ONCE when concurrent callers (Filmstrip, Waveform,
  Keyframes, Proactive Preprocessor, Quick Edit) need the same plaintext file.
- Prefer /dev/shm on Linux when writable and within strict memory headroom + budget;
  fall back transparently to settings.tmp_dir on macOS, Windows, or low-RAM hosts.
- Private permissions always: 0700 directories, 0600 files; never follow symlinks.
- Immediate ref-counted cleanup when the last consumer exits, plus shutdown sweep.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from .crypto import decrypt_range, read_header
from .ram_staging import (
    GIB,
    MIB,
    ensure_private_dir,
    ram_headroom_ok,
    ram_root,
    shared_ram_budget_bytes,
)

logger = logging.getLogger("vaultplay.staging")

# Cap dedicated to transient shared staging so Studio warm-up & downloads keep headroom.
SHARED_STAGING_MAX_BYTES = 8 * GIB
SHARED_STAGING_SINGLE_MAX_BYTES = 4 * GIB


def staging_ram_cap_bytes() -> int:
    """Return max RAM bytes allocated to transient shared staging (0 if unavailable)."""
    raw = os.environ.get("KEEPPLAY_STAGING_RAM_MAX_BYTES", "").strip()
    if raw:
        try:
            v = int(raw)
            if v > 0:
                return v
        except ValueError:
            pass
    shared = shared_ram_budget_bytes()
    if shared <= 0:
        return 0
    return min(SHARED_STAGING_MAX_BYTES, max(256 * MIB, shared // 4))


def choose_staging_base(
    tmp_fallback: Path | None,
    need_bytes: int = 0,
    *,
    current_ram_bytes: int = 0,
) -> tuple[Path, bool]:
    """Choose a private staging parent directory: (/dev/shm/... , True) or (disk, False)."""
    need = max(0, int(need_bytes))
    cap = staging_ram_cap_bytes()
    if (
        cap > 0
        and need <= SHARED_STAGING_SINGLE_MAX_BYTES
        and (current_ram_bytes + need) <= cap
        and ram_headroom_ok(need)
    ):
        try:
            root = ensure_private_dir(ram_root())
            sub = ensure_private_dir(root / "shared")
            return sub, True
        except OSError:
            pass

    if tmp_fallback is not None:
        try:
            base = ensure_private_dir(Path(tmp_fallback))
            return base, False
        except OSError:
            pass
    return Path(tempfile.gettempdir()), False


def _decrypt_asset_private(
    enc_path: Path,
    dst_path: Path,
    master_key: bytes,
    owner_id: int,
    asset_id: str,
) -> int:
    hdr = read_header(enc_path)
    fd = os.open(str(dst_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            if hdr.plain_size > 0:
                for chunk in decrypt_range(
                    enc_path, 0, hdr.plain_size - 1, master_key, owner_id, asset_id
                ):
                    out.write(chunk)
    except Exception:
        try:
            dst_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return int(hdr.plain_size)


@dataclass
class _StagedEntry:
    key: tuple[int, str]
    work_dir: Path
    file_path: Path
    size_bytes: int
    in_ram: bool
    ready: threading.Event = field(default_factory=threading.Event)
    error: BaseException | None = None
    refcount: int = 1


class SharedMediaStager:
    """Reference-counted singleflight plaintext stager for encrypted vault assets."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[int, str], _StagedEntry] = {}
        self._ram_bytes: int = 0
        self.decrypt_count: int = 0
        self.reuse_count: int = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "active_entries": len(self._entries),
                "ram_bytes": self._ram_bytes,
                "decrypt_count": self.decrypt_count,
                "reuse_count": self.reuse_count,
            }

    @contextlib.contextmanager
    def stage_asset(
        self,
        *,
        enc_path: Path,
        master_key: bytes,
        owner_id: int,
        asset_id: str,
        tmp_fallback: Path | None = None,
        suffix: str = ".mp4",
    ) -> Iterator[Path]:
        """Yield a read-only staged plaintext path, deduplicating concurrent decrypts."""
        key = (int(owner_id), str(asset_id))
        clean_suffix = suffix if (suffix and suffix.startswith(".") and len(suffix) <= 12) else ".bin"
        leader = False
        entry: _StagedEntry | None = None

        with self._lock:
            existing = self._entries.get(key)
            if existing is not None:
                existing.refcount += 1
                self.reuse_count += 1
                entry = existing
            else:
                try:
                    plain_size = int(read_header(enc_path).plain_size)
                except Exception:
                    plain_size = 0
                base_dir, in_ram = choose_staging_base(
                    tmp_fallback,
                    plain_size,
                    current_ram_bytes=self._ram_bytes,
                )
                work = Path(tempfile.mkdtemp(prefix="kp_stg_", dir=str(base_dir)))
                try:
                    os.chmod(work, 0o700)
                except OSError:
                    pass
                file_path = work / f"asset{clean_suffix}"
                entry = _StagedEntry(
                    key=key,
                    work_dir=work,
                    file_path=file_path,
                    size_bytes=plain_size,
                    in_ram=in_ram,
                    refcount=1,
                )
                self._entries[key] = entry
                if in_ram:
                    self._ram_bytes += plain_size
                self.decrypt_count += 1
                leader = True

        assert entry is not None
        if leader:
            try:
                actual = _decrypt_asset_private(
                    enc_path, entry.file_path, master_key, int(owner_id), str(asset_id)
                )
                with self._lock:
                    if entry.in_ram and actual != entry.size_bytes:
                        self._ram_bytes = max(0, self._ram_bytes - entry.size_bytes + actual)
                    entry.size_bytes = actual
            except BaseException as exc:
                entry.error = exc
            finally:
                entry.ready.set()
        else:
            entry.ready.wait()

        try:
            if entry.error is not None:
                raise entry.error
            yield entry.file_path
        finally:
            to_delete: Path | None = None
            with self._lock:
                entry.refcount -= 1
                if entry.refcount <= 0:
                    if self._entries.get(key) is entry:
                        del self._entries[key]
                    if entry.in_ram:
                        self._ram_bytes = max(0, self._ram_bytes - entry.size_bytes)
                    to_delete = entry.work_dir
            if to_delete is not None:
                shutil.rmtree(to_delete, ignore_errors=True)

    def cleanup_all(self) -> None:
        """Best-effort sweep on shutdown."""
        with self._lock:
            dirs = [e.work_dir for e in self._entries.values()]
            self._entries.clear()
            self._ram_bytes = 0
        for d in dirs:
            shutil.rmtree(d, ignore_errors=True)


_DEFAULT_STAGER = SharedMediaStager()


def get_media_stager() -> SharedMediaStager:
    return _DEFAULT_STAGER


def reset_media_stager() -> SharedMediaStager:
    """Test helper: clean up active entries and reset counters."""
    _DEFAULT_STAGER.cleanup_all()
    with _DEFAULT_STAGER._lock:
        _DEFAULT_STAGER.decrypt_count = 0
        _DEFAULT_STAGER.reuse_count = 0
    return _DEFAULT_STAGER
