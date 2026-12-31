"""v1.6.1 D1 & D2 HTTP endpoints for same-resolution compression and bloated edit cleanup."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .auth import AuthenticatedUser, require_destructive_confirm, require_user
from .compress import (
    MAX_BATCH_ITEMS,
    MAX_BLOATED_ITEMS,
    compress_media_item,
    estimate_compression_row,
    estimate_single_compression_sample,
    scan_bloated_edits,
)
from .db import db_conn, db_write_conn

router = APIRouter(prefix="/api", tags=["compress"])
NO_STORE = {"Cache-Control": "no-store"}


def _mark_compress_settled(db_path, owner_id: int, media_id: str) -> None:
    """Remember that bloated-edit compression already ran on the item's current file."""
    with db_write_conn(db_path) as conn:
        conn.execute(
            "UPDATE media_items SET compress_settled_asset_id = video_asset_id "
            "WHERE id = ? AND owner_id = ?",
            (media_id, owner_id),
        )


def _caches(request: Request) -> dict:
    return {
        "thumb_cache": getattr(request.app.state, "thumb_cache", None),
        "warmup_cache": getattr(request.app.state, "studio_warmup", None),
    }


def _require_confirm_for_overwrite(request: Request, save_mode: str) -> None:
    """L1: replacing the stored video is destructive and needs X-Confirm-Destructive."""
    if save_mode == "overwrite":
        require_destructive_confirm(request)


class CompressEstimateRequest(BaseModel):
    media_ids: list[str] = Field(default_factory=list, max_length=200)
    codec: str = "h264"


class CompressRunRequest(BaseModel):
    media_ids: list[str] = Field(default_factory=list, max_length=MAX_BATCH_ITEMS)
    codec: str = "h264"
    save_mode: str = "copy"


class SingleCompressRequest(BaseModel):
    codec: str = "h264"
    save_mode: str = "copy"


@router.post("/media/compress/estimate")
def estimate_batch_compression(
    payload: CompressEstimateRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    response.headers.update(NO_STORE)
    ids = [str(x).strip() for x in payload.media_ids if str(x).strip()]
    if not ids:
        return {"items": [], "total_current_bytes": 0, "total_estimated_bytes": 0, "total_savings_bytes": 0, "total_savings_pct": 0.0}
    settings = request.app.state.settings
    ph = ",".join("?" for _ in ids)
    with db_conn(settings.db_path) as conn:
        rows = conn.execute(
            f"SELECT id, title, plain_size, width, height, duration_sec, mime_type, video_asset_id "
            f"FROM media_items WHERE owner_id = ? AND deleted_at IS NULL AND id IN ({ph})",
            [user.id, *ids],
        ).fetchall()
    if len(rows) == 1:
        items = [estimate_single_compression_sample(settings, request.app.state.master_key, user.id, dict(rows[0]), codec=payload.codec)]
    else:
        items = [estimate_compression_row(dict(r), codec=payload.codec) for r in rows]
    cur_b = sum(i["current_bytes"] for i in items)
    est_b = sum(i["estimated_bytes"] for i in items)
    est_low = sum(i.get("estimated_bytes_low", i["estimated_bytes"]) for i in items)
    est_high = sum(i.get("estimated_bytes_high", i["estimated_bytes"]) for i in items)
    sav_b = max(0, cur_b - est_b)
    sav_pct = round((sav_b / cur_b) * 100.0, 1) if cur_b > 0 else 0.0
    return {
        "items": items,
        "total_current_bytes": cur_b,
        "total_estimated_bytes": est_b,
        "total_estimated_bytes_low": est_low,
        "total_estimated_bytes_high": est_high,
        "total_savings_bytes": sav_b,
        "total_savings_pct": sav_pct,
        "estimate_method": items[0].get("method", "range") if len(items) == 1 else "range",
    }


@router.get("/media/bloated-edits")
def get_bloated_edits(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    response.headers.update(NO_STORE)
    return scan_bloated_edits(request.app.state.settings.db_path, user.id)


@router.post("/media/bloated-edits/compress")
def compress_bloated_edits(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    response.headers.update(NO_STORE)
    require_destructive_confirm(request)
    scan = scan_bloated_edits(request.app.state.settings.db_path, user.id)
    # M4: bound the work done by one request; the banner can be pressed again for the rest.
    todo = scan["items"][:MAX_BLOATED_ITEMS]
    results = []
    for item in todo:
        res = compress_media_item(
            request.app.state.settings,
            request.app.state.master_key,
            user.id,
            item["id"],
            codec="h264",
            save_mode="overwrite",
            verify_parity=True,
            **_caches(request),
        )
        results.append(res)
        # Replaced or "already small enough": this file is done. A later edit changes
        # video_asset_id, which makes the copy eligible again.
        if res.get("ok"):
            _mark_compress_settled(request.app.state.settings.db_path, user.id, item["id"])
    replaced = sum(1 for r in results if r.get("ok") and not r.get("skipped"))
    skipped = sum(1 for r in results if r.get("skipped"))
    failed = sum(1 for r in results if not r.get("ok"))
    saved = sum(int(r.get("savings_bytes") or 0) for r in results if r.get("ok") and not r.get("skipped"))
    return {
        "ok": True,
        "replaced": replaced,
        "skipped": skipped,
        "failed": failed,
        "total_savings_bytes": saved,
        "remaining": max(0, len(scan["items"]) - len(todo)),
        "results": results,
    }


@router.post("/media/{media_id}/compress")
def compress_single_media(
    media_id: str,
    payload: SingleCompressRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    response.headers.update(NO_STORE)
    _require_confirm_for_overwrite(request, payload.save_mode)
    res = compress_media_item(
        request.app.state.settings,
        request.app.state.master_key,
        user.id,
        media_id,
        codec=payload.codec,
        save_mode=payload.save_mode,
        **_caches(request),
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or "압축 실패")
    return res


@router.post("/media/compress/batch")
def compress_batch_media(
    payload: CompressRunRequest,
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_user),
) -> dict:
    response.headers.update(NO_STORE)
    _require_confirm_for_overwrite(request, payload.save_mode)
    ids = [str(x).strip() for x in payload.media_ids if str(x).strip()]
    results = [
        compress_media_item(
            request.app.state.settings,
            request.app.state.master_key,
            user.id,
            mid,
            codec=payload.codec,
            save_mode=payload.save_mode,
            **_caches(request),
        )
        for mid in ids
    ]
    compressed = sum(1 for r in results if r.get("ok") and not r.get("skipped"))
    skipped = sum(1 for r in results if r.get("skipped"))
    failed = sum(1 for r in results if not r.get("ok"))
    saved = sum(int(r.get("savings_bytes") or 0) for r in results if r.get("ok") and not r.get("skipped"))
    return {
        "ok": True,
        "compressed": compressed,
        "skipped": skipped,
        "failed": failed,
        "total_savings_bytes": saved,
        "results": results,
    }


