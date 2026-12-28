"""Media catalog, Range-decrypted streaming, thumbnails, previews, and progress."""

from __future__ import annotations

import math
import re
import secrets
import sqlite3
import struct
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .auth import AuthenticatedUser, require_user, utc_now_iso
from .crypto import VaultCryptoError, decrypt_all, decrypt_range, read_header
from .db import db_conn
from .media_metadata import ensure_media_exif
from .media_timeline_cache import (
    get_or_build_filmstrip,
    get_or_build_keyframes,
    get_or_build_waveform,
    invalidate_media_timeline_cache,
    remove_legacy_plaintext_filmstrip_for_media,
    validate_media_id_strict,
)
from .ingest import asset_path
from .preview_hd import preview_cache_paths, resolve_preview_variant
from .proxy import proxy_asset_id
from .visual_features import cosine as cosine_similarity, load_visual_features
from .thumb_cache import ThumbLRUCache, detect_image_mime, maybe_transcode_webp
from .naming import MAX_NAME_LEN, build_content_disposition, sanitize_export_filename, validate_display_name
from .zipstream import sanitize_zip_filename

router = APIRouter(prefix="/api", tags=["media"])

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

NO_STORE_HEADERS = {
    "Cache-Control": "private, no-store",
    "Pragma": "no-cache",
}


class MediaPatch(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=MAX_NAME_LEN)
    channel: Optional[str] = Field(default=None, max_length=120)
    description: Optional[str] = Field(default=None, max_length=4000)
    favorite: Optional[bool] = None
    tags: Optional[list[str]] = None


class ProgressPut(BaseModel):
    position_sec: float = Field(ge=0.0)
    duration_sec: Optional[float] = Field(default=None, ge=0.0)
    log_history: bool = True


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
        "thumb_url": f"/api/media/{mid}/thumb" if row["thumb_asset_id"] else None,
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


@router.get("/media")
@router.get("/v1/media")
def list_media(
    request: Request,
    response: Response,
    q: Optional[str] = Query(default=None, max_length=120),
    channel: Optional[str] = Query(default=None, max_length=120),
    tag: Optional[str] = Query(default=None, max_length=40),
    collection_id: Optional[str] = Query(default=None, max_length=64),
    favorite: Optional[bool] = Query(default=None),
    aspect: Optional[str] = Query(default=None, max_length=20),
    kinds: Optional[str] = Query(default=None, max_length=40),
    orientations: Optional[str] = Query(default=None, max_length=60),
    qualities: Optional[str] = Query(default=None, max_length=80),
    states: Optional[str] = Query(default=None, max_length=80),
    date_from: Optional[str] = Query(default=None, max_length=20),
    date_to: Optional[str] = Query(default=None, max_length=20),
    min_duration: Optional[float] = Query(default=None, ge=0, allow_inf_nan=False),
    max_duration: Optional[float] = Query(default=None, ge=0, allow_inf_nan=False),
    min_size_mb: Optional[float] = Query(default=None, ge=0, allow_inf_nan=False),
    max_size_mb: Optional[float] = Query(default=None, ge=0, allow_inf_nan=False),
    camera: Optional[str] = Query(default=None, max_length=100),
    filter: str = Query(default="all"),
    trashed: bool = Query(default=False),
    sort: str = Query(default="newest"),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    where = ["m.owner_id = ?"]
    params: list = [user.id]
    if trashed:
        where.append("m.deleted_at IS NOT NULL")
    else:
        where.append("m.deleted_at IS NULL")
        if filter == "edited":
            where.append("(m.parent_media_id IS NOT NULL OR m.edited_at IS NOT NULL)")
        elif filter == "originals":
            where.append("m.parent_media_id IS NULL")
    joins = [
        "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ?",
        "LEFT JOIN media_items mp ON mp.id = m.parent_media_id",
    ]
    join_params: list = [user.id]

    if collection_id:
        joins.append(
            "JOIN collection_items ci ON ci.media_id = m.id AND ci.collection_id = ?"
        )
        join_params.append(collection_id)

    if tag:
        joins.append(
            "JOIN media_tags mt_f ON mt_f.media_id = m.id "
            "JOIN tags t_f ON t_f.id = mt_f.tag_id AND t_f.owner_id = ? AND t_f.name = ?"
        )
        join_params.extend([user.id, tag.strip()])

    if channel:
        where.append("m.channel = ?")
        params.append(channel.strip())

    if favorite is not None:
        where.append("m.favorite = ?")
        params.append(1 if favorite else 0)

    if aspect:
        # Strict allow-list: unknown values are rejected instead of silently ignored.
        a = aspect.strip().lower()
        if a == "portrait":
            where.append("(m.height > m.width AND m.width > 0)")
        elif a == "landscape":
            where.append("(m.width >= m.height AND m.width > 0)")
        else:
            raise HTTPException(status_code=422, detail="aspect must be 'portrait' or 'landscape'")

    def _parse_group(raw: Optional[str], mapping: dict[str, str], field_name: str) -> None:
        if not raw or not raw.strip():
            return
        tokens = [tok.strip().lower() for tok in raw.split(",") if tok.strip()]
        if not tokens:
            return
        clauses: list[str] = []
        for tok in tokens:
            if tok not in mapping:
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid {field_name} filter value: {tok}",
                )
            clauses.append(mapping[tok])
        # OR within each group; groups combine via AND in outer WHERE.
        where.append("(" + " OR ".join(clauses) + ")")

    _parse_group(
        kinds,
        {
            "video": "(m.mime_type NOT LIKE 'image/%' AND m.mime_type NOT LIKE 'audio/%')",
            "photo": "(m.mime_type LIKE 'image/%')",
            "audio": "(m.mime_type LIKE 'audio/%')",
        },
        "kinds",
    )
    _parse_group(
        orientations,
        {
            "vertical": "(m.width > 0 AND m.height > m.width AND (m.height - m.width) * 20 > m.height)",
            "horizontal": "(m.width > 0 AND m.width > m.height AND (m.width - m.height) * 20 > m.width)",
            "square": "(m.width > 0 AND m.height > 0 AND ABS(m.width - m.height) * 20 <= MAX(m.width, m.height))",
        },
        "orientations",
    )
    _parse_group(
        qualities,
        {
            # Resolution class is the short side (standard "720p"/"1080p" naming), so a tall
            # vertical 720x1920 video is 720p and must not match 1080p+.
            "4k": "(m.width > 0 AND m.height > 0 AND MIN(m.width, m.height) >= 2160)",
            "1080p": "(m.width > 0 AND m.height > 0 AND MIN(m.width, m.height) >= 1080)",
            "short": "(m.mime_type NOT LIKE 'image/%' AND m.duration_sec > 0 AND m.duration_sec <= 60.0)",
            "long": "(m.mime_type NOT LIKE 'image/%' AND m.duration_sec >= 180.0)",
        },
        "qualities",
    )
    _parse_group(
        states,
        {
            "favorite": "(m.favorite = 1)",
            "edited": "(m.parent_media_id IS NOT NULL OR m.edited_at IS NOT NULL)",
            "uncollected": "(NOT EXISTS (SELECT 1 FROM collection_items ci_u WHERE ci_u.media_id = m.id))",
        },
        "states",
    )

    _iso_date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    _date_expr = "COALESCE(NULLIF(m.taken_at, ''), NULLIF(m.created_at, ''), m.ingested_at)"
    if date_from and date_from.strip():
        df = date_from.strip()
        if not _iso_date_re.match(df):
            raise HTTPException(status_code=422, detail="date_from must be YYYY-MM-DD")
        where.append(f"{_date_expr} >= ?")
        params.append(df)
    if date_to and date_to.strip():
        dt = date_to.strip()
        if not _iso_date_re.match(dt):
            raise HTTPException(status_code=422, detail="date_to must be YYYY-MM-DD")
        where.append(f"{_date_expr} <= ?")
        params.append(dt + "T23:59:59Z")
    if min_duration is not None:
        if not math.isfinite(min_duration):
            raise HTTPException(status_code=422, detail="Invalid min_duration")
        where.append("m.duration_sec >= ?")
        params.append(float(min_duration))
    if max_duration is not None:
        if not math.isfinite(max_duration):
            raise HTTPException(status_code=422, detail="Invalid max_duration")
        where.append("m.duration_sec <= ?")
        params.append(float(max_duration))
    if min_size_mb is not None:
        if not math.isfinite(min_size_mb):
            raise HTTPException(status_code=422, detail="Invalid min_size_mb")
        where.append("m.plain_size >= ?")
        params.append(int(round(min_size_mb * 1024 * 1024)))
    if max_size_mb is not None:
        if not math.isfinite(max_size_mb):
            raise HTTPException(status_code=422, detail="Invalid max_size_mb")
        where.append("m.plain_size <= ?")
        params.append(int(round(max_size_mb * 1024 * 1024)))
    if camera and camera.strip():
        cam_esc = camera.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("m.camera_model LIKE ? ESCAPE '\\'")
        params.append(f"%{cam_esc}%")

    sem_scores: dict[str, float] = {}
    if q and q.strip():
        clean_q = q.strip()
        # Split into whitespace tokens so combining search text + #hashtag chip matches both!
        # Strip leading '#' on tag matches so '#travel' matches tags.name='travel'.
        tokens = [tok.strip() for tok in clean_q.split() if tok.strip()][:8]
        tok_clauses: list[str] = []
        tok_params: list[Any] = []
        for tok in tokens:
            tag_tok = tok.lstrip("#").strip() if tok.startswith("#") and len(tok) > 1 else ""
            if tag_tok:
                t_like = f"%{tag_tok}%"
                tok_clauses.append(
                    "(EXISTS (SELECT 1 FROM media_tags mt_q JOIN tags t_q ON t_q.id = mt_q.tag_id "
                    "         WHERE mt_q.media_id = m.id AND t_q.name LIKE ?) "
                    " OR m.title LIKE ? OR m.description LIKE ?)"
                )
                tok_params.extend([t_like, f"%{tok}%", f"%{tok}%"])
            else:
                like = f"%{tok}%"
                tok_clauses.append(
                    "(m.title LIKE ? OR m.channel LIKE ? OR m.description LIKE ? OR "
                    "EXISTS (SELECT 1 FROM media_tags mt_q JOIN tags t_q ON t_q.id = mt_q.tag_id "
                    "        WHERE mt_q.media_id = m.id AND t_q.name LIKE ?))"
                )
                tok_params.extend([like, like, like, like])
        lex_clause = "(" + " AND ".join(tok_clauses) + ")" if tok_clauses else "1=1"
        semantic = getattr(request.app.state, "semantic_service", None)
        if semantic is not None and semantic.enabled and not trashed:
            sem_hits = semantic.search_similar(user.id, clean_q, top_k=50)
            sem_scores = {mid: score for mid, score in sem_hits}
        if sem_scores:
            placeholders = ",".join("?" for _ in sem_scores)
            where.append(f"({lex_clause} OR m.id IN ({placeholders}))")
            params.extend([*tok_params, *sem_scores.keys()])
        else:
            where.append(lex_clause)
            params.extend(tok_params)

    order_map = {
        "newest": "COALESCE(NULLIF(m.taken_at, ''), m.ingested_at) DESC, m.ingested_at DESC, m.id DESC",
        "oldest": "COALESCE(NULLIF(m.taken_at, ''), m.ingested_at) ASC, m.ingested_at ASC, m.id ASC",
        "title": "LOWER(m.title) ASC, m.ingested_at DESC",
        "duration": "m.duration_sec DESC, m.ingested_at DESC",
        "duration_asc": "m.duration_sec ASC, m.ingested_at DESC",
        "recent": "COALESCE(wp.updated_at, '') DESC, m.ingested_at DESC",
        "edited_recent": "COALESCE(m.edited_at, m.ingested_at) DESC, m.id DESC",
        "parent": "COALESCE(mp.title, m.title) ASC, COALESCE(m.edited_at, m.ingested_at) DESC",
        "aspect": "(CAST(m.width AS REAL) / MAX(1, m.height)) DESC, m.ingested_at DESC",
        "size": "m.plain_size DESC, m.ingested_at DESC",
        "size_asc": "m.plain_size ASC, m.ingested_at DESC",
    }
    if sort not in order_map:
        raise HTTPException(status_code=422, detail=f"Invalid sort value: {sort}")
    if collection_id and sort == "newest":
        order_sql = "ci.position ASC, ci.added_at ASC"
    else:
        order_sql = order_map[sort]

    sql = (
        "SELECT m.*, mp.title AS parent_title, wp.position_sec, wp.updated_at AS progress_updated_at "
        "FROM media_items m "
        + " ".join(joins)
        + " WHERE "
        + " AND ".join(where)
        + f" ORDER BY {order_sql}"
    )

    with db_conn(db_path) as con:
        rows = con.execute(sql, join_params + params).fetchall()
        mids = [str(r["id"]) for r in rows]
        tags_map = _load_tags_map(con, mids)
        col_map = _load_collections_map(con, mids)
        items = [_serialize_media(r, tags_map.get(str(r["id"]), []), col_map.get(str(r["id"]), [])) for r in rows]
        trash_count = int(
            con.execute(
                "SELECT COUNT(*) FROM media_items WHERE owner_id = ? AND deleted_at IS NOT NULL",
                (user.id,),
            ).fetchone()[0]
        )
        edited_count = int(
            con.execute(
                "SELECT COUNT(*) FROM media_items "
                "WHERE owner_id = ? AND deleted_at IS NULL "
                "AND (parent_media_id IS NOT NULL OR edited_at IS NOT NULL)",
                (user.id,),
            ).fetchone()[0]
        )

    response.headers.update(NO_STORE_HEADERS)
    return {
        "items": items,
        "total": len(items),
        "trash_count": trash_count,
        "edited_count": edited_count,
    }


MAX_EXCLUDE_IDS = 100
ASPECT_TOLERANCE = 0.12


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


@router.get("/media/random-similar")
@router.get("/v1/media/random-similar")
def random_similar_video(
    request: Request,
    response: Response,
    media_id: str = Query(min_length=1, max_length=64),
    exclude_ids: Optional[str] = Query(default=None, max_length=4000),
    collection_id: Optional[str] = Query(default=None, max_length=64),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    """v0.2.6 Shorts bar: one random video with the same aspect ratio (+-12%)
    and a similar length as media_id, owned by the signed-in user.

    exclude_ids (comma-separated, first 100) are skipped first; if that removes
    every match, only media_id stays excluded so the reel keeps going while at
    least 2 matching videos exist. No match returns {"item": null}.
    """
    db_path: Path = request.app.state.settings.db_path
    exclude = [x.strip() for x in (exclude_ids or "").split(",") if x.strip()][:MAX_EXCLUDE_IDS]
    cid = (collection_id or "").strip() or None
    with db_conn(db_path) as con:
        cur = con.execute(
            "SELECT id, width, height, duration_sec, mime_type FROM media_items "
            "WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
            (media_id, user.id),
        ).fetchone()
        if cur is None:
            raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
        if cid is not None:
            owned = con.execute(
                "SELECT 1 FROM collections WHERE id = ? AND owner_id = ?", (cid, user.id)
            ).fetchone()
            if owned is None:
                raise HTTPException(status_code=404, detail="컬렉션을 찾을 수 없습니다.")
        row = None
        width = int(cur["width"] or 0)
        height = int(cur["height"] or 0)
        is_video = not str(cur["mime_type"] or "").startswith("image/")
        if is_video and width > 0 and height > 0:
            duration = float(cur["duration_sec"] or 0.0)
            sql, params = _similar_candidates_sql(
                user.id, media_id, width, height, duration, exclude, cid
            )
            row = _choose_uniform(con, sql, params)
            if row is None and exclude:
                # Whole matching pool has been seen: restart, excluding only current.
                sql, params = _similar_candidates_sql(
                    user.id, media_id, width, height, duration, [], cid
                )
                row = _choose_uniform(con, sql, params)
        item = None
        if row is not None:
            mid = str(row["id"])
            full = con.execute(
                "SELECT m.*, wp.position_sec, wp.updated_at AS progress_updated_at "
                "FROM media_items m "
                "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
                "WHERE m.id = ? AND m.owner_id = ?",
                (user.id, mid, user.id),
            ).fetchone()
            tags = _load_tags_map(con, [mid]).get(mid, [])
            cols = _load_collections_map(con, [mid]).get(mid, [])
            item = _serialize_media(full, tags, cols)
    response.headers.update(NO_STORE_HEADERS)
    return {"item": item}


def _title_tokens(text: str) -> set[str]:
    import re
    return {
        tok
        for tok in re.findall(r"[0-9a-zA-Z가-힣]{2,}", (text or "").lower())
        if len(tok) >= 2
    }


_GENERIC_CHANNELS = {"", "직접 업로드", "direct upload", "metube", "프레임 캡처", "업로드"}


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


@router.get("/media/{media_id}/similar")
@router.get("/v1/media/{media_id}/similar")
def list_similar_media(
    media_id: str,
    request: Request,
    response: Response,
    limit: int = Query(default=12, ge=1, le=40),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    """Similar media finder for QuickView (v1.2.1.2: visual + content first).

    Strictly scoped to the authenticated user's non-trashed media (excluding media_id)
    and searches the whole library, not a recent-items window. Ranking combines:
    optional ml-svc CLIP embeddings, local thumbnail fingerprints (always available),
    same channel, shared tags, shared title words; kind/aspect/duration are tie-breakers.
    """
    settings = request.app.state.settings
    with db_conn(settings.db_path) as con:
        cur = con.execute(
            "SELECT * FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
            (media_id, user.id),
        ).fetchone()
        if cur is None:
            raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")

        cand_rows = con.execute(
            "SELECT m.*, mp.title AS parent_title, wp.position_sec, wp.updated_at AS progress_updated_at "
            "FROM media_items m "
            "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
            "LEFT JOIN media_items mp ON mp.id = m.parent_media_id "
            "WHERE m.owner_id = ? AND m.deleted_at IS NULL AND m.id != ? "
            "ORDER BY m.ingested_at DESC",
            (user.id, user.id, media_id),
        ).fetchall()
        all_ids = [media_id] + [str(r["id"]) for r in cand_rows]
        tags_map = _load_tags_map(con, all_ids)
        try:
            clip_vecs = _load_clip_vectors(con, user.id)
        except sqlite3.Error:
            clip_vecs = {}

    master_key = getattr(request.app.state, "master_key", None)
    visual_vecs: dict[str, tuple[float, ...]] = {}
    if master_key is not None:
        try:
            visual_vecs = load_visual_features(
                settings.db_path, settings.vault_dir, master_key, user.id, [cur, *cand_rows]
            )
        except Exception:
            visual_vecs = {}

    cur_tags = {t.lower() for t in tags_map.get(media_id, [])}
    cur_tokens = _title_tokens(str(cur["title"] or ""))
    cur_channel = str(cur["channel"] or "").strip().lower()
    cur_mime = str(cur["mime_type"] or "")
    cur_kind = "photo" if cur_mime.startswith("image/") else ("audio" if cur_mime.startswith("audio/") else "video")
    cur_w, cur_h = int(cur["width"] or 0), int(cur["height"] or 0)
    cur_ar = (cur_w / cur_h) if (cur_w > 0 and cur_h > 0) else 0.0
    cur_dur = float(cur["duration_sec"] or 0.0)
    src_visual = visual_vecs.get(media_id)
    src_clip = clip_vecs.get(media_id)

    scored: list[tuple[float, sqlite3.Row]] = []
    for r in cand_rows:
        cid = str(r["id"])
        visual = None
        if src_visual is not None and cid in visual_vecs:
            visual = cosine_similarity(src_visual, visual_vecs[cid])
        clip = None
        cand_clip = clip_vecs.get(cid)
        if src_clip is not None and cand_clip is not None and len(cand_clip) == len(src_clip):
            clip = cosine_similarity(src_clip, cand_clip)

        r_channel = str(r["channel"] or "").strip().lower()
        same_channel = r_channel == cur_channel and cur_channel not in _GENERIC_CHANNELS
        shared_tags = len(cur_tags & {t.lower() for t in tags_map.get(cid, [])})
        shared_tokens = len(cur_tokens & _title_tokens(str(r["title"] or "")))

        rmime = str(r["mime_type"] or "")
        rkind = "photo" if rmime.startswith("image/") else ("audio" if rmime.startswith("audio/") else "video")
        rw, rh = int(r["width"] or 0), int(r["height"] or 0)
        aspect_diff = None
        if cur_ar > 0 and rw > 0 and rh > 0:
            rar = rw / rh
            aspect_diff = abs(rar - cur_ar) / max(cur_ar, 0.1)
        rdur = float(r["duration_sec"] or 0.0)
        duration_ratio = None
        if cur_dur > 0 and rdur > 0:
            duration_ratio = min(cur_dur, rdur) / max(cur_dur, rdur)

        score = _similar_score(
            visual=visual,
            clip=clip,
            same_channel=same_channel,
            shared_tags=shared_tags,
            shared_title_tokens=shared_tokens,
            same_kind=(rkind == cur_kind),
            aspect_diff=aspect_diff,
            duration_ratio=duration_ratio,
        )
        scored.append((score, r))

    scored.sort(key=lambda pair: (pair[0], str(pair[1]["ingested_at"])), reverse=True)
    top_rows = [r for _s, r in scored[:limit]]
    top_ids = [str(r["id"]) for r in top_rows]
    with db_conn(settings.db_path) as con:
        col_map = _load_collections_map(con, top_ids)
    items = [
        _serialize_media(r, tags_map.get(str(r["id"]), []), col_map.get(str(r["id"]), []))
        for r in top_rows
    ]

    response.headers.update(NO_STORE_HEADERS)
    return {"items": items, "total": len(items)}


@router.get("/media/cameras")
@router.get("/v1/media/cameras")
def list_media_cameras(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        rows = con.execute(
            "SELECT DISTINCT camera_model FROM media_items "
            "WHERE owner_id = ? AND deleted_at IS NULL AND camera_model != '' "
            "ORDER BY camera_model ASC LIMIT 100",
            (user.id,),
        ).fetchall()
    cameras = [str(r["camera_model"]) for r in rows]
    response.headers.update(NO_STORE_HEADERS)
    return {"cameras": cameras}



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
                "thumbnail_url": f"/api/faces/{r['id']}/thumbnail" if r["thumb_asset_id"] else None,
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


@router.get("/media/{media_id}/info")
@router.get("/v1/media/{media_id}/info")
def get_media_info(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    """Return full sanitized metadata, EXIF (plain GPS text only), related items, and 2B faces slot."""
    settings = request.app.state.settings
    master_key = getattr(request.app.state, "master_key", None)
    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT m.*, wp.position_sec, wp.updated_at AS progress_updated_at "
            "FROM media_items m "
            "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
            "WHERE m.id = ? AND m.owner_id = ? AND m.deleted_at IS NULL",
            (user.id, media_id, user.id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
        tags = _load_tags_map(con, [media_id]).get(media_id, [])
        cols = _load_collections_map(con, [media_id]).get(media_id, [])

    exif, taken_at, camera_model = ensure_media_exif(settings, master_key, row)
    media_obj = _serialize_media(row, tags, cols)
    if taken_at:
        media_obj["taken_at"] = taken_at
    if camera_model:
        media_obj["camera_model"] = camera_model

    # Related items (visually/tag-similar, owner-isolated, excluding trash)
    related: list[dict] = []
    try:
        with db_conn(settings.db_path) as con:
            cand_rows = con.execute(
                "SELECT m.*, wp.position_sec, wp.updated_at AS progress_updated_at "
                "FROM media_items m "
                "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
                "WHERE m.owner_id = ? AND m.deleted_at IS NULL AND m.id != ? "
                "ORDER BY m.ingested_at DESC LIMIT 200",
                (user.id, user.id, media_id),
            ).fetchall()
            if cand_rows:
                cand_ids = [str(r["id"]) for r in cand_rows]
                cand_tags = _load_tags_map(con, cand_ids)
                cand_cols = _load_collections_map(con, cand_ids)
                clip_vecs = _load_clip_vectors(con, user.id)
                ref_vec = clip_vecs.get(media_id)
                ref_tokens = _title_tokens(str(row["title"]))
                ref_tags_set = set(tags)
                ref_cols_set = set(cols)
                scored = []
                for cr in cand_rows:
                    cid = str(cr["id"])
                    sc = _similar_score(
                        row,
                        ref_tags_set,
                        ref_cols_set,
                        ref_tokens,
                        ref_vec,
                        cr,
                        set(cand_tags.get(cid, [])),
                        set(cand_cols.get(cid, [])),
                        clip_vecs.get(cid),
                    )
                    scored.append((sc, cr, cid))
                scored.sort(key=lambda t: t[0], reverse=True)
                for _sc, cr, cid in scored[:8]:
                    related.append(_serialize_media(cr, cand_tags.get(cid, []), cand_cols.get(cid, [])))
    except Exception:
        related = []

    response.headers.update(NO_STORE_HEADERS)
    return {
        "media": media_obj,
        "exif": {
            "camera_make": exif.get("camera_make", ""),
            "camera_model": exif.get("camera_model", ""),
            "lens": exif.get("lens", ""),
            "focal_length": exif.get("focal_length", ""),
            "aperture": exif.get("aperture", ""),
            "shutter_speed": exif.get("shutter_speed", ""),
            "iso": exif.get("iso"),
            "gps_lat": exif.get("gps_lat"),
            "gps_lon": exif.get("gps_lon"),
            "gps_text": exif.get("gps_text", ""),
            "bitrate": exif.get("bitrate"),
            "audio_codec": exif.get("audio_codec", ""),
        },
        "related": related,
        "faces": _load_media_faces_info(settings.db_path, user.id, media_id),
        "ocr": _load_media_ocr_info(settings.db_path, user.id, media_id),
    }


@router.get("/media/{media_id}")
def get_media(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT m.*, wp.position_sec, wp.updated_at AS progress_updated_at "
            "FROM media_items m "
            "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
            "WHERE m.id = ? AND m.owner_id = ?",
            (user.id, media_id, user.id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
        tags = _load_tags_map(con, [media_id]).get(media_id, [])
        cols = _load_collections_map(con, [media_id]).get(media_id, [])
    response.headers.update(NO_STORE_HEADERS)
    return _serialize_media(row, tags, cols)


@router.patch("/media/{media_id}")
def patch_media(
    media_id: str,
    payload: MediaPatch,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        existing = con.execute(
            "SELECT id FROM media_items WHERE id = ? AND owner_id = ?",
            (media_id, user.id),
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")

        updates: list[str] = []
        values: list = []
        if payload.title is not None:
            try:
                clean_title = validate_display_name(payload.title, field_label="제목")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            updates.append("title = ?")
            values.append(clean_title)
        if payload.channel is not None:
            updates.append("channel = ?")
            values.append(payload.channel.strip())
        if payload.description is not None:
            updates.append("description = ?")
            values.append(payload.description)
        if payload.favorite is not None:
            updates.append("favorite = ?")
            values.append(1 if payload.favorite else 0)

        if updates:
            con.execute(
                f"UPDATE media_items SET {', '.join(updates)} WHERE id = ? AND owner_id = ?",
                values + [media_id, user.id],
            )
        if payload.tags is not None:
            _set_media_tags(con, user.id, media_id, payload.tags)

        row = con.execute(
            "SELECT m.*, wp.position_sec, wp.updated_at AS progress_updated_at "
            "FROM media_items m "
            "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
            "WHERE m.id = ? AND m.owner_id = ?",
            (user.id, media_id, user.id),
        ).fetchone()
        tags = _load_tags_map(con, [media_id]).get(media_id, [])
        cols = _load_collections_map(con, [media_id]).get(media_id, [])

    response.headers.update(NO_STORE_HEADERS)
    return _serialize_media(row, tags, cols)


@router.delete("/media/{media_id}")
@router.delete("/v1/media/{media_id}")
def delete_media(
    media_id: str,
    request: Request,
    response: Response,
    permanent: bool = Query(default=False),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    settings = request.app.state.settings
    if not permanent:
        now = utc_now_iso()
        with db_conn(settings.db_path) as con:
            row = con.execute(
                "SELECT id, deleted_at FROM media_items WHERE id = ? AND owner_id = ?",
                (media_id, user.id),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
            if row["deleted_at"] is None:
                con.execute(
                    "UPDATE media_items SET deleted_at = ? WHERE id = ? AND owner_id = ?",
                    (now, media_id, user.id),
                )
        remove_legacy_plaintext_filmstrip_for_media(settings.vault_dir, user.id, media_id)
        sem = getattr(request.app.state, "semantic_service", None)
        if sem is not None:
            sem.remove_media(user.id, media_id)
        ai_eng = getattr(request.app.state, "ai_engine", None)
        if ai_eng is not None:
            ai_eng.remove_media_from_index(user.id, media_id)
        warmup = getattr(request.app.state, "studio_warmup", None)
        if warmup is not None:
            warmup.invalidate_media(media_id, user.id)
        response.headers.update(NO_STORE_HEADERS)
        return {"ok": True, "id": media_id, "trashed": True, "deleted_at": now}

    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT video_asset_id, thumb_asset_id, preview_asset_id, proxy_relpath "
            "FROM media_items WHERE id = ? AND owner_id = ?",
            (media_id, user.id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
        frame_rows = con.execute(
            "SELECT asset_id FROM video_frames WHERE media_id = ? AND owner_id = ?",
            (media_id, user.id),
        ).fetchall()
        asset_ids = [
            str(row["video_asset_id"]),
            str(row["thumb_asset_id"]),
            str(row["preview_asset_id"]),
        ] + [str(fr["asset_id"]) for fr in frame_rows]
        if proxy_asset_id(row["proxy_relpath"]):
            asset_ids.append(str(proxy_asset_id(row["proxy_relpath"])))
        cache_paths = preview_cache_paths(settings.vault_dir, str(row["preview_asset_id"]))
    ai_eng = getattr(request.app.state, "ai_engine", None)
    if ai_eng is not None:
        ai_eng.purge_media(user.id, media_id)
    with db_conn(settings.db_path) as con:
        con.execute("DELETE FROM media_items WHERE id = ? AND owner_id = ?", (media_id, user.id))

    for aid in asset_ids:
        try:
            asset_path(settings.vault_dir, aid).unlink(missing_ok=True)
        except OSError:
            pass
    for cached in cache_paths:
        cached.unlink(missing_ok=True)

    tcache = getattr(request.app.state, "thumb_cache", None)
    if tcache is not None and row["thumb_asset_id"]:
        tcache.evict_asset(user.id, str(row["thumb_asset_id"]))
    invalidate_media_timeline_cache(settings.vault_dir, user.id, media_id)
    sem = getattr(request.app.state, "semantic_service", None)
    if sem is not None:
        sem.remove_media(user.id, media_id)
    warmup = getattr(request.app.state, "studio_warmup", None)
    if warmup is not None:
        warmup.invalidate_media(media_id, user.id)
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "id": media_id, "permanent": True}


@router.post("/media/{media_id}/restore")
@router.post("/v1/media/{media_id}/restore")
def restore_media(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT id, deleted_at FROM media_items WHERE id = ? AND owner_id = ?",
            (media_id, user.id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
        con.execute(
            "UPDATE media_items SET deleted_at = NULL WHERE id = ? AND owner_id = ?",
            (media_id, user.id),
        )
    from .proxy import notify_proxy_workers

    notify_proxy_workers(media_id)  # proactive single-pass prep for restored item
    sem = getattr(request.app.state, "semantic_service", None)
    if sem is not None:
        sem.invalidate_owner(user.id)
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "id": media_id, "restored": True}


@router.post("/trash/empty")
@router.post("/v1/trash/empty")
def empty_trash(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    settings = request.app.state.settings
    asset_ids: list[str] = []
    trash_cache_paths: list[Path] = []
    with db_conn(settings.db_path) as con:
        rows = con.execute(
            "SELECT id, video_asset_id, thumb_asset_id, preview_asset_id, proxy_relpath "
            "FROM media_items WHERE owner_id = ? AND deleted_at IS NOT NULL",
            (user.id,),
        ).fetchall()
        for r in rows:
            asset_ids.extend([
                str(r["video_asset_id"]),
                str(r["thumb_asset_id"]),
                str(r["preview_asset_id"]),
            ])
            if proxy_asset_id(r["proxy_relpath"]):
                asset_ids.append(str(proxy_asset_id(r["proxy_relpath"])))
            trash_cache_paths.extend(preview_cache_paths(settings.vault_dir, str(r["preview_asset_id"])))
        frame_rows = con.execute(
            "SELECT vf.asset_id FROM video_frames vf "
            "JOIN media_items m ON m.id = vf.media_id "
            "WHERE m.owner_id = ? AND m.deleted_at IS NOT NULL",
            (user.id,),
        ).fetchall()
        asset_ids.extend(str(fr["asset_id"]) for fr in frame_rows)
        trashed_ids = [str(r["id"]) for r in rows]
        deleted_count = len(rows)
    ai_eng = getattr(request.app.state, "ai_engine", None)
    if ai_eng is not None:
        for tid in trashed_ids:
            ai_eng.purge_media(user.id, tid)
    if deleted_count:
        with db_conn(settings.db_path) as con:
            con.execute(
                "DELETE FROM media_items WHERE owner_id = ? AND deleted_at IS NOT NULL",
                (user.id,),
            )

    for aid in asset_ids:
        try:
            asset_path(settings.vault_dir, aid).unlink(missing_ok=True)
        except OSError:
            pass

    for cached in trash_cache_paths:
        cached.unlink(missing_ok=True)
    tcache = getattr(request.app.state, "thumb_cache", None)
    if tcache is not None and deleted_count:
        tcache.evict_owner(user.id)
    for tid in trashed_ids:
        invalidate_media_timeline_cache(settings.vault_dir, user.id, tid)


    sem = getattr(request.app.state, "semantic_service", None)
    if sem is not None:
        sem.invalidate_owner(user.id)
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "deleted_count": deleted_count}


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


@router.get("/media/{media_id}/stream")
def stream_media(
    media_id: str,
    request: Request,
    quality: str = Query(default="auto", pattern="^(auto|proxy|original)$"),
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    """Stream the frame-accurate proxy when ready (default), else the original."""
    settings = request.app.state.settings
    row = _fetch_media_assets(settings.db_path, media_id, user.id)
    proxy_aid = proxy_asset_id(row["proxy_relpath"])
    use_proxy = quality != "original" and proxy_aid is not None
    if use_proxy:
        fpath = asset_path(settings.vault_dir, str(proxy_aid))
        if not fpath.exists():
            use_proxy = False
    if use_proxy:
        resp = _stream_encrypted_asset(
            request, fpath, int(row["owner_id"]), str(proxy_aid), "video/mp4",
            extra_headers={"X-VP-Stream-Source": "proxy"},
        )
    else:
        fpath = asset_path(settings.vault_dir, str(row["video_asset_id"]))
        resp = _stream_encrypted_asset(
            request,
            fpath,
            int(row["owner_id"]),
            str(row["video_asset_id"]),
            str(row["mime_type"] or "video/mp4"),
            extra_headers={"X-VP-Stream-Source": "original"},
        )
    return resp


def _download_disposition(title: str, source_name: str) -> str:
    """attachment disposition with cross-OS sanitized ASCII fallback + RFC 5987 filename*."""
    ext = Path(source_name or "video.mp4").suffix.lower() or ".mp4"
    base_title = (title or "").strip() or Path(source_name or "video").stem
    filename = sanitize_export_filename(base_title, ext)
    return build_content_disposition(filename)


@router.get("/media/{media_id}/download")
def download_media(
    media_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    """Download the ORIGINAL decrypted file (never the streaming proxy)."""
    settings = request.app.state.settings
    row = _fetch_media_assets(settings.db_path, media_id, user.id)
    fpath = asset_path(settings.vault_dir, str(row["video_asset_id"]))
    return _stream_encrypted_asset(
        request,
        fpath,
        int(row["owner_id"]),
        str(row["video_asset_id"]),
        "application/octet-stream",
        disposition=_download_disposition(str(row["title"] or ""), str(row["source_name"] or "")),
    )


@router.get("/media/{media_id}/preview")
def stream_preview(
    media_id: str,
    request: Request,
    quality: str = Query(default="sm", pattern="^(sm|hd)$"),
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    """Moving hover thumbnail. quality=hd serves the 480 short-edge variant when ready.

    While hd (or a legacy item's summary sm) is still being generated, the best
    ready sm variant is returned with X-Preview-Quality: sm, so hover never fails.
    """
    settings = request.app.state.settings
    row = _fetch_media_assets(settings.db_path, media_id, user.id)
    fpath, asset_id, served = resolve_preview_variant(
        settings, request.app.state.master_key, row, media_id, quality
    )
    return _stream_encrypted_asset(
        request,
        fpath,
        int(row["owner_id"]),
        asset_id,
        "video/mp4",
        extra_headers={"X-Preview-Quality": served},
    )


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


@router.get("/media/{media_id}/thumb")
def get_thumb(
    media_id: str,
    request: Request,
    v: Optional[str] = Query(default=None, max_length=80),
    r: Optional[str] = Query(default=None, max_length=80),
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    """Decrypted poster with owner-verified LRU cache and optional WebP transcoding.

    Versioned URLs (?v=thumb asset id, with legacy ?r= fallback) receive
    private immutable caching. Always verifies DB ownership before cache reads.
    """
    import hashlib

    settings = request.app.state.settings
    row = _fetch_media_assets(settings.db_path, media_id, user.id)
    owner_id = int(row["owner_id"])
    thumb_aid = str(row["thumb_asset_id"])
    ver = v if v is not None else r
    accept = request.headers.get("accept", "").lower()
    wants_webp = "image/webp" in accept
    fmt = "webp" if wants_webp else "orig"
    etag_suffix = "w" if wants_webp else "j"

    etag = '"' + hashlib.sha256(f"{media_id}:{thumb_aid}:{etag_suffix}".encode()).hexdigest()[:32] + '"'
    if ver is not None and ver == thumb_aid:
        cache = "private, max-age=31536000, immutable"
    else:
        cache = "private, max-age=86400"
    cache_headers = {"Cache-Control": cache, "ETag": etag, "Vary": "Cookie, Accept"}
    inm = request.headers.get("if-none-match", "")
    if inm and _if_none_match_matches(inm, etag):
        return Response(status_code=304, headers=cache_headers)

    tcache: Optional[ThumbLRUCache] = getattr(request.app.state, "thumb_cache", None)
    if tcache is not None:
        cached = tcache.get(owner_id, thumb_aid, fmt)
        if cached is not None:
            return Response(content=cached[0], media_type=cached[1], headers=cache_headers)

    fpath = asset_path(settings.vault_dir, thumb_aid)
    try:
        raw = decrypt_all(
            fpath,
            request.app.state.master_key,
            owner_id,
            thumb_aid,
        )
    except VaultCryptoError as exc:
        raise HTTPException(status_code=404, detail="썸네일을 복호화할 수 없습니다.") from exc

    src_mime = detect_image_mime(raw)
    if wants_webp:
        out_bytes, out_mime = maybe_transcode_webp(raw, src_mime)
    else:
        out_bytes, out_mime = raw, src_mime

    if tcache is not None:
        tcache.put(owner_id, thumb_aid, fmt, out_bytes, out_mime)

    return Response(content=out_bytes, media_type=out_mime, headers=cache_headers)


@router.get("/media/{media_id}/progress")
def get_progress(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        exists = con.execute(
            "SELECT duration_sec FROM media_items WHERE id = ? AND owner_id = ?",
            (media_id, user.id),
        ).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
        row = con.execute(
            "SELECT position_sec, duration_sec, updated_at FROM watch_progress "
            "WHERE user_id = ? AND media_id = ?",
            (user.id, media_id),
        ).fetchone()
    response.headers.update(NO_STORE_HEADERS)
    if row is None:
        return {
            "media_id": media_id,
            "position_sec": 0.0,
            "duration_sec": float(exists["duration_sec"]),
            "updated_at": None,
        }
    return {
        "media_id": media_id,
        "position_sec": float(row["position_sec"]),
        "duration_sec": float(row["duration_sec"]),
        "updated_at": str(row["updated_at"]),
    }


@router.put("/media/{media_id}/progress")
def put_progress(
    media_id: str,
    payload: ProgressPut,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    now = utc_now_iso()
    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT duration_sec FROM media_items WHERE id = ? AND owner_id = ?",
            (media_id, user.id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
        duration = float(payload.duration_sec if payload.duration_sec is not None else row["duration_sec"])
        pos = min(payload.position_sec, duration) if duration > 0 else payload.position_sec
        con.execute(
            "INSERT INTO watch_progress (user_id, media_id, position_sec, duration_sec, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, media_id) DO UPDATE SET "
            "position_sec = excluded.position_sec, "
            "duration_sec = excluded.duration_sec, "
            "updated_at = excluded.updated_at",
            (user.id, media_id, round(pos, 2), round(duration, 2), now),
        )
        if payload.log_history:
            last = con.execute(
                "SELECT id, media_id FROM watch_history WHERE user_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (user.id,),
            ).fetchone()
            if last and str(last["media_id"]) == media_id:
                con.execute(
                    "UPDATE watch_history SET watched_at = ?, position_sec = ? WHERE id = ?",
                    (now, round(pos, 2), int(last["id"])),
                )
            else:
                con.execute(
                    "INSERT INTO watch_history (user_id, media_id, watched_at, position_sec) "
                    "VALUES (?, ?, ?, ?)",
                    (user.id, media_id, now, round(pos, 2)),
                )
    response.headers.update(NO_STORE_HEADERS)
    return {
        "media_id": media_id,
        "position_sec": round(pos, 2),
        "duration_sec": round(duration, 2),
        "updated_at": now,
    }


@router.get("/history")
def list_history(
    request: Request,
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        rows = con.execute(
            "SELECT h.id, h.media_id, h.watched_at, h.position_sec, "
            "       m.title, m.channel, m.duration_sec "
            "FROM watch_history h "
            "JOIN media_items m ON m.id = h.media_id "
            "WHERE h.user_id = ? AND m.deleted_at IS NULL "
            "ORDER BY h.watched_at DESC, h.id DESC LIMIT ?",
            (user.id, limit),
        ).fetchall()
    items = [
        {
            "id": int(r["id"]),
            "media_id": str(r["media_id"]),
            "title": str(r["title"]),
            "channel": str(r["channel"]),
            "duration_sec": float(r["duration_sec"]),
            "position_sec": float(r["position_sec"]),
            "watched_at": str(r["watched_at"]),
            "thumb_url": f"/api/media/{r['media_id']}/thumb",
        }
        for r in rows
    ]
    response.headers.update(NO_STORE_HEADERS)
    return {"items": items}


@router.delete("/history")
def clear_history(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        con.execute("DELETE FROM watch_history WHERE user_id = ?", (user.id,))
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True}


# ===== v1.3.0 M2C: Timeline Filmstrip, Audio Waveform, and Keyframes Endpoints =====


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


@router.get("/media/{media_id}/filmstrip")
@router.get("/v1/media/{media_id}/filmstrip")
def get_media_filmstrip(
    media_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    settings, master_key, row, enc_path = _resolve_active_media_for_timeline(request, user, media_id)
    mime = str(row["mime_type"] or "")
    if not mime.startswith("video/"):
        raise HTTPException(status_code=400, detail="필름스트립은 영상 미디어만 지원합니다.")
    try:
        p_aid = proxy_asset_id(row["proxy_relpath"])
        p_enc = asset_path(settings.vault_dir, p_aid) if p_aid else None
        data, frames, tile_w, tile_h = get_or_build_filmstrip(
            vault_dir=settings.vault_dir,
            owner_id=user.id,
            media_id=str(row["id"]),
            enc_path=enc_path,
            asset_id=str(row["video_asset_id"]),
            master_key=master_key,
            duration_sec=float(row["duration_sec"] or 0.0),
            tmp_base=settings.tmp_dir,
            proxy_enc_path=p_enc,
            proxy_asset_id=p_aid,
                db_path=settings.db_path,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail="필름스트립을 생성할 수 없습니다.") from exc
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "private, no-store",
            "X-Filmstrip-Frames": str(frames),
            "X-Filmstrip-Width": str(tile_w),
            "X-Filmstrip-Height": str(tile_h),
        },
    )


@router.get("/media/{media_id}/waveform")
@router.get("/v1/media/{media_id}/waveform")
def get_media_waveform(
    media_id: str,
    request: Request,
    buckets: int = Query(default=200, ge=32, le=400),
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    settings, master_key, row, enc_path = _resolve_active_media_for_timeline(request, user, media_id)
    mime = str(row["mime_type"] or "")
    if not (mime.startswith("audio/") or mime.startswith("video/")):
        raise HTTPException(status_code=400, detail="파형은 오디오 또는 영상 미디어만 지원합니다.")
    try:
        return get_or_build_waveform(
            vault_dir=settings.vault_dir,
            owner_id=user.id,
            media_id=str(row["id"]),
            enc_path=enc_path,
            asset_id=str(row["video_asset_id"]),
            master_key=master_key,
            duration_sec=float(row["duration_sec"] or 0.0),
            buckets=buckets,
            tmp_base=settings.tmp_dir,
                db_path=settings.db_path,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail="오디오 파형을 생성할 수 없습니다.") from exc


@router.get("/media/{media_id}/keyframes")
@router.get("/v1/media/{media_id}/keyframes")
def get_media_keyframes(
    media_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    settings, master_key, row, enc_path = _resolve_active_media_for_timeline(request, user, media_id)
    mime = str(row["mime_type"] or "")
    if not mime.startswith("video/"):
        raise HTTPException(status_code=400, detail="키프레임 추출은 영상 미디어만 지원합니다.")
    try:
        return get_or_build_keyframes(
            vault_dir=settings.vault_dir,
            owner_id=user.id,
            media_id=str(row["id"]),
            enc_path=enc_path,
            asset_id=str(row["video_asset_id"]),
            master_key=master_key,
            duration_sec=float(row["duration_sec"] or 0.0),
            tmp_base=settings.tmp_dir,
                db_path=settings.db_path,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail="키프레임 정보를 추출할 수 없습니다.") from exc
