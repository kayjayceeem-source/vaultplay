"""Collections, channels, tags, and ingest queue API routes."""

from __future__ import annotations

import uuid
from collections import Counter
import re
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from .auth import AuthenticatedUser, require_admin, require_user, utc_now_iso
from .db import db_conn
from .ingest import sanitize_ingest_error
from .naming import MAX_NAME_LEN, validate_display_name
from .routes_media_helpers import NO_STORE_HEADERS
from .thumb_urls import media_thumb_url

router = APIRouter(prefix="/api", tags=["library"])


class CollectionCreate(BaseModel):
    name: str = Field(min_length=1, max_length=MAX_NAME_LEN)
    description: str = Field(default="", max_length=600)


class CollectionPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=MAX_NAME_LEN)
    description: Optional[str] = Field(default=None, max_length=600)


class CollectionItemPayload(BaseModel):
    media_id: str = Field(min_length=1, max_length=64)
    position: Optional[int] = Field(default=None, ge=0)


@router.get("/collections")
def list_collections(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        cols = con.execute(
            "SELECT id, name, description, created_at FROM collections "
            "WHERE owner_id = ? ORDER BY created_at DESC",
            (user.id,),
        ).fetchall()
        # Single batched query across all user collections (zero N+1).
        items_by_col: dict[str, list[sqlite3.Row]] = {}
        if cols:
            all_rows = con.execute(
                "SELECT ci.collection_id, ci.media_id, m.duration_sec, m.thumb_asset_id "
                "FROM collection_items ci "
                "JOIN collections c ON c.id = ci.collection_id AND c.owner_id = ? "
                "JOIN media_items m ON m.id = ci.media_id "
                "WHERE m.deleted_at IS NULL AND m.owner_id = ? "
                "ORDER BY ci.position ASC, ci.added_at DESC",
                (user.id, user.id),
            ).fetchall()
            for r in all_rows:
                items_by_col.setdefault(str(r["collection_id"]), []).append(r)

        out = []
        for col in cols:
            cid = str(col["id"])
            item_rows = items_by_col.get(cid, [])
            mids = [str(r["media_id"]) for r in item_rows]
            total_dur = sum(float(r["duration_sec"] or 0.0) for r in item_rows)
            # Items without a stored thumbnail (e.g. audio) would 404 on /thumb; skip them as covers.
            covers = [r for r in item_rows if r["thumb_asset_id"]][:4]
            cover_ids = [str(r["media_id"]) for r in covers]
            cover_urls = [
                media_thumb_url(user.id, r["media_id"], r["thumb_asset_id"])
                + (f"?v={r['thumb_asset_id']}" if r["thumb_asset_id"] else "")
                for r in covers
            ]
            out.append(
                {
                    "id": cid,
                    "name": str(col["name"]),
                    "description": str(col["description"]),
                    "created_at": str(col["created_at"]),
                    "item_count": len(mids),
                    "total_duration_sec": round(total_dur, 2),
                    "media_ids": mids,
                    "cover_media_ids": cover_ids,
                    "cover_thumb_urls": cover_urls,
                    "cover_media_id": cover_ids[0] if cover_ids else None,
                    "cover_thumb_url": cover_urls[0] if cover_urls else None,
                }
            )
    response.headers.update(NO_STORE_HEADERS)
    return {"items": out}


@router.post("/collections", status_code=201)
def create_collection(
    payload: CollectionCreate,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    cid = uuid.uuid4().hex
    now = utc_now_iso()
    try:
        name = validate_display_name(payload.name.strip(), field_label="컬렉션 이름")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    with db_conn(db_path) as con:
        # v0.2.6.1 (L1): take the write lock before the name check so a concurrent
        # POST or folder upload (ensure_named_collection) cannot create the same
        # (owner_id, name) twice. Sequential same-name POST now answers 409 too.
        con.execute("BEGIN IMMEDIATE")
        clash = con.execute(
            "SELECT 1 FROM collections WHERE owner_id = ? AND name = ? LIMIT 1",
            (user.id, name),
        ).fetchone()
        if clash is not None:
            raise HTTPException(status_code=409, detail="같은 이름의 컬렉션이 이미 있습니다.")
        con.execute(
            "INSERT INTO collections (id, owner_id, name, description, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (cid, user.id, name, payload.description.strip(), now),
        )
    response.headers.update(NO_STORE_HEADERS)
    return {
        "id": cid,
        "name": name,
        "description": payload.description.strip(),
        "created_at": now,
        "item_count": 0,
        "total_duration_sec": 0.0,
        "media_ids": [],
        "cover_media_id": None,
        "cover_thumb_url": None,
    }


@router.patch("/collections/{collection_id}")
def patch_collection(
    collection_id: str,
    payload: CollectionPatch,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        # v0.2.6.1 (L1): lock before reading so the duplicate-name check and the
        # rename are atomic against concurrent creates, renames and folder uploads.
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT id, name, description, created_at FROM collections "
            "WHERE id = ? AND owner_id = ?",
            (collection_id, user.id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="컬렉션을 찾을 수 없습니다.")
        name = str(row["name"])
        desc = payload.description.strip() if payload.description is not None else str(row["description"])
        if payload.name is not None:
            try:
                name = validate_display_name(payload.name.strip(), field_label="컬렉션 이름")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            clash = con.execute(
                "SELECT 1 FROM collections WHERE owner_id = ? AND name = ? AND id != ? LIMIT 1",
                (user.id, name, collection_id),
            ).fetchone()
            if clash is not None:
                raise HTTPException(status_code=409, detail="같은 이름의 컬렉션이 이미 있습니다.")
        con.execute(
            "UPDATE collections SET name = ?, description = ? WHERE id = ? AND owner_id = ?",
            (name, desc, collection_id, user.id),
        )
    response.headers.update(NO_STORE_HEADERS)
    return {"id": collection_id, "name": name, "description": desc}


@router.delete("/collections/{collection_id}")
def delete_collection(
    collection_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        cur = con.execute(
            "DELETE FROM collections WHERE id = ? AND owner_id = ?",
            (collection_id, user.id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="컬렉션을 찾을 수 없습니다.")
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "id": collection_id}


@router.post("/collections/{collection_id}/items")
def add_collection_item(
    collection_id: str,
    payload: CollectionItemPayload,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    now = utc_now_iso()
    with db_conn(db_path) as con:
        col = con.execute(
            "SELECT id FROM collections WHERE id = ? AND owner_id = ?",
            (collection_id, user.id),
        ).fetchone()
        if col is None:
            raise HTTPException(status_code=404, detail="컬렉션을 찾을 수 없습니다.")
        med = con.execute(
            "SELECT id FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
            (payload.media_id, user.id),
        ).fetchone()
        if med is None:
            raise HTTPException(status_code=404, detail="미디어를 찾을 수 없습니다.")

        if payload.position is None:
            pos_row = con.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos "
                "FROM collection_items WHERE collection_id = ?",
                (collection_id,),
            ).fetchone()
            pos = int(pos_row["next_pos"])
        else:
            pos = payload.position

        con.execute(
            "INSERT INTO collection_items (collection_id, media_id, position, added_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(collection_id, media_id) DO UPDATE SET position = excluded.position",
            (collection_id, payload.media_id, pos, now),
        )
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "collection_id": collection_id, "media_id": payload.media_id, "position": pos}


@router.delete("/collections/{collection_id}/items")
def remove_collection_item(
    collection_id: str,
    request: Request,
    response: Response,
    media_id: str = Query(min_length=1, max_length=64),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        col = con.execute(
            "SELECT id FROM collections WHERE id = ? AND owner_id = ?",
            (collection_id, user.id),
        ).fetchone()
        if col is None:
            raise HTTPException(status_code=404, detail="컬렉션을 찾을 수 없습니다.")
        con.execute(
            "DELETE FROM collection_items WHERE collection_id = ? AND media_id = ?",
            (collection_id, media_id),
        )
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "collection_id": collection_id, "media_id": media_id}


@router.get("/channels")
def list_channels(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        rows = con.execute(
            "SELECT channel, COUNT(*) AS cnt FROM media_items "
            "WHERE owner_id = ? AND deleted_at IS NULL AND channel != '' "
            "GROUP BY channel ORDER BY cnt DESC, channel ASC",
            (user.id,),
        ).fetchall()
    response.headers.update(NO_STORE_HEADERS)
    return {
        "items": [{"name": str(r["channel"]), "count": int(r["cnt"])} for r in rows]
    }


_HASHTAG_RE = re.compile(r"#([0-9A-Za-z_\uAC00-\uD7A3\u3131-\u318E]{2,32})")
_WORD_RE = re.compile(r"[0-9A-Za-z\uAC00-\uD7A3]{2,24}")
_KEYWORD_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "this", "that", "your", "you", "are",
    "was", "were", "have", "has", "not", "but", "all", "can", "out", "new",
    "how", "why", "what", "when", "who", "into", "over", "just", "more",
    "mp4", "webm", "mkv", "mov", "avi", "m4v", "video", "clip", "full",
    "official", "hd", "4k", "1080p", "720p", "2024", "2025", "2026",
    "영상", "동영상", "편집", "사본", "원본", "클립", "전체", "최신",
})


@router.get("/keywords")
def list_keywords(
    request: Request,
    response: Response,
    limit: int = Query(default=24, ge=1, le=60),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    """Return top #hashtags, explicit tags, and frequent title keywords for library filter chips."""
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        media_rows = con.execute(
            "SELECT title, description FROM media_items "
            "WHERE owner_id = ? AND deleted_at IS NULL",
            (user.id,),
        ).fetchall()
        tag_rows = con.execute(
            "SELECT t.name, COUNT(m.id) AS cnt "
            "FROM tags t "
            "JOIN media_tags mt ON mt.tag_id = t.id "
            "JOIN media_items m ON m.id = mt.media_id AND m.deleted_at IS NULL "
            "WHERE t.owner_id = ? "
            "GROUP BY t.id HAVING cnt > 0 "
            "ORDER BY cnt DESC, t.name ASC",
            (user.id,),
        ).fetchall()

    hashtag_counts: Counter[str] = Counter()
    hashtag_display: dict[str, str] = {}
    word_counts: Counter[str] = Counter()
    word_display: dict[str, str] = {}

    for row in media_rows:
        title = str(row["title"] or "")
        desc = str(row["description"] or "")
        text_for_hash = f"{title} {desc}"
        seen_in_item_hash: set[str] = set()
        for m in _HASHTAG_RE.finditer(text_for_hash):
            raw = m.group(1)
            key = raw.lower()
            if key in seen_in_item_hash:
                continue
            seen_in_item_hash.add(key)
            hashtag_counts[key] += 1
            hashtag_display.setdefault(key, f"#{raw}")

        seen_in_item_word: set[str] = set()
        for m in _WORD_RE.finditer(title):
            raw = m.group(0)
            key = raw.lower()
            if key.isdigit() or key in _KEYWORD_STOPWORDS or key in seen_in_item_word:
                continue
            seen_in_item_word.add(key)
            word_counts[key] += 1
            word_display.setdefault(key, raw)

    items: list[dict] = []
    seen_keys: set[str] = set()

    # 1. Explicit user tags
    for tr in tag_rows:
        name = str(tr["name"]).strip()
        if not name:
            continue
        k = name.lstrip("#").lower()
        if k in seen_keys:
            continue
        seen_keys.add(k)
        label = name if name.startswith("#") else f"#{name}"
        items.append({"label": label, "query": name, "kind": "tag", "count": int(tr["cnt"])})

    # 2. Extracted #hashtags from titles/descriptions
    for key, cnt in hashtag_counts.most_common(limit):
        if key in seen_keys:
            continue
        seen_keys.add(key)
        lbl = hashtag_display[key]
        items.append({"label": lbl, "query": lbl, "kind": "hashtag", "count": int(cnt)})

    # 3. Frequent meaningful title keywords (prefer words appearing >= 2 times, fallback >= 1)
    min_freq = 2 if len(media_rows) >= 3 else 1
    for key, cnt in word_counts.most_common(limit * 2):
        if len(items) >= limit:
            break
        if cnt < min_freq or key in seen_keys:
            continue
        seen_keys.add(key)
        lbl = word_display[key]
        items.append({"label": lbl, "query": lbl, "kind": "keyword", "count": int(cnt)})

    items = items[:limit]
    response.headers.update(NO_STORE_HEADERS)
    return {"items": items}


@router.get("/tags")
def list_tags(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        rows = con.execute(
            "SELECT t.name, COUNT(m.id) AS cnt "
            "FROM tags t "
            "JOIN media_tags mt ON mt.tag_id = t.id "
            "JOIN media_items m ON m.id = mt.media_id AND m.deleted_at IS NULL "
            "WHERE t.owner_id = ? "
            "GROUP BY t.id HAVING cnt > 0 "
            "ORDER BY cnt DESC, t.name ASC",
            (user.id,),
        ).fetchall()
    response.headers.update(NO_STORE_HEADERS)
    return {
        "items": [{"name": str(r["name"]), "count": int(r["cnt"])} for r in rows]
    }


@router.get("/ingest/jobs")
def list_ingest_jobs(
    request: Request,
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
    user: AuthenticatedUser = Depends(require_admin),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        rows = con.execute(
            "SELECT id, filename, status, media_id, error, file_size, updated_at, created_at "
            "FROM ingest_jobs ORDER BY updated_at DESC, created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    items = [
        {
            "id": str(r["id"]),
            "filename": str(r["filename"]),
            "status": str(r["status"]),
            "media_id": r["media_id"],
            # Defensive: also clean rows stored before v0.1.1.
            "error": sanitize_ingest_error(str(r["error"])),
            "file_size": int(r["file_size"]),
            "updated_at": str(r["updated_at"]),
            "created_at": str(r["created_at"]),
        }
        for r in rows
    ]
    response.headers.update(NO_STORE_HEADERS)
    return {"items": items}


@router.post("/ingest/scan")
def trigger_ingest_scan(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_admin),
) -> dict:
    worker = request.app.state.ingest_worker
    ingested = worker.scan_once()
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "ingested_ids": ingested}


@router.post("/ingest/jobs/{job_id}/retry")
def retry_ingest_job(
    job_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_admin),
) -> dict:
    settings = request.app.state.settings
    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT id, filename, status FROM ingest_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="작업을 찾을 수 없습니다.")
        filename = str(row["filename"])

    worker = request.app.state.ingest_worker
    worker.clear_failed(filename)
    # Run enough passes to satisfy stability gate for an already-settled file.
    ingested: list[str] = []
    for _ in range(max(1, settings.stable_checks)):
        ingested.extend(worker.scan_once())

    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "filename": filename, "ingested_ids": ingested}


class BulkCollectionItemsPayload(BaseModel):
    media_ids: list[str] = Field(default_factory=list, max_length=500)


@router.post("/collections/{collection_id}/items/bulk")
def add_collection_items_bulk(
    collection_id: str,
    payload: BulkCollectionItemsPayload,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    ids = [str(x).strip() for x in (payload.media_ids or []) if str(x).strip()]
    db_path: Path = request.app.state.settings.db_path
    now = utc_now_iso()
    with db_conn(db_path) as con:
        col = con.execute(
            "SELECT id FROM collections WHERE id = ? AND owner_id = ?",
            (collection_id, user.id),
        ).fetchone()
        if col is None:
            raise HTTPException(status_code=404, detail="컬렉션을 찾을 수 없습니다.")
        if not ids:
            response.headers.update(NO_STORE_HEADERS)
            return {"ok": True, "collection_id": collection_id, "added": 0}
        placeholders = ",".join("?" for _ in ids)
        valid_rows = con.execute(
            f"SELECT id FROM media_items WHERE owner_id = ? AND deleted_at IS NULL AND id IN ({placeholders})",
            [user.id, *ids],
        ).fetchall()
        valid_ids = [r["id"] for r in valid_rows]
        pos_row = con.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos FROM collection_items WHERE collection_id = ?",
            (collection_id,),
        ).fetchone()
        next_pos = int(pos_row["next_pos"])
        rows_to_insert = [(collection_id, mid, next_pos + i, now) for i, mid in enumerate(valid_ids)]
        if rows_to_insert:
            con.executemany(
                "INSERT INTO collection_items (collection_id, media_id, position, added_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(collection_id, media_id) DO NOTHING",
                rows_to_insert,
            )
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "collection_id": collection_id, "added": len(valid_ids)}
