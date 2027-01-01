"""Streaming, serialization, similarity scoring, and timeline-lookup helpers for routes_media."""

from __future__ import annotations

import re
import secrets
import sqlite3
import struct
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from .auth import AuthenticatedUser
from .crypto import VaultCryptoError, decrypt_range, read_header
from .db import db_conn
from .ingest import asset_path
from .media_timeline_cache import validate_media_id_strict
from .naming import build_content_disposition, sanitize_export_filename
from .proxy import proxy_asset_id
from .thumb_urls import media_thumb_url

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
ASPECT_TOLERANCE = 0.12

NO_STORE_HEADERS = {
    "Cache-Control": "private, no-store",
    "Pragma": "no-cache",
}

def _parse_range(range_header: str, total_size: int) -> tuple[int, int]:
    """Parse a single HTTP byte range; raises HTTPException(416) on invalid range."""
    if total_size <= 0:
        raise HTTPException(
            status_code=416,
            detail="Range Not Satisfiable",
            headers={"Content-Range": f"bytes */{total_size}", **NO_STORE_HEADERS},
        )
    match = _RANGE_RE.match(range_header.strip())
    if not match:
        raise HTTPException(
            status_code=416,
            detail="Invalid Range header",
            headers={"Content-Range": f"bytes */{total_size}", **NO_STORE_HEADERS},
        )
    start_s, end_s = match.group(1), match.group(2)
    if not start_s and not end_s:
        raise HTTPException(
            status_code=416,
            detail="Empty Range header",
            headers={"Content-Range": f"bytes */{total_size}", **NO_STORE_HEADERS},
        )
    if not start_s:
        suffix = int(end_s)
        if suffix <= 0:
            raise HTTPException(
                status_code=416,
                detail="Zero suffix range",
                headers={"Content-Range": f"bytes */{total_size}", **NO_STORE_HEADERS},
            )
        start = max(0, total_size - suffix)
        end = total_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else total_size - 1
        if start >= total_size or end < start:
            raise HTTPException(
                status_code=416,
                detail="Range out of bounds",
                headers={"Content-Range": f"bytes */{total_size}", **NO_STORE_HEADERS},
            )
        end = min(end, total_size - 1)
    return start, end


def _stream_encrypted_asset(
    request: Request,
    file_path: Path,
    owner_id: int,
    asset_id: str,
    mime_type: str,
    extra_headers: dict[str, str] | None = None,
    disposition: str | None = None,
) -> Response:
    master_key: bytes = request.app.state.master_key
    base = {**NO_STORE_HEADERS, **(extra_headers or {})}
    if disposition:
        base["Content-Disposition"] = disposition
    try:
        hdr = read_header(file_path)
    except VaultCryptoError as exc:
        raise HTTPException(status_code=404, detail="암호화된 미디어 파일을 열 수 없습니다.") from exc

    total = hdr.plain_size
    range_header = request.headers.get("range")

    if range_header:
        start, end = _parse_range(range_header, total)
        length = end - start + 1
        headers = {
            **base,
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{end}/{total}",
            "Content-Length": str(length),
        }
        return StreamingResponse(
            decrypt_range(file_path, start, end, master_key, owner_id, asset_id),
            status_code=206,
            media_type=mime_type,
            headers=headers,
        )

    headers = {
        **base,
        "Accept-Ranges": "bytes",
        "Content-Length": str(total),
    }
    if total == 0:
        return Response(content=b"", status_code=200, media_type=mime_type, headers=headers)
    return StreamingResponse(
        decrypt_range(file_path, 0, total - 1, master_key, owner_id, asset_id),
        status_code=200,
        media_type=mime_type,
        headers=headers,
    )


def _load_tags_map(con: sqlite3.Connection, media_ids: list[str]) -> dict[str, list[str]]:
    if not media_ids:
        return {}
    placeholders = ",".join("?" for _ in media_ids)
    rows = con.execute(
        f"SELECT mt.media_id, t.name "
        f"FROM media_tags mt JOIN tags t ON t.id = mt.tag_id "
        f"WHERE mt.media_id IN ({placeholders}) ORDER BY t.name ASC",
        media_ids,
    ).fetchall()
    out: dict[str, list[str]] = {mid: [] for mid in media_ids}
    for row in rows:
        out[str(row["media_id"])].append(str(row["name"]))
    return out


def _load_collections_map(con: sqlite3.Connection, media_ids: list[str]) -> dict[str, list[str]]:
    if not media_ids:
        return {}
    placeholders = ",".join("?" for _ in media_ids)
    rows = con.execute(
        f"SELECT media_id, collection_id FROM collection_items "
        f"WHERE media_id IN ({placeholders})",
        media_ids,
    ).fetchall()
    out: dict[str, list[str]] = {mid: [] for mid in media_ids}
    for row in rows:
        out[str(row["media_id"])].append(str(row["collection_id"]))
    return out


def _serialize_media(
    row: sqlite3.Row,
    tags: list[str],
    collection_ids: list[str],
) -> dict:
    mid = str(row["id"])
    return {
        "id": mid,
        "title": str(row["title"]),
        "channel": str(row["channel"]),
        "description": str(row["description"]),
        "duration_sec": float(row["duration_sec"]),
        "width": int(row["width"]),
        "height": int(row["height"]),
        "fps": float(row["fps"]),
        "codec": str(row["codec"]),
        "mime_type": str(row["mime_type"]),
        "media_kind": (
            "photo" if str(row["mime_type"]).startswith("image/")
            else ("audio" if str(row["mime_type"]).startswith("audio/") else "video")
        ),
        "plain_size": int(row["plain_size"]),
        "source_name": str(row["source_name"]),
        "favorite": bool(row["favorite"]),
        "parent_media_id": row["parent_media_id"],
        "parent_title": row["parent_title"] if "parent_title" in row.keys() else None,
        "edited_at": row["edited_at"],
        "deleted_at": row["deleted_at"],
        "is_edited": bool(row["parent_media_id"] or row["edited_at"]),
        "created_at": str(row["created_at"]),
        "ingested_at": str(row["ingested_at"]),
        "taken_at": (row["taken_at"] if "taken_at" in row.keys() else None),
        "camera_model": (str(row["camera_model"] or "") if "camera_model" in row.keys() else ""),
        "position_sec": float(row["position_sec"] or 0.0),
        "progress_updated_at": row["progress_updated_at"],
        "tags": tags,
        "collection_ids": collection_ids,
        "thumb_url": (
            media_thumb_url(row["owner_id"] if "owner_id" in row.keys() else None, mid, row["thumb_asset_id"])
            if row["thumb_asset_id"] else None
        ),
        # Changes whenever the poster is replaced, so cached thumbnails bust.
        "thumb_rev": str(row["thumb_asset_id"]),
        "preview_url": f"/api/media/{mid}/preview" if row["preview_asset_id"] else None,
        "stream_url": f"/api/media/{mid}/stream",
        "download_url": f"/api/media/{mid}/download",
        "has_proxy": proxy_asset_id(
            row["proxy_relpath"] if "proxy_relpath" in row.keys() else None
        ) is not None,
    }


def _set_media_tags(
    con: sqlite3.Connection,
    owner_id: int,
    media_id: str,
    raw_tags: list[str],
) -> list[str]:
    clean: list[str] = []
    seen: set[str] = set()
    for t in raw_tags:
        name = t.strip()
        if not name or len(name) > 40:
            continue
        low = name.lower()
        if low in seen:
            continue
        seen.add(low)
        clean.append(name)

    con.execute("DELETE FROM media_tags WHERE media_id = ?", (media_id,))
    for name in clean:
        con.execute(
            "INSERT OR IGNORE INTO tags (owner_id, name) VALUES (?, ?)",
            (owner_id, name),
        )
        tag_row = con.execute(
            "SELECT id FROM tags WHERE owner_id = ? AND name = ?",
            (owner_id, name),
        ).fetchone()
        if tag_row:
            con.execute(
                "INSERT OR IGNORE INTO media_tags (media_id, tag_id) VALUES (?, ?)",
                (media_id, int(tag_row["id"])),
            )
    return clean


def similar_duration_bounds(duration: float) -> tuple[float, float] | None:
    """Return (min_dur, max_dur) for "similar length", or None when unknown."""
    d = float(duration or 0.0)
    if d <= 0:
        return None
    return max(0.0, min(d * 0.5, d - 15.0)), max(d * 2.0, d + 15.0)


def _similar_candidates_sql(
    owner_id: int,
    current_id: str,
    width: int,
    height: int,
    duration: float,
    exclude: list[str],
    collection_id: str | None,
) -> tuple[str, list]:
    ar = float(width) / float(height)
    sql = (
        "SELECT m.id FROM media_items m "
        "WHERE m.owner_id = ? AND m.deleted_at IS NULL "
        "AND m.mime_type NOT LIKE 'image/%' "
        "AND m.width > 0 AND m.height > 0 AND m.id != ? "
        "AND (CAST(m.width AS REAL) / m.height) BETWEEN ? AND ? "
    )
    params: list = [
        owner_id,
        current_id,
        ar * (1.0 - ASPECT_TOLERANCE),
        ar * (1.0 + ASPECT_TOLERANCE),
    ]
    bounds = similar_duration_bounds(duration)
    if bounds is None:
        # Unknown current length: only compare against short (<= 60 s) videos.
        sql += "AND m.duration_sec <= 60 "
    else:
        sql += "AND m.duration_sec BETWEEN ? AND ? "
        params.extend(bounds)
    if collection_id:
        sql += (
            "AND EXISTS (SELECT 1 FROM collection_items ci "
            "WHERE ci.collection_id = ? AND ci.media_id = m.id) "
        )
        params.append(collection_id)
    if exclude:
        sql += "AND m.id NOT IN (" + ",".join("?" for _ in exclude) + ") "
        params.extend(exclude)
    return sql, params


def _choose_uniform(con: sqlite3.Connection, sql: str, params: list) -> dict | None:
    """Fetch every matching id and pick one uniformly with secrets.choice."""
    ids = [str(r["id"]) for r in con.execute(sql, params).fetchall()]
    if not ids:
        return None
    return {"id": secrets.choice(ids)}


def _title_tokens(text: str) -> set[str]:
    import re
    return {
        tok
        for tok in re.findall(r"[0-9a-zA-Z가-힣]{2,}", (text or "").lower())
        if len(tok) >= 2
    }


def _load_clip_vectors(con: sqlite3.Connection, owner_id: int) -> dict[str, tuple[float, ...]]:
    """Optional ml-svc embeddings for one owner, keyed by media id (same model only)."""
    rows = con.execute(
        "SELECT e.media_id, e.model, e.dim, e.vector FROM media_embeddings e "
        "JOIN media_items m ON m.id = e.media_id "
        "WHERE e.owner_user_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL",
        (owner_id, owner_id),
    ).fetchall()
    out: dict[str, tuple[float, ...]] = {}
    models: dict[str, str] = {}
    for r in rows:
        blob = bytes(r["vector"] or b"")
        dim = int(r["dim"] or 0)
        if dim <= 0 or len(blob) != dim * 4:
            continue
        out[str(r["media_id"])] = struct.unpack(f"<{dim}f", blob)
        models[str(r["media_id"])] = str(r["model"])
    return out


def _similar_score(
    *,
    visual: float | None,
    clip: float | None,
    same_channel: bool,
    shared_tags: int,
    shared_title_tokens: int,
    same_kind: bool,
    aspect_diff: float | None,
    duration_ratio: float | None,
) -> float:
    """Content signals (visual, channel, tags, title) dominate; format signals only break ties."""
    score = 0.0
    if clip is not None:
        score += 6.0 * max(0.0, clip)
    if visual is not None:
        # Local thumbnail fingerprint; slightly lower weight when a CLIP score exists.
        score += (4.0 if clip is not None else 6.0) * max(0.0, visual)
    if same_channel:
        score += 1.6
    score += min(3, shared_tags) * 4.0
    score += min(3, shared_title_tokens) * 2.0
    if same_kind:
        score += 0.25
    if aspect_diff is not None and aspect_diff <= 0.15:
        score += 0.15
    if duration_ratio is not None and duration_ratio >= 0.5:
        score += 0.15 * duration_ratio
    return score


def _load_media_faces_info(db_path: Path, owner_id: int, media_id: str) -> list[dict]:
    try:
        with db_conn(db_path) as con:
            rows = con.execute(
                "SELECT f.id, f.person_id, f.bbox_x, f.bbox_y, f.bbox_w, f.bbox_h, f.score, "
                "       f.thumb_asset_id, COALESCE(p.name, '') AS person_name "
                "FROM media_faces f "
                "JOIN media_items m ON m.id = f.media_id "
                "LEFT JOIN people p ON p.id = f.person_id AND p.owner_id = f.owner_id "
                "WHERE f.media_id = ? AND f.owner_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL "
                "ORDER BY f.bbox_x ASC",
                (media_id, int(owner_id), int(owner_id)),
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "person_id": str(r["person_id"]) if r["person_id"] else None,
                "person_name": str(r["person_name"] or ""),
                "bbox_x": float(r["bbox_x"]),
                "bbox_y": float(r["bbox_y"]),
                "bbox_w": float(r["bbox_w"]),
                "bbox_h": float(r["bbox_h"]),
                "score": float(r["score"]),
                "thumbnail_url": (
                    f"/api/faces/{r['id']}/thumbnail/account/{int(owner_id)}/{r['thumb_asset_id']}"
                    if r["thumb_asset_id"] else None
                ),
            }
            for r in rows
        ]
    except Exception:
        return []


def _load_media_ocr_info(db_path: Path, owner_id: int, media_id: str) -> dict:
    try:
        with db_conn(db_path) as con:
            r = con.execute(
                "SELECT text, status, box_count, updated_at FROM media_ocr "
                "WHERE media_id = ? AND owner_id = ?",
                (media_id, int(owner_id)),
            ).fetchone()
        if r is None:
            return {"status": "none", "text": "", "box_count": 0}
        return {
            "status": str(r["status"] or "none"),
            "text": str(r["text"] or ""),
            "box_count": int(r["box_count"] or 0),
        }
    except Exception:
        return {"status": "none", "text": "", "box_count": 0}


def _fetch_media_assets(db_path: Path, media_id: str, owner_id: int) -> sqlite3.Row:
    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT owner_id, mime_type, video_asset_id, thumb_asset_id, preview_asset_id, "
            "proxy_relpath, title, source_name, width, height, preview_summary "
            "FROM media_items WHERE id = ? AND owner_id = ?",
            (media_id, owner_id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
    return row


def _download_disposition(title: str, source_name: str) -> str:
    """attachment disposition with cross-OS sanitized ASCII fallback + RFC 5987 filename*."""
    ext = Path(source_name or "video.mp4").suffix.lower() or ".mp4"
    base_title = (title or "").strip() or Path(source_name or "video").stem
    filename = sanitize_export_filename(base_title, ext)
    return build_content_disposition(filename)


def _strip_weak_etag(tag: str) -> str:
    t = tag.strip()
    if t.startswith(("W/", "w/")):
        return t[2:].strip()
    return t


def _if_none_match_matches(inm: str, etag: str) -> bool:
    """RFC 9110 weak comparison for If-None-Match supporting '*' and W/"..."."""
    target = _strip_weak_etag(etag)
    for part in inm.split(","):
        cand = part.strip()
        if not cand:
            continue
        if cand == "*" or _strip_weak_etag(cand) == target:
            return True
    return False


def _resolve_active_media_for_timeline(
    request: Request,
    user: AuthenticatedUser,
    media_id: str,
) -> tuple[Any, bytes, sqlite3.Row, Path]:
    """Enforce vault unlocked (503), strict media_id hex/UUID (400), owner + non-deleted (404)."""
    settings = request.app.state.settings
    master_key = getattr(request.app.state, "master_key", None)
    if master_key is None:
        raise HTTPException(status_code=503, detail="보관함이 잠겨 있습니다. 먼저 잠금을 해제해 주세요.")
    try:
        clean_id = validate_media_id_strict(media_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT id, owner_id, mime_type, video_asset_id, proxy_relpath, duration_sec "
            "FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
            (clean_id, user.id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
    enc_path = asset_path(settings.vault_dir, str(row["video_asset_id"]))
    if not enc_path.is_file():
        raise HTTPException(status_code=404, detail="미디어 파일을 찾을 수 없습니다.")
    return settings, master_key, row, enc_path




# Public aliases for cross-module use
load_collections_map = _load_collections_map
load_tags_map = _load_tags_map
serialize_media = _serialize_media


# Public aliases for cross-module use
RANGE_RE = _RANGE_RE
choose_uniform = _choose_uniform
download_disposition = _download_disposition
fetch_media_assets = _fetch_media_assets
if_none_match_matches = _if_none_match_matches
load_clip_vectors = _load_clip_vectors
load_media_faces_info = _load_media_faces_info
load_media_ocr_info = _load_media_ocr_info
parse_range = _parse_range
resolve_active_media_for_timeline = _resolve_active_media_for_timeline
set_media_tags = _set_media_tags
similar_candidates_sql = _similar_candidates_sql
similar_score = _similar_score
stream_encrypted_asset = _stream_encrypted_asset
strip_weak_etag = _strip_weak_etag
title_tokens = _title_tokens
