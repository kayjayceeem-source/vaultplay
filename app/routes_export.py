"""Streaming ZIP64 download and direct streaming video upload routes."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import anyio
from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .auth import AuthenticatedUser, require_user
from .crypto import decrypt_range, read_header
from .db import db_conn
from .ingest import (
    ALLOWED_EXTS,
    asset_path,
    encrypt_and_register_video,
    find_duplicate_by_source_sha256,
    sanitize_ingest_error,
)
from .routes_media import (
    NO_STORE_HEADERS,
    _load_collections_map,
    _load_tags_map,
    _serialize_media,
)
from .zipstream import (
    ZipEntry,
    deduplicate_arcnames,
    sanitize_zip_filename,
    stream_zip_entries,
)

router = APIRouter(tags=["export"])

MAX_ZIP_ITEMS = 200
UPLOAD_CHUNK_SIZE = 256 * 1024  # 256 KiB streaming chunks


class ZipExportRequest(BaseModel):
    media_ids: list[str] = Field(default_factory=list)
    collection_id: Optional[str] = Field(default=None, max_length=64)
    filter: Optional[str] = Field(default=None, max_length=32)


def _content_disposition(filename: str) -> str:
    ascii_fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in filename)
    encoded = quote(filename, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


@router.post("/api/v1/export/zip")
@router.post("/api/export/zip")
def export_zip(
    payload: ZipExportRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> StreamingResponse:
    settings = request.app.state.settings
    master_key: bytes = request.app.state.master_key

    zip_name = "vaultplay-export.zip"
    rows = []
    with db_conn(settings.db_path) as con:
        if payload.collection_id:
            col = con.execute(
                "SELECT id, name FROM collections WHERE id = ? AND owner_id = ?",
                (payload.collection_id, user.id),
            ).fetchone()
            if col is None:
                raise HTTPException(status_code=404, detail="컬렉션을 찾을 수 없습니다.")
            zip_name = sanitize_zip_filename(f"{col['name']}.zip", fallback_ext=".zip")
            rows = con.execute(
                "SELECT m.id, m.title, m.source_name, m.video_asset_id, m.plain_size "
                "FROM media_items m "
                "JOIN collection_items ci ON ci.media_id = m.id AND ci.collection_id = ? "
                "WHERE m.owner_id = ? AND m.deleted_at IS NULL "
                "ORDER BY ci.position ASC, ci.added_at ASC "
                "LIMIT ?",
                (payload.collection_id, user.id, MAX_ZIP_ITEMS + 1),
            ).fetchall()
        elif payload.filter == "edited" and not payload.media_ids:
            zip_name = "vaultplay-edited.zip"
            rows = con.execute(
                "SELECT id, title, source_name, video_asset_id, plain_size "
                "FROM media_items "
                "WHERE owner_id = ? AND deleted_at IS NULL "
                "AND (parent_media_id IS NOT NULL OR edited_at IS NOT NULL) "
                "ORDER BY ingested_at DESC LIMIT ?",
                (user.id, MAX_ZIP_ITEMS + 1),
            ).fetchall()
        else:
            unique_ids = list(dict.fromkeys(mid.strip() for mid in payload.media_ids if mid and mid.strip()))
            if not unique_ids:
                raise HTTPException(status_code=400, detail="다운로드할 영상을 1개 이상 선택해 주세요.")
            if len(unique_ids) > MAX_ZIP_ITEMS:
                raise HTTPException(
                    status_code=400,
                    detail=f"한 번에 최대 {MAX_ZIP_ITEMS}개까지 ZIP으로 내보낼 수 있습니다.",
                )
            placeholders = ",".join("?" for _ in unique_ids)
            rows = con.execute(
                f"SELECT id, title, source_name, video_asset_id, plain_size "
                f"FROM media_items "
                f"WHERE owner_id = ? AND deleted_at IS NULL AND id IN ({placeholders})",
                [user.id] + unique_ids,
            ).fetchall()

    if not rows:
        raise HTTPException(status_code=400, detail="내보낼 수 있는 영상이 없습니다.")
    if len(rows) > MAX_ZIP_ITEMS:
        raise HTTPException(
            status_code=400,
            detail=f"한 번에 최대 {MAX_ZIP_ITEMS}개까지 ZIP으로 내보낼 수 있습니다.",
        )

    raw_names: list[str] = []
    valid_rows = []
    for r in rows:
        enc_path = asset_path(settings.vault_dir, str(r["video_asset_id"]))
        if not enc_path.exists():
            continue
        ext = Path(str(r["source_name"] or "video.mp4")).suffix.lower() or ".mp4"
        base_title = str(r["title"] or "").strip()
        candidate = f"{base_title}{ext}" if base_title else str(r["source_name"] or f"video{ext}")
        raw_names.append(sanitize_zip_filename(candidate, fallback_ext=ext))
        valid_rows.append((r, enc_path))

    if not valid_rows:
        raise HTTPException(status_code=404, detail="암호화된 미디어 파일을 찾을 수 없습니다.")

    arcnames = deduplicate_arcnames(raw_names)
    entries: list[ZipEntry] = []
    for (r, enc_path), arcname in zip(valid_rows, arcnames):
        aid = str(r["video_asset_id"])
        owner_id = user.id

        def _make_opener(p: Path = enc_path, asset_id: str = aid, oid: int = owner_id):
            def _open():
                hdr = read_header(p)
                if hdr.plain_size == 0:
                    return iter(())
                return decrypt_range(p, 0, hdr.plain_size - 1, master_key, oid, asset_id)
            return _open

        entries.append(ZipEntry(arcname=arcname, open_chunks=_make_opener()))

    return StreamingResponse(
        stream_zip_entries(entries),
        media_type="application/zip",
        headers={
            **NO_STORE_HEADERS,
            "Content-Disposition": _content_disposition(zip_name),
        },
    )


@router.post("/api/v1/media/upload", status_code=201)
@router.post("/api/media/upload", status_code=201)
async def upload_media(
    request: Request,
    file: UploadFile = File(...),
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    """Stream-upload a video directly into VaultPlay with source_sha256 dedupe."""
    settings = request.app.state.settings
    master_key: bytes = request.app.state.master_key

    orig_name = Path(file.filename or "upload.mp4").name
    ext = Path(orig_name).suffix.lower()
    if ext not in ALLOWED_EXTS:
        raise HTTPException(
            status_code=400,
            detail="지원하지 않는 파일 형식입니다. (.mp4, .mkv, .webm, .mov, .m4v)",
        )

    tmpdir = tempfile.mkdtemp(prefix="vp-upload-")
    os.chmod(tmpdir, 0o700)
    tmp_path = Path(tmpdir) / f"upload{ext}"
    try:
        hasher = hashlib.sha256()
        total_bytes = 0
        with open(tmp_path, "wb") as out_fh:
            while True:
                chunk = await file.read(UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
                out_fh.write(chunk)
                total_bytes += len(chunk)
        await file.close()

        if total_bytes <= 0:
            raise HTTPException(status_code=400, detail="빈 파일은 업로드할 수 없습니다.")

        sha256_hex = hasher.hexdigest()

        # Apply the exact same source_sha256-only dedupe rule as inbox ingest.
        existing_id = await anyio.to_thread.run_sync(
            find_duplicate_by_source_sha256, settings.db_path, user.id, sha256_hex
        )
        if existing_id is not None:
            return JSONResponse(
                status_code=200,
                content={
                    "duplicate": True,
                    "media_id": existing_id,
                    "detail": "이미 보관함에 있는 동일한 원본 영상입니다.",
                },
                headers=NO_STORE_HEADERS,
            )

        def _process_upload() -> dict[str, Any]:
            media_id = encrypt_and_register_video(
                settings=settings,
                master_key=master_key,
                owner_id=user.id,
                src_path=tmp_path,
                source_name=orig_name,
                file_size=total_bytes,
                sha256_hex=sha256_hex,
                default_channel="직접 업로드",
                job_id=None,
            )
            with db_conn(settings.db_path) as con:
                row = con.execute(
                    "SELECT m.*, wp.position_sec, wp.updated_at AS progress_updated_at "
                    "FROM media_items m "
                    "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
                    "WHERE m.id = ? AND m.owner_id = ?",
                    (user.id, media_id, user.id),
                ).fetchone()
                tags = _load_tags_map(con, [media_id]).get(media_id, [])
                cols = _load_collections_map(con, [media_id]).get(media_id, [])
            return _serialize_media(row, tags, cols)

        try:
            item = await anyio.to_thread.run_sync(_process_upload)
        except Exception as exc:
            detail = sanitize_ingest_error(str(exc))[:240]
            raise HTTPException(
                status_code=400,
                detail=f"유효한 동영상 파일이 아닙니다: {detail}",
            ) from exc

        return JSONResponse(
            status_code=201,
            content={"duplicate": False, "item": item},
            headers=NO_STORE_HEADERS,
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
