"""v1.6.1 D1 & D2 HTTP endpoints for same-resolution compression and bloated edit cleanup."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .auth import AuthenticatedUser, require_user
from .compress import compress_media_item, estimate_compression_row, scan_bloated_edits
from .db import db_conn

router = APIRouter(prefix="/api", tags=["compress"])
NO_STORE = {"Cache-Control": "no-store"}


class CompressEstimateRequest(BaseModel):
    media_ids: list[str] = Field(default_factory=list, max_length=200)
    codec: str = "h264"


class CompressRunRequest(BaseModel):
    media_ids: list[str] = Field(default_factory=list, max_length=200)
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
            f"SELECT id, title, plain_size, width, height, duration_sec, mime_type "
            f"FROM media_items WHERE owner_id = ? AND deleted_at IS NULL AND id IN ({ph})",
            [user.id, *ids],
        ).fetchall()
    items = [estimate_compression_row(dict(r), codec=payload.codec) for r in rows]
    cur_b = sum(i["current_bytes"] for i in items)
    est_b = sum(i["estimated_bytes"] for i in items)
    sav_b = max(0, cur_b - est_b)
    sav_pct = round((sav_b / cur_b) * 100.0, 1) if cur_b > 0 else 0.0
    return {
        "items": items,
        "total_current_bytes": cur_b,
        "total_estimated_bytes": est_b,
        "total_savings_bytes": sav_b,
        "total_savings_pct": sav_pct,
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
    scan = scan_bloated_edits(request.app.state.settings.db_path, user.id)
    results = []
    for item in scan["items"]:
        res = compress_media_item(
            request.app.state.settings,
            request.app.state.master_key,
            user.id,
            item["id"],
            codec="h264",
            save_mode="overwrite",
            verify_parity=True,
        )
        results.append(res)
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
    res = compress_media_item(
        request.app.state.settings,
        request.app.state.master_key,
        user.id,
        media_id,
        codec=payload.codec,
        save_mode=payload.save_mode,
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
    ids = [str(x).strip() for x in payload.media_ids if str(x).strip()]
    results = [
        compress_media_item(
            request.app.state.settings,
            request.app.state.master_key,
            user.id,
            mid,
            codec=payload.codec,
            save_mode=payload.save_mode,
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


