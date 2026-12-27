"""Local visual fingerprints for "similar videos" (v1.2.1.2).

Why this exists: semantic CLIP embeddings live in media_embeddings only when the
optional ml-svc is configured, and the similar endpoint read a non-existent
"embedding" column, so similarity silently fell back to metadata (kind, aspect,
duration). This module builds a small cross-platform fingerprint from each item's
already-generated thumbnail using Pillow only, caches it in media_visual_features,
and compares fingerprints with cosine similarity.

Fingerprint layout (unit-normalized float32):
- 4x4 grid of mean RGB (48 values): coarse color layout / composition.
- 4x4 grid of luma standard deviation (16 values): where detail/texture sits.
- 64-bit difference hash as +/-1 bits (64 values): structure independent of color.
"""

from __future__ import annotations

import io
import math
import struct
import threading
from pathlib import Path
from typing import Any

from PIL import Image

from .auth import utc_now_iso
from .crypto import VaultCryptoError, decrypt_all
from .db import db_conn
from .ingest import asset_path

VISUAL_MODEL = "kp-thumb-v1"
GRID = 4
DHASH_W, DHASH_H = 9, 8
FEATURE_DIM = GRID * GRID * 3 + GRID * GRID + (DHASH_W - 1) * DHASH_H

# Weights inside the fingerprint; color layout dominates, structure refines.
_W_COLOR = 1.0
_W_TEXTURE = 0.6
_W_DHASH = 0.8

_COMPUTE_LOCK = threading.Lock()


def pack_vector(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_vector(blob: bytes) -> tuple[float, ...]:
    dim = len(blob) // 4
    return struct.unpack(f"<{dim}f", blob[: dim * 4])


def compute_fingerprint(image_bytes: bytes) -> list[float] | None:
    """Return a unit-length fingerprint for encoded image bytes, or None if undecodable."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            im.draft("RGB", (128, 128))
            rgb = im.convert("RGB")
    except Exception:
        return None

    small = rgb.resize((GRID * 8, GRID * 8), Image.Resampling.BILINEAR)
    px = small.load()
    cell = 8
    colors: list[float] = []
    textures: list[float] = []
    for gy in range(GRID):
        for gx in range(GRID):
            rs = gs = bs = 0.0
            lumas: list[float] = []
            for y in range(gy * cell, (gy + 1) * cell):
                for x in range(gx * cell, (gx + 1) * cell):
                    r, g, b = px[x, y]
                    rs += r
                    gs += g
                    bs += b
                    lumas.append(0.299 * r + 0.587 * g + 0.114 * b)
            n = float(cell * cell)
            colors.extend([(rs / n) / 255.0, (gs / n) / 255.0, (bs / n) / 255.0])
            mean = sum(lumas) / n
            var = sum((v - mean) ** 2 for v in lumas) / n
            textures.append(math.sqrt(var) / 128.0)

    gray = rgb.convert("L").resize((DHASH_W, DHASH_H), Image.Resampling.BILINEAR)
    gp = gray.load()
    bits: list[float] = []
    for y in range(DHASH_H):
        for x in range(DHASH_W - 1):
            bits.append(1.0 if gp[x, y] > gp[x + 1, y] else -1.0)

    vec = (
        [c * _W_COLOR for c in _center(colors)]
        + [t * _W_TEXTURE for t in _center(textures)]
        + [b * _W_DHASH / math.sqrt(len(bits)) for b in bits]
    )
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-9:
        return None
    return [v / norm for v in vec]


def _center(values: list[float]) -> list[float]:
    """Remove the mean so flat brightness/color shifts do not dominate cosine."""
    if not values:
        return values
    mean = sum(values) / len(values)
    return [v - mean for v in values]


def cosine(a: tuple[float, ...] | list[float], b: tuple[float, ...] | list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-9 or nb <= 1e-9:
        return 0.0
    return dot / (na * nb)


def _fingerprint_source_asset(row: Any) -> str:
    thumb = str(row["thumb_asset_id"] or "")
    if thumb:
        return thumb
    mime = str(row["mime_type"] or "")
    if mime.startswith("image/"):
        return str(row["video_asset_id"] or "")
    return ""


def load_visual_features(
    db_path: Path,
    vault_dir: Path,
    master_key: bytes,
    owner_id: int,
    rows: list[Any],
    *,
    max_new: int = 20000,
) -> dict[str, tuple[float, ...]]:
    """Return {media_id: fingerprint} for rows, computing and caching up to max_new missing ones.

    Cached rows are reused only while the thumbnail asset id is unchanged, so edits
    that replace the poster automatically refresh the fingerprint.
    """
    wanted: dict[str, str] = {}
    for r in rows:
        aid = _fingerprint_source_asset(r)
        if aid:
            wanted[str(r["id"])] = aid
    if not wanted:
        return {}

    cached: dict[str, tuple[float, ...]] = {}
    with db_conn(db_path) as con:
        for fr in con.execute(
            "SELECT media_id, thumb_asset_id, vector FROM media_visual_features "
            "WHERE owner_id = ? AND model = ?",
            (owner_id, VISUAL_MODEL),
        ).fetchall():
            mid = str(fr["media_id"])
            if wanted.get(mid) == str(fr["thumb_asset_id"]):
                cached[mid] = unpack_vector(bytes(fr["vector"]))

    missing = [mid for mid in wanted if mid not in cached]
    if not missing:
        return cached

    computed: list[tuple[str, str, bytes, str]] = []
    now = utc_now_iso()
    with _COMPUTE_LOCK:
        for mid in missing[:max_new]:
            aid = wanted[mid]
            path = asset_path(vault_dir, aid)
            if not path.exists():
                continue
            try:
                raw = decrypt_all(path, master_key, owner_id, aid)
            except (VaultCryptoError, OSError):
                continue
            vec = compute_fingerprint(raw)
            if vec is None:
                continue
            cached[mid] = tuple(vec)
            computed.append((mid, aid, pack_vector(vec), now))
        if computed:
            with db_conn(db_path) as con:
                con.executemany(
                    "INSERT INTO media_visual_features (media_id, owner_id, model, thumb_asset_id, vector, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(media_id) DO UPDATE SET owner_id = excluded.owner_id, model = excluded.model, "
                    "thumb_asset_id = excluded.thumb_asset_id, vector = excluded.vector, updated_at = excluded.updated_at",
                    [(mid, owner_id, VISUAL_MODEL, aid, blob, ts) for mid, aid, blob, ts in computed],
                )
    return cached
