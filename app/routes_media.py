"""Media catalog, Range-decrypted streaming, thumbnails, previews, and progress."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .auth import AuthenticatedUser, require_user, utc_now_iso
from .crypto import VaultCryptoError, decrypt_all, decrypt_range, read_header
from .db import db_conn
from .ingest import asset_path

router = APIRouter(prefix="/api", tags=["media"])

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

NO_STORE_HEADERS = {
    "Cache-Control": "private, no-store",
    "Pragma": "no-cache",
}


class MediaPatch(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=240)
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
) -> Response:
    master_key: bytes = request.app.state.master_key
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
            **NO_STORE_HEADERS,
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
        **NO_STORE_HEADERS,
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
        "plain_size": int(row["plain_size"]),
        "source_name": str(row["source_name"]),
        "favorite": bool(row["favorite"]),
        "created_at": str(row["created_at"]),
        "ingested_at": str(row["ingested_at"]),
        "position_sec": float(row["position_sec"] or 0.0),
        "progress_updated_at": row["progress_updated_at"],
        "tags": tags,
        "collection_ids": collection_ids,
        "thumb_url": f"/api/media/{mid}/thumb",
        "preview_url": f"/api/media/{mid}/preview",
        "stream_url": f"/api/media/{mid}/stream",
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
def list_media(
    request: Request,
    response: Response,
    q: Optional[str] = Query(default=None, max_length=120),
    channel: Optional[str] = Query(default=None, max_length=120),
    tag: Optional[str] = Query(default=None, max_length=40),
    collection_id: Optional[str] = Query(default=None, max_length=64),
    favorite: Optional[bool] = Query(default=None),
    sort: str = Query(default="newest"),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    where = ["m.owner_id = ?"]
    params: list = [user.id]
    joins = [
        "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ?"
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

    if q and q.strip():
        like = f"%{q.strip()}%"
        where.append(
            "(m.title LIKE ? OR m.channel LIKE ? OR m.description LIKE ? OR "
            "EXISTS (SELECT 1 FROM media_tags mt_q JOIN tags t_q ON t_q.id = mt_q.tag_id "
            "        WHERE mt_q.media_id = m.id AND t_q.name LIKE ?))"
        )
        params.extend([like, like, like, like])

    order_map = {
        "newest": "m.ingested_at DESC, m.id DESC",
        "oldest": "m.ingested_at ASC, m.id ASC",
        "title": "LOWER(m.title) ASC, m.ingested_at DESC",
        "duration": "m.duration_sec DESC, m.ingested_at DESC",
        "recent": "COALESCE(wp.updated_at, '') DESC, m.ingested_at DESC",
    }
    if collection_id and sort == "newest":
        order_sql = "ci.position ASC, ci.added_at ASC"
    else:
        order_sql = order_map.get(sort, order_map["newest"])

    sql = (
        "SELECT m.*, wp.position_sec, wp.updated_at AS progress_updated_at "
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

    response.headers.update(NO_STORE_HEADERS)
    return {"items": items, "total": len(items)}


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
            updates.append("title = ?")
            values.append(payload.title.strip())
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
def delete_media(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    settings = request.app.state.settings
    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT video_asset_id, thumb_asset_id, preview_asset_id "
            "FROM media_items WHERE id = ? AND owner_id = ?",
            (media_id, user.id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")
        asset_ids = [
            str(row["video_asset_id"]),
            str(row["thumb_asset_id"]),
            str(row["preview_asset_id"]),
        ]
        con.execute("DELETE FROM media_items WHERE id = ? AND owner_id = ?", (media_id, user.id))

    for aid in asset_ids:
        try:
            asset_path(settings.vault_dir, aid).unlink(missing_ok=True)
        except OSError:
            pass

    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "id": media_id}


def _fetch_media_assets(db_path: Path, media_id: str, owner_id: int) -> sqlite3.Row:
    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT owner_id, mime_type, video_asset_id, thumb_asset_id, preview_asset_id "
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
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    settings = request.app.state.settings
    row = _fetch_media_assets(settings.db_path, media_id, user.id)
    fpath = asset_path(settings.vault_dir, str(row["video_asset_id"]))
    return _stream_encrypted_asset(
        request,
        fpath,
        int(row["owner_id"]),
        str(row["video_asset_id"]),
        str(row["mime_type"] or "video/mp4"),
    )


@router.get("/media/{media_id}/preview")
def stream_preview(
    media_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    settings = request.app.state.settings
    row = _fetch_media_assets(settings.db_path, media_id, user.id)
    fpath = asset_path(settings.vault_dir, str(row["preview_asset_id"]))
    return _stream_encrypted_asset(
        request,
        fpath,
        int(row["owner_id"]),
        str(row["preview_asset_id"]),
        "video/mp4",
    )


@router.get("/media/{media_id}/thumb")
def get_thumb(
    media_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    settings = request.app.state.settings
    row = _fetch_media_assets(settings.db_path, media_id, user.id)
    fpath = asset_path(settings.vault_dir, str(row["thumb_asset_id"]))
    try:
        data = decrypt_all(
            fpath,
            request.app.state.master_key,
            int(row["owner_id"]),
            str(row["thumb_asset_id"]),
        )
    except VaultCryptoError as exc:
        raise HTTPException(status_code=404, detail="썸네일을 복호화할 수 없습니다.") from exc
    return Response(content=data, media_type="image/jpeg", headers=NO_STORE_HEADERS)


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
            "WHERE h.user_id = ? "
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
