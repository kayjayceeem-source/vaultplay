"""Smart OCR engine (clean-room Immich v4.0.1 2-stage pipeline + Kaycee Smart OCR rule).

- Default mode 'smart': auto-runs on photos/images; skips videos by default (on-demand via API).
- Modes: 'smart' (default), 'off' (opt-out), 'all' (photos + video thumbnails/keyframes).
- 2-stage skip: detect boxes (min_detection_score=0.5) -> if 0 boxes, skip recognition immediately!
- Recognition filter: keep lines with score > min_recognition_score (default 0.8), max_resolution=736, skip <32px.
- 2-char overlapping Korean/CJK bigrams indexed into SQLite FTS5 so 2-char Korean queries ("제주", "카페") match cleanly.
- Permissive OSS only: RapidOCR (Apache-2.0) + PP-OCRv5 / korean_PP-OCRv5_rec_mobile (Apache-2.0) when installed.
"""

from __future__ import annotations

import io
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from PIL import Image

from .auth import utc_now_iso
from .db import db_conn

MAX_IMAGE_PIXELS = 80_000_000
MIN_IMAGE_EDGE = 32

_TOKEN_RE = re.compile(r"[0-9A-Za-z\uAC00-\uD7A3\u3040-\u30FF\u4E00-\u9FFF]+")
_HANGUL_CJK_RE = re.compile(r"[\uAC00-\uD7A3\u3040-\u30FF\u4E00-\u9FFF]")


def korean_bigrams(text: str) -> str:
    """Generate 2-char overlapping bigrams for Korean/CJK tokens so SQLite FTS5 matches 2-char queries."""
    if not text:
        return ""
    out: list[str] = []
    seen: set[str] = set()
    for tok in _TOKEN_RE.findall(text.lower()):
        if tok not in seen:
            out.append(tok)
            seen.add(tok)
        if _HANGUL_CJK_RE.search(tok) and len(tok) >= 2:
            for i in range(len(tok) - 1):
                bg = tok[i : i + 2]
                if bg not in seen:
                    out.append(bg)
                    seen.add(bg)
    return " ".join(out)


def _fts_query_terms(query: str) -> str:
    """Build safe FTS5 MATCH expression combining raw tokens and 2-char Korean bigrams."""
    tokens = _TOKEN_RE.findall(query.lower())
    if not tokens:
        return ""
    clauses: list[str] = []
    for tok in tokens[:8]:
        safe = tok.replace('"', "")
        if not safe:
            continue
        if _HANGUL_CJK_RE.search(safe) and len(safe) >= 2:
            bgs = [safe[i : i + 2] for i in range(len(safe) - 1)]
            # Match every overlapping bigram for exact Korean substring precision
            sub = " AND ".join(f'"{bg}"' for bg in bgs[:8])
            clauses.append(f"({sub})")
        else:
            clauses.append(f'"{safe}"*')
    return " AND ".join(clauses)


@dataclass
class OcrDetectionBox:
    box: tuple[float, float, float, float]
    score: float


@dataclass
class OcrRecognitionLine:
    text: str
    score: float


class OcrBackend(Protocol):
    def detect_boxes(self, image: Image.Image) -> list[OcrDetectionBox]: ...
    def recognize_boxes(self, image: Image.Image, boxes: list[OcrDetectionBox]) -> list[OcrRecognitionLine]: ...
    def unload(self) -> None: ...


class RapidOcrBackend:
    """Optional RapidOCR (Apache-2.0) adapter using ONNX Runtime; gracefully degrades if uninstalled."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._engine: Any = None
        self._available: bool | None = None

    @property
    def available(self) -> bool:
        if self._available is None:
            try:
                import rapidocr_onnxruntime  # type: ignore[import-not-found] # noqa: F401
                self._available = True
            except Exception:
                try:
                    import rapidocr  # type: ignore[import-not-found] # noqa: F401
                    self._available = True
                except Exception:
                    self._available = False
        return bool(self._available)

    def _ensure_engine(self) -> Any:
        if self._engine is not None:
            return self._engine
        with self._lock:
            if self._engine is not None:
                return self._engine
            try:
                from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
                self._engine = RapidOCR()
            except Exception:
                try:
                    from rapidocr import RapidOCR  # type: ignore[import-not-found]
                    self._engine = RapidOCR()
                except Exception:
                    self._engine = None
            return self._engine

    def detect_boxes(self, image: Image.Image) -> list[OcrDetectionBox]:
        eng = self._ensure_engine()
        if eng is None:
            return []
        import numpy as np
        arr = np.asarray(image.convert("RGB"))
        res, _ = eng(arr, use_det=True, use_cls=False, use_rec=False)
        if not res:
            return []
        boxes: list[OcrDetectionBox] = []
        for item in res:
            try:
                pts = item[0] if isinstance(item, (list, tuple)) and len(item) >= 1 else item
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                boxes.append(OcrDetectionBox(box=(min(xs), min(ys), max(xs), max(ys)), score=0.9))
            except Exception:
                continue
        return boxes

    def recognize_boxes(self, image: Image.Image, boxes: list[OcrDetectionBox]) -> list[OcrRecognitionLine]:
        eng = self._ensure_engine()
        if eng is None or not boxes:
            return []
        import numpy as np
        arr = np.asarray(image.convert("RGB"))
        res, _ = eng(arr, use_det=True, use_cls=False, use_rec=True)
        if not res:
            return []
        lines: list[OcrRecognitionLine] = []
        for item in res:
            if isinstance(item, (list, tuple)) and len(item) >= 3:
                txt = str(item[1] or "").strip()
                try:
                    sc = float(item[2])
                except (TypeError, ValueError):
                    sc = 0.0
                if txt:
                    lines.append(OcrRecognitionLine(text=txt, score=sc))
        return lines

    def unload(self) -> None:
        with self._lock:
            self._engine = None


@dataclass
class SmartOcrResult:
    text: str
    box_count: int
    status: str  # 'done' | 'empty' | 'skipped' | 'error'
    recognition_skipped: bool = False


def run_smart_ocr_on_image_bytes(
    image_bytes: bytes,
    backend: OcrBackend,
    *,
    min_detection_score: float = 0.5,
    min_recognition_score: float = 0.8,
    max_resolution: int = 736,
) -> SmartOcrResult:
    """Run 2-stage Smart OCR with 80MP cap, <32px skip, short-edge resize, and 0-box skip."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            w, h = im.size
            if w * h > MAX_IMAGE_PIXELS:
                return SmartOcrResult(text="", box_count=0, status="skipped", recognition_skipped=True)
            if w < MIN_IMAGE_EDGE or h < MIN_IMAGE_EDGE:
                return SmartOcrResult(text="", box_count=0, status="empty", recognition_skipped=True)
            rgb = im.convert("RGB")
    except Exception:
        return SmartOcrResult(text="", box_count=0, status="error", recognition_skipped=True)

    # Immich v4.0.1 rule: resize only when short edge exceeds max_resolution (default 736)
    short_edge = min(rgb.width, rgb.height)
    if max_resolution > 0 and short_edge > max_resolution:
        scale = max_resolution / float(short_edge)
        new_w = max(MIN_IMAGE_EDGE, int(round(rgb.width * scale)))
        new_h = max(MIN_IMAGE_EDGE, int(round(rgb.height * scale)))
        rgb = rgb.resize((new_w, new_h), Image.Resampling.BILINEAR)

    # Stage 1: Detection
    raw_boxes = backend.detect_boxes(rgb)
    valid_boxes = [
        b for b in raw_boxes
        if b.score >= min_detection_score
        and (b.box[2] - b.box[0]) >= 3.0
        and (b.box[3] - b.box[1]) >= 3.0
    ]
    if not valid_boxes:
        return SmartOcrResult(text="", box_count=0, status="empty", recognition_skipped=True)

    # Stage 2: Recognition (only reached when valid text boxes exist!)
    lines = backend.recognize_boxes(rgb, valid_boxes)
    kept = [
        ln.text.strip()
        for ln in lines
        if ln.text and ln.text.strip() and ln.score > min_recognition_score
    ]
    joined = "\n".join(kept).strip()
    return SmartOcrResult(
        text=joined,
        box_count=len(valid_boxes),
        status="done" if joined else "empty",
        recognition_skipped=False,
    )


def should_auto_ocr(media_type: str, ocr_mode: str) -> bool:
    """Kaycee's Smart OCR policy: photos auto in 'smart', videos skipped by default."""
    mode = (ocr_mode or "smart").strip().lower()
    if mode == "off":
        return False
    if mode == "all":
        return media_type in ("image", "video")
    # Default 'smart': photos only; videos are on-demand
    return media_type == "image"


def upsert_ocr_result(
    db_path: Path,
    owner_id: int,
    media_id: str,
    text: str,
    *,
    box_count: int = 0,
    status: str = "done",
    lang: str = "ko",
    expected_asset_id: str | None = None,
) -> bool:
    """Atomically store OCR text + Korean 2-char bigrams in media_ocr and media_ocr_fts.

    When expected_asset_id is given, the media row is re-checked inside the same
    write transaction (BEGIN IMMEDIATE). If the item was trashed, deleted, or
    overwritten (video_asset_id changed) while OCR was running, nothing is written
    and False is returned, so stale pre-overwrite text can never come back.
    """
    clean_text = (text or "").strip()[:32768]
    bg = korean_bigrams(clean_text)
    now = utc_now_iso()
    with db_conn(db_path) as con:
        if expected_asset_id is not None:
            con.execute("BEGIN IMMEDIATE")
            if not media_source_is_current(con, owner_id, media_id, expected_asset_id):
                return False
        con.execute(
            "INSERT INTO media_ocr(media_id, owner_id, text, bigrams, lang, status, box_count, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(media_id) DO UPDATE SET "
            "  text = excluded.text, bigrams = excluded.bigrams, lang = excluded.lang, "
            "  status = excluded.status, box_count = excluded.box_count, updated_at = excluded.updated_at",
            (media_id, int(owner_id), clean_text, bg, lang, status, int(box_count), now),
        )
        con.execute("DELETE FROM media_ocr_fts WHERE media_id = ?", (media_id,))
        if clean_text:
            con.execute(
                "INSERT INTO media_ocr_fts(media_id, owner_id, text, bigrams) VALUES (?, ?, ?, ?)",
                (media_id, int(owner_id), clean_text, bg),
            )
    return True


def media_source_is_current(con: Any, owner_id: int, media_id: str, expected_asset_id: str) -> bool:
    """True when media_id still belongs to owner_id, is not trashed, and still points at expected_asset_id.

    Call inside the write transaction that stores derived AI data (OCR, faces).
    """
    row = con.execute(
        "SELECT video_asset_id, deleted_at FROM media_items WHERE id = ? AND owner_id = ?",
        (media_id, int(owner_id)),
    ).fetchone()
    if row is None or row["deleted_at"] is not None:
        return False
    return str(row["video_asset_id"] or "") == str(expected_asset_id or "")


def search_ocr(
    db_path: Path,
    owner_id: int,
    query: str,
    *,
    limit: int = 40,
) -> list[dict[str, Any]]:
    """Search OCR FTS5 strictly scoped to owner_id and non-trashed media."""
    fts_expr = _fts_query_terms(query)
    if not fts_expr:
        return []
    with db_conn(db_path) as con:
        try:
            rows = con.execute(
                "SELECT f.media_id, o.text, bm25(media_ocr_fts) AS rank "
                "FROM media_ocr_fts f "
                "JOIN media_ocr o ON o.media_id = f.media_id "
                "JOIN media_items m ON m.id = f.media_id "
                "WHERE media_ocr_fts MATCH ? "
                "  AND m.owner_id = ? "
                "  AND m.deleted_at IS NULL "
                "ORDER BY rank ASC LIMIT ?",
                (fts_expr, int(owner_id), int(limit)),
            ).fetchall()
        except Exception:
            return []
    out: list[dict[str, Any]] = []
    for r in rows:
        txt = str(r["text"] or "")
        snippet = txt[:160] + ("…" if len(txt) > 160 else "")
        out.append({
            "media_id": str(r["media_id"]),
            "snippet": snippet,
            "rank": float(r["rank"]) if r["rank"] is not None else 0.0,
        })
    return out


def purge_media_ocr(db_path: Path, owner_id: int, media_id: str) -> None:
    with db_conn(db_path) as con:
        con.execute("DELETE FROM media_ocr_fts WHERE media_id = ?", (media_id,))
        con.execute("DELETE FROM media_ocr WHERE media_id = ? AND owner_id = ?", (media_id, int(owner_id)))


def purge_owner_ocr(db_path: Path, owner_id: int) -> None:
    with db_conn(db_path) as con:
        con.execute("DELETE FROM media_ocr_fts WHERE owner_id = ?", (int(owner_id),))
        con.execute("DELETE FROM media_ocr WHERE owner_id = ?", (int(owner_id),))
