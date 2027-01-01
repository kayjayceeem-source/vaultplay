"""Per-user transparent PNG overlay asset storage and validation for Studio (LFMEv2 encrypted at rest)."""

from __future__ import annotations

import io
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from .crypto import decrypt_all, encrypt_file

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
    """Return the verified path to an owner's PNG overlay asset (.lfme2 preferred, legacy .png fallback)."""
    try:
        aid = validate_overlay_asset_id(asset_id)
    except OverlayAssetError as exc:
        raise LookupError(str(exc)) from exc
    user_dir = _user_overlay_dir(vault_dir, owner_id)
    for ext in (".lfme2", ".png"):
        target = (user_dir / f"{aid}{ext}").resolve()
        if target.is_relative_to(user_dir) and target.is_file():
            return target
    raise LookupError("오버레이 이미지를 찾을 수 없습니다.")


def read_user_overlay_png_bytes(
    vault_dir: Path,
    owner_id: int,
    asset_id: str,
    master_key: bytes | None = None,
) -> bytes:
    """Read and decrypt an owner's PNG overlay asset into bytes."""
    path = resolve_user_overlay_png(vault_dir, owner_id, asset_id)
    aid = validate_overlay_asset_id(asset_id)
    if path.suffix == ".lfme2":
        if not master_key:
            raise LookupError("보관함 키가 없어 오버레이 이미지를 복호화할 수 없습니다.")
        return decrypt_all(path, master_key, int(owner_id), f"ov_{aid}")
    return path.read_bytes()


def materialize_user_overlay_png(
    vault_dir: Path,
    owner_id: int,
    asset_id: str,
    dst_path: Path,
    master_key: bytes | None = None,
) -> Path:
    """Decrypt an owner's PNG overlay into dst_path (inside private render work_dir) for ffmpeg."""
    png_bytes = read_user_overlay_png_bytes(vault_dir, owner_id, asset_id, master_key=master_key)
    dst_path.write_bytes(png_bytes)
    try:
        os.chmod(dst_path, 0o600)
    except OSError:
        pass
    return dst_path


def _write_overlay_asset(
    user_dir: Path,
    owner_id: int,
    aid: str,
    clean_png: bytes,
    master_key: bytes | None,
) -> None:
    ext = ".lfme2" if master_key else ".png"
    dest = (user_dir / f"{aid}{ext}").resolve()
    if not dest.is_relative_to(user_dir):
        raise OverlayAssetError("잘못된 저장 경로입니다.")
    if master_key:
        fd, tmp_name = tempfile.mkstemp(prefix=f".ov-{aid}-", suffix=".png", dir=str(user_dir))
        tmp_plain = Path(tmp_name)
        try:
            os.close(fd)
            os.chmod(tmp_plain, 0o600)
            tmp_plain.write_bytes(clean_png)
            encrypt_file(tmp_plain, dest, master_key, int(owner_id), f"ov_{aid}")
        finally:
            tmp_plain.unlink(missing_ok=True)
        return
    tmp = user_dir / f".{aid}.tmp"
    tmp.write_bytes(clean_png)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(dest)


def save_user_overlay_png(
    vault_dir: Path,
    owner_id: int,
    raw_bytes: bytes,
    filename: str = "overlay.png",
    master_key: bytes | None = None,
) -> dict[str, Any]:
    """Validate a PNG upload (magic bytes, Pillow RGBA, size/dims) and store encrypted per-user."""
    if not raw_bytes:
        raise OverlayAssetError("빈 파일은 업로드할 수 없습니다.")
    if len(raw_bytes) > MAX_OVERLAY_PNG_BYTES:
        raise OverlayAssetError("PNG 파일 크기는 최대 10MB까지 지원합니다.")
    if not raw_bytes.startswith(PNG_MAGIC):
        raise OverlayAssetError("PNG 형식 파일만 업로드할 수 있습니다.")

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
    existing = list(user_dir.glob("*.lfme2")) + list(user_dir.glob("*.png"))
    if len(existing) >= MAX_OVERLAY_ASSETS_PER_USER:
        raise OverlayAssetError(f"오버레이 PNG는 사용자당 최대 {MAX_OVERLAY_ASSETS_PER_USER}개까지 저장할 수 있습니다.")

    aid = uuid.uuid4().hex
    _write_overlay_asset(user_dir, owner_id, aid, clean_png, master_key)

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


# List metadata (width, height, plaintext size) per stored file. Keyed by path and
# file identity (inode, mtime, ctime, size), so a replaced file is read again.
# Only dimensions and sizes are kept in memory, never image bytes.
_LIST_META_CACHE: dict[str, tuple[tuple[int, int, int, int], tuple[int, int, int]]] = {}
_LIST_META_CACHE_MAX = 4096


def _overlay_list_metadata(p, st, vault_dir, owner_id, aid, master_key) -> tuple[int, int, int]:
    ident = (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    key = str(p)
    hit = _LIST_META_CACHE.get(key)
    if hit is not None and hit[0] == ident:
        return hit[1]
    raw = read_user_overlay_png_bytes(vault_dir, owner_id, aid, master_key=master_key)
    with Image.open(io.BytesIO(raw)) as im:
        w, h = im.size
    meta = (w, h, len(raw))
    if len(_LIST_META_CACHE) >= _LIST_META_CACHE_MAX:
        _LIST_META_CACHE.clear()
    _LIST_META_CACHE[key] = (ident, meta)
    return meta


def list_user_overlay_pngs(
    vault_dir: Path,
    owner_id: int,
    master_key: bytes | None = None,
) -> list[dict[str, Any]]:
    user_dir = _user_overlay_dir(vault_dir, owner_id)
    candidates = list(user_dir.glob("*.lfme2")) + list(user_dir.glob("*.png"))
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    dated = []
    for p in candidates:
        try:
            dated.append((p.stat(), p))
        except OSError:
            continue
    for st, p in sorted(dated, key=lambda x: x[0].st_mtime, reverse=True):
        aid = p.stem.lower()
        if not ASSET_ID_RE.match(aid) or aid in seen:
            continue
        seen.add(aid)
        try:
            w, h, size_bytes = _overlay_list_metadata(p, st, vault_dir, owner_id, aid, master_key)
        except Exception:
            continue
        items.append({
            "asset_id": aid,
            "width": w,
            "height": h,
            "size_bytes": size_bytes,
            "url": f"/api/v1/studio/overlays/png/{aid}",
        })
    return items


def delete_user_overlay_png(vault_dir: Path, owner_id: int, asset_id: str) -> None:
    path = resolve_user_overlay_png(vault_dir, owner_id, asset_id)
    path.unlink(missing_ok=True)
