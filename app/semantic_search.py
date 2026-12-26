"""Decoupled background semantic search service (ml-svc adapter + per-user SQLite vectors).

Design guarantees:
- Zero overhead when VAULTPLAY_ML_SVC_URL is unset.
- Event-driven background worker: sleeps indefinitely when idle (zero idle CPU/DB polling).
- Strict per-user isolation: every similarity query filters WHERE owner_user_id = ?.
- Short timeout + circuit breaker: if ml-svc is unreachable, search falls back silently
  and instantaneously to lexical search.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import struct
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .auth import utc_now_iso
from .config import Settings
from .crypto import VaultCryptoError, decrypt_all
from .db import db_conn
from .ingest import asset_path

logger = logging.getLogger("vaultplay.semantic")

HttpClientFn = Callable[[str, dict[str, Any], dict[str, str], float], dict[str, Any]]


def _pack_vector(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *(float(x) for x in vec))


def _unpack_vector(blob: bytes, dim: int) -> tuple[float, ...]:
    if dim <= 0 or len(blob) != dim * 4:
        return ()
    return struct.unpack(f"<{dim}f", blob)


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
    body = json.dumps(payload).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **headers}
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw)


class SemanticSearchService:
    """Client + per-user SQLite vector store + event-driven background indexer."""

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

    def index_media_item(self, media_id: str) -> bool:
        """Index one media item using its encrypted moving preview / thumb + metadata."""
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

        # Reuse existing length-adaptive moving preview thumbnail (or still thumb) for multimodal video/image.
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
        """Clear existing embeddings and wake background worker to re-index."""
        with db_conn(self.settings.db_path) as con:
            cur = con.execute("DELETE FROM media_embeddings")
            cleared = int(cur.rowcount or 0)
        self.notify()
        return cleared

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            # Sleep completely idle until notified (zero idle CPU or DB polling).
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
        """Return [(media_id, score), ...] strictly scoped to owner_id."""
        clean_q = (query or "").strip()
        if not clean_q or not self.enabled or self._breaker_open():
            return []
        res = self._call_embed({"kind": "query", "text": clean_q}, timeout=2.5)
        if res is None:
            return []
        q_vec, _ = res
        q_dim = len(q_vec)

        with db_conn(self.settings.db_path) as con:
            rows = con.execute(
                "SELECT e.media_id, e.dim, e.vector "
                "FROM media_embeddings e "
                "JOIN media_items m ON m.id = e.media_id "
                "WHERE e.owner_user_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL",
                (owner_id, owner_id),
            ).fetchall()

        scored: list[tuple[str, float]] = []
        for r in rows:
            dim = int(r["dim"])
            if dim != q_dim:
                continue
            vec = _unpack_vector(bytes(r["vector"]), dim)
            score = _cosine_similarity(q_vec, vec)
            if score >= min_score:
                scored.append((str(r["media_id"]), score))

        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:top_k]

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
        }
