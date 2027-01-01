"""Media catalog, Range-decrypted streaming, thumbnails, previews, and progress."""

from __future__ import annotations
from ..proxy import notify_proxy_workers
from ..registries.library_filters import get_library_filter_sql
from ..ram_cache import READ_CACHE
from .media_store import fetch_trash_and_edited_counts

import math
import re
import sqlite3
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from ..auth import AuthenticatedUser, require_user, require_destructive_confirm, utc_now_iso
from ..db import db_conn, db_write_conn
from ..duplicates import find_owner_duplicates
from ..media_metadata import ensure_media_exif
from ..media_cleanup import (
    invalidate_media_timeline_cache,
    preview_cache_paths,
    remove_legacy_plaintext_filmstrip_for_media,
)
from ..ingest import asset_path
from ..asset_refs import unlink_unreferenced_assets
from ..proxy import proxy_asset_id
from ..visual_features import cosine as cosine_similarity, load_visual_features
from ..thumb_urls import media_thumb_url
from ..naming import MAX_NAME_LEN, validate_display_name

from .. import media_paging
from ..routes_media_helpers import (  # noqa: F401 - public re-exports
    NO_STORE_HEADERS,
    RANGE_RE as _RANGE_RE,
    choose_uniform as _choose_uniform,
    download_disposition as _download_disposition,
    fetch_media_assets as _fetch_media_assets,
    if_none_match_matches as _if_none_match_matches,
    load_clip_vectors as _load_clip_vectors,
    load_collections_map as _load_collections_map,
    load_media_faces_info as _load_media_faces_info,
    load_media_ocr_info as _load_media_ocr_info,
    load_tags_map as _load_tags_map,
    parse_range as _parse_range,
    resolve_active_media_for_timeline as _resolve_active_media_for_timeline,
    serialize_media as _serialize_media,
    set_media_tags as _set_media_tags,
    similar_candidates_sql as _similar_candidates_sql,
    similar_score as _similar_score,
    stream_encrypted_asset as _stream_encrypted_asset,
    strip_weak_etag as _strip_weak_etag,
    title_tokens as _title_tokens,
    similar_duration_bounds,
)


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














def _apply_media_basic_filters(where, params, joins, join_params, *, user, collection_id, channel, tag, favorite, person_ids, aspect):
    if collection_id:
        joins.append(
            "JOIN collection_items ci ON ci.media_id = m.id AND ci.collection_id = ?"
        )
        join_params.append(collection_id)

    if tag:
        # F089: same rule as "#tag" search — case-insensitive exact match, leading '#' ignored.
        tag_name = tag.strip().lstrip("#").strip()
        joins.append(
            "JOIN media_tags mt_f ON mt_f.media_id = m.id "
            "JOIN tags t_f ON t_f.id = mt_f.tag_id AND t_f.owner_id = ? AND LOWER(t_f.name) = LOWER(?)"
        )
        join_params.extend([user.id, tag_name])

    if channel:
        where.append("m.channel = ?")
        params.append(channel.strip())

    if person_ids and person_ids.strip():
        # F074: person selection is one more AND filter on the shared list query,
        # so kind/state/date filters and the full result set apply together.
        pids = [x.strip() for x in person_ids.split(",") if x.strip()][:20]
        if pids:
            ph = ",".join("?" for _ in pids)
            where.append(
                "EXISTS (SELECT 1 FROM media_faces mf_p WHERE mf_p.media_id = m.id "
                f"AND mf_p.owner_id = ? AND mf_p.person_id IN ({ph}))"
            )
            params.extend([user.id, *pids])

    if favorite is not None:
        where.append("m.favorite = ?")
        params.append(1 if favorite else 0)



def _apply_media_group_filters(where, params, *, aspect, kinds, orientations, qualities, states):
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
            "short": "(m.mime_type NOT LIKE 'image/%' AND m.mime_type NOT LIKE 'audio/%' AND m.duration_sec > 0 AND m.duration_sec <= 60.0)",
            "long": "(m.mime_type NOT LIKE 'image/%' AND m.mime_type NOT LIKE 'audio/%' AND m.duration_sec >= 180.0)",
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


def _apply_media_range_filters(where, params, *, date_from, date_to, tz_offset_min, min_duration, max_duration, min_size_mb, max_size_mb, camera):
    _iso_date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    _date_expr = "COALESCE(NULLIF(m.taken_at, ''), m.created_at)"
    def _local_day_utc_bounds(day_str: str, offset_min: Optional[int]) -> tuple[str, str]:
        if offset_min is None:
            return day_str, day_str + "T23:59:59Z"
        from datetime import datetime, timedelta, timezone
        base = datetime.strptime(day_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        start_utc = base + timedelta(minutes=int(offset_min))
        end_utc = start_utc + timedelta(days=1) - timedelta(seconds=1)
        return start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), end_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    if date_from and date_from.strip():
        df = date_from.strip()
        if not _iso_date_re.match(df):
            raise HTTPException(status_code=422, detail="date_from must be YYYY-MM-DD")
        utc_start, _ = _local_day_utc_bounds(df, tz_offset_min)
        if tz_offset_min is not None:
            where.append(
                f"(CASE WHEN {_date_expr} LIKE '%Z' OR {_date_expr} LIKE '%+00:00' "
                f"THEN {_date_expr} >= ? ELSE {_date_expr} >= ? END)"
            )
            params.extend([utc_start, df])
        else:
            where.append(f"{_date_expr} >= ?")
            params.append(df)
    if date_to and date_to.strip():
        dt = date_to.strip()
        if not _iso_date_re.match(dt):
            raise HTTPException(status_code=422, detail="date_to must be YYYY-MM-DD")
        _, utc_end = _local_day_utc_bounds(dt, tz_offset_min)
        if tz_offset_min is not None:
            where.append(
                f"(CASE WHEN {_date_expr} LIKE '%Z' OR {_date_expr} LIKE '%+00:00' "
                f"THEN {_date_expr} <= ? ELSE {_date_expr} <= ? END)"
            )
            params.extend([utc_end, dt + "T23:59:59"])
        else:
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
        where.append("LOWER(TRIM(COALESCE(m.camera_model, ''))) = LOWER(?)")
        params.append(camera.strip())



def _apply_media_search_and_sort(where, params, *, q, sort, collection_id, trashed, user, request):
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
                tok_clauses.append(
                    "(EXISTS (SELECT 1 FROM media_tags mt_q JOIN tags t_q ON t_q.id = mt_q.tag_id "
                    "         WHERE mt_q.media_id = m.id AND t_q.owner_id = ? AND LOWER(t_q.name) = LOWER(?)) "
                    " OR m.title LIKE ? OR m.description LIKE ?)"
                )
                tok_params.extend([user.id, tag_tok, f"%{tok}%", f"%{tok}%"])
            else:
                like = f"%{tok}%"
                tok_clauses.append(
                    "(m.title LIKE ? OR m.channel LIKE ? OR m.description LIKE ? OR "
                    "EXISTS (SELECT 1 FROM media_tags mt_q JOIN tags t_q ON t_q.id = mt_q.tag_id "
                    "        WHERE mt_q.media_id = m.id AND t_q.name LIKE ?) OR "
                    "EXISTS (SELECT 1 FROM media_faces f_q JOIN people p_q ON p_q.id = f_q.person_id "
                    "        WHERE f_q.media_id = m.id AND p_q.owner_id = ? AND p_q.name LIKE ?))"
                )
                tok_params.extend([like, like, like, like, user.id, like])
        lex_clause = "(" + " AND ".join(tok_clauses) + ")" if tok_clauses else "1=1"
        # v1.6.1 A3: primary results are strict lexical matches; semantic fallback stays separate
        # with a stricter score threshold so gibberish queries never flood primary results.
        base_where_for_sem = list(where)
        base_params_for_sem = list(params)
        where.append(lex_clause)
        params.extend(tok_params)
        semantic = getattr(request.app.state, "semantic_service", None)
        if semantic is not None and semantic.enabled and not trashed:
            sem_hits = semantic.search_similar(user.id, clean_q, top_k=24, min_score=0.34)
            sem_scores = {mid: float(score) for mid, score in sem_hits if float(score) >= 0.34}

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
    collection_order = bool(collection_id and sort == "newest")
    if collection_order:
        order_sql = "ci.position ASC, ci.added_at ASC"
    else:
        order_sql = order_map[sort]

    return sem_scores, base_where_for_sem if (q and q.strip()) else None, base_params_for_sem if (q and q.strip()) else None, collection_order, order_sql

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
    tz_offset_min: Optional[int] = Query(default=None, ge=-840, le=840),
    min_duration: Optional[float] = Query(default=None, ge=0, allow_inf_nan=False),
    max_duration: Optional[float] = Query(default=None, ge=0, allow_inf_nan=False),
    min_size_mb: Optional[float] = Query(default=None, ge=0, allow_inf_nan=False),
    max_size_mb: Optional[float] = Query(default=None, ge=0, allow_inf_nan=False),
    camera: Optional[str] = Query(default=None, max_length=100),
    person_ids: Optional[str] = Query(default=None, max_length=512),
    filter: str = Query(default="all"),
    trashed: bool = Query(default=False),
    sort: str = Query(default="newest"),
    paged: bool = Query(default=False),
    limit: Optional[int] = Query(default=None, ge=1, le=500),
    cursor: Optional[str] = Query(default=None, max_length=1024),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    db_path: Path = request.app.state.settings.db_path
    _media_cache_key = (int(user.id), str(request.url.query)) if not q else None
    if _media_cache_key is not None:
        _hit, _cached = READ_CACHE.get(db_path, "list_media", _media_cache_key)
        if _hit:
            response.headers.update(NO_STORE_HEADERS)
            return _cached
    where = ["m.owner_id = ?"]
    params: list = [user.id]
    if trashed:
        where.append("m.deleted_at IS NOT NULL")
    else:
        where.append("m.deleted_at IS NULL")
        _filter_sql = get_library_filter_sql(filter)
        if _filter_sql:
            where.append(_filter_sql)
    joins = [
        "LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ?",
        "LEFT JOIN media_items mp ON mp.id = m.parent_media_id",
    ]
    join_params: list = [user.id]

    _apply_media_basic_filters(where, params, joins, join_params, user=user, collection_id=collection_id, channel=channel, tag=tag, favorite=favorite, person_ids=person_ids, aspect=aspect)
    _apply_media_group_filters(where, params, aspect=aspect, kinds=kinds, orientations=orientations, qualities=qualities, states=states)
    _apply_media_range_filters(where, params, date_from=date_from, date_to=date_to, tz_offset_min=tz_offset_min, min_duration=min_duration, max_duration=max_duration, min_size_mb=min_size_mb, max_size_mb=max_size_mb, camera=camera)
    sem_scores, base_where_for_sem, base_params_for_sem, collection_order, order_sql = _apply_media_search_and_sort(where, params, q=q, sort=sort, collection_id=collection_id, trashed=trashed, user=user, request=request)
    # v1.7.2 first load: paged=1 (or a cursor) returns one keyset page.
    paging = bool(paged or cursor)
    page_limit = media_paging.clamp_limit(limit)
    keys = media_paging.sort_keys(sort, collection_order)
    sort_id = media_paging.sort_id_for(sort, collection_order)
    page_where = ""
    page_params: list[Any] = []
    if paging and cursor:
        try:
            values, last_id = media_paging.decode_cursor(cursor, sort_id, len(keys) - 1)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        clause, page_params = media_paging.keyset_where(keys, values, last_id)
        page_where = " AND " + clause
    if paging:
        order_sql = media_paging.order_by_sql(keys)

    key_select = (", " + media_paging.select_key_sql(keys)) if paging else ""
    sql = (
        "SELECT m.*, mp.title AS parent_title, wp.position_sec, wp.updated_at AS progress_updated_at"
        + key_select
        + " FROM media_items m "
        + " ".join(joins)
        + " WHERE "
        + " AND ".join(where)
        + page_where
        + f" ORDER BY {order_sql}"
        + (f" LIMIT {page_limit + 1}" if paging else "")
    )
    count_sql = (
        "SELECT COUNT(*) FROM media_items m "
        + " ".join(joins)
        + " WHERE "
        + " AND ".join(where)
    )

    similar_items: list[dict[str, Any]] = []
    with db_conn(db_path) as con:
        rows = con.execute(sql, join_params + params + page_params).fetchall()
        matched_total: Optional[int] = None
        next_cursor: Optional[str] = None
        date_counts: Optional[dict[str, int]] = None
        # The client keeps the counts from the first page for subsequent pages.
        first_counts = not (paging and cursor)
        if paging and first_counts:
            date_counts = _local_day_counts(
                con, joins, join_params, where, params, tz_offset_min
            )
        if paging:
            has_more = len(rows) > page_limit
            rows = rows[:page_limit]
            if has_more and rows:
                next_cursor = media_paging.encode_cursor(sort_id, rows[-1], len(keys) - 1)
            if first_counts:
                matched_total = int(con.execute(count_sql, join_params + params).fetchone()[0])
        mids = [str(r["id"]) for r in rows]
        tags_map = _load_tags_map(con, mids)
        col_map = _load_collections_map(con, mids)
        items = [_serialize_media(r, tags_map.get(str(r["id"]), []), col_map.get(str(r["id"]), [])) for r in rows]
        if sem_scores and not items:
            sem_only_ids = [mid for mid in sem_scores if mid not in set(mids)]
            if sem_only_ids:
                ph = ",".join("?" for _ in sem_only_ids)
                sem_where = list(base_where_for_sem) + [f"m.id IN ({ph})"]
                sem_sql = (
                    "SELECT m.*, mp.title AS parent_title, wp.position_sec, wp.updated_at AS progress_updated_at "
                    "FROM media_items m "
                    + " ".join(joins)
                    + " WHERE "
                    + " AND ".join(sem_where)
                )
                sem_rows = con.execute(sem_sql, join_params + base_params_for_sem + sem_only_ids).fetchall()
                sem_rows = sorted(sem_rows, key=lambda r: float(sem_scores.get(str(r["id"]), 0.0)), reverse=True)
                smids = [str(r["id"]) for r in sem_rows]
                stags = _load_tags_map(con, smids)
                scols = _load_collections_map(con, smids)
                similar_items = [_serialize_media(r, stags.get(str(r["id"]), []), scols.get(str(r["id"]), [])) for r in sem_rows]
        trash_count: Optional[int] = None
        edited_count: Optional[int] = None
        if first_counts:
            trash_count, edited_count = fetch_trash_and_edited_counts(con, user.id)

    response.headers.update(NO_STORE_HEADERS)
    result = {
        "items": items,
        "similar_items": similar_items,
        "total": len(items),
        "trash_count": trash_count,
        "edited_count": edited_count,
    }
    if paging:
        # total stays the number of items in this response for old readers;
        # matched_total is every item matching the filters.
        result["matched_total"] = matched_total
        result["next_cursor"] = next_cursor
        result["has_more"] = next_cursor is not None
        result["date_counts"] = date_counts
    _result = result
    if _media_cache_key is not None:
        READ_CACHE.put(db_path, "list_media", _media_cache_key, _result)
    return _result

def _local_day_counts(
    con: Any,
    joins: list[str],
    join_params: list[Any],
    where: list[str],
    params: list[Any],
    tz_offset_min: Optional[int],
) -> dict[str, int]:
    """Count matching items per local calendar day, like the grid date headers.

    Aware timestamps (ending in Z or an offset) move by the browser offset
    (JS getTimezoneOffset: minutes behind UTC). Naive values keep their date.
    """
    from datetime import datetime, timedelta, timezone

    sql = (
        "SELECT COALESCE(NULLIF(m.taken_at, ''), m.ingested_at, m.created_at) AS d "
        "FROM media_items m " + " ".join(joins) + " WHERE " + " AND ".join(where)
    )
    shift = timedelta(minutes=-(tz_offset_min or 0))
    counts: dict[str, int] = {}
    for (raw,) in con.execute(sql, join_params + params).fetchall():
        text = str(raw or "").strip()
        key = "0000-00-00"
        if text:
            aware = text.endswith(("Z", "z")) or (
                len(text) >= 6 and text[-6] in "+-" and text[-3] == ":"
            ) or (len(text) >= 5 and text[-5] in "+-" and text[-4:].isdigit())
            if aware:
                try:
                    dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    key = (dt.astimezone(timezone.utc) + shift).date().isoformat()
                except ValueError:
                    key = text[:10]
            else:
                key = text[:10]
        counts[key] = counts.get(key, 0) + 1
    return counts



MAX_EXCLUDE_IDS = 100
ASPECT_TOLERANCE = 0.12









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




_GENERIC_CHANNELS = {"", "직접 업로드", "direct upload", "metube", "프레임 캡처", "업로드"}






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

    scored = _list_similar_media_step(cand_rows, clip_vecs, cur, media_id, tags_map, visual_vecs)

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







def get_media_info(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    """Return full sanitized metadata, EXIF (plain GPS text only), related items, and 2B faces slot."""
    settings = request.app.state.settings
    cols, con, exif, media_obj, row, tags = _get_media_info_part(media_id, request, settings, user)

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


def list_media_duplicates(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    """Detect duplicate media groups strictly for the authenticated owner (deleted_at IS NULL)."""
    with db_conn(request.app.state.settings.db_path) as con:
        data = find_owner_duplicates(con, user.id)
    response.headers.update(NO_STORE_HEADERS)
    return data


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


def delete_media(
    media_id: str,
    request: Request,
    response: Response,
    permanent: bool = Query(default=False),
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    settings = request.app.state.settings
    if permanent:
        require_destructive_confirm(request)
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
        asset_ids = _delete_media_step(frame_rows, row)
        cache_paths = preview_cache_paths(settings.vault_dir, str(row["preview_asset_id"]))
    ai_eng = getattr(request.app.state, "ai_engine", None)
    if ai_eng is not None:
        ai_eng.purge_media(user.id, media_id)
    with db_conn(settings.db_path) as con:
        con.execute("DELETE FROM media_items WHERE id = ? AND owner_id = ?", (media_id, user.id))

    # M1: legacy compressed copies share thumb/preview assets; keep files another row still uses.
    with db_conn(settings.db_path) as con:
        unlink_unreferenced_assets(con, settings.vault_dir, asset_ids)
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

    notify_proxy_workers(media_id)  # proactive single-pass prep for restored item
    sem = getattr(request.app.state, "semantic_service", None)
    if sem is not None:
        sem.invalidate_owner(user.id)
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "id": media_id, "restored": True}


def empty_trash(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
    write_conn_fn=db_write_conn,
) -> dict:
    require_destructive_confirm(request)
    settings = request.app.state.settings
    asset_ids: list[str] = []
    trash_cache_paths: list[Path] = []
    # v1.6.3 L2: decide and delete in one write transaction. A re-upload that restores
    # an item between the listing and the delete used to lose its OCR/AI rows while
    # the item itself survived. BEGIN IMMEDIATE blocks that restore until we commit,
    # and only rows actually deleted here get their derived data purged.
    with write_conn_fn(settings.db_path) as con:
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
        deleted_count = 0
        if trashed_ids:
            cur = con.execute(
                "DELETE FROM media_items WHERE owner_id = ? AND deleted_at IS NOT NULL",
                (user.id,),
            )
            deleted_count = cur.rowcount
    ai_eng = getattr(request.app.state, "ai_engine", None)
    if ai_eng is not None:
        for tid in trashed_ids:
            ai_eng.purge_media(user.id, tid)

    with db_conn(settings.db_path) as con:
        unlink_unreferenced_assets(con, settings.vault_dir, asset_ids)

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
            "       m.title, m.channel, m.duration_sec, m.thumb_asset_id "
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
            "thumb_url": media_thumb_url(user.id, r["media_id"], r["thumb_asset_id"]),
        }
        for r in rows
    ]
    response.headers.update(NO_STORE_HEADERS)
    return {"items": items}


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

class BulkMediaIdsRequest(BaseModel):
    media_ids: list[str] = Field(default_factory=list, max_length=500)


def bulk_trash_media(
    payload: BulkMediaIdsRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    ids = [str(x).strip() for x in (payload.media_ids or []) if str(x).strip()]
    response.headers.update(NO_STORE_HEADERS)
    if not ids:
        return {"ok": True, "trashed": 0}
    settings = request.app.state.settings
    now = utc_now_iso()
    placeholders = ",".join("?" for _ in ids)
    with db_write_conn(settings.db_path) as conn:
        rows = conn.execute(
            f"SELECT id FROM media_items "
            f"WHERE owner_id = ? AND deleted_at IS NULL AND id IN ({placeholders})",
            [user.id, *ids],
        ).fetchall()
        changed_ids = [str(r["id"]) for r in rows]
        if changed_ids:
            c_ph = ",".join("?" for _ in changed_ids)
            conn.execute(
                f"UPDATE media_items SET deleted_at = ? "
                f"WHERE owner_id = ? AND deleted_at IS NULL AND id IN ({c_ph})",
                [now, user.id, *changed_ids],
            )
        changed = len(changed_ids)
    # Same derived-data cleanup as a single soft delete (L3), only for actually-changed IDs (R2).
    sem = getattr(request.app.state, "semantic_service", None)
    ai_eng = getattr(request.app.state, "ai_engine", None)
    warmup = getattr(request.app.state, "studio_warmup", None)
    for media_id in changed_ids:
        remove_legacy_plaintext_filmstrip_for_media(settings.vault_dir, user.id, media_id)
        if sem is not None:
            sem.remove_media(user.id, media_id)
        if ai_eng is not None:
            ai_eng.remove_media_from_index(user.id, media_id)
        if warmup is not None:
            warmup.invalidate_media(media_id, user.id)
    return {"ok": True, "trashed": int(changed or 0)}


def _delete_media_step(frame_rows, row):
    asset_ids = [
        str(row["video_asset_id"]),
        str(row["thumb_asset_id"]),
        str(row["preview_asset_id"]),
    ] + [str(fr["asset_id"]) for fr in frame_rows]
    if proxy_asset_id(row["proxy_relpath"]):
        asset_ids.append(str(proxy_asset_id(row["proxy_relpath"])))
    return asset_ids



def _list_similar_media_step(cand_rows, clip_vecs, cur, media_id, tags_map, visual_vecs):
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
    return scored



def _get_media_info_part(media_id, request, settings, user):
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
    return cols, con, exif, media_obj, row, tags

