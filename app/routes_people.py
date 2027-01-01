"""People & Faces management routes (clean-room Immich v4.0.1 UX + strict multi-user isolation)."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .ai_search import get_ai_settings
from .auth import AuthenticatedUser, require_user, require_destructive_confirm, utc_now_iso
from .routes_media import NO_STORE_HEADERS
from .db import db_conn, db_write_conn
from .thumb_urls import THUMB_CACHE_CONTROL
from .people_counts import refresh_people_list_counts
from .face_engine import (
    PeopleMergeError,
    cleanup_orphan_people,
    find_merge_suggestions,
    merge_people,
    read_encrypted_face_crop,
)

router = APIRouter(prefix="/api", tags=["people"])


def _require_unlocked(request: Request) -> Any:
    if getattr(request.app.state, "vault_locked", False) or getattr(request.app.state, "master_key", None) is None:
        raise HTTPException(status_code=503, detail="Vault is locked")
    engine = getattr(request.app.state, "ai_engine", None)
    if engine is None or engine.master_key is None:
        raise HTTPException(status_code=503, detail="Vault is locked")
    return engine


class PersonPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=120)
    is_hidden: bool | None = None
    is_favorite: bool | None = None
    cover_face_id: str | None = Field(default=None, max_length=64)
    birthday: str | None = Field(default=None, max_length=32)


class PeopleMergeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_id: str = Field(..., min_length=1, max_length=64)
    source_ids: list[str] = Field(..., min_length=1, max_length=20)


class FacePatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_id: str | None = Field(default=None, max_length=64)
    new_person_name: str | None = Field(default=None, max_length=120)
    detach: bool = False


@router.get("/people")
@router.get("/v1/people")
def list_people(
    request: Request,
    response: Response,
    include_hidden: bool = Query(default=False),
    include_all: bool = Query(default=False),
    limit: Optional[int] = Query(default=None, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    _require_unlocked(request)
    db_path = request.app.state.settings.db_path
    from .ram_cache import READ_CACHE
    cache_key = (int(user.id), bool(include_hidden), bool(include_all), limit, int(offset))
    hit, cached_payload = READ_CACHE.get(db_path, "list_people", cache_key)
    if hit:
        response.headers.update(NO_STORE_HEADERS)
        return cached_payload
    ai_cfg = get_ai_settings(db_path, user.id)
    min_faces = int(ai_cfg["face_min_faces"])

    # v1.7.2: read persisted counts; only dirty/missing people are recounted.
    with db_write_conn(db_path) as con:
        refresh_people_list_counts(con, user.id)
    with db_conn(db_path) as con:
        rows = con.execute(
            "SELECT p.id, p.name, p.cover_face_id, p.is_hidden, p.is_favorite, p.birthday, p.updated_at, "
            "       COALESCE(c.media_count, 0) AS media_count, "
            "       COALESCE(c.face_count, 0) AS face_count "
            "FROM people p "
            "LEFT JOIN people_list_counts c ON c.person_id = p.id "
            "WHERE p.owner_id = ? "
            "ORDER BY p.is_favorite DESC, media_count DESC, p.updated_at DESC",
            (user.id,),
        ).fetchall()

    named: list[dict[str, Any]] = []
    unnamed: list[dict[str, Any]] = []
    hidden_count = 0

    for r in rows:
        is_hidden = bool(r["is_hidden"])
        if is_hidden:
            hidden_count += 1
            if not include_hidden:
                continue
        mc = int(r["media_count"] or 0)
        fc = int(r["face_count"] or 0)
        name = str(r["name"] or "").strip()
        # Hide empty clusters (e.g. all media currently in trash)
        if mc == 0:
            continue
        # Immich: people with fewer faces than Minimum recognized faces are hidden,
        # named or not. Nothing is deleted; include_all=true still shows them.
        if not include_all and fc < min_faces:
            continue
        item = {
            "id": str(r["id"]),
            "name": name,
            "cover_face_id": str(r["cover_face_id"]) if r["cover_face_id"] else None,
            "is_hidden": is_hidden,
            "is_favorite": bool(r["is_favorite"]),
            "birthday": str(r["birthday"]) if r["birthday"] else None,
            "media_count": mc,
            "face_count": fc,
            "thumbnail_url": f"/api/people/{r['id']}/thumbnail/account/{int(user.id)}",
        }
        if name:
            named.append(item)
        else:
            unnamed.append(item)

    top_people = sorted(
        [p for p in (named + unnamed) if not p["is_hidden"]],
        key=lambda x: (1 if x["is_favorite"] else 0, 1 if x["name"] else 0, x["media_count"]),
        reverse=True,
    )[:12]

    suggestions = find_merge_suggestions(
        db_path,
        user.id,
        max_distance=float(ai_cfg["face_max_distance"]),
        limit=6,
        min_visible_faces=1 if include_all else min_faces,
    )

    response.headers.update(NO_STORE_HEADERS)
    page_info: dict[str, Any] = {}
    if limit is not None:
        # v1.7.2: optional page over the visible list in display order
        # (named people first, then unnamed). Without limit the full lists return.
        combined = named + unnamed
        page = combined[offset:offset + limit]
        page_ids = {p["id"] for p in page}
        page_info = {
            "named_total": len(named),
            "unnamed_total": len(unnamed),
            "offset": offset,
            "limit": limit,
            "has_more": offset + limit < len(combined),
        }
        named = [p for p in named if p["id"] in page_ids]
        unnamed = [p for p in unnamed if p["id"] in page_ids]
    payload = {
        "named": named,
        "unnamed": unnamed,
        **page_info,
        "top_people": top_people,
        "hidden_count": hidden_count,
        "merge_suggestions": suggestions,
        "min_faces": min_faces,
    }
    READ_CACHE.put(db_path, "list_people", cache_key, payload)
    return payload


@router.get("/people/{person_id}")
@router.get("/v1/people/{person_id}")
def get_person_detail(
    person_id: str,
    request: Request,
    response: Response,
    limit: int = Query(default=60, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    _require_unlocked(request)
    db_path = request.app.state.settings.db_path
    with db_conn(db_path) as con:
        person = con.execute(
            "SELECT id, name, cover_face_id, is_hidden, is_favorite, birthday, updated_at "
            "FROM people WHERE id = ? AND owner_id = ?",
            (person_id, user.id),
        ).fetchone()
        if person is None:
            raise HTTPException(status_code=404, detail="인물을 찾을 수 없습니다.")

        total = int(
            con.execute(
                "SELECT COUNT(DISTINCT m.id) AS c "
                "FROM media_faces f "
                "JOIN media_items m ON m.id = f.media_id "
                "WHERE f.person_id = ? AND f.owner_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL",
                (person_id, user.id, user.id),
            ).fetchone()["c"]
        )
        media_rows = con.execute(
            "SELECT DISTINCT m.id, m.title, m.source_name, m.mime_type, m.width, m.height, "
            "       m.duration_sec, m.favorite, m.ingested_at, m.taken_at, m.camera_model "
            "FROM media_faces f "
            "JOIN media_items m ON m.id = f.media_id "
            "WHERE f.person_id = ? AND f.owner_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL "
            "ORDER BY COALESCE(m.taken_at, m.ingested_at) DESC "
            "LIMIT ? OFFSET ?",
            (person_id, user.id, user.id, limit, offset),
        ).fetchall()
        face_rows = con.execute(
            "SELECT f.id, f.media_id, f.score, f.thumb_asset_id FROM media_faces f "
            "JOIN media_items m ON m.id = f.media_id "
            "WHERE f.person_id = ? AND f.owner_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL "
            "ORDER BY f.score DESC LIMIT 24",
            (person_id, user.id, user.id),
        ).fetchall()

    response.headers.update(NO_STORE_HEADERS)
    return {
        "person": {
            "id": str(person["id"]),
            "name": str(person["name"] or ""),
            "cover_face_id": str(person["cover_face_id"]) if person["cover_face_id"] else None,
            "is_hidden": bool(person["is_hidden"]),
            "is_favorite": bool(person["is_favorite"]),
            "birthday": str(person["birthday"]) if person["birthday"] else None,
            "media_count": total,
            "thumbnail_url": f"/api/people/{person['id']}/thumbnail/account/{int(user.id)}",
        },
        "faces": [
            {
                "id": str(fr["id"]),
                "media_id": str(fr["media_id"]),
                "score": float(fr["score"]),
                "thumbnail_url": (
                        f"/api/faces/{fr['id']}/thumbnail/account/{int(user.id)}/{fr['thumb_asset_id']}"
                        if fr["thumb_asset_id"] else f"/api/faces/{fr['id']}/thumbnail/account/{int(user.id)}"
                    ),
            }
            for fr in face_rows
        ],
        "items": [dict(r) for r in media_rows],
        "total": total,
    }


@router.patch("/people/{person_id}")
@router.patch("/v1/people/{person_id}")
def patch_person(
    person_id: str,
    payload: PersonPatchRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    _require_unlocked(request)
    db_path = request.app.state.settings.db_path
    now = utc_now_iso()
    same_name_match: dict[str, Any] | None = None

    with db_conn(db_path) as con:
        person = con.execute(
            "SELECT id, name, cover_face_id, is_hidden, is_favorite, birthday "
            "FROM people WHERE id = ? AND owner_id = ?",
            (person_id, user.id),
        ).fetchone()
        if person is None:
            raise HTTPException(status_code=404, detail="인물을 찾을 수 없습니다.")

        new_name = str(person["name"] or "")
        if payload.name is not None:
            new_name = payload.name.strip()
            if new_name:
                dup = con.execute(
                    "SELECT id, name FROM people WHERE owner_id = ? AND id != ? AND LOWER(name) = LOWER(?) LIMIT 1",
                    (user.id, person_id, new_name),
                ).fetchone()
                if dup is not None:
                    same_name_match = {"id": str(dup["id"]), "name": str(dup["name"])}

        new_hidden = int(payload.is_hidden) if payload.is_hidden is not None else int(person["is_hidden"])
        new_fav = int(payload.is_favorite) if payload.is_favorite is not None else int(person["is_favorite"])
        new_bday = payload.birthday.strip() if payload.birthday is not None else person["birthday"]
        new_cover = person["cover_face_id"]
        pin_cover_sql = ""
        if payload.cover_face_id is not None:
            face = con.execute(
                "SELECT id FROM media_faces WHERE id = ? AND owner_id = ? AND person_id = ?",
                (payload.cover_face_id, user.id, person_id),
            ).fetchone()
            if face is None:
                raise HTTPException(status_code=404, detail="대표 얼굴을 찾을 수 없습니다.")
            new_cover = str(face["id"])
            pin_cover_sql = ", cover_pinned = 1"

        con.execute(
            f"UPDATE people SET name = ?, cover_face_id = ?, is_hidden = ?, is_favorite = ?, "
            f"       birthday = ?, updated_at = ?{pin_cover_sql} "
            f"WHERE id = ? AND owner_id = ?",
            (new_name, new_cover, new_hidden, new_fav, new_bday, now, person_id, user.id),
        )

    response.headers.update(NO_STORE_HEADERS)
    return {
        "ok": True,
        "id": person_id,
        "name": new_name,
        "cover_face_id": new_cover,
        "is_hidden": bool(new_hidden),
        "is_favorite": bool(new_fav),
        "birthday": new_bday,
        "same_name_match": same_name_match,
    }


@router.post("/people/merge")
@router.post("/v1/people/merge")
def post_merge_people(
    payload: PeopleMergeRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    _require_unlocked(request)
    require_destructive_confirm(request)
    try:
        res = merge_people(
            request.app.state.settings.db_path,
            user.id,
            payload.target_id,
            payload.source_ids,
        )
    except PeopleMergeError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    response.headers.update(NO_STORE_HEADERS)
    return res


@router.delete("/people/{person_id}")
@router.delete("/v1/people/{person_id}")
def delete_person(
    person_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    _require_unlocked(request)
    now = utc_now_iso()
    with db_conn(request.app.state.settings.db_path) as con:
        row = con.execute(
            "SELECT id FROM people WHERE id = ? AND owner_id = ?",
            (person_id, user.id),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="인물을 찾을 수 없습니다.")
        con.execute(
            "UPDATE media_faces SET person_id = NULL, is_manual = 1, updated_at = ? "
            "WHERE person_id = ? AND owner_id = ?",
            (now, person_id, user.id),
        )
        con.execute("DELETE FROM people WHERE id = ? AND owner_id = ?", (person_id, user.id))
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "id": person_id}


@router.get("/people/{person_id}/thumbnail")
@router.get("/v1/people/{person_id}/thumbnail")
def get_person_thumbnail(
    person_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    _require_unlocked(request)
    settings = request.app.state.settings
    master_key = request.app.state.master_key
    with db_conn(settings.db_path) as con:
        person = con.execute(
            "SELECT id, cover_face_id FROM people WHERE id = ? AND owner_id = ?",
            (person_id, user.id),
        ).fetchone()
        if person is None:
            raise HTTPException(status_code=404, detail="인물을 찾을 수 없습니다.")
        thumb_aid: str | None = None
        if person["cover_face_id"]:
            f = con.execute(
                "SELECT f.thumb_asset_id FROM media_faces f "
                "JOIN media_items m ON m.id = f.media_id "
                "WHERE f.id = ? AND f.owner_id = ? AND m.deleted_at IS NULL",
                (str(person["cover_face_id"]), user.id),
            ).fetchone()
            if f and f["thumb_asset_id"]:
                thumb_aid = str(f["thumb_asset_id"])
        if not thumb_aid:
            f = con.execute(
                "SELECT f.thumb_asset_id FROM media_faces f "
                "JOIN media_items m ON m.id = f.media_id "
                "WHERE f.person_id = ? AND f.owner_id = ? AND m.deleted_at IS NULL "
                "  AND f.thumb_asset_id IS NOT NULL "
                "ORDER BY f.score DESC LIMIT 1",
                (person_id, user.id),
            ).fetchone()
            if f and f["thumb_asset_id"]:
                thumb_aid = str(f["thumb_asset_id"])
    if not thumb_aid:
        raise HTTPException(status_code=404, detail="얼굴 썸네일을 찾을 수 없습니다.")
    data = read_encrypted_face_crop(settings.vault_dir, master_key, user.id, thumb_aid)
    if data is None:
        raise HTTPException(status_code=404, detail="얼굴 썸네일을 복호화할 수 없습니다.")
    return Response(content=data, media_type="image/jpeg", headers=NO_STORE_HEADERS)


@router.get("/faces/{face_id}/thumbnail")
@router.get("/v1/faces/{face_id}/thumbnail")
def get_face_thumbnail(
    face_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    return _face_thumbnail_response(face_id, request, user, None)


def _face_thumbnail_response(
    face_id: str, request: Request, user: AuthenticatedUser, version: Optional[str]
) -> Response:
    _require_unlocked(request)
    settings = request.app.state.settings
    master_key = request.app.state.master_key
    with db_conn(settings.db_path) as con:
        f = con.execute(
            "SELECT f.thumb_asset_id FROM media_faces f "
            "JOIN media_items m ON m.id = f.media_id "
            "WHERE f.id = ? AND f.owner_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL",
            (face_id, user.id, user.id),
        ).fetchone()
    if f is None or not f["thumb_asset_id"]:
        raise HTTPException(status_code=404, detail="얼굴 썸네일을 찾을 수 없습니다.")
    asset = str(f["thumb_asset_id"])
    data = read_encrypted_face_crop(settings.vault_dir, master_key, user.id, asset)
    if data is None:
        raise HTTPException(status_code=404, detail="얼굴 썸네일을 복호화할 수 없습니다.")
    headers = dict(NO_STORE_HEADERS)
    if version is not None and version == asset:
        etag = hashlib.sha256(f"{user.id}:{face_id}:{asset}".encode()).hexdigest()[:32]
        headers = {"Cache-Control": THUMB_CACHE_CONTROL, "ETag": '"' + etag + '"', "Vary": "Cookie"}
    return Response(content=data, media_type="image/jpeg", headers=headers)


@router.get("/people/{person_id}/thumbnail/account/{account_id}")
@router.get("/v1/people/{person_id}/thumbnail/account/{account_id}")
def get_account_person_thumbnail(
    person_id: str,
    account_id: int,
    request: Request,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    # A person's cover can change when media is trashed or faces are reassigned.
    # This URL has no version, so it stays no-store while keeping accounts distinct.
    if account_id != int(user.id):
        raise HTTPException(status_code=404, detail="인물을 찾을 수 없습니다.")
    return get_person_thumbnail(person_id=person_id, request=request, user=user)


@router.get("/faces/{face_id}/thumbnail/account/{account_id}")
@router.get("/v1/faces/{face_id}/thumbnail/account/{account_id}")
@router.get("/faces/{face_id}/thumbnail/account/{account_id}/{version}")
@router.get("/v1/faces/{face_id}/thumbnail/account/{account_id}/{version}")
def get_account_face_thumbnail(
    face_id: str,
    account_id: int,
    request: Request,
    version: Optional[str] = None,
    user: AuthenticatedUser = Depends(require_user),
) -> Response:
    if account_id != int(user.id):
        raise HTTPException(status_code=404, detail="얼굴 썸네일을 찾을 수 없습니다.")
    return _face_thumbnail_response(face_id, request, user, version)


@router.patch("/faces/{face_id}")
@router.patch("/v1/faces/{face_id}")
def patch_face(
    face_id: str,
    payload: FacePatchRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    """Assign face to existing person, create & assign new person, or detach ('이 사람 아니에요')."""
    _require_unlocked(request)
    db_path = request.app.state.settings.db_path
    now = utc_now_iso()

    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        face = con.execute(
            "SELECT f.id, f.person_id FROM media_faces f "
            "JOIN media_items m ON m.id = f.media_id "
            "WHERE f.id = ? AND f.owner_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL",
            (face_id, user.id, user.id),
        ).fetchone()
        if face is None:
            raise HTTPException(status_code=404, detail="얼굴 정보를 찾을 수 없습니다.")

        new_person_id: str | None = None
        new_person_name = ""

        if payload.detach:
            con.execute(
                "UPDATE media_faces SET person_id = NULL, is_manual = 1, updated_at = ? "
                "WHERE id = ? AND owner_id = ?",
                (now, face_id, user.id),
            )
            cleanup_orphan_people(con, user.id)
        elif payload.person_id:
            target = con.execute(
                "SELECT id, name, cover_face_id FROM people WHERE id = ? AND owner_id = ?",
                (payload.person_id, user.id),
            ).fetchone()
            if target is None:
                raise HTTPException(status_code=404, detail="대상 인물을 찾을 수 없습니다.")
            new_person_id = str(target["id"])
            new_person_name = str(target["name"] or "")
            con.execute(
                "UPDATE media_faces SET person_id = ?, is_manual = 1, updated_at = ? "
                "WHERE id = ? AND owner_id = ?",
                (new_person_id, now, face_id, user.id),
            )
            if not target["cover_face_id"]:
                con.execute(
                    "UPDATE people SET cover_face_id = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
                    (face_id, now, new_person_id, user.id),
                )
            cleanup_orphan_people(con, user.id)
        elif payload.new_person_name is not None and payload.new_person_name.strip():
            clean_name = payload.new_person_name.strip()
            existing = con.execute(
                "SELECT id, name FROM people WHERE owner_id = ? AND LOWER(name) = LOWER(?) LIMIT 1",
                (user.id, clean_name),
            ).fetchone()
            if existing is not None:
                new_person_id = str(existing["id"])
                new_person_name = str(existing["name"])
            else:
                new_person_id = uuid.uuid4().hex
                new_person_name = clean_name
                con.execute(
                    "INSERT INTO people(id, owner_id, name, cover_face_id, is_hidden, is_favorite, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 0, 0, ?, ?)",
                    (new_person_id, user.id, new_person_name, face_id, now, now),
                )
            con.execute(
                "UPDATE media_faces SET person_id = ?, is_manual = 1, updated_at = ? "
                "WHERE id = ? AND owner_id = ?",
                (new_person_id, now, face_id, user.id),
            )
            cleanup_orphan_people(con, user.id)
        else:
            raise HTTPException(status_code=400, detail="변경할 인물 정보를 지정해 주세요.")

    response.headers.update(NO_STORE_HEADERS)
    return {
        "ok": True,
        "face_id": face_id,
        "person_id": new_person_id,
        "person_name": new_person_name,
    }


@router.post("/media/{media_id}/faces/detect")
@router.post("/v1/media/{media_id}/faces/detect")
def detect_media_faces(
    media_id: str,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict[str, Any]:
    engine = _require_unlocked(request)
    try:
        faces = engine.run_faces_for_media(user.id, media_id, auto_cluster=True)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    response.headers.update(NO_STORE_HEADERS)
    return {"ok": True, "media_id": media_id, "faces": faces}
