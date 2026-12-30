"""Asynchronous multimodal semantic search integration (ml-svc) for KeepPlay.

Design guarantees:
- Strictly optional: if VAULTPLAY_ML_SVC_URL is empty, indexing and semantic queries
  are completely idle (zero background threads, zero HTTP calls) and search falls back
  to instant SQLite title/channel search.
- Strict per-user isolation: every embedding row stores owner_user_id and every query
  joins media_items with WHERE owner_user_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL.
  The in-memory VectorIndex maintains a completely separate bucket per owner_user_id.
- Lazy-loaded VectorIndex: 0 idle RAM when unused; loads an owner's L2-normalized float32
  matrix on first search, uses numpy BLAS dot product + argpartition top-k when numpy is
  installed (pure-Python fallback otherwise), and stays in sync on upsert/delete/restore/reindex.
- Circuit breaker: 3 consecutive failures open the breaker for 30s so ml-svc downtime
  never slows down or breaks the app.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import sqlite3
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

try:
    import numpy as np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - pure-Python fallback
    np = None  # type: ignore[assignment]

from .auth import utc_now_iso
from .config import Settings
from .crypto import VaultCryptoError, decrypt_all
from .db import db_conn
from .ingest import asset_path

logger = logging.getLogger("vaultplay.semantic")

HttpClientFn = Callable[[str, dict[str, Any], dict[str, str], float], dict[str, Any]]
MAX_ML_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap


def _pack_vector(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack_vector(blob: bytes, dim: int) -> tuple[float, ...]:
    if dim <= 0 or len(blob) != dim * 4:
        return ()
    return struct.unpack(f"<{dim}f", blob)


def _normalize_py(vec: list[float] | tuple[float, ...]) -> tuple[float, ...] | None:
    norm_sq = sum(x * x for x in vec)
    if norm_sq <= 1e-24:
        return None
    inv = 1.0 / math.sqrt(norm_sq)
    return tuple(x * inv for x in vec)


def _cosine_similarity(a: tuple[float, ...] | list[float], b: tuple[float, ...] | list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    denom = math.sqrt(na) * math.sqrt(nb)
    if denom <= 1e-12:
        return 0.0
    return dot / denom


def _default_http_post(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> dict[str, Any]:
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme or "").lower() not in ("http", "https"):
        raise ValueError("ml-svc URL은 http:// 또는 https:// 스킴만 허용됩니다.")
    body = json.dumps(payload).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **headers}
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw_bytes = resp.read(MAX_ML_RESPONSE_BYTES + 1)
        if len(raw_bytes) > MAX_ML_RESPONSE_BYTES:
            raise ValueError("ml-svc 응답 크기가 허용 한도(2MB)를 초과했습니다.")
        return json.loads(raw_bytes.decode("utf-8"))


class _OwnerVectorBucket:
    """Contiguous L2-normalized vector storage for a single owner_user_id."""

    def __init__(self, dim: int, *, use_numpy: bool) -> None:
        self.dim = dim
        self.use_numpy = bool(use_numpy and np is not None)
        self.ids: list[str] = []
        self.id_to_pos: dict[str, int] = {}
        self.count = 0
        if self.use_numpy:
            self._cap = 16
            self.matrix: Any = np.empty((self._cap, dim), dtype=np.float32)
            self.vectors: list[tuple[float, ...]] = []
        else:
            self._cap = 0
            self.matrix = None
            self.vectors = []

    def _ensure_cap(self, needed: int) -> None:
        if not self.use_numpy or needed <= self._cap:
            return
        new_cap = max(needed, self._cap * 2)
        grown = np.empty((new_cap, self.dim), dtype=np.float32)
        if self.count > 0:
            grown[: self.count] = self.matrix[: self.count]
        self.matrix = grown
        self._cap = new_cap

    def upsert(self, media_id: str, vec: list[float] | tuple[float, ...]) -> bool:
        """Insert or update one normalized vector. Returns False if dim mismatch."""
        if len(vec) != self.dim:
            return False
        if self.use_numpy:
            arr = np.asarray(vec, dtype=np.float32)
            norm = float(np.linalg.norm(arr))
            if norm <= 1e-12 or not math.isfinite(norm):
                self.remove(media_id)
                return True
            arr = arr / np.float32(norm)
            pos = self.id_to_pos.get(media_id)
            if pos is not None:
                self.matrix[pos] = arr
                return True
            self._ensure_cap(self.count + 1)
            pos = self.count
            self.matrix[pos] = arr
            self.ids.append(media_id)
            self.id_to_pos[media_id] = pos
            self.count += 1
            return True

        normed = _normalize_py(vec)
        if normed is None:
            self.remove(media_id)
            return True
        pos = self.id_to_pos.get(media_id)
        if pos is not None:
            self.vectors[pos] = normed
            return True
        pos = self.count
        self.vectors.append(normed)
        self.ids.append(media_id)
        self.id_to_pos[media_id] = pos
        self.count += 1
        return True

    def remove(self, media_id: str) -> None:
        pos = self.id_to_pos.pop(media_id, None)
        if pos is None:
            return
        last = self.count - 1
        if pos != last:
            moved_id = self.ids[last]
            self.ids[pos] = moved_id
            self.id_to_pos[moved_id] = pos
            if self.use_numpy:
                self.matrix[pos] = self.matrix[last]
            else:
                self.vectors[pos] = self.vectors[last]
        self.ids.pop()
        if not self.use_numpy:
            self.vectors.pop()
        self.count = last

    def search(
        self,
        q_vec: list[float] | tuple[float, ...],
        *,
        top_k: int,
        min_score: float,
    ) -> list[tuple[str, float]]:
        if self.count == 0 or len(q_vec) != self.dim or top_k <= 0:
            return []
        if self.use_numpy:
            q_arr = np.asarray(q_vec, dtype=np.float32)
            q_norm = float(np.linalg.norm(q_arr))
            if q_norm <= 1e-12 or not math.isfinite(q_norm):
                return []
            q_arr = q_arr / np.float32(q_norm)
            scores = self.matrix[: self.count] @ q_arr
            qualifying = np.flatnonzero(scores >= np.float32(min_score))
            if qualifying.size == 0:
                return []
            if qualifying.size > top_k:
                q_scores = scores[qualifying]
                part_idx = np.argpartition(q_scores, -top_k)[-top_k:]
                top_indices = qualifying[part_idx]
            else:
                top_indices = qualifying
            order = np.argsort(scores[top_indices])[::-1]
            ordered = top_indices[order]
            return [(self.ids[int(i)], float(scores[int(i)])) for i in ordered]

        q_normed = _normalize_py(q_vec)
        if q_normed is None:
            return []
        scored: list[tuple[str, float]] = []
        for idx in range(self.count):
            dot = sum(a * b for a, b in zip(q_normed, self.vectors[idx]))
            if dot >= min_score:
                scored.append((self.ids[idx], dot))
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:top_k]


class VectorIndex:
    """Thread-safe, strictly per-owner isolated, lazy-loaded in-memory vector index."""

    def __init__(self, *, use_numpy: bool | None = None) -> None:
        self._use_numpy = (np is not None) if use_numpy is None else bool(use_numpy and np is not None)
        self._lock = threading.RLock()
        self._buckets: dict[int, _OwnerVectorBucket | None] = {}

    @property
    def backend(self) -> str:
        return "numpy" if self._use_numpy else "python"

    def is_loaded(self, owner_id: int) -> bool:
        with self._lock:
            return owner_id in self._buckets

    def load_owner_rows(
        self,
        owner_id: int,
        rows: list[tuple[str, int, bytes]],
    ) -> _OwnerVectorBucket | None:
        """Build an owner's bucket from raw (media_id, dim, vector_blob) rows."""
        if not rows:
            with self._lock:
                self._buckets[owner_id] = None
            return None

        # Choose the most recent/common positive dimension; ignore mismatched legacy blobs.
        dim = int(rows[0][1])
        if dim <= 0:
            with self._lock:
                self._buckets[owner_id] = None
            return None

        valid_ids: list[str] = []
        valid_blobs: list[bytes] = []
        expected_len = dim * 4
        for mid, rdim, blob in rows:
            if int(rdim) == dim and len(blob) == expected_len:
                valid_ids.append(str(mid))
                valid_blobs.append(blob)

        if not valid_ids:
            with self._lock:
                self._buckets[owner_id] = None
            return None

        bucket = _OwnerVectorBucket(dim, use_numpy=self._use_numpy)
        if bucket.use_numpy:
            joined = b"".join(valid_blobs)
            raw_mat = np.frombuffer(joined, dtype="<f4").reshape(len(valid_ids), dim).astype(np.float32, copy=True)
            norms = np.linalg.norm(raw_mat, axis=1)
            mask = np.isfinite(norms) & (norms > 1e-12)
            kept_mat = raw_mat[mask]
            kept_norms = norms[mask][:, np.newaxis]
            kept_mat /= kept_norms
            kept_ids = [mid for mid, ok in zip(valid_ids, mask.tolist()) if ok]
            n = len(kept_ids)
            bucket._cap = max(16, n)
            bucket.matrix = np.empty((bucket._cap, dim), dtype=np.float32)
            if n > 0:
                bucket.matrix[:n] = kept_mat
            bucket.ids = kept_ids
            bucket.id_to_pos = {mid: i for i, mid in enumerate(kept_ids)}
            bucket.count = n
        else:
            for mid, blob in zip(valid_ids, valid_blobs):
                vec = _unpack_vector(blob, dim)
                if vec:
                    bucket.upsert(mid, vec)

        with self._lock:
            self._buckets[owner_id] = bucket
        return bucket

    def upsert(self, owner_id: int, media_id: str, vec: list[float] | tuple[float, ...]) -> None:
        """Incrementally update an owner's bucket ONLY if it is already loaded in memory."""
        with self._lock:
            if owner_id not in self._buckets:
                return
            bucket = self._buckets[owner_id]
            if bucket is None:
                bucket = _OwnerVectorBucket(len(vec), use_numpy=self._use_numpy)
                self._buckets[owner_id] = bucket
            if not bucket.upsert(media_id, vec):
                # Dimension changed (e.g., new ml-svc model) -> reload lazily on next search.
                self._buckets.pop(owner_id, None)

    def remove(self, owner_id: int, media_id: str) -> None:
        with self._lock:
            bucket = self._buckets.get(owner_id)
            if bucket is not None:
                bucket.remove(media_id)

    def invalidate_owner(self, owner_id: int) -> None:
        with self._lock:
            self._buckets.pop(owner_id, None)

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()

    def search(
        self,
        owner_id: int,
        q_vec: list[float] | tuple[float, ...],
        *,
        top_k: int = 50,
        min_score: float = 0.25,
        loader: Callable[[int], list[tuple[str, int, bytes]]] | None = None,
    ) -> list[tuple[str, float]]:
        with self._lock:
            loaded = owner_id in self._buckets
            bucket = self._buckets.get(owner_id)
        if not loaded and loader is not None:
            rows = loader(owner_id)
            bucket = self.load_owner_rows(owner_id, rows)
        with self._lock:
            bucket = self._buckets.get(owner_id)
            if bucket is None:
                return []
            return bucket.search(q_vec, top_k=top_k, min_score=min_score)


class SemanticSearchService:
    """Client + per-user SQLite vector store + lazy in-memory VectorIndex + background indexer."""

    def __init__(
        self,
        settings: Settings,
        master_key: bytes | None,
        *,
        http_client: HttpClientFn | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.settings = settings
        self.master_key = master_key
        self._http_post = http_client or _default_http_post
        self._now_fn = now_fn or time.monotonic
        self._lock = threading.Lock()
        self._fail_count = 0
        self._breaker_until = 0.0
        self._last_healthy: bool | None = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.vector_index = VectorIndex()

    @property
    def enabled(self) -> bool:
        return bool((self.settings.ml_svc_url or "").strip())

    def set_master_key(self, master_key: bytes) -> None:
        self.master_key = master_key
        self.notify()

    def set_http_client(self, client: HttpClientFn | None) -> None:
        self._http_post = client or _default_http_post

    def start(self) -> None:
        if not self.enabled:
            return
        self._stop.clear()
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="keepplay-semantic-indexer",
                daemon=True,
            )
            self._thread.start()
            self._wake.set()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def notify(self) -> None:
        if self.enabled:
            self._wake.set()

    def remove_media(self, owner_id: int, media_id: str) -> None:
        """Remove a media item from owner_id's vector bucket and its SQLite embedding row.

        Deleting the SQLite row matters for overwrite edits: the background indexer
        skips items that already have an embedding, so a stale pre-edit CLIP vector
        would otherwise survive. Missing DB/table is tolerated.
        """
        self.vector_index.remove(owner_id, media_id)
        try:
            with db_conn(self.settings.db_path) as con:
                con.execute(
                    "DELETE FROM media_embeddings WHERE media_id = ? AND owner_user_id = ?",
                    (str(media_id), int(owner_id)),
                )
        except (sqlite3.Error, OSError):
            logger.debug("media_embeddings cleanup skipped for %s", media_id, exc_info=True)

    def invalidate_owner(self, owner_id: int) -> None:
        """Drop owner_id's cached vector bucket so the next search reloads from SQLite."""
        self.vector_index.invalidate_owner(owner_id)

    def _headers(self) -> dict[str, str]:
        tok = (self.settings.ml_svc_token or "").strip()
        return {"Authorization": f"Bearer {tok}"} if tok else {}

    def _breaker_open(self) -> bool:
        with self._lock:
            return self._now_fn() < self._breaker_until

    def _record_success(self) -> None:
        with self._lock:
            self._fail_count = 0
            self._breaker_until = 0.0
            self._last_healthy = True

    def _record_failure(self) -> None:
        with self._lock:
            self._fail_count += 1
            self._last_healthy = False
            if self._fail_count >= 3:
                self._breaker_until = self._now_fn() + 30.0

    def _call_embed(self, payload: dict[str, Any], *, timeout: float = 2.5) -> tuple[list[float], str] | None:
        if not self.enabled or self._breaker_open():
            return None
        base = self.settings.ml_svc_url.rstrip("/")
        headers = self._headers()
        for endpoint in ("/v1/embed", "/embed"):
            try:
                data = self._http_post(f"{base}{endpoint}", payload, headers, timeout)
                vec = data.get("vector") or data.get("embedding")
                if isinstance(vec, list) and len(vec) >= 4:
                    floats = [float(x) for x in vec]
                    if all(math.isfinite(x) for x in floats):
                        self._record_success()
                        model = str(data.get("model") or "ml-svc")[:80]
                        return floats, model
            except urllib.error.HTTPError as exc:
                if exc.code == 404 and endpoint == "/v1/embed":
                    continue
                self._record_failure()
                return None
            except Exception:
                self._record_failure()
                return None
        self._record_failure()
        return None

    def _load_owner_vectors_from_db(self, owner_id: int) -> list[tuple[str, int, bytes]]:
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT e.media_id, e.dim, e.vector "
                "FROM media_embeddings e "
                "JOIN media_items m ON m.id = e.media_id "
                "WHERE e.owner_user_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL "
                "ORDER BY e.updated_at DESC",
                (owner_id, owner_id),
            ).fetchall()
        return [(str(r["media_id"]), int(r["dim"]), bytes(r["vector"])) for r in rows]

    def index_media_item(self, media_id: str) -> bool:
        """Index one media item using its encrypted moving preview / thumb + metadata."""
        from .adaptive_controller import slot as _kp_slot
        with _kp_slot("embedding", interactive=False):
            if not self.enabled or self.master_key is None:
                return False
            with db_conn(self.settings.db_path) as con:
                row = con.execute(
                    "SELECT id, owner_id, title, channel, description, mime_type, "
                    "preview_asset_id, thumb_asset_id "
                    "FROM media_items WHERE id = ? AND deleted_at IS NULL",
                    (media_id,),
                ).fetchone()
            if row is None:
                return False

            owner_id = int(row["owner_id"])
            mime = str(row["mime_type"] or "")
            text_parts = [str(row["title"] or ""), str(row["channel"] or ""), str(row["description"] or "")]
            text_summary = " ".join(p.strip() for p in text_parts if p and p.strip())[:1000]

            payload: dict[str, Any] = {
                "kind": "audio" if mime.startswith("audio/") else ("image" if mime.startswith("image/") else "video"),
                "text": text_summary,
            }

            preview_aid = str(row["preview_asset_id"] or "")
            thumb_aid = str(row["thumb_asset_id"] or "")
            chosen_aid = preview_aid or thumb_aid
            if chosen_aid and not mime.startswith("audio/"):
                enc_path = asset_path(self.settings.vault_dir, chosen_aid)
                if enc_path.exists():
                    try:
                        raw_bytes = decrypt_all(enc_path, self.master_key, owner_id, chosen_aid)
                        if raw_bytes and len(raw_bytes) <= 4 * 1024 * 1024:
                            payload["media_b64"] = base64.b64encode(raw_bytes).decode("ascii")
                            payload["media_kind"] = "preview" if chosen_aid == preview_aid else "thumb"
                    except VaultCryptoError:
                        pass

            res = self._call_embed(payload, timeout=10.0)
            if res is None:
                return False
            vec, model = res
            blob = _pack_vector(vec)
            now = utc_now_iso()
            with db_conn(self.settings.db_path) as con:
                con.execute(
                    "INSERT INTO media_embeddings (media_id, owner_user_id, model, dim, vector, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(media_id) DO UPDATE SET "
                    "owner_user_id = excluded.owner_user_id, model = excluded.model, "
                    "dim = excluded.dim, vector = excluded.vector, updated_at = excluded.updated_at",
                    (media_id, owner_id, model, len(vec), blob, now),
                )
            self.vector_index.upsert(owner_id, media_id, vec)
            return True

    def index_pending_once(self, batch_size: int = 20) -> int:
        """Index up to batch_size unindexed items; returns number indexed."""
        if not self.enabled or self.master_key is None or self._breaker_open():
            return 0
        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT m.id FROM media_items m "
                "LEFT JOIN media_embeddings e ON e.media_id = m.id "
                "WHERE e.media_id IS NULL AND m.deleted_at IS NULL "
                "ORDER BY m.ingested_at DESC LIMIT ?",
                (batch_size,),
            ).fetchall()
        count = 0
        for r in rows:
            if self._stop.is_set() or self._breaker_open():
                break
            if self.index_media_item(str(r["id"])):
                count += 1
        return count

    def reindex_all(self) -> int:
        """Clear existing embeddings + in-memory index and wake background worker to re-index."""
        with db_conn(self.settings.db_path) as con:
            cur = con.execute("DELETE FROM media_embeddings")
            cleared = int(cur.rowcount or 0)
        self.vector_index.clear()
        self.notify()
        return cleared

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait()
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                while not self._stop.is_set():
                    indexed = self.index_pending_once(batch_size=10)
                    if indexed == 0:
                        break
            except Exception:
                logger.exception("Unhandled error in semantic indexer")

    def search_similar(
        self,
        owner_id: int,
        query: str,
        *,
        top_k: int = 50,
        min_score: float = 0.25,
    ) -> list[tuple[str, float]]:
        """Return [(media_id, score), ...] strictly scoped to owner_id via per-owner VectorIndex."""
        clean_q = (query or "").strip()
        if not clean_q or not self.enabled or self._breaker_open():
            return []
        res = self._call_embed({"kind": "query", "text": clean_q}, timeout=2.5)
        if res is None:
            return []
        q_vec, _ = res
        return self.vector_index.search(
            owner_id,
            q_vec,
            top_k=top_k,
            min_score=min_score,
            loader=self._load_owner_vectors_from_db,
        )

    def get_status(self, owner_id: int | None = None) -> dict[str, Any]:
        with db_conn(self.settings.db_path) as con:
            if owner_id is not None:
                indexed = int(
                    con.execute(
                        "SELECT COUNT(*) FROM media_embeddings WHERE owner_user_id = ?",
                        (owner_id,),
                    ).fetchone()[0]
                )
                total = int(
                    con.execute(
                        "SELECT COUNT(*) FROM media_items WHERE owner_id = ? AND deleted_at IS NULL",
                        (owner_id,),
                    ).fetchone()[0]
                )
            else:
                indexed = int(con.execute("SELECT COUNT(*) FROM media_embeddings").fetchone()[0])
                total = int(
                    con.execute(
                        "SELECT COUNT(*) FROM media_items WHERE deleted_at IS NULL"
                    ).fetchone()[0]
                )
        healthy = bool(self.enabled and not self._breaker_open() and self._last_healthy is not False)
        return {
            "enabled": self.enabled,
            "healthy": healthy,
            "indexed_count": indexed,
            "total_count": total,
            "vector_backend": self.vector_index.backend,
        }
