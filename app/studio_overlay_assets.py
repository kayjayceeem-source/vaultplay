"""Per-user transparent PNG overlay asset storage and validation for Studio."""

from __future__ import annotations

import io
import os
import re
import uuid
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
ASSET_ID_RE = re.compile(r"^[0-9a-f]{32}$")
MAX_OVERLAY_PNG_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_OVERLAY_PNG_DIM = 4096
MAX_OVERLAY_PNG_PIXELS = 4096 * 4096
MAX_OVERLAY_ASSETS_PER_USER = 100


class OverlayAssetError(ValueError):
    """Raised when an uploaded PNG overlay fails validation."""


def _user_overlay_dir(vault_dir: Path, owner_id: int) -> Path:
    base = (vault_dir / "studio_overlays" / f"u{int(owner_id)}").resolve()
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return base


def validate_overlay_asset_id(asset_id: str) -> str:
    aid = (asset_id or "").strip().lower()
    if not ASSET_ID_RE.match(aid):
        raise OverlayAssetError("유효하지 않은 오버레이 이미지 ID입니다.")
    return aid


def resolve_user_overlay_png(vault_dir: Path, owner_id: int, asset_id: str) -> Path:
    """Return the verified path to an owner's PNG overlay asset, or raise LookupError."""
    try:
        aid = validate_overlay_asset_id(asset_id)
    except OverlayAssetError as exc:
        raise LookupError(str(exc)) from exc
    user_dir = _user_overlay_dir(vault_dir, owner_id)
    target = (user_dir / f"{aid}.png").resolve()
    if not target.is_relative_to(user_dir) or not target.is_file():
        raise LookupError("오버레이 이미지를 찾을 수 없습니다.")
    return target


def save_user_overlay_png(
    vault_dir: Path,
    owner_id: int,
    raw_bytes: bytes,
    filename: str = "overlay.png",
) -> dict[str, Any]:
    """Validate a PNG upload (magic bytes, Pillow RGBA, size/dims) and store per-user."""
    if not raw_bytes:
        raise OverlayAssetError("빈 파일은 업로드할 수 없습니다.")
    if len(raw_bytes) > MAX_OVERLAY_PNG_BYTES:
        raise OverlayAssetError("PNG 파일 크기는 최대 10MB까지 지원합니다.")
    if not raw_bytes.startswith(PNG_MAGIC):
        raise OverlayAssetError("PNG 형식 파일만 업로드할 수 있습니다.")

    # Verify PNG integrity and dimensions without decompression bombs
    prev_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_OVERLAY_PNG_PIXELS
    try:
        with Image.open(io.BytesIO(raw_bytes)) as probe:
            if probe.format != "PNG":
                raise OverlayAssetError("PNG 형식 파일만 업로드할 수 있습니다.")
            probe.verify()
        with Image.open(io.BytesIO(raw_bytes)) as img:
            w, h = img.size
            if w < 1 or h < 1 or w > MAX_OVERLAY_PNG_DIM or h > MAX_OVERLAY_PNG_DIM:
                raise OverlayAssetError(f"이미지 크기는 최대 {MAX_OVERLAY_PNG_DIM}x{MAX_OVERLAY_PNG_DIM}px까지 지원합니다.")
            if w * h > MAX_OVERLAY_PNG_PIXELS:
                raise OverlayAssetError("이미지 해상도가 허용 범위를 초과했습니다.")
            rgba = img.convert("RGBA")
            alpha_extrema = rgba.getchannel("A").getextrema()
            has_alpha = bool(alpha_extrema and alpha_extrema[0] < 255)
            out_buf = io.BytesIO()
            rgba.save(out_buf, format="PNG", optimize=False)
            clean_png = out_buf.getvalue()
    except OverlayAssetError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise OverlayAssetError("손상되었거나 지원하지 않는 PNG 파일입니다.") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = prev_max

    user_dir = _user_overlay_dir(vault_dir, owner_id)
    existing = list(user_dir.glob("*.png"))
    if len(existing) >= MAX_OVERLAY_ASSETS_PER_USER:
        raise OverlayAssetError(f"오버레이 PNG는 사용자당 최대 {MAX_OVERLAY_ASSETS_PER_USER}개까지 저장할 수 있습니다.")

    aid = uuid.uuid4().hex
    dest = (user_dir / f"{aid}.png").resolve()
    if not dest.is_relative_to(user_dir):
        raise OverlayAssetError("잘못된 저장 경로입니다.")
    tmp = user_dir / f".{aid}.tmp"
    tmp.write_bytes(clean_png)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(dest)

    safe_name = Path(filename or "overlay.png").name[:80]
    if not safe_name.lower().endswith(".png"):
        safe_name = f"{safe_name}.png"
    return {
        "asset_id": aid,
        "width": w,
        "height": h,
        "has_alpha": has_alpha,
        "size_bytes": len(clean_png),
        "filename": safe_name,
        "url": f"/api/v1/studio/overlays/png/{aid}",
    }


def list_user_overlay_pngs(vault_dir: Path, owner_id: int) -> list[dict[str, Any]]:
    user_dir = _user_overlay_dir(vault_dir, owner_id)
    items: list[dict[str, Any]] = []
    for p in sorted(user_dir.glob("*.png"), key=lambda x: x.stat().st_mtime, reverse=True):
        aid = p.stem.lower()
        if not ASSET_ID_RE.match(aid):
            continue
        w = h = 0
        try:
            with Image.open(p) as im:
                w, h = im.size
        except OSError:
            continue
        items.append({
            "asset_id": aid,
            "width": w,
            "height": h,
            "size_bytes": p.stat().st_size,
            "url": f"/api/v1/studio/overlays/png/{aid}",
        })
    return items


def delete_user_overlay_png(vault_dir: Path, owner_id: int, asset_id: str) -> None:
    target = resolve_user_overlay_png(vault_dir, owner_id, asset_id)
    target.unlink(missing_ok=True)
