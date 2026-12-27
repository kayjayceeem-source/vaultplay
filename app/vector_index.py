"""Per-owner isolated HNSW vector index (USearch f16 mmap + atomic SIGBUS-safe numpy fallback).

Security & concurrency invariants (해커-도로 P0):
- Strictly isolated per owner under <data_dir>/ai_index/<owner_id>/ with 0700/0600 permissions.
- Per-owner RLock serializes search, add, remove, save, and unload.
- NEVER overwrite or truncate a live mmap file in place (prevents Linux SIGBUS):
  always release/close handle first -> write temp file -> fsync -> os.replace -> chmod 0600.
- Full unload_all() called on vault lock and idle timeout.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import tempfile
import threading
from pathlib import Path
from typing import Any

import numpy as np

try:
    from usearch.index import Index as _USearchIndex  # type: ignore[import-not-found]
    HAS_USEARCH = True
except Exception:
    _USearchIndex = None
    HAS_USEARCH = False


def _chmod_safe(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _fsync_dir(dir_path: Path) -> None:
    try:
        fd = os.open(str(dir_path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _item_key(item_id: str) -> int:
    """Deterministic positive 63-bit integer key for USearch."""
    digest = hashlib.blake2b(item_id.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "little") & 0x7FFFFFFFFFFFFFFF


class OwnerVectorIndex:
    """Per-owner vector store supporting USearch f16 mmap or exact numpy fallback."""

    def __init__(self, base_dir: Path, owner_id: int, namespace: str = "media", dim: int = 128) -> None:
        self.owner_id = int(owner_id)
        self.namespace = "".join(c for c in namespace if c.isalnum() or c in ("_", "-")) or "media"
        self.dim = int(dim)
        self.owner_dir = base_dir / str(self.owner_id)
        self.meta_path = self.owner_dir / f"{self.namespace}.meta.json"
        self.vec_path = self.owner_dir / f"{self.namespace}.vpvec"
        self.usearch_path = self.owner_dir / f"{self.namespace}.usearch"
        self._lock = threading.RLock()
        self._loaded = False
        self._vectors: dict[str, np.ndarray] = {}
        self._usearch: Any = None
        self._key_to_id: dict[int, str] = {}

    def _ensure_dir(self) -> None:
        self.owner_dir.parent.mkdir(parents=True, exist_ok=True)
        _chmod_safe(self.owner_dir.parent, 0o700)
        self.owner_dir.mkdir(parents=True, exist_ok=True)
        _chmod_safe(self.owner_dir, 0o700)

    def _release_handles_locked(self) -> None:
        """Close any live mmap/USearch handle BEFORE writing or unloading (SIGBUS guard)."""
        if self._usearch is not None:
            try:
                if hasattr(self._usearch, "reset"):
                    self._usearch.reset()
            except Exception:
                pass
            self._usearch = None

    def unload(self) -> None:
        """Release all in-memory vectors and mmap handles."""
        with self._lock:
            self._release_handles_locked()
            self._vectors.clear()
            self._key_to_id.clear()
            self._loaded = False

    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._vectors.clear()
        self._key_to_id.clear()
        self._release_handles_locked()
        if self.vec_path.exists():
            try:
                raw = self.vec_path.read_bytes()
                if len(raw) >= 12 and raw[:4] == b"VPV1":
                    dim, count = struct.unpack("<II", raw[4:12])
                    if dim > 0:
                        self.dim = dim
                    pos = 12
                    for _ in range(count):
                        if pos + 2 > len(raw):
                            break
                        id_len = struct.unpack("<H", raw[pos : pos + 2])[0]
                        pos += 2
                        item_id = raw[pos : pos + id_len].decode("utf-8", errors="ignore")
                        pos += id_len
                        nbytes = self.dim * 2  # float16
                        if pos + nbytes > len(raw):
                            break
                        arr = np.frombuffer(raw[pos : pos + nbytes], dtype=np.float16).astype(np.float32)
                        pos += nbytes
                        norm = float(np.linalg.norm(arr))
                        if norm > 0:
                            arr = arr / norm
                        self._vectors[item_id] = arr
                        self._key_to_id[_item_key(item_id)] = item_id
            except Exception:
                self._vectors.clear()
                self._key_to_id.clear()
        if HAS_USEARCH and self.usearch_path.exists() and self.meta_path.exists():
            try:
                meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
                self.dim = int(meta.get("dim", self.dim))
                self._key_to_id = {int(k): str(v) for k, v in (meta.get("keys") or {}).items()}
                idx = _USearchIndex(ndim=self.dim, metric="cos", dtype="f16")
                idx.view(str(self.usearch_path))
                self._usearch = idx
            except Exception:
                self._release_handles_locked()
        self._loaded = True

    def _atomic_write_bytes(self, dst: Path, data: bytes) -> None:
        self._ensure_dir()
        fd, tmp_name = tempfile.mkstemp(prefix=".idx-", suffix=".tmp", dir=str(self.owner_dir))
        tmp_path = Path(tmp_name)
        try:
            _chmod_safe(tmp_path, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, dst)
            _chmod_safe(dst, 0o600)
            _fsync_dir(self.owner_dir)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def _save_locked(self) -> None:
        self._ensure_dir()
        # CRITICAL: release any mmap view before replacing index files (SIGBUS guard)
        self._release_handles_locked()

        # Always persist compact f16 binary backup for exact reload & fallback
        buf = bytearray()
        buf.extend(b"VPV1")
        buf.extend(struct.pack("<II", self.dim, len(self._vectors)))
        for item_id, vec in self._vectors.items():
            id_bytes = item_id.encode("utf-8")
            if len(id_bytes) > 65535:
                continue
            buf.extend(struct.pack("<H", len(id_bytes)))
            buf.extend(id_bytes)
            buf.extend(vec.astype(np.float16).tobytes())
        self._atomic_write_bytes(self.vec_path, bytes(buf))

        if HAS_USEARCH and self._vectors:
            try:
                idx = _USearchIndex(ndim=self.dim, metric="cos", dtype="f16")
                keys_map: dict[str, str] = {}
                for item_id, vec in self._vectors.items():
                    k = _item_key(item_id)
                    idx.add(k, vec.astype(np.float32))
                    keys_map[str(k)] = item_id
                fd, tmp_name = tempfile.mkstemp(prefix=".us-", suffix=".tmp", dir=str(self.owner_dir))
                os.close(fd)
                tmp_path = Path(tmp_name)
                try:
                    idx.save(str(tmp_path))
                    with open(tmp_path, "rb") as fh:
                        os.fsync(fh.fileno())
                    _chmod_safe(tmp_path, 0o600)
                    os.replace(tmp_path, self.usearch_path)
                    _chmod_safe(self.usearch_path, 0o600)
                    _fsync_dir(self.owner_dir)
                except BaseException:
                    tmp_path.unlink(missing_ok=True)
                    raise
                meta_bytes = json.dumps({"dim": self.dim, "keys": keys_map}).encode("utf-8")
                self._atomic_write_bytes(self.meta_path, meta_bytes)
                # Re-open mmap view cleanly after atomic swap
                view_idx = _USearchIndex(ndim=self.dim, metric="cos", dtype="f16")
                view_idx.view(str(self.usearch_path))
                self._usearch = view_idx
            except Exception:
                self._release_handles_locked()

    def upsert(self, item_id: str, vector: list[float] | np.ndarray, *, persist: bool = True) -> None:
        arr = np.asarray(vector, dtype=np.float32).ravel()
        if arr.size == 0:
            return
        norm = float(np.linalg.norm(arr))
        if not np.isfinite(norm) or norm <= 0:
            return
        arr = arr / norm
        with self._lock:
            self._load_locked()
            if not self._vectors:
                self.dim = int(arr.size)
            elif arr.size != self.dim:
                return
            self._vectors[str(item_id)] = arr
            self._key_to_id[_item_key(str(item_id))] = str(item_id)
            if persist:
                self._save_locked()

    def remove(self, item_id: str, *, persist: bool = True) -> bool:
        with self._lock:
            self._load_locked()
            removed = self._vectors.pop(str(item_id), None) is not None
            self._key_to_id.pop(_item_key(str(item_id)), None)
            if removed and persist:
                self._save_locked()
            return removed

    def search(self, query_vector: list[float] | np.ndarray, *, limit: int = 30) -> list[tuple[str, float]]:
        q = np.asarray(query_vector, dtype=np.float32).ravel()
        if q.size == 0:
            return []
        norm = float(np.linalg.norm(q))
        if not np.isfinite(norm) or norm <= 0:
            return []
        q = q / norm
        with self._lock:
            self._load_locked()
            if q.size != self.dim:
                return []
            if self._usearch is not None and len(self._key_to_id) > 0:
                try:
                    matches = self._usearch.search(q, min(max(1, limit), len(self._key_to_id)))
                    out: list[tuple[str, float]] = []
                    for m in matches:
                        item_id = self._key_to_id.get(int(m.key))
                        if item_id is not None:
                            out.append((item_id, float(1.0 - float(m.distance))))
                    out.sort(key=lambda x: x[1], reverse=True)
                    return out[:limit]
                except Exception:
                    pass
            if not self._vectors:
                return []
            ids = list(self._vectors.keys())
            mat = np.stack([self._vectors[i] for i in ids], axis=0)
            sims = mat @ q
            order = np.argsort(-sims)[:limit]
            return [(ids[int(idx)], float(sims[int(idx)])) for idx in order]

    def count(self) -> int:
        with self._lock:
            self._load_locked()
            return len(self._vectors)

    def purge_files(self) -> None:
        with self._lock:
            self._release_handles_locked()
            self._vectors.clear()
            self._key_to_id.clear()
            self._loaded = False
            for p in (self.vec_path, self.usearch_path, self.meta_path):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass


class VectorIndexManager:
    """Manages per-owner isolated vector indices."""

    def __init__(self, data_dir: Path) -> None:
        self.base_dir = data_dir / "ai_index"
        self._lock = threading.Lock()
        self._indices: dict[tuple[int, str], OwnerVectorIndex] = {}

    def get(self, owner_id: int, namespace: str = "media", dim: int = 128) -> OwnerVectorIndex:
        key = (int(owner_id), namespace)
        with self._lock:
            idx = self._indices.get(key)
            if idx is None:
                idx = OwnerVectorIndex(self.base_dir, int(owner_id), namespace=namespace, dim=dim)
                self._indices[key] = idx
            return idx

    def unload_owner(self, owner_id: int) -> None:
        with self._lock:
            keys = [k for k in self._indices if k[0] == int(owner_id)]
            for k in keys:
                self._indices[k].unload()

    def unload_all(self) -> None:
        with self._lock:
            for idx in self._indices.values():
                idx.unload()
            self._indices.clear()

    def remove_media(self, owner_id: int, media_id: str) -> None:
        for ns in ("media", "visual", "semantic"):
            idx = self.get(owner_id, namespace=ns)
            idx.remove(media_id, persist=True)

    def purge_owner(self, owner_id: int) -> None:
        with self._lock:
            keys = [k for k in self._indices if k[0] == int(owner_id)]
            for k in keys:
                self._indices.pop(k).purge_files()
        owner_dir = self.base_dir / str(int(owner_id))
        if owner_dir.exists():
            for child in owner_dir.iterdir():
                try:
                    child.unlink(missing_ok=True)
                except OSError:
                    pass
            try:
                owner_dir.rmdir()
            except OSError:
                pass
