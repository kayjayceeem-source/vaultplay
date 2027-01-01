"""Streaming ZIP64 download and direct streaming video upload routes."""

from __future__ import annotations
from .db import db_write_conn

import hashlib
import shutil
from pathlib import Path
from typing import Any, Optional

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from python_multipart import MultipartParser
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import parse_options_header

from .auth import AuthenticatedUser, require_user
from .upload_priority import prioritize_upload
from .config import make_private_tempdir
from .crypto import decrypt_range, read_header
from .db import db_conn
from .naming import build_content_disposition
from .quotas import enforce_user_quota, get_remaining_quota_bytes
from .photo_edit import ImageTooLargeError
from .ingest import (
    ALLOWED_EXTS,
    asset_path,
    encrypt_and_register_video,
    find_duplicate_by_source_sha256,
    sanitize_ingest_error,
)
from .upload_collections import (
    owned_media_exists,
    file_uploaded_media,
    find_owned_collection,
)
from .routes_media_helpers import (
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
    return build_content_disposition(filename)


@router.post("/api/v1/export/zip")
@router.post("/api/export/zip")
def export_zip(
    payload: ZipExportRequest,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> StreamingResponse:
    settings = request.app.state.settings
    master_key: bytes = request.app.state.master_key

    rows, zip_name = _export_zip_step(payload, settings, user)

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


def _load_serialized_item(db_path: Path, user_id: int, media_id: str) -> dict[str, Any] | None:
    """Serialize one owned media row with fresh tags and collection ids."""
    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT m.*, wp.position_sec, wp.updated_at AS progress_updated_at "
            "FROM media_items m "
            "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
            "WHERE m.id = ? AND m.owner_id = ?",
            (user_id, media_id, user_id),
        ).fetchone()
        if row is None:
            return None
        tags = _load_tags_map(con, [media_id]).get(media_id, [])
        cols = _load_collections_map(con, [media_id]).get(media_id, [])
    return _serialize_media(row, tags, cols)


class _UploadTooLarge(Exception):
    """Raised while streaming when the uploaded file exceeds max_upload_bytes."""


class _UploadRejected(Exception):
    """Raised for a malformed or unsupported multipart upload body."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _too_large_response() -> JSONResponse:
    return JSONResponse(
        status_code=413,
        content={"detail": "업로드 파일이 허용된 최대 크기를 초과했습니다."},
        headers=NO_STORE_HEADERS,
    )


def _declared_length_exceeds(request: Request, limit: int) -> bool:
    raw = request.headers.get("content-length")
    if raw is None:
        return False
    try:
        declared = int(raw.strip())
    except ValueError:
        return False
    return declared > limit


class _MultipartFileSink:
    """Stream the `file` part of a multipart body straight into one open file.

    Unlike Starlette's UploadFile, nothing is spooled to the system temp dir:
    bytes go directly to the private work file, and the cumulative file size is
    checked on every chunk so an oversized body is cut off early.
    """

    def __init__(self, out_fh: Any, limit: int) -> None:
        self._out = out_fh
        self._limit = limit
        self.hasher = hashlib.sha256()
        self.total_bytes = 0
        self.filename: str | None = None
        self._header_field = b""
        self._header_value = b""
        self._headers: dict[bytes, bytes] = {}
        self._part_is_file = False
        self._files_seen = 0

    def on_part_begin(self) -> None:
        self._headers = {}
        self._part_is_file = False

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._header_field += data[start:end]

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._header_value += data[start:end]

    def on_header_end(self) -> None:
        self._headers[self._header_field.strip().lower()] = self._header_value.strip()
        self._header_field = b""
        self._header_value = b""

    def on_headers_finished(self) -> None:
        disposition, options = parse_options_header(self._headers.get(b"content-disposition", b""))
        if disposition != b"form-data" or options.get(b"name") != b"file":
            return
        if b"filename" not in options:
            return
        self._files_seen += 1
        if self._files_seen > 1:
            raise _UploadRejected("한 번에 파일 1개만 업로드할 수 있습니다.")
        self._part_is_file = True
        self.filename = options[b"filename"].decode("utf-8", errors="replace")

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if not self._part_is_file:
            return
        chunk = data[start:end]
        self.total_bytes += len(chunk)
        if self.total_bytes > self._limit:
            raise _UploadTooLarge()
        self.hasher.update(chunk)
        self._out.write(chunk)

    def on_part_end(self) -> None:
        self._part_is_file = False


async def _stream_multipart_file(request: Request, sink: _MultipartFileSink) -> None:
    content_type = request.headers.get("content-type", "")
    media_type, params = parse_options_header(content_type)
    boundary = params.get(b"boundary")
    if media_type != b"multipart/form-data" or not boundary:
        raise _UploadRejected("multipart/form-data 형식의 업로드가 필요합니다.")
    try:
        parser = MultipartParser(
            boundary,
            callbacks={
                "on_part_begin": sink.on_part_begin,
                "on_header_field": sink.on_header_field,
                "on_header_value": sink.on_header_value,
                "on_header_end": sink.on_header_end,
                "on_headers_finished": sink.on_headers_finished,
                "on_part_data": sink.on_part_data,
                "on_part_end": sink.on_part_end,
            },
        )
    except FormParserError as exc:
        raise _UploadRejected("업로드 본문을 해석할 수 없습니다.") from exc
    try:
        async for chunk in request.stream():
            if chunk:
                parser.write(chunk)
        parser.finalize()
    except (_UploadTooLarge, _UploadRejected):
        raise
    except Exception as exc:
        raise _UploadRejected("업로드 본문을 해석할 수 없습니다.") from exc
    finally:
        parser.close()


def _restore_if_trashed(db_path, owner_id: int, media_id: str) -> bool:
    """Clear deleted_at when the duplicate is in Trash. Returns True if it was restored."""

    with db_write_conn(db_path) as con:
        cur = con.execute(
            "UPDATE media_items SET deleted_at = NULL "
            "WHERE id = ? AND owner_id = ? AND deleted_at IS NOT NULL",
            (media_id, owner_id),
        )
        return cur.rowcount == 1


# The app sends one file part; multipart headers and an optional title are small.
# This allowance keeps files that exactly fit, and duplicate files, from being
# rejected only because Content-Length also counts multipart framing.
_UPLOAD_MULTIPART_ALLOWANCE = 64 * 1024


def _reject_over_quota_upload_before_body(request: Request, db_path: Path, owner_id: int) -> None:
    """Reject uploads that cannot fit and cannot match an existing (or trashed) item.

    Possible duplicates are still received because only their hash can confirm a
    match. Edited items may retain the original hash with a different stored size,
    so their original size is unknown here. The exact quota check runs after hashing.
    """
    raw = request.headers.get("content-length")
    if raw is None:
        return
    try:
        declared = int(raw.strip())
    except ValueError:
        return
    if declared <= 0:
        return

    with db_conn(db_path) as con:
        remaining = get_remaining_quota_bytes(con, owner_id)
        if remaining is None or declared <= remaining:
            return
        if remaining > 0 and declared - _UPLOAD_MULTIPART_ALLOWANCE <= remaining:
            return
        possible_duplicate = con.execute(
            """
            SELECT 1 FROM media_items
            WHERE owner_id = ? AND source_sha256 IS NOT NULL AND source_sha256 != ''
              AND (edited_at IS NOT NULL OR (plain_size < ? AND plain_size >= ?))
            LIMIT 1
            """,
            (owner_id, declared, declared - _UPLOAD_MULTIPART_ALLOWANCE),
        ).fetchone()
        if possible_duplicate is None:
            enforce_user_quota(con, owner_id, declared)


@router.post("/api/v1/media/upload", status_code=201)
@router.post("/api/media/upload", status_code=201)
async def upload_media(
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
    collection_id: Optional[str] = Query(default=None),
    folder_name: Optional[str] = Query(default=None),
) -> Response:
    """Stream-upload a video directly into VaultPlay with source_sha256 dedupe.

    The body is parsed as a stream and written once into a 0700 directory under
    settings.tmp_dir (never /tmp). Bodies over settings.max_upload_bytes are
    rejected with 413, either up front via Content-Length or mid-stream.
    """
    settings = request.app.state.settings
    master_key: bytes = request.app.state.master_key
    limit = settings.max_upload_bytes

    if _declared_length_exceeds(request, limit):
        return _too_large_response()
    # v0.2.6 collection-as-folder: validate the target before reading the body so
    # a bad target never leaves a stored upload behind. Unknown and other users'
    # collections both answer 404.
    target_collection_id = (collection_id or "").strip() or None
    if target_collection_id is not None:
        with db_conn(settings.db_path) as con:
            if find_owned_collection(con, user.id, target_collection_id) is None:
                raise HTTPException(status_code=404, detail="컬렉션을 찾을 수 없습니다.")

    _reject_over_quota_upload_before_body(request, settings.db_path, user.id)

    tmpdir = make_private_tempdir(settings, "vp-upload-")
    tmp_root = Path(tmpdir)
    tmp_path = tmp_root / "upload.bin"
    try:
        with open(tmp_path, "wb") as out_fh:
            sink = _MultipartFileSink(out_fh, limit)
            try:
                await _stream_multipart_file(request, sink)
            except _UploadTooLarge:
                return _too_large_response()
            except _UploadRejected as exc:
                raise HTTPException(status_code=400, detail=exc.detail) from exc

        if sink.filename is None:
            raise HTTPException(status_code=422, detail="업로드할 파일(file)이 없습니다.")
        orig_name = Path(sink.filename or "upload.mp4").name
        ext = Path(orig_name).suffix.lower()
        if ext not in ALLOWED_EXTS:
            raise HTTPException(
                status_code=400,
                detail="지원하지 않는 파일 형식입니다. (.mp4, .mkv, .webm, .mov, .m4v, .jpg, .jpeg, .png, .webp, .mp3, .m4a, .opus, .flac, .wav, .ogg)",
            )
        total_bytes = sink.total_bytes
        if total_bytes <= 0:
            raise HTTPException(status_code=400, detail="빈 파일은 업로드할 수 없습니다.")

        sha256_hex = sink.hasher.hexdigest()

        # Apply the exact same source_sha256-only dedupe rule as inbox ingest.
        existing_id = await anyio.to_thread.run_sync(
            find_duplicate_by_source_sha256, settings.db_path, user.id, sha256_hex
        )
        if existing_id is not None:
            # v1.6.2: re-uploading a file that sits in Trash restores it, so the upload
            # does not look lost. Filing below then links it like any other duplicate.
            restored = await anyio.to_thread.run_sync(
                _restore_if_trashed, settings.db_path, user.id, existing_id
            )
            if restored:
                from .proxy import notify_proxy_workers
                notify_proxy_workers(existing_id)
                sem = getattr(request.app.state, "semantic_service", None)
                if sem is not None:
                    sem.invalidate_owner(user.id)
            # A duplicate dropped onto a collection still joins that collection.
            # v1.6.3 I1: if the matched item is permanently deleted meanwhile, filing or
            # loading it fails or returns None; store the upload as a new item instead
            # of answering 500.
            item = None
            target, added, in_trash = None, [], False
            try:
                target, added, in_trash = await anyio.to_thread.run_sync(
                    lambda: file_uploaded_media(
                        settings.db_path,
                        user.id,
                        existing_id,
                        target_collection_id=target_collection_id,
                        folder_name=folder_name,
                    )
                )
                item = await anyio.to_thread.run_sync(
                    _load_serialized_item, settings.db_path, user.id, existing_id
                )
            except Exception:
                if owned_media_exists(settings.db_path, user.id, existing_id):
                    raise
            if item is None:
                existing_id = None
            if existing_id is not None:
                detail = "이미 보관함에 있는 동일한 원본 영상입니다."
                if target is not None and target.name:
                    detail = f"이미 보관함에 있어 «{target.name}» 컬렉션에 추가했습니다."
                if restored:
                    detail = "휴지통에 같은 파일이 있어 복원했습니다."
                return JSONResponse(
                    status_code=200,
                    content={
                        "duplicate": True,
                        "in_trash": in_trash,
                        "restored": restored,
                        "media_id": existing_id,
                        "detail": detail,
                        "item": item,
                        "target_collection": target.as_dict() if target else None,
                        "added_to_collections": [c.as_dict() for c in added],
                    },
                    headers=NO_STORE_HEADERS,
                )

        # Enforce exact user storage quota before encrypting a new (non-duplicate) file.
        with db_conn(settings.db_path) as con:
            enforce_user_quota(con, user.id, total_bytes)

        filed: dict[str, Any] = {}

        @prioritize_upload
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
            target, added, _in_trash = file_uploaded_media(
                settings.db_path,
                user.id,
                media_id,
                target_collection_id=target_collection_id,
                folder_name=folder_name,
            )
            filed["target"] = target
            filed["added"] = added
            return _load_serialized_item(settings.db_path, user.id, media_id)

        try:
            item = await anyio.to_thread.run_sync(_process_upload)
        except HTTPException:
            raise
        except ImageTooLargeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            detail = sanitize_ingest_error(str(exc))[:240]
            raise HTTPException(
                status_code=400,
                detail=f"유효한 미디어 파일이 아닙니다: {detail}",
            ) from exc

        target = filed.get("target")
        added = filed.get("added", [])
        return JSONResponse(
            status_code=201,
            content={
                "duplicate": False,
                "item": item,
                "target_collection": target.as_dict() if target else None,
                "added_to_collections": [c.as_dict() for c in added],
            },
            headers=NO_STORE_HEADERS,
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _export_zip_step(payload, settings, user):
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
    return rows, zip_name

