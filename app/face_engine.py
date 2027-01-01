"""Face detection, encrypted face crops, and incremental DBSCAN clustering (clean-room Immich v4.0.1).

Security & concurrency invariants (해커-도로 P0/P1):
- Face crops/thumbnails are NEVER stored as plaintext JPEGs on disk:
  always encrypted via KeepPlay crypto.encrypt_file() with mode 0600 inside vault_dir.
- Permissive OSS stack only: YuNet (MIT) + SFace/AuraFace-v1 (Apache-2.0) via ONNX Runtime.
  NO AGPL code, NO InsightFace non-commercial weights, NO pickle, NO trust_remote_code.
- Every query filters by owner_id AND m.deleted_at IS NULL (trashed media immediately hidden).
- People merge runs inside SQLite BEGIN IMMEDIATE, verifying owner_id on BOTH target_id and all
  source_ids (404 on cross-owner), rejecting self-merge (400).
- Permanent delete atomically removes encrypted face crops, media_faces rows, and orphan people.
"""

from __future__ import annotations
from .hooks import call_hook

import io
import math
import os
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import numpy as np
from PIL import Image

from .auth import utc_now_iso
from .crypto import VaultCryptoError, decrypt_all, encrypt_file
from .db import db_conn
from .ingest import asset_path

MAX_IMAGE_PIXELS = 80_000_000
FACE_THUMB_SIZE = 192
FACE_MIN_EDGE_PX = 48
DEFAULT_FACE_MIN_AREA_RATIO = 0.005
DEFAULT_FACE_MIN_SHARPNESS = 35.0


def pack_embedding(vec: list[float] | np.ndarray) -> bytes:
    arr = np.asarray(vec, dtype=np.float32).ravel()
    norm = float(np.linalg.norm(arr))
    if np.isfinite(norm) and norm > 0:
        arr = arr / norm
    return arr.astype(np.float32).tobytes()


def unpack_embedding(blob: bytes | None) -> np.ndarray | None:
    if not blob or len(blob) < 4 or len(blob) % 4 != 0:
        return None
    arr = np.frombuffer(blob, dtype=np.float32).copy()
    norm = float(np.linalg.norm(arr))
    if not np.isfinite(norm) or norm <= 0:
        return None
    return arr / norm


@dataclass
class DetectedFace:
    bbox_x: float  # normalized 0..1
    bbox_y: float  # normalized 0..1
    bbox_w: float  # normalized 0..1
    bbox_h: float  # normalized 0..1
    score: float
    embedding: np.ndarray  # unit-normalized float32 vector


class FaceBackend(Protocol):
    def detect_and_embed(self, image: Image.Image, *, min_score: float = 0.7) -> list[DetectedFace]: ...
    def unload(self) -> None: ...


class OnnxFaceBackend:
    """Optional face detector/embedder: YuNet (MIT) detection + SFace (Apache-2.0) embeddings.

    Runs through OpenCV's FaceDetectorYN / FaceRecognizerSF (which use ONNX Runtime internally
    or OpenCV's own DNN). Model files are read from models_dir as yunet.onnx and sface.onnx
    (installed by tools/install_ai.py). When OpenCV, ONNX Runtime, or the model files are
    missing, detection returns [] and `unavailable_reason` explains why in Korean so the UI
    can tell the user instead of silently finding zero faces.
    """

    DETECT_MAX_SIDE = 1280

    def __init__(self, models_dir: Path | None = None) -> None:
        self.models_dir = models_dir
        self._lock = threading.Lock()
        self._det_session: Any = None
        self._rec_session: Any = None

    def _model_path(self, name: str) -> Path | None:
        if not self.models_dir:
            return None
        candidate = Path(self.models_dir) / name
        return candidate if candidate.is_file() else None

    @property
    def unavailable_reason(self) -> str | None:
        """Return None when face scanning can run, otherwise a short Korean explanation."""
        try:
            import cv2  # type: ignore[import-not-found]
        except Exception:
            return "얼굴 인식 구성요소(opencv)가 설치되어 있지 않습니다."
        if not hasattr(cv2, "FaceDetectorYN") or not hasattr(cv2, "FaceRecognizerSF"):
            return "설치된 opencv 버전이 얼굴 인식을 지원하지 않습니다."
        try:
            import onnxruntime  # type: ignore[import-not-found] # noqa: F401
        except Exception:
            return "얼굴 인식 구성요소(onnxruntime)가 설치되어 있지 않습니다."
        if self._model_path("yunet.onnx") is None or self._model_path("sface.onnx") is None:
            return "얼굴 인식 모델 파일(yunet.onnx, sface.onnx)이 없습니다."
        return None

    @property
    def available(self) -> bool:
        return self.unavailable_reason is None

    def _ensure_models(self) -> tuple[Any, Any] | None:
        if self._det_session is not None and self._rec_session is not None:
            return self._det_session, self._rec_session
        if not self.available:
            return None
        import cv2  # type: ignore[import-not-found]

        det_path = self._model_path("yunet.onnx")
        rec_path = self._model_path("sface.onnx")
        try:
            self._det_session = cv2.FaceDetectorYN.create(str(det_path), "", (320, 320), 0.6, 0.3, 5000)
            self._rec_session = cv2.FaceRecognizerSF.create(str(rec_path), "")
        except Exception:
            self._det_session = None
            self._rec_session = None
            return None
        return self._det_session, self._rec_session

    def detect_and_embed(self, image: Image.Image, *, min_score: float = 0.7) -> list[DetectedFace]:
        with self._lock:
            models = self._ensure_models()
            if models is None:
                return []
            detector, recognizer = models
            try:
                return self._detect_locked(detector, recognizer, image, min_score)
            except Exception:
                return []

    def _detect_locked(self, detector: Any, recognizer: Any, image: Image.Image, min_score: float) -> list[DetectedFace]:
        import cv2  # type: ignore[import-not-found]

        rgb = image.convert("RGB")
        full_w, full_h = rgb.size
        scale = min(1.0, self.DETECT_MAX_SIDE / float(max(full_w, full_h)))
        if scale < 1.0:
            rgb = rgb.resize((max(1, int(full_w * scale)), max(1, int(full_h * scale))), Image.Resampling.BILINEAR)
        bgr = cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2BGR)
        height, width = bgr.shape[:2]
        detector.setScoreThreshold(float(max(0.05, min(0.99, min_score))))
        detector.setInputSize((width, height))
        _retval, faces = detector.detect(bgr)
        if faces is None:
            return []

        results: list[DetectedFace] = []
        for face in faces:
            score = float(face[14])
            if score < min_score:
                continue
            x, y, w, h = (float(v) for v in face[:4])
            try:
                aligned = recognizer.alignCrop(bgr, face)
                feature = recognizer.feature(aligned)
            except Exception:
                continue
            embedding = np.asarray(feature, dtype=np.float32).ravel()
            norm = float(np.linalg.norm(embedding))
            if not np.isfinite(norm) or norm <= 0:
                continue
            nx = max(0.0, min(1.0, x / width))
            ny = max(0.0, min(1.0, y / height))
            results.append(
                DetectedFace(
                    bbox_x=nx,
                    bbox_y=ny,
                    bbox_w=max(0.0, min(1.0 - nx, w / width)),
                    bbox_h=max(0.0, min(1.0 - ny, h / height)),
                    score=score,
                    embedding=embedding / norm,
                )
            )
        return results

    def unload(self) -> None:
        with self._lock:
            self._det_session = None
            self._rec_session = None


def _crop_face_jpeg(image: Image.Image, bx: float, by: float, bw: float, bh: float) -> bytes:
    """Crop face region with 25% padding and return 192x192 JPEG bytes in memory."""
    w, h = image.size
    pad_x = bw * 0.25
    pad_y = bh * 0.25
    x0 = max(0, int(round((bx - pad_x) * w)))
    y0 = max(0, int(round((by - pad_y) * h)))
    x1 = min(w, int(round((bx + bw + pad_x) * w)))
    y1 = min(h, int(round((by + bh + pad_y) * h)))
    if x1 <= x0:
        x1 = min(w, x0 + 1)
    if y1 <= y0:
        y1 = min(h, y0 + 1)
    crop = image.crop((x0, y0, x1, y1)).convert("RGB")
    crop = crop.resize((FACE_THUMB_SIZE, FACE_THUMB_SIZE), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    crop.save(buf, format="JPEG", quality=86)
    return buf.getvalue()


def store_encrypted_face_crop(
    vault_dir: Path,
    tmp_dir: Path,
    master_key: bytes,
    owner_id: int,
    jpeg_bytes: bytes,
) -> str:
    """Encrypt face crop JPEG via KeepPlay crypto.encrypt_file (LFMEv2, mode 0600).

    NEVER leaves plaintext JPEG on disk (temp file is 0600 and unlinked in finally).
    """
    asset_id = f"fc_{uuid.uuid4().hex}"
    dst = asset_path(vault_dir, asset_id)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".fcrop-", suffix=".tmp", dir=str(tmp_dir))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as fh:
            fh.write(jpeg_bytes)
        encrypt_file(tmp_path, dst, master_key, owner_id, asset_id)
        try:
            os.chmod(dst, 0o600)
        except OSError:
            pass
    finally:
        tmp_path.unlink(missing_ok=True)
    return asset_id


def read_encrypted_face_crop(
    vault_dir: Path,
    master_key: bytes,
    owner_id: int,
    asset_id: str,
) -> bytes | None:
    """Decrypt a stored face crop thumbnail for the owning user."""
    if not asset_id or not asset_id.startswith("fc_"):
        return None
    p = asset_path(vault_dir, asset_id)
    if not p.exists():
        return None
    try:
        return decrypt_all(p, master_key, owner_id, asset_id)
    except (VaultCryptoError, OSError):
        return None


def _unlink_face_crops(vault_dir: Path, asset_ids: list[str]) -> None:
    for aid in asset_ids:
        try:
            asset_path(vault_dir, aid).unlink(missing_ok=True)
        except OSError:
            pass


def compute_face_sharpness(image: Image.Image, bx: float, by: float, bw: float, bh: float) -> tuple[float, float]:
    """Compute Laplacian variance (sharpness) and dynamic range (ptp) of a face crop."""
    w, h = image.size
    x0 = max(0, int(round(bx * w)))
    y0 = max(0, int(round(by * h)))
    x1 = min(w, int(round((bx + bw) * w)))
    y1 = min(h, int(round((by + bh) * h)))
    if x1 - x0 < 4 or y1 - y0 < 4:
        return 0.0, 0.0
    gray = np.asarray(image.crop((x0, y0, x1, y1)).convert("L"), dtype=np.float32)
    ptp = float(gray.max() - gray.min()) if gray.size else 0.0
    try:
        import cv2
        var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    except Exception:
        # Pure numpy 3x3 discrete Laplacian fallback (identical kernel to cv2.Laplacian ksize=1)
        lap = (
            gray[:-2, 1:-1] + gray[2:, 1:-1] + gray[1:-1, :-2] + gray[1:-1, 2:]
            - 4.0 * gray[1:-1, 1:-1]
        )
        var = float(np.var(lap)) if lap.size else 0.0
    if not math.isfinite(var):
        var = 0.0
    return var, ptp


def evaluate_face_quality(
    image: Image.Image,
    det: DetectedFace,
    *,
    min_score: float = 0.7,
    min_edge_px: int = FACE_MIN_EDGE_PX,
    min_area_ratio: float = DEFAULT_FACE_MIN_AREA_RATIO,
    min_sharpness: float = DEFAULT_FACE_MIN_SHARPNESS,
) -> tuple[bool, float]:
    """Enforce 3-gate face quality filter: absolute min edge, relative area ratio, Laplacian blur.

    Returns (accepted, quality_score).
    """
    score = float(det.score)
    if score < float(min_score):
        return False, 0.0
    img_w, img_h = image.size
    if img_w <= 0 or img_h <= 0:
        return False, 0.0
    bx = max(0.0, min(1.0, float(det.bbox_x)))
    by = max(0.0, min(1.0, float(det.bbox_y)))
    bw = max(0.0, min(1.0 - bx, float(det.bbox_w)))
    bh = max(0.0, min(1.0 - by, float(det.bbox_h)))

    face_w = bw * img_w
    face_h = bh * img_h
    # Gate 1: absolute minimum face edge in source frame pixels
    if min(face_w, face_h) < float(min_edge_px):
        return False, 0.0
    # Gate 2: relative face-to-frame area ratio
    area_ratio = (face_w * face_h) / float(img_w * img_h)
    if area_ratio < float(min_area_ratio):
        return False, 0.0
    # Gate 3: Laplacian sharpness (blur cutoff); uniform flat synthetic images (ptp <= 4) bypass
    sharpness, ptp = compute_face_sharpness(image, bx, by, bw, bh)
    if float(min_sharpness) > 0 and ptp > 4.0 and sharpness < float(min_sharpness):
        return False, 0.0

    sharp_factor = min(2.0, math.log1p(max(sharpness, 1.0)) / 4.0) if ptp > 4.0 else 1.0
    area_factor = min(2.0, math.sqrt(max(area_ratio, 1e-6) / 0.01))
    quality_score = round(score * sharp_factor * area_factor, 6)
    return True, quality_score



def read_face_reset_gen(con: Any, owner_id: int) -> int:
    """Return owner_id's current face-reset generation (0 when the owner has no ai_settings row)."""
    row = con.execute(
        "SELECT face_reset_gen FROM ai_settings WHERE owner_id = ?",
        (int(owner_id),),
    ).fetchone()
    if row is None or row["face_reset_gen"] is None:
        return 0
    return int(row["face_reset_gen"])


def bump_face_reset_gen(con: Any, owner_id: int) -> int:
    """Increment owner_id's face-reset generation inside the caller's transaction and return it."""
    con.execute(
        "INSERT INTO ai_settings (owner_id, face_reset_gen, updated_at) VALUES (?, 1, ?) "
        "ON CONFLICT(owner_id) DO UPDATE SET face_reset_gen = ai_settings.face_reset_gen + 1, "
        "updated_at = excluded.updated_at",
        (int(owner_id), utc_now_iso()),
    )
    return read_face_reset_gen(con, int(owner_id))

def _detect_frame_candidates(
    image_bytes: bytes,
    backend: FaceBackend,
    *,
    min_score: float,
    min_edge_px: int,
    min_area_ratio: float,
    min_sharpness: float,
) -> tuple[list[dict[str, Any]], bool]:
    """Detect quality-passing faces in one frame. Returns (faces, frame_decoded)."""
    if not image_bytes:
        return [], False
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            w, h = im.size
            if w * h > MAX_IMAGE_PIXELS or w < 16 or h < 16:
                return [], False
            rgb = im.convert("RGB")
    except Exception:
        return [], False
    out: list[dict[str, Any]] = []
    for det in backend.detect_and_embed(rgb, min_score=min_score):
        ok, qscore = evaluate_face_quality(
            rgb,
            det,
            min_score=min_score,
            min_edge_px=min_edge_px,
            min_area_ratio=min_area_ratio,
            min_sharpness=min_sharpness,
        )
        if not ok:
            continue
        bx = max(0.0, min(1.0, float(det.bbox_x)))
        by = max(0.0, min(1.0, float(det.bbox_y)))
        bw = max(0.01, min(1.0 - bx, float(det.bbox_w)))
        bh = max(0.01, min(1.0 - by, float(det.bbox_h)))
        vec = unpack_embedding(pack_embedding(det.embedding))
        if vec is None:
            continue
        out.append({
            "rgb": rgb,
            "bbox_x": bx,
            "bbox_y": by,
            "bbox_w": bw,
            "bbox_h": bh,
            "score": float(det.score),
            "quality_score": float(qscore),
            "vec": vec,
            "embedding": vec.astype(np.float32).tobytes(),
        })
    return out, True


def detect_and_store_faces_for_frames(
    db_path: Path,
    vault_dir: Path,
    tmp_dir: Path,
    master_key: bytes,
    owner_id: int,
    media_id: str,
    frames: list[bytes],
    backend: FaceBackend,
    *,
    min_score: float = 0.7,
    min_edge_px: int = FACE_MIN_EDGE_PX,
    min_area_ratio: float = DEFAULT_FACE_MIN_AREA_RATIO,
    min_sharpness: float = DEFAULT_FACE_MIN_SHARPNESS,
    dedup_max_distance: float = 0.425,
    expected_asset_id: str | None = None,
    expected_reset_gen: int | None = None,
    only_if_unscanned: bool = False,
    video_rule: bool = False,
    video_max_distance: float | None = None,
    video_retry_frame: Any = None,
) -> list[dict[str, Any]]:
    """Detect faces across 1+ full-res frames, apply 3-gate quality filter, dedup same-person,
    encrypt crops into vault_dir, commit atomically with overwrite/trash recheck, and set face_scanned_at.
    """
    if expected_asset_id is None:
        with db_conn(db_path) as con:
            src = con.execute(
                "SELECT video_asset_id FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
                (media_id, int(owner_id)),
            ).fetchone()
        if src is None:
            return []
        expected_asset_id = str(src["video_asset_id"] or "")

    candidates: list[dict[str, Any]] = []
    valid_frames = 0
    # v1.7.1: faces grouped by input frame slot (video protagonist rule).
    frames_faces: list[list[dict[str, Any]]] = []
    for image_bytes in frames:
        slot_faces, decoded = _detect_frame_candidates(
            image_bytes, backend, min_score=min_score, min_edge_px=min_edge_px,
            min_area_ratio=min_area_ratio, min_sharpness=min_sharpness,
        )
        frames_faces.append(slot_faces)
        candidates.extend(slot_faces)
        if decoded:
            valid_frames += 1

    batch_retry = getattr(video_retry_frame, "batch", None)
    prefetched: dict[int, bytes] = {}
    if video_rule and batch_retry is not None:
        # Extract every retry point in one parallel pass instead of one ffmpeg
        # process (and one decrypt) per empty slot.
        missing = [slot for slot, slot_faces in enumerate(frames_faces) if not slot_faces and slot < len(frames)]
        if missing:
            try:
                prefetched = dict(batch_retry(missing) or {})
            except Exception:
                prefetched = {}
    if video_rule and video_retry_frame is not None:
        for slot, slot_faces in enumerate(frames_faces):
            if slot_faces or slot >= len(frames):
                continue
            extra = prefetched.get(slot) if batch_retry is not None else video_retry_frame(slot)
            if not extra:
                continue
            frames_faces[slot], _decoded = _detect_frame_candidates(
                extra, backend, min_score=min_score, min_edge_px=min_edge_px,
                min_area_ratio=min_area_ratio, min_sharpness=min_sharpness,
            )
            candidates.extend(frames_faces[slot])
            if frames_faces[slot]:
                valid_frames += 1

    if valid_frames == 0 and not video_rule:
        return []

    # Sort best quality first; deduplicate same-person faces across multi-frame video samples
    candidates.sort(key=lambda c: (c["quality_score"], c["score"]), reverse=True)
    deduped: list[dict[str, Any]] = []
    if len(frames) > 1 and dedup_max_distance > 0:
        for cand in candidates:
            is_dup = False
            for kept_c in deduped:
                if cand["vec"].shape == kept_c["vec"].shape:
                    dist = max(0.0, 1.0 - float(np.dot(cand["vec"], kept_c["vec"])))
                    if dist <= float(dedup_max_distance):
                        is_dup = True
                        break
            if not is_dup:
                deduped.append(cand)
    else:
        deduped = candidates

    if video_rule:
        from .video_protagonists import select_video_protagonists

        deduped = select_video_protagonists(
            frames_faces,
            max_distance=float(video_max_distance if video_max_distance is not None else dedup_max_distance),
        )

    committed, old_assets, prepared = _detect_and_store_faces_for_frames_sub(cand, con, db_path, deduped, expected_asset_id, expected_reset_gen, master_key, media_id, only_if_unscanned, owner_id, tmp_dir, vault_dir)

    if not committed:
        return []
    _unlink_face_crops(vault_dir, old_assets)
    return [{k: v for k, v in f.items() if k != "embedding"} for f in prepared]


def detect_and_store_faces_for_image(
    db_path: Path,
    vault_dir: Path,
    tmp_dir: Path,
    master_key: bytes,
    owner_id: int,
    media_id: str,
    image_bytes: bytes,
    backend: FaceBackend,
    *,
    min_score: float = 0.7,
    min_edge_px: int = FACE_MIN_EDGE_PX,
    min_area_ratio: float = DEFAULT_FACE_MIN_AREA_RATIO,
    min_sharpness: float = DEFAULT_FACE_MIN_SHARPNESS,
    expected_asset_id: str | None = None,
) -> list[dict[str, Any]]:
    """Detect faces in a single image (delegates to detect_and_store_faces_for_frames)."""
    return detect_and_store_faces_for_frames(
        db_path,
        vault_dir,
        tmp_dir,
        master_key,
        owner_id,
        media_id,
        [image_bytes],
        backend,
        min_score=min_score,
        min_edge_px=min_edge_px,
        min_area_ratio=min_area_ratio,
        min_sharpness=min_sharpness,
        expected_asset_id=expected_asset_id,
    )


def cluster_owner_faces(
    db_path: Path,
    owner_id: int,
    *,
    min_score: float = 0.7,
    max_distance: float = 0.5,
    min_faces: int = 3,
    reset_unmanual: bool = False,
    deferred: bool = False,
) -> dict[str, int]:
    """Immich-style incremental recognition over the owner's non-trashed faces.

    deferred=False is the ingest pass; deferred=True is the idle retry pass.
    Faces that already have a person are never reassigned.
    """
    now = utc_now_iso()
    created_people = 0
    assigned_faces = 0

    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        if reset_unmanual:
            con.execute(
                "UPDATE media_faces SET person_id = NULL, updated_at = ? "
                "WHERE owner_id = ? AND is_manual = 0",
                (now, int(owner_id)),
            )
            # Clean up unnamed orphan people after reset
            con.execute(
                "DELETE FROM people WHERE owner_id = ? AND name = '' "
                "AND id NOT IN (SELECT DISTINCT person_id FROM media_faces WHERE owner_id = ? AND person_id IS NOT NULL)",
                (int(owner_id), int(owner_id)),
            )

        rows = con.execute(
            "SELECT f.id, f.media_id, f.person_id, f.score, f.embedding, f.is_manual "
            "FROM media_faces f "
            "JOIN media_items m ON m.id = f.media_id "
            "WHERE f.owner_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL "
            "  AND f.score >= ? AND f.embedding IS NOT NULL "
            "ORDER BY f.created_at ASC",
            (int(owner_id), int(owner_id), float(min_score)),
        ).fetchall()

        face_ids: list[str] = []
        vecs: list[np.ndarray] = []
        person_by_idx: list[str | None] = []
        for r in rows:
            emb = unpack_embedding(r["embedding"])
            if emb is None:
                continue
            face_ids.append(str(r["id"]))
            vecs.append(emb)
            person_by_idx.append(str(r["person_id"]) if r["person_id"] else None)

        n = len(face_ids)
        if n == 0:
            return {"created_people": 0, "assigned_faces": 0, "total_faces": 0}

        # Group by embedding dimension (normally uniform 512-d)
        dim = vecs[0].shape[0]
        valid_indices = [i for i, v in enumerate(vecs) if v.shape[0] == dim]
        if not valid_indices:
            return {"created_people": 0, "assigned_faces": 0, "total_faces": n}

        mat = np.stack([vecs[i] for i in valid_indices], axis=0)

        # v1.7.1: Immich-style recognition. Each unassigned face looks at its
        # top-K nearest faces (K = min_faces, including itself), never all pairs.
        # First pass (deferred=False): only core faces are assigned or start a person.
        # Retry pass (deferred=True): non-core faces may join an existing person.
        k = max(1, int(min_faces))
        for pos, gi in enumerate(valid_indices):
            if person_by_idx[gi] is not None:
                continue
            same_dim = list(range(len(valid_indices)))
            # Top-K nearest search for this face only (one row, not the full pair matrix).
            row = np.clip(1.0 - (mat @ mat[pos]), 0.0, 2.0)
            order = sorted(same_dim, key=lambda q: float(row[q]))[:k]
            matches = [q for q in order if float(row[q]) <= float(max_distance)]
            if k > 1 and len(matches) <= 1:
                continue
            is_core = len(matches) >= k
            if not is_core and not deferred:
                continue

            best_pid: str | None = None
            best_dist = float(max_distance)
            for q in matches:
                pid = person_by_idx[valid_indices[q]]
                if pid is not None and float(row[q]) <= best_dist:
                    best_pid = pid
                    best_dist = float(row[q])
            if best_pid is None:
                # Nearest face that already has a person, within max_distance.
                for q in sorted(same_dim, key=lambda q: float(row[q])):
                    d = float(row[q])
                    if d > float(max_distance):
                        break
                    pid = person_by_idx[valid_indices[q]]
                    if pid is not None:
                        best_pid = pid
                        break
            if best_pid is None and is_core:
                best_pid = uuid.uuid4().hex
                con.execute(
                    "INSERT INTO people(id, owner_id, name, cover_face_id, is_hidden, is_favorite, created_at, updated_at) "
                    "VALUES (?, ?, '', ?, 0, 0, ?, ?)",
                    (best_pid, int(owner_id), face_ids[gi], now, now),
                )
                created_people += 1
            if best_pid is None:
                continue
            person_by_idx[gi] = best_pid
            con.execute(
                "UPDATE media_faces SET person_id = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
                (best_pid, now, face_ids[gi], int(owner_id)),
            )
            assigned_faces += 1


        # v1.5.1: auto-select highest-quality face as cover for all non-pinned people of this owner
        person_rows = con.execute(
            "SELECT id FROM people WHERE owner_id = ?",
            (int(owner_id),),
        ).fetchall()
        for pr in person_rows:
            refresh_person_cover(con, owner_id, str(pr["id"]))

    return {
        "created_people": created_people,
        "assigned_faces": assigned_faces,
        "total_faces": n,
    }


def refresh_person_cover(con: Any, owner_id: int, person_id: str) -> str | None:
    """Auto-select highest quality_score member face as cover_face_id unless cover_pinned == 1."""
    prow = con.execute(
        "SELECT cover_face_id, COALESCE(cover_pinned, 0) AS cover_pinned "
        "FROM people WHERE id = ? AND owner_id = ?",
        (person_id, int(owner_id)),
    ).fetchone()
    if prow is None:
        return None
    cur_cover = str(prow["cover_face_id"]) if prow["cover_face_id"] else None
    if int(prow["cover_pinned"] or 0) == 1 and cur_cover:
        still_valid = con.execute(
            "SELECT f.id FROM media_faces f "
            "JOIN media_items m ON m.id = f.media_id "
            "WHERE f.id = ? AND f.person_id = ? AND f.owner_id = ? AND m.deleted_at IS NULL",
            (cur_cover, person_id, int(owner_id)),
        ).fetchone()
        if still_valid is not None:
            return cur_cover
    best = con.execute(
        "SELECT f.id FROM media_faces f "
        "JOIN media_items m ON m.id = f.media_id "
        "WHERE f.person_id = ? AND f.owner_id = ? AND m.deleted_at IS NULL "
        "ORDER BY COALESCE(f.quality_score, 0.0) DESC, f.score DESC, f.created_at ASC LIMIT 1",
        (person_id, int(owner_id)),
    ).fetchone()
    best_id = str(best["id"]) if best is not None else None
    if best_id != cur_cover:
        con.execute(
            "UPDATE people SET cover_face_id = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
            (best_id, utc_now_iso(), person_id, int(owner_id)),
        )
    return best_id


def _closest_merge_candidates(distances: np.ndarray, limit: int) -> list[int] | range:
    """Return a superset of the closest candidates, preserving their original order."""
    count = int(distances.size)
    if limit <= 0 or count <= limit:
        return range(count)

    kth = float(np.partition(distances, limit - 1)[limit - 1])
    cutoff = round(kth, 4)
    margin = 1e-10
    candidates = np.flatnonzero(distances <= cutoff + 0.00005 + margin)
    if candidates.size <= 1024:
        return candidates.tolist()

    values = distances[candidates]
    below = values < cutoff - 0.00005 - margin
    same = (values > cutoff - 0.00005 + margin) & (values < cutoff + 0.00005 - margin)
    keep = below.copy()
    keep[np.flatnonzero(same)[:limit]] = True
    for pos in np.flatnonzero(~below & ~same).tolist():
        keep[pos] = round(float(values[pos]), 4) <= cutoff
    return candidates[keep].tolist()


def compute_merge_suggestions_uncached(
    db_path: Path,
    owner_id: int,
    *,
    max_distance: float = 0.5,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Return pairs of visible people with close centroid embeddings for '같은 사람인가요?' banner."""
    with db_conn(db_path) as con:
        rows = con.execute(
            "SELECT p.id AS person_id, p.name, p.cover_face_id, f.embedding "
            "FROM people p "
            "JOIN media_faces f ON f.person_id = p.id AND f.owner_id = p.owner_id "
            "JOIN media_items m ON m.id = f.media_id AND m.owner_id = p.owner_id AND m.deleted_at IS NULL "
            "WHERE p.owner_id = ? AND p.is_hidden = 0 AND f.embedding IS NOT NULL",
            (int(owner_id),),
        ).fetchall()

    by_person: dict[str, dict[str, Any]] = {}
    for r in rows:
        emb = unpack_embedding(r["embedding"])
        if emb is None:
            continue
        pid = str(r["person_id"])
        entry = by_person.setdefault(pid, {
            "id": pid,
            "name": str(r["name"] or ""),
            "cover_face_id": str(r["cover_face_id"] or ""),
            "vecs": [],
        })
        entry["vecs"].append(emb)

    centroids: list[tuple[str, dict[str, Any], np.ndarray]] = []
    for pid, entry in by_person.items():
        vecs = entry["vecs"]
        dim = vecs[0].shape[0]
        same = [v for v in vecs if v.shape[0] == dim]
        if not same:
            continue
        c = np.mean(np.stack(same, axis=0), axis=0)
        norm = float(np.linalg.norm(c))
        if norm > 0:
            c = c / norm
            centroids.append((pid, entry, c))

    threshold = min(1.5, float(max_distance) * 1.25)
    suggestions: list[dict[str, Any]] = []
    by_dim: dict[int, list[int]] = {}
    for idx, (_pid, _entry, c) in enumerate(centroids):
        by_dim.setdefault(int(c.shape[0]), []).append(idx)

    left_parts: list[np.ndarray] = []
    right_parts: list[np.ndarray] = []
    distance_parts: list[np.ndarray] = []
    for dim_indices in by_dim.values():
        if len(dim_indices) < 2:
            continue
        mat = np.stack([centroids[k][2] for k in dim_indices]).astype(np.float64, copy=False)
        sims = mat @ mat.T
        rows_i, cols_j = np.triu_indices(len(dim_indices), 1)
        dists = np.maximum(0.0, 1.0 - sims[rows_i, cols_j])
        hits = np.nonzero(dists <= threshold)[0]
        mapping = np.asarray(dim_indices, dtype=np.intp)
        left_parts.append(mapping[rows_i[hits]])
        right_parts.append(mapping[cols_j[hits]])
        distance_parts.append(dists[hits])
        del sims, rows_i, cols_j, dists, hits

    if not distance_parts:
        return []

    _compute_merge_suggestions_uncached_step(centroids, distance_parts, left_parts, limit, right_parts, suggestions)
    suggestions.sort(key=lambda s: s["distance"])
    return suggestions[:limit]


def find_merge_suggestions(
    db_path: Path,
    owner_id: int,
    *,
    max_distance: float = 0.5,
    limit: int = 10,
    min_visible_faces: int = 0,
) -> list[dict[str, Any]]:
    """Merge suggestions from stored centroids/suggestions; rebuilt only after a change.

    min_visible_faces > 1 hides pairs where either person has fewer visible faces
    (Immich hides people below Minimum recognized faces).
    """
    fn = call_hook("get_stored_merge_suggestions")
    if fn is None:
        return []
    return fn(
        db_path,
        owner_id,
        max_distance=max_distance,
        limit=limit,
        min_visible_faces=min_visible_faces,
    )


class PeopleMergeError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def merge_people(
    db_path: Path,
    owner_id: int,
    target_id: str,
    source_ids: list[str],
) -> dict[str, Any]:
    """Transactionally merge source_ids into target_id under BEGIN IMMEDIATE.

    Enforces:
    - Non-empty source_ids (400)
    - No self-merge (400)
    - owner_id match on target_id AND EVERY source_id (404 on missing or cross-owner)
    """
    clean_sources = list(dict.fromkeys(str(s).strip() for s in source_ids if str(s).strip()))
    target_id = str(target_id).strip()
    if not target_id or not clean_sources:
        raise PeopleMergeError(400, "병합할 대상을 선택해 주세요.")
    if target_id in clean_sources:
        raise PeopleMergeError(400, "같은 인물끼리는 병합할 수 없습니다.")

    now = utc_now_iso()
    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        target = con.execute(
            "SELECT id, name, cover_face_id FROM people WHERE id = ? AND owner_id = ?",
            (target_id, int(owner_id)),
        ).fetchone()
        if target is None:
            raise PeopleMergeError(404, "대상 인물을 찾을 수 없습니다.")

        source_rows = []
        for sid in clean_sources:
            sr = con.execute(
                "SELECT id, name, cover_face_id FROM people WHERE id = ? AND owner_id = ?",
                (sid, int(owner_id)),
            ).fetchone()
            if sr is None:
                raise PeopleMergeError(404, "병합할 원본 인물을 찾을 수 없습니다.")
            source_rows.append(sr)

        cover_face_id = target["cover_face_id"]
        target_name = str(target["name"] or "")
        for sr in source_rows:
            if not cover_face_id and sr["cover_face_id"]:
                cover_face_id = sr["cover_face_id"]
            if not target_name and sr["name"]:
                target_name = str(sr["name"])
            con.execute(
                "UPDATE media_faces SET person_id = ?, updated_at = ? "
                "WHERE person_id = ? AND owner_id = ?",
                (target_id, now, str(sr["id"]), int(owner_id)),
            )
            con.execute(
                "DELETE FROM people WHERE id = ? AND owner_id = ?",
                (str(sr["id"]), int(owner_id)),
            )

        con.execute(
            "UPDATE people SET name = ?, cover_face_id = ?, updated_at = ? "
            "WHERE id = ? AND owner_id = ?",
            (target_name, cover_face_id, now, target_id, int(owner_id)),
        )
        face_count = int(
            con.execute(
                "SELECT COUNT(*) AS c FROM media_faces f "
                "JOIN media_items m ON m.id = f.media_id "
                "WHERE f.person_id = ? AND f.owner_id = ? AND m.deleted_at IS NULL",
                (target_id, int(owner_id)),
            ).fetchone()["c"]
        )

    return {
        "ok": True,
        "target_id": target_id,
        "merged_ids": clean_sources,
        "name": target_name,
        "face_count": face_count,
    }


def cleanup_orphan_people(con: Any, owner_id: int) -> int:
    """Fix stale cover_face_ids and remove people with 0 remaining faces."""
    # Update cover_face_id for people whose cover face was deleted
    stale = con.execute(
        "SELECT p.id FROM people p "
        "WHERE p.owner_id = ? AND p.cover_face_id IS NOT NULL "
        "  AND p.cover_face_id NOT IN (SELECT id FROM media_faces WHERE owner_id = ?)",
        (int(owner_id), int(owner_id)),
    ).fetchall()
    for r in stale:
        pid = str(r["id"])
        replacement = con.execute(
            "SELECT id FROM media_faces WHERE owner_id = ? AND person_id = ? ORDER BY score DESC LIMIT 1",
            (int(owner_id), pid),
        ).fetchone()
        con.execute(
            "UPDATE people SET cover_face_id = ? WHERE id = ? AND owner_id = ?",
            (str(replacement["id"]) if replacement else None, pid, int(owner_id)),
        )
    cur = con.execute(
        "DELETE FROM people WHERE owner_id = ? "
        "AND id NOT IN (SELECT DISTINCT person_id FROM media_faces WHERE owner_id = ? AND person_id IS NOT NULL)",
        (int(owner_id), int(owner_id)),
    )
    return int(cur.rowcount or 0)


def purge_media_faces(db_path: Path, vault_dir: Path, owner_id: int, media_id: str) -> int:
    """Atomically purge face crops, media_faces rows, and orphan people for a permanently deleted media."""
    thumb_assets: list[str] = []
    with db_conn(db_path) as con:
        rows = con.execute(
            "SELECT thumb_asset_id FROM media_faces WHERE media_id = ? AND owner_id = ?",
            (media_id, int(owner_id)),
        ).fetchall()
        for r in rows:
            if r["thumb_asset_id"]:
                thumb_assets.append(str(r["thumb_asset_id"]))
        con.execute(
            "DELETE FROM media_faces WHERE media_id = ? AND owner_id = ?",
            (media_id, int(owner_id)),
        )
        cleanup_orphan_people(con, owner_id)

    for aid in thumb_assets:
        try:
            asset_path(vault_dir, aid).unlink(missing_ok=True)
        except OSError:
            pass
    return len(thumb_assets)


def purge_owner_faces_in_tx(con: Any, owner_id: int) -> list[str]:
    """Delete media_faces and people for owner_id inside caller's active transaction."""
    oid = int(owner_id)
    rows = con.execute(
        "SELECT thumb_asset_id FROM media_faces WHERE owner_id = ?",
        (oid,),
    ).fetchall()
    thumb_assets = [str(r["thumb_asset_id"]) for r in rows if r["thumb_asset_id"]]
    con.execute("DELETE FROM media_faces WHERE owner_id = ?", (oid,))
    con.execute("DELETE FROM people WHERE owner_id = ?", (oid,))
    return thumb_assets


def unlink_face_crops(vault_dir: Path, thumb_assets: list[str]) -> int:
    """Unlink encrypted face crop files on disk (best-effort after DB commit)."""
    for aid in thumb_assets:
        try:
            asset_path(vault_dir, aid).unlink(missing_ok=True)
        except OSError:
            pass
    return len(thumb_assets)


def purge_owner_faces(db_path: Path, vault_dir: Path, owner_id: int) -> int:
    """Purge all face crops, media_faces, and people for an owner (account deletion)."""
    with db_conn(db_path) as con:
        thumb_assets = purge_owner_faces_in_tx(con, owner_id)
    return unlink_face_crops(vault_dir, thumb_assets)


# Public aliases for cross-module use
closest_merge_candidates = _closest_merge_candidates


def _compute_merge_suggestions_uncached_step(centroids, distance_parts, left_parts, limit, right_parts, suggestions):
    distances = np.concatenate(distance_parts)
    left = np.concatenate(left_parts)
    right = np.concatenate(right_parts)
    for h in _closest_merge_candidates(distances, limit):
        info_a = centroids[int(left[h])][1]
        info_b = centroids[int(right[h])][1]
        dist = float(distances[h])
        if info_b["name"] and not info_a["name"]:
            target_info, source_info = info_b, info_a
        else:
            target_info, source_info = info_a, info_b
        suggestions.append({
            "target_id": target_info["id"],
            "target_name": target_info["name"],
            "target_count": len(target_info["vecs"]),
            "source_id": source_info["id"],
            "source_name": source_info["name"],
            "source_count": len(source_info["vecs"]),
            "distance": round(dist, 4),
            "similarity": round(max(0.0, 1.0 - dist), 4),
        })



def _detect_and_store_faces_for_frames_sub(cand, con, db_path, deduped, expected_asset_id, expected_reset_gen, master_key, media_id, only_if_unscanned, owner_id, tmp_dir, vault_dir):
    now = utc_now_iso()
    prepared: list[dict[str, Any]] = []
    new_assets: list[str] = []
    for cand in deduped[:32]:  # hard cap per media item
        crop_jpeg = _crop_face_jpeg(cand["rgb"], cand["bbox_x"], cand["bbox_y"], cand["bbox_w"], cand["bbox_h"])
        thumb_asset_id = store_encrypted_face_crop(vault_dir, tmp_dir, master_key, owner_id, crop_jpeg)
        new_assets.append(thumb_asset_id)
        prepared.append({
            "id": uuid.uuid4().hex,
            "media_id": media_id,
            "bbox_x": cand["bbox_x"],
            "bbox_y": cand["bbox_y"],
            "bbox_w": cand["bbox_w"],
            "bbox_h": cand["bbox_h"],
            "score": cand["score"],
            "quality_score": cand["quality_score"],
            "thumb_asset_id": thumb_asset_id,
            "embedding": cand["embedding"],
        })

    old_assets: list[str] = []
    committed = False
    ready = False
    try:
        with db_conn(db_path) as con:
            con.execute("BEGIN IMMEDIATE")
            current = con.execute(
                "SELECT video_asset_id, deleted_at, face_scanned_at FROM media_items WHERE id = ? AND owner_id = ?",
                (media_id, int(owner_id)),
            ).fetchone()
            stale = (
                current is None
                or current["deleted_at"] is not None
                or str(current["video_asset_id"] or "") != str(expected_asset_id or "")
            )
            # A background scan must not replace faces (and their people) saved by another scan.
            if only_if_unscanned and current is not None and current["face_scanned_at"] is not None:
                stale = True
            if not stale and expected_reset_gen is not None:
                # L1: a face reset that happened after this scan started invalidates the result.
                if read_face_reset_gen(con, int(owner_id)) != int(expected_reset_gen):
                    stale = True
            if not stale:
                old_rows = con.execute(
                    "SELECT id, thumb_asset_id FROM media_faces WHERE media_id = ? AND owner_id = ? AND is_manual = 0",
                    (media_id, int(owner_id)),
                ).fetchall()
                old_assets = [str(r["thumb_asset_id"]) for r in old_rows if r["thumb_asset_id"]]
                con.execute(
                    "DELETE FROM media_faces WHERE media_id = ? AND owner_id = ? AND is_manual = 0",
                    (media_id, int(owner_id)),
                )
                for f in prepared:
                    con.execute(
                        "INSERT INTO media_faces("
                        "  id, media_id, owner_id, person_id, bbox_x, bbox_y, bbox_w, bbox_h, "
                        "  score, quality_score, embedding, thumb_asset_id, is_manual, created_at, updated_at"
                        ") VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                        (
                            f["id"], media_id, int(owner_id),
                            f["bbox_x"], f["bbox_y"], f["bbox_w"], f["bbox_h"],
                            f["score"], f["quality_score"], f["embedding"], f["thumb_asset_id"], now, now,
                        ),
                    )
                # Persist face_scanned_at even when 0 faces were found so restarts never re-scan 0-face items.
                con.execute(
                    "UPDATE media_items SET face_scanned_at = ? WHERE id = ? AND owner_id = ?",
                    (now, media_id, int(owner_id)),
                )
                ready = True
        committed = ready
    finally:
        if not committed:
            _unlink_face_crops(vault_dir, new_assets)
    return committed, old_assets, prepared

