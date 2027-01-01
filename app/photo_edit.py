"""EXIF-safe photo thumbnailing and non-destructive/overwrite encrypted photo editing."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from .auth import utc_now_iso
from .config import Settings, auto_worker_defaults, ensure_tmp_dir
from .crypto import decrypt_all, encrypt_file
from .db import db_conn
from .photo_transforms import apply_gaussian_blur, apply_perspective_tilt
from .color_blur import apply_photo_color_grade
from .media_timeline_cache import invalidate_media_timeline_cache
from .smart_ocr import purge_media_ocr
from .face_engine import purge_media_faces
from .quotas import serialized_quota_write

logger = logging.getLogger("vaultplay.photo_edit")

# Bound concurrent Pillow decode/encode work to keep memory predictable.
PHOTO_EDIT_SLOTS = threading.Semaphore(auto_worker_defaults()["photo_edit_slots"])

# Cap decoded image size (~80MP) to guard against decompression bombs.
# Pillow only raises DecompressionBombError above 2x this value, so every
# Image.open() path must also call ensure_pixel_limit() explicitly.
MAX_IMAGE_PIXELS = 80_000_000
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS


class ImageTooLargeError(ValueError):
    """Raised when an image exceeds MAX_IMAGE_PIXELS; mapped to HTTP 400."""


def ensure_pixel_limit(img: Image.Image) -> None:
    """Reject images over 80MP using header dimensions, before any decode."""
    if int(img.width) * int(img.height) > MAX_IMAGE_PIXELS:
        raise ImageTooLargeError("Image exceeds 80MP limit")


# Per-media locks serialize photo overwrite saves of the same item so two
# concurrent overwrites cannot each delete only the asset they first read
# and leave the other's superseded file orphaned in the vault.
_item_locks_guard = threading.Lock()
_item_locks: dict[str, list] = {}  # media_id -> [threading.Lock, refcount]


@contextmanager
def photo_item_lock(media_id: str) -> Iterator[None]:
    """Hold the lock for one media item; drop the entry once nobody uses it."""
    with _item_locks_guard:
        entry = _item_locks.get(media_id)
        if entry is None:
            entry = [threading.Lock(), 0]
            _item_locks[media_id] = entry
        entry[1] += 1
    entry[0].acquire()
    try:
        yield
    finally:
        entry[0].release()
        with _item_locks_guard:
            entry[1] -= 1
            if entry[1] == 0 and _item_locks.get(media_id) is entry:
                del _item_locks[media_id]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

_MIME_TO_FORMAT = {
    "image/jpeg": ("JPEG", ".jpg"),
    "image/png": ("PNG", ".png"),
    "image/webp": ("WEBP", ".webp"),
}


@dataclass(frozen=True)
class PhotoProbe:
    width: int
    height: int
    codec: str


def _make_jpeg_thumb(img: Image.Image, out_jpg: Path, max_w: int = 640) -> None:
    """Create a JPEG thumbnail from an already EXIF-transposed PIL image."""
    thumb = img.copy()
    if thumb.width > max_w:
        new_h = max(1, int(round(thumb.height * (max_w / float(thumb.width)))))
        thumb = thumb.resize((max_w, new_h), Image.Resampling.LANCZOS)
    if thumb.mode in ("RGBA", "LA") or (thumb.mode == "P" and "transparency" in thumb.info):
        rgba = thumb.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (24, 26, 32))
        bg.paste(rgba, mask=rgba.split()[3])
        thumb = bg
    elif thumb.mode != "RGB":
        thumb = thumb.convert("RGB")
    thumb.save(out_jpg, format="JPEG", quality=80, optimize=True)


def probe_and_thumb_photo(src_path: Path, out_thumb_jpg: Path) -> PhotoProbe:
    """Read an image with EXIF orientation applied and emit a JPEG thumbnail."""
    # Share the 2 photo slots with edits so concurrent large uploads cannot spike RAM.
    with PHOTO_EDIT_SLOTS, Image.open(src_path) as raw:
        ensure_pixel_limit(raw)
        fmt = (raw.format or Path(src_path).suffix.lstrip(".") or "image").lower()
        img = ImageOps.exif_transpose(raw)
        w, h = int(img.width), int(img.height)
        if w <= 0 or h <= 0:
            raise ValueError("이미지 크기를 읽을 수 없습니다.")
        _make_jpeg_thumb(img, out_thumb_jpg)
        return PhotoProbe(width=w, height=h, codec=fmt)


def _save_edited_image(img: Image.Image, out_path: Path, mime_type: str) -> None:
    """Save edited image preserving format & alpha (PNG/WebP), without stale EXIF Orientation."""
    fmt, _ext = _MIME_TO_FORMAT.get(mime_type, ("PNG", ".png"))
    if fmt == "JPEG":
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            out = bg
        elif img.mode != "RGB":
            out = img.convert("RGB")
        else:
            out = img
        # Omit EXIF so stale Orientation tags are never written back.
        out.save(out_path, format="JPEG", quality=92, subsampling=0, optimize=True)
    elif fmt == "WEBP":
        out = img if img.mode in ("RGB", "RGBA") else img.convert("RGBA" if "A" in img.getbands() else "RGB")
        out.save(out_path, format="WEBP", quality=92, method=4)
    else:
        # PNG: preserve alpha channel cleanly
        if img.mode == "P" and "transparency" in img.info:
            out = img.convert("RGBA")
        elif img.mode not in ("RGB", "RGBA", "L", "LA"):
            out = img.convert("RGBA" if "A" in img.getbands() else "RGB")
        else:
            out = img
        out.save(out_path, format="PNG", optimize=True)


def edit_photo(
    *,
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    media_id: str,
    rotate: int = 0,
    flip_h: bool = False,
    flip_v: bool = False,
    crop: dict[str, float] | None = None,
    tilt: dict[str, float] | None = None,
    blur: dict[str, Any] | None = None,
    color: dict[str, Any] | None = None,
    save_mode: str = "copy",
    title: str | None = None,
    thumb_cache: Any = None,
    ai_engine: Any = None,
    semantic_service: Any = None,
) -> dict[str, Any]:
    """Apply EXIF-safe rotate/flip/crop to an encrypted photo and persist copy or overwrite."""
    if rotate not in (0, 90, 180, 270):
        raise ValueError("rotate는 0, 90, 180, 270 중 하나여야 합니다.")
    if save_mode not in ("copy", "overwrite"):
        raise ValueError("save_mode는 copy 또는 overwrite여야 합니다.")

    # Overwrite reads the source, writes new assets, and swaps them under a
    # per-item lock, so a concurrent overwrite starts from this one's result.
    item_lock = photo_item_lock(media_id) if save_mode == "overwrite" else nullcontext()
    with item_lock:
        return _edit_photo_locked(
            settings=settings,
            master_key=master_key,
            owner_id=owner_id,
            media_id=media_id,
            rotate=rotate,
            flip_h=flip_h,
            flip_v=flip_v,
            crop=crop,
            tilt=tilt,
            blur=blur,
            color=color,
            save_mode=save_mode,
            title=title,
            thumb_cache=thumb_cache,
            ai_engine=ai_engine,
            semantic_service=semantic_service,
        )


def _edit_photo_locked(
    *,
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    media_id: str,
    rotate: int,
    flip_h: bool,
    flip_v: bool,
    crop: dict[str, float] | None,
    tilt: dict[str, float] | None,
    blur: dict[str, Any] | None,
    color: dict[str, Any] | None,
    save_mode: str,
    title: str | None,
    thumb_cache: Any = None,
    ai_engine: Any = None,
    semantic_service: Any = None,
) -> dict[str, Any]:
    """Do the photo edit; caller holds the per-item lock for overwrite saves."""
    from .ingest import asset_path
    from .routes_media_helpers import load_collections_map as _load_collections_map, load_tags_map as _load_tags_map, serialize_media as _serialize_media

    with db_conn(settings.db_path) as con:
        src = con.execute(
            "SELECT * FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
            (media_id, owner_id),
        ).fetchone()
    if src is None:
        raise LookupError("사진을 찾을 수 없습니다.")

    mime_type = str(src["mime_type"] or "")
    if not mime_type.startswith("image/"):
        raise ValueError("사진 파일만 사진 편집 API로 편집할 수 있습니다.")

    src_asset_id = str(src["video_asset_id"])
    src_enc_path = asset_path(settings.vault_dir, src_asset_id)
    if not src_enc_path.exists():
        raise LookupError("암호화된 원본 사진 파일을 찾을 수 없습니다.")

    _, out_ext = _MIME_TO_FORMAT.get(mime_type, ("PNG", ".png"))
    tmp_base = ensure_tmp_dir(settings)
    new_asset_id = f"vid_{uuid.uuid4().hex}"
    new_thumb_id = f"thb_{uuid.uuid4().hex}"
    new_asset_dst = asset_path(settings.vault_dir, new_asset_id)
    new_thumb_dst = asset_path(settings.vault_dir, new_thumb_id)
    written: list[Path] = []

    try:
        with tempfile.TemporaryDirectory(prefix="vp-photo-", dir=str(tmp_base)) as tmpdir:
            os.chmod(tmpdir, 0o700)
            tmp_root = Path(tmpdir)
            src_plain = tmp_root / f"src{out_ext}"
            out_plain = tmp_root / f"out{out_ext}"
            out_thumb = tmp_root / "thumb.jpg"

            src_plain.write_bytes(decrypt_all(src_enc_path, master_key, owner_id, src_asset_id))

            with Image.open(src_plain) as raw:
                ensure_pixel_limit(raw)
                # 1. Always normalize EXIF orientation BEFORE any transform/crop.
                img = ImageOps.exif_transpose(raw)
                img.load()

            # 2. Blur FIRST, in source-image normalized coordinates (v1.2.2 H1).
            #    The editor stores blur strokes/rects relative to the untransformed
            #    source pixels, so rotate/flip/tilt/crop carry the blurred pixels
            #    with them and the masked content can never shift out of the blur.
            if blur is not None:
                img = apply_gaussian_blur(
                    img,
                    strokes=blur.get("strokes") or [],
                    rects=blur.get("rects") or [],
                )

            # 3. Match video editor transform order: rotate CW -> flip_h -> flip_v -> tilt -> crop
            if rotate == 90:
                img = img.transpose(Image.Transpose.ROTATE_270)
            elif rotate == 180:
                img = img.transpose(Image.Transpose.ROTATE_180)
            elif rotate == 270:
                img = img.transpose(Image.Transpose.ROTATE_90)

            if flip_h:
                img = img.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
            if flip_v:
                img = img.transpose(Image.Transpose.FLIP_TOP_BOTTOM)

            if tilt is not None:
                img = apply_perspective_tilt(
                    img,
                    straighten=float(tilt.get("straighten", 0.0)),
                    horizontal=float(tilt.get("horizontal", 0.0)),
                    vertical=float(tilt.get("vertical", 0.0)),
                )

            if crop is not None:
                cx = float(crop["x"])
                cy = float(crop["y"])
                cw = float(crop["w"])
                ch = float(crop["h"])
                if cx < 0 or cy < 0 or cw < 0.05 or ch < 0.05 or cx + cw > 1.001 or cy + ch > 1.001:
                    raise ValueError("크롭 영역이 유효 범위를 벗어났습니다.")
                iw, ih = img.width, img.height
                left = max(0, min(iw - 1, int(round(cx * iw))))
                top = max(0, min(ih - 1, int(round(cy * ih))))
                right = max(left + 1, min(iw, int(round((cx + cw) * iw))))
                bottom = max(top + 1, min(ih, int(round((cy + ch) * ih))))
                img = img.crop((left, top, right, bottom))

            if color is not None:
                img = apply_photo_color_grade(img, color)

            out_w, out_h = int(img.width), int(img.height)
            _save_edited_image(img, out_plain, mime_type)
            _make_jpeg_thumb(img, out_thumb)
            out_size = out_plain.stat().st_size
            # Hash of the bytes actually stored, so overwrite dedupe matches them.
            out_sha256 = _sha256_file(out_plain)

            settings.vault_dir.mkdir(parents=True, exist_ok=True)
            encrypt_file(out_plain, new_asset_dst, master_key, owner_id, new_asset_id)
            written.append(new_asset_dst)
            encrypt_file(out_thumb, new_thumb_dst, master_key, owner_id, new_thumb_id)
            written.append(new_thumb_dst)

        now = utc_now_iso()
        old_files: list[Path] = []

        if save_mode == "overwrite":
            with db_conn(settings.db_path) as con:
                # Read the assets the row points at NOW, right before replacing
                # them, so whichever files this save supersedes get deleted.
                current = con.execute(
                    "SELECT video_asset_id, thumb_asset_id, deleted_at FROM media_items "
                    "WHERE id = ? AND owner_id = ?",
                    (media_id, owner_id),
                ).fetchone()
                if current is None or current["deleted_at"] is not None:
                    raise LookupError("사진을 찾을 수 없습니다.")
                old_asset_id = str(current["video_asset_id"] or "")
                old_thumb_id = str(current["thumb_asset_id"] or "")
                con.execute(
                    "UPDATE media_items SET width = ?, height = ?, plain_size = ?, "
                    "video_asset_id = ?, thumb_asset_id = ?, edited_at = ?, source_sha256 = ? "
                    "WHERE id = ? AND owner_id = ?",
                    (
                        out_w, out_h, out_size, new_asset_id, new_thumb_id, now, out_sha256,
                        media_id, owner_id,
                    ),
                )
                row = con.execute(
                    "SELECT m.*, mp.title AS parent_title, wp.position_sec, wp.updated_at AS progress_updated_at "
                    "FROM media_items m "
                    "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
                    "LEFT JOIN media_items mp ON mp.id = m.parent_media_id "
                    "WHERE m.id = ? AND m.owner_id = ?",
                    (owner_id, media_id, owner_id),
                ).fetchone()
                tags = _load_tags_map(con, [media_id]).get(media_id, [])
                cols = _load_collections_map(con, [media_id]).get(media_id, [])
            if old_asset_id and old_asset_id != new_asset_id:
                old_files.append(asset_path(settings.vault_dir, old_asset_id))
            if old_thumb_id and old_thumb_id != new_thumb_id:
                if thumb_cache is not None:
                    thumb_cache.evict_asset(owner_id, old_thumb_id)
                old_files.append(asset_path(settings.vault_dir, old_thumb_id))
            # 2C: invalidate timeline cache + 2B M1: purge stale OCR/FTS5/faces/crops/vectors on overwrite
            invalidate_media_timeline_cache(settings.vault_dir, owner_id, media_id)
            if ai_engine is not None:
                ai_engine.purge_media(owner_id, media_id)
            else:
                purge_media_ocr(settings.db_path, owner_id, media_id)
                purge_media_faces(settings.db_path, settings.vault_dir, owner_id, media_id)
            if semantic_service is not None:
                semantic_service.remove_media(owner_id, media_id)
            for p in old_files:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            from .hooks import emit
            emit("ai_media_changed", owner_id)
            return _serialize_media(row, tags, cols)

        # save_mode == "copy"
        new_id = uuid.uuid4().hex
        clean_title = re.sub(r"(?:\s*\(편집본?\))+$", "", str(src["title"] or "").strip())
        base_title = (title or "").strip() or f"{clean_title} (편집본)"
        with serialized_quota_write(settings.db_path, owner_id, out_size) as con:
            con.execute(
                "INSERT INTO media_items "
                "(id, owner_id, title, channel, description, duration_sec, width, height, "
                " fps, codec, mime_type, plain_size, video_asset_id, thumb_asset_id, "
                " preview_asset_id, source_name, source_sha256, parent_media_id, edited_at, "
                " deleted_at, favorite, created_at, ingested_at, preview_summary) "
                "VALUES (?, ?, ?, ?, ?, 0.0, ?, ?, 0.0, ?, ?, ?, ?, ?, '', ?, NULL, ?, ?, NULL, 0, ?, ?, 0)",
                (
                    new_id, owner_id, base_title, str(src["channel"]), str(src["description"]),
                    out_w, out_h, str(src["codec"]), mime_type, out_size,
                    new_asset_id, new_thumb_id, str(src["source_name"]),
                    media_id, now, now, now,
                ),
            )
            # Copy source tags to edited copy
            con.execute(
                "INSERT OR IGNORE INTO media_tags (media_id, tag_id) "
                "SELECT ?, tag_id FROM media_tags WHERE media_id = ?",
                (new_id, media_id),
            )
            row = con.execute(
                "SELECT m.*, mp.title AS parent_title, wp.position_sec, wp.updated_at AS progress_updated_at "
                "FROM media_items m "
                "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
                "LEFT JOIN media_items mp ON mp.id = m.parent_media_id "
                "WHERE m.id = ? AND m.owner_id = ?",
                (owner_id, new_id, owner_id),
            ).fetchone()
            tags = _load_tags_map(con, [new_id]).get(new_id, [])
            cols = _load_collections_map(con, [new_id]).get(new_id, [])
        from .hooks import emit
        emit("ai_media_changed", owner_id)
        return _serialize_media(row, tags, cols)
    except Exception:
        for p in written:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        raise


from .hooks import register_hook as _register_hook
_register_hook("get_probe_and_thumb_photo", lambda: probe_and_thumb_photo)
