"""Encrypted video comments, single-frame extraction, and contact sheet routes.

100% encrypted at rest:
- Comments are stored in SQLite strictly as AES-256-GCM ciphertext (body_ct, body_nonce)
  with AAD bound to (owner_id, media_id, comment_id).
- Extracted PNG frames and contact sheets are encrypted on disk as LFMEv2 assets
  under vault_dir, with private 0700 temp dirs always removed in finally.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .auth import AuthenticatedUser, require_user, utc_now_iso
from .config import make_private_tempdir
from .editor import FRAME_EXTRACT_SLOTS
from .crypto import (
    VaultCryptoError,
    decrypt_all,
    decrypt_range,
    decrypt_text_field,
    encrypt_file,
    encrypt_text_field,
    read_header,
)
from .db import db_conn
from .ingest import asset_path, av1_input_decoder_args
from .naming import build_content_disposition
from .routes_media import NO_STORE_HEADERS

router = APIRouter(tags=["extras"])


class CommentCreate(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    body: str = Field(min_length=1, max_length=4000)
    at_sec: Optional[float] = Field(default=None, ge=0.0, allow_inf_nan=False)


class CommentPatch(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    body: str = Field(min_length=1, max_length=4000)
    at_sec: Optional[float] = Field(default=None, ge=0.0, allow_inf_nan=False)


class FrameExtractRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    at_sec: float = Field(ge=0.0, allow_inf_nan=False)


class ContactSheetRequest(BaseModel):
    count: int = Field(default=12, ge=4, le=24)


def _require_owned_media(con: Any, media_id: str, owner_id: int) -> Any:
    row = con.execute(
        "SELECT id, title, duration_sec, width, height, codec, video_asset_id, source_name "
        "FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
        (media_id, owner_id),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
    return row


def _decrypt_video_to_temp(
    enc_path: Path,
    dst_path: Path,
    master_key: bytes,
    owner_id: int,
    asset_id: str,
) -> None:
    hdr = read_header(enc_path)
    with open(dst_path, "wb") as out_fh:
        if hdr.plain_size > 0:
            for chunk in decrypt_range(
                enc_path, 0, hdr.plain_size - 1, master_key, owner_id, asset_id
            ):
                out_fh.write(chunk)


def _png_dimensions(png_path: Path) -> tuple[int, int]:
    """Read PNG width/height from the standard 24-byte IHDR header."""
    with open(png_path, "rb") as fh:
        hdr = fh.read(24)
    if len(hdr) == 24 and hdr[:8] == b"\x89PNG\r\n\x1a\n":
        w = int.from_bytes(hdr[16:20], "big")
        h = int.from_bytes(hdr[20:24], "big")
        return w, h
    return 0, 0


def _serialize_frame(row: Any) -> dict[str, Any]:
    mid = str(row["media_id"])
    fid = str(row["id"])
    try:
        timestamps = json.loads(str(row["timestamps_json"] or "[]"))
    except json.JSONDecodeError:
        timestamps = []
    return {
        "id": fid,
        "media_id": mid,
        "kind": str(row["kind"]),
        "at_sec": float(row["at_sec"]) if row["at_sec"] is not None else None,
        "frame_count": int(row["frame_count"] or 1),
        "width": int(row["width"] or 0),
        "height": int(row["height"] or 0),
        "timestamps": timestamps,
        "created_at": str(row["created_at"]),
        "image_url": f"/api/videos/{mid}/frames/{fid}/image",
        "download_url": f"/api/videos/{mid}/frames/{fid}/image?download=1",
    }


# ==================== Encrypted Video Comments ====================


@router.get("/api/videos/{media_id}/comments")
@router.get("/api/v1/media/{media_id}/comments")
def list_comments(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    db_path: Path = request.app.state.settings.db_path
    master_key: bytes = request.app.state.master_key
    with db_conn(db_path) as con:
        _require_owned_media(con, media_id, user.id)
        rows = con.execute(
            "SELECT id, media_id, at_sec, body_ct, body_nonce, created_at, updated_at "
            "FROM video_comments WHERE media_id = ? AND owner_id = ? "
            "ORDER BY created_at ASC, id ASC",
            (media_id, user.id),
        ).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        cid = str(r["id"])
        try:
            body = decrypt_text_field(
                bytes(r["body_ct"]),
                bytes(r["body_nonce"]),
                master_key,
                user.id,
                media_id,
                cid,
            )
        except VaultCryptoError as exc:
            raise HTTPException(status_code=500, detail="댓글 복호화에 실패했습니다.") from exc
        items.append({
            "id": cid,
            "media_id": media_id,
            "body": body,
            "at_sec": float(r["at_sec"]) if r["at_sec"] is not None else None,
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        })
    response.headers.update(NO_STORE_HEADERS)
    return {"items": items}


@router.post("/api/videos/{media_id}/comments", status_code=201)
@router.post("/api/v1/media/{media_id}/comments", status_code=201)
def create_comment(
    media_id: str,
    payload: CommentCreate,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    db_path: Path = request.app.state.settings.db_path
    master_key: bytes = request.app.state.master_key
    body_text = payload.body.strip()
    if not body_text:
        raise HTTPException(status_code=400, detail="댓글 내용을 입력해 주세요.")

    cid = uuid.uuid4().hex
    now = utc_now_iso()
    at_sec = round(float(payload.at_sec), 2) if payload.at_sec is not None else None
    ct, nonce = encrypt_text_field(body_text, master_key, user.id, media_id, cid)

    with db_conn(db_path) as con:
        _require_owned_media(con, media_id, user.id)
        con.execute(
            "INSERT INTO video_comments "
            "(id, media_id, owner_id, at_sec, body_ct, body_nonce, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (cid, media_id, user.id, at_sec, ct, nonce, now, now),
        )
    response.headers.update(NO_STORE_HEADERS)
    return {
        "id": cid,
        "media_id": media_id,
        "body": body_text,
        "at_sec": at_sec,
        "created_at": now,
        "updated_at": now,
    }


@router.patch("/api/videos/{media_id}/comments/{comment_id}")
@router.patch("/api/v1/media/{media_id}/comments/{comment_id}")
def update_comment(
    media_id: str,
    comment_id: str,
    payload: CommentPatch,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    db_path: Path = request.app.state.settings.db_path
    master_key: bytes = request.app.state.master_key
    body_text = payload.body.strip()
    if not body_text:
        raise HTTPException(status_code=400, detail="댓글 내용을 입력해 주세요.")

    now = utc_now_iso()
    ct, nonce = encrypt_text_field(body_text, master_key, user.id, media_id, comment_id)

    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT id, at_sec, created_at FROM video_comments "
            "WHERE id = ? AND media_id = ? AND owner_id = ?",
            (comment_id, media_id, user.id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="댓글을 찾을 수 없습니다.")
        at_sec = (
            round(float(payload.at_sec), 2)
            if payload.at_sec is not None
            else (float(row["at_sec"]) if row["at_sec"] is not None else None)
        )
        con.execute(
            "UPDATE video_comments SET body_ct = ?, body_nonce = ?, at_sec = ?, updated_at = ? "
            "WHERE id = ? AND media_id = ? AND owner_id = ?",
            (ct, nonce, at_sec, now, comment_id, media_id, user.id),
        )
        created_at = str(row["created_at"])

    response.headers.update(NO_STORE_HEADERS)
    return {
        "id": comment_id,
        "media_id": media_id,
        "body": body_text,
        "at_sec": at_sec,
        "created_at": created_at,
        "updated_at": now,
    }


@router.delete("/api/videos/{media_id}/comments/{comment_id}")
@router.delete("/api/v1/media/{media_id}/comments/{comment_id}")
def delete_comment(
    media_id: str,
    comment_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        cur = con.execute(
            "DELETE FROM video_comments WHERE id = ? AND media_id = ? AND owner_id = ?",
            (comment_id, media_id, user.id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="댓글을 찾을 수 없습니다.")
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "id": comment_id}


# ==================== Encrypted Frame Extraction & Contact Sheet ====================


@router.get("/api/videos/{media_id}/frames")
@router.get("/api/v1/media/{media_id}/frames")
def list_frames(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        _require_owned_media(con, media_id, user.id)
        rows = con.execute(
            "SELECT * FROM video_frames WHERE media_id = ? AND owner_id = ? "
            "ORDER BY created_at DESC, id DESC",
            (media_id, user.id),
        ).fetchall()
    response.headers.update(NO_STORE_HEADERS)
    return {"items": [_serialize_frame(r) for r in rows]}


@router.post("/api/videos/{media_id}/frames/extract", status_code=201)
@router.post("/api/v1/media/{media_id}/frames/extract", status_code=201)
def extract_single_frame(
    media_id: str,
    payload: FrameExtractRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    settings = request.app.state.settings
    master_key: bytes = request.app.state.master_key
    with db_conn(settings.db_path) as con:
        media = _require_owned_media(con, media_id, user.id)

    duration = float(media["duration_sec"] or 0.0)
    seek = max(0.0, min(float(payload.at_sec), max(0.0, duration - 0.03))) if duration > 0.05 else 0.0
    video_aid = str(media["video_asset_id"])
    src_ext = Path(str(media["source_name"] or "video.mp4")).suffix.lower() or ".mp4"
    enc_video = asset_path(settings.vault_dir, video_aid)

    frame_id = uuid.uuid4().hex
    frame_aid = f"frm_{uuid.uuid4().hex}"
    frame_dst = asset_path(settings.vault_dir, frame_aid)

    # L1: at most 2 frame/contact-sheet/poster extractions run at once.
    FRAME_EXTRACT_SLOTS.acquire()
    try:
        tmpdir = make_private_tempdir(settings, "vp-frame-")
    except BaseException:
        FRAME_EXTRACT_SLOTS.release()
        raise
    try:
        tmp_root = Path(tmpdir)
        plain_src = tmp_root / f"source{src_ext}"
        out_png = tmp_root / "frame.png"
        _decrypt_video_to_temp(enc_video, plain_src, master_key, user.id, video_aid)

        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-threads", str(max(1, settings.ffmpeg_threads)),
            "-ss", f"{seek:.3f}",
            *av1_input_decoder_args(str(media["codec"] or "")),
            "-i", str(plain_src),
            "-frames:v", "1",
            str(out_png),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0 or not out_png.exists() or out_png.stat().st_size == 0:
            fallback = [
                "ffmpeg", "-y", "-v", "error",
                "-i", str(plain_src),
                "-frames:v", "1",
                str(out_png),
            ]
            proc2 = subprocess.run(fallback, capture_output=True, text=True, timeout=60)
            if proc2.returncode != 0 or not out_png.exists() or out_png.stat().st_size == 0:
                raise HTTPException(status_code=500, detail="프레임을 추출하지 못했습니다.")

        w, h = _png_dimensions(out_png)
        encrypt_file(out_png, frame_dst, master_key, user.id, frame_aid)
    except HTTPException:
        frame_dst.unlink(missing_ok=True)
        raise
    except Exception as exc:
        frame_dst.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="프레임 암호화에 실패했습니다.") from exc
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        FRAME_EXTRACT_SLOTS.release()

    now = utc_now_iso()
    ts_list = [round(seek, 2)]
    with db_conn(settings.db_path) as con:
        con.execute(
            "INSERT INTO video_frames "
            "(id, media_id, owner_id, kind, at_sec, frame_count, width, height, asset_id, timestamps_json, created_at) "
            "VALUES (?, ?, ?, 'frame', ?, 1, ?, ?, ?, ?, ?)",
            (frame_id, media_id, user.id, round(seek, 2), w, h, frame_aid, json.dumps(ts_list), now),
        )
        row = con.execute("SELECT * FROM video_frames WHERE id = ?", (frame_id,)).fetchone()
    response.headers.update(NO_STORE_HEADERS)
    return _serialize_frame(row)


@router.post("/api/videos/{media_id}/frames/contact-sheet", status_code=201)
@router.post("/api/v1/media/{media_id}/frames/contact-sheet", status_code=201)
def create_contact_sheet(
    media_id: str,
    payload: ContactSheetRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    settings = request.app.state.settings
    master_key: bytes = request.app.state.master_key
    with db_conn(settings.db_path) as con:
        media = _require_owned_media(con, media_id, user.id)

    duration = max(0.2, float(media["duration_sec"] or 1.0))
    count = int(payload.count)
    cols = 4 if count >= 8 else min(count, 4)
    rows_n = math.ceil(count / cols)
    timestamps = [round((duration * (i + 0.5)) / count, 2) for i in range(count)]

    video_aid = str(media["video_asset_id"])
    src_ext = Path(str(media["source_name"] or "video.mp4")).suffix.lower() or ".mp4"
    enc_video = asset_path(settings.vault_dir, video_aid)

    frame_id = uuid.uuid4().hex
    sheet_aid = f"sht_{uuid.uuid4().hex}"
    sheet_dst = asset_path(settings.vault_dir, sheet_aid)

    FRAME_EXTRACT_SLOTS.acquire()
    try:
        tmpdir = make_private_tempdir(settings, "vp-sheet-")
    except BaseException:
        FRAME_EXTRACT_SLOTS.release()
        raise
    try:
        tmp_root = Path(tmpdir)
        plain_src = tmp_root / f"source{src_ext}"
        out_png = tmp_root / "contact_sheet.png"
        _decrypt_video_to_temp(enc_video, plain_src, master_key, user.id, video_aid)

        fps_rate = max(0.05, count / duration)
        vf = f"fps={fps_rate:.6f},scale=320:-2,tile={cols}x{rows_n}:padding=4:margin=4:color=0x11151c"
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-threads", str(max(1, settings.ffmpeg_threads)),
            *av1_input_decoder_args(str(media["codec"] or "")),
            "-i", str(plain_src),
            "-vf", vf,
            "-frames:v", "1",
            str(out_png),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if proc.returncode != 0 or not out_png.exists() or out_png.stat().st_size == 0:
            raise HTTPException(status_code=500, detail="컨택트 시트를 생성하지 못했습니다.")

        w, h = _png_dimensions(out_png)
        encrypt_file(out_png, sheet_dst, master_key, user.id, sheet_aid)
    except HTTPException:
        sheet_dst.unlink(missing_ok=True)
        raise
    except Exception as exc:
        sheet_dst.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="컨택트 시트 암호화에 실패했습니다.") from exc
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        FRAME_EXTRACT_SLOTS.release()

    now = utc_now_iso()
    with db_conn(settings.db_path) as con:
        con.execute(
            "INSERT INTO video_frames "
            "(id, media_id, owner_id, kind, at_sec, frame_count, width, height, asset_id, timestamps_json, created_at) "
            "VALUES (?, ?, ?, 'contact_sheet', NULL, ?, ?, ?, ?, ?, ?)",
            (frame_id, media_id, user.id, count, w, h, sheet_aid, json.dumps(timestamps), now),
        )
        row = con.execute("SELECT * FROM video_frames WHERE id = ?", (frame_id,)).fetchone()
    response.headers.update(NO_STORE_HEADERS)
    return _serialize_frame(row)


@router.get("/api/videos/{media_id}/frames/{frame_id}/image")
@router.get("/api/v1/media/{media_id}/frames/{frame_id}/image")
def get_frame_image(
    media_id: str,
    frame_id: str,
    request: Request,
    download: bool = Query(default=False),
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    settings = request.app.state.settings
    master_key: bytes = request.app.state.master_key
    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT asset_id, kind, at_sec FROM video_frames "
            "WHERE id = ? AND media_id = ? AND owner_id = ?",
            (frame_id, media_id, user.id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="프레임을 찾을 수 없습니다.")

    aid = str(row["asset_id"])
    enc_path = asset_path(settings.vault_dir, aid)
    try:
        png_bytes = decrypt_all(enc_path, master_key, user.id, aid)
    except VaultCryptoError as exc:
        raise HTTPException(status_code=404, detail="암호화된 프레임 파일을 열 수 없습니다.") from exc

    headers = dict(NO_STORE_HEADERS)
    if download:
        fname = (
            f"contact-sheet-{frame_id[:8]}.png"
            if str(row["kind"]) == "contact_sheet"
            else f"frame-{frame_id[:8]}.png"
        )
        headers["Content-Disposition"] = build_content_disposition(fname)
    return Response(content=png_bytes, media_type="image/png", headers=headers)


@router.delete("/api/videos/{media_id}/frames/{frame_id}")
@router.delete("/api/v1/media/{media_id}/frames/{frame_id}")
def delete_frame(
    media_id: str,
    frame_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    settings = request.app.state.settings
    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT asset_id FROM video_frames WHERE id = ? AND media_id = ? AND owner_id = ?",
            (frame_id, media_id, user.id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="프레임을 찾을 수 없습니다.")
        aid = str(row["asset_id"])
        con.execute(
            "DELETE FROM video_frames WHERE id = ? AND media_id = ? AND owner_id = ?",
            (frame_id, media_id, user.id),
        )
    try:
        asset_path(settings.vault_dir, aid).unlink(missing_ok=True)
    except OSError:
        pass
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "id": frame_id}


@router.get("/api/frames")
@router.get("/api/v1/frames")
def list_all_frames(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """All extracted frames/contact sheets owned by the caller (owner-scoped)."""
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        rows = con.execute(
            "SELECT vf.*, m.title AS media_title, m.deleted_at AS media_deleted_at "
            "FROM video_frames vf JOIN media_items m ON m.id = vf.media_id "
            "WHERE vf.owner_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL "
            "ORDER BY vf.created_at DESC, vf.id DESC",
            (user.id, user.id),
        ).fetchall()
    items = []
    for r in rows:
        item = _serialize_frame(r)
        item["media_title"] = str(r["media_title"] or "")
        items.append(item)
    response.headers.update(NO_STORE_HEADERS)
    return {"items": items, "count": len(items)}
