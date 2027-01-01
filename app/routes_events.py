"""One authenticated SSE stream per browser tab, carrying per-user deltas."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .auth import AuthenticatedUser, require_user, utc_now_iso
from .db import db_conn

router = APIRouter()
HEARTBEAT_SEC = 25.0
MAX_STREAMS_PER_USER = 4
MAX_STREAMS_TOTAL = 64
PAGE_SIZE = 200

_hubs: dict[str, "EventHub"] = {}
_hubs_lock = threading.Lock()

def _key(db_path: Path) -> str:
    return str(Path(db_path).resolve())


def notify_commit(db_path: Path) -> None:
    """Wake subscribers after a committed application write."""
    if not _hubs:
        return
    with _hubs_lock:
        hub = _hubs.get(_key(db_path))
    if hub is not None:
        hub.notify_threadsafe()


class EventHub:
    """Event-driven wakeups. Idle hubs perform no database or filesystem polling."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        # dict keeps connection order so the oldest stream can be replaced first.
        self.subscribers: dict[Subscriber, None] = {}
        self.fd: int | None = None
        self.loop: asyncio.AbstractEventLoop | None = None

    def subscribe(self, user_id: int | None = None) -> "Subscriber":
        loop = asyncio.get_running_loop()
        mine = [s for s in self.subscribers if user_id is not None and s.user_id == user_id]
        excess = max(0, len(mine) - MAX_STREAMS_PER_USER + 1)
        if len(self.subscribers) - excess >= MAX_STREAMS_TOTAL:
            raise HTTPException(
                status_code=429,
                detail="실시간 연결이 너무 많습니다. 잠시 후 다시 시도해 주세요.",
                headers={"Retry-After": "10"},
            )
        for old in mine[:excess]:
            old.evicted = True
            old.closing = True
            self.unsubscribe(old)
            if old.loop is not loop and not old.loop.is_closed():
                old.loop.call_soon_threadsafe(old.event.set)
            else:
                old.event.set()
        sub = Subscriber(loop)
        sub.user_id = user_id
        if not self.subscribers:
            self.loop = loop
            with _hubs_lock:
                _hubs[_key(self.db_path)] = self
        self.subscribers[sub] = None
        return sub

    def unsubscribe(self, sub: "Subscriber") -> None:
        self.subscribers.pop(sub, None)
        if not self.subscribers:
            with _hubs_lock:
                if _hubs.get(_key(self.db_path)) is self:
                    _hubs.pop(_key(self.db_path), None)

    def wake(self, close: bool = False) -> None:
        for sub in list(self.subscribers):
            if close:
                sub.closing = True
            sub.event.set()

    def notify_threadsafe(self) -> None:
        loop = self.loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self.wake)
            except RuntimeError:
                pass

    def close_all(self) -> None:
        loop = self.loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(lambda: self.wake(close=True))
            except RuntimeError:
                pass


class Subscriber:
    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.event = asyncio.Event()
        self.closing = False
        self.user_id: int | None = None
        self.evicted = False
        self.expires_at: str | None = None


def hub_for(app) -> EventHub:
    hub = getattr(app.state, "event_hub", None)
    if hub is None:
        hub = EventHub(app.state.settings.db_path)
        app.state.event_hub = hub
    return hub


def get_media_delta(con, owner: int, mid: str) -> dict | None:
    from .routes_media_helpers import load_collections_map as _load_collections_map, load_tags_map as _load_tags_map, serialize_media as _serialize_media

    row = con.execute(
        "SELECT m.*, wp.position_sec, wp.updated_at AS progress_updated_at "
        "FROM media_items m LEFT JOIN watch_progress wp ON wp.media_id = m.id AND wp.user_id = ? "
        "WHERE m.id = ? AND m.owner_id = ?",
        (owner, mid, owner),
    ).fetchone()
    if row is None:
        return None
    return _serialize_media(
        row,
        _load_tags_map(con, [mid]).get(mid, []),
        _load_collections_map(con, [mid]).get(mid, []),
    )


def download_counts(con, owner: int) -> dict:
    r = con.execute(
        "SELECT "
        "SUM(status IN ('queued','paused','sleeping','downloading','ingesting')) AS active, "
        "SUM(status = 'paused') AS paused, "
        "SUM(status = 'done') AS completed, "
        "SUM(status IN ('failed','canceled')) AS failed, "
        "SUM(status IN ('done','failed','canceled')) AS total_history "
        "FROM download_jobs WHERE owner_id = ?",
        (owner,),
    ).fetchone()
    return {k: int(r[k] or 0) for k in ("active", "paused", "completed", "failed", "total_history")}


def batch_delta(con, owner: int, bid: str) -> dict | None:
    if not bid:
        return None
    from .download_batches import summarize_owner_batches

    exists = con.execute(
        "SELECT 1 FROM download_batches WHERE id = ? AND owner_id = ?", (bid, owner)
    ).fetchone()
    if not exists:
        return None
    # Only the affected batch is returned to the client.
    return summarize_owner_batches(con, owner, batch_id=bid)[0]


def collection_delta(con, owner: int, cid: str) -> dict | None:
    r = con.execute(
        "SELECT * FROM collections WHERE id = ? AND owner_id = ?", (cid, owner)
    ).fetchone()
    if r is None:
        return None
    rows = con.execute(
        "SELECT m.id, m.duration_sec, m.thumb_asset_id FROM collection_items ci "
        "JOIN media_items m ON m.id = ci.media_id "
        "WHERE ci.collection_id = ? AND m.owner_id = ? AND m.deleted_at IS NULL "
        "ORDER BY ci.position ASC, ci.added_at DESC",
        (cid, owner),
    ).fetchall()
    mids = [str(x["id"]) for x in rows]
    cover_ids = [str(x["id"]) for x in rows if x["thumb_asset_id"]][:4]
    thumbs = {str(x["id"]): x["thumb_asset_id"] for x in rows}
    cover_urls = [f"/api/media/{mid}/thumb?v={thumbs[mid]}" for mid in cover_ids]
    out = dict(r)
    out.update({
        "id": cid,
        "name": str(r["name"]),
        "description": str(r["description"]),
        "created_at": str(r["created_at"]),
        "item_count": len(mids),
        "total_duration_sec": round(sum(float(x["duration_sec"] or 0) for x in rows), 2),
        "media_ids": mids,
        "cover_media_ids": cover_ids,
        "cover_thumb_urls": cover_urls,
        "cover_media_id": cover_ids[0] if cover_ids else None,
        "cover_thumb_url": cover_urls[0] if cover_urls else None,
    })
    return out


def people_delta(con, owner: int, pid: str) -> dict | None:
    r = con.execute(
        "SELECT p.*, "
        "COUNT(DISTINCT CASE WHEN m.deleted_at IS NULL AND m.id IS NOT NULL THEN f.media_id END) AS media_count, "
        "COUNT(CASE WHEN m.id IS NOT NULL AND m.deleted_at IS NULL THEN f.id END) AS face_count "
        "FROM people p "
        "LEFT JOIN media_faces f ON f.person_id = p.id AND f.owner_id = p.owner_id "
        "LEFT JOIN media_items m ON m.id = f.media_id AND m.owner_id = p.owner_id "
        "WHERE p.id = ? AND p.owner_id = ? GROUP BY p.id",
        (pid, owner),
    ).fetchone()
    if r is None:
        return None
    return {
        "id": str(r["id"]),
        "name": str(r["name"] or "").strip(),
        "cover_face_id": str(r["cover_face_id"]) if r["cover_face_id"] else None,
        "is_hidden": bool(r["is_hidden"]),
        "is_favorite": bool(r["is_favorite"]),
        "birthday": str(r["birthday"]) if r["birthday"] else None,
        "media_count": int(r["media_count"]),
        "face_count": int(r["face_count"]),
        "thumbnail_url": f"/api/people/{r['id']}/thumbnail",
    }


def job_delta(con, owner: int, kind: str, jid: str) -> dict | None:
    if kind == "edit":
        from .editor_ffmpeg import serialize_edit_job

        row = con.execute(
            "SELECT j.*, ms.title AS source_title, mr.title AS result_title FROM edit_jobs j "
            "LEFT JOIN media_items ms ON ms.id = j.source_media_id "
            "LEFT JOIN media_items mr ON mr.id = j.result_media_id "
            "WHERE j.id = ? AND j.owner_id = ?",
            (jid, owner),
        ).fetchone()
        return serialize_edit_job(row) if row else None
    row = con.execute(
        "SELECT job_id, title, mode, status, progress, output_media_id, error, created_at, updated_at, "
        "(project_snapshot_json IS NOT NULL AND project_snapshot_json != '') AS has_snapshot "
        "FROM studio_jobs WHERE job_id = ? AND user_id = ?",
        (jid, owner),
    ).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["has_snapshot"] = bool(out["has_snapshot"])
    return out


def latest_cursor(con) -> int:
    row = con.execute("SELECT seq FROM sqlite_sequence WHERE name = 'user_events'").fetchone()
    return int(row[0]) if row else 0


def session_expiry(con, user: AuthenticatedUser) -> str | None:
    row = con.execute(
        "SELECT s.expires_at FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.token_hash = ? AND s.user_id = ? AND s.expires_at > ? AND u.is_active = 1",
        (user.token_hash, user.id, utc_now_iso()),
    ).fetchone()
    return str(row["expires_at"]) if row is not None else None


def session_valid(con, user: AuthenticatedUser) -> bool:
    return session_expiry(con, user) is not None


def read_events(app, user: AuthenticatedUser, cursor: int | None,
                session_state: Subscriber | None = None) -> dict[str, Any]:
    """Read a user's changes after cursor without exposing other users' rows."""
    owner = user.id
    with db_conn(app.state.settings.db_path) as con:
        con.execute("BEGIN")
        expires_at = session_expiry(con, user)
        if expires_at is None:
            return {"unauthorized": True}
        if session_state is not None:
            session_state.expires_at = expires_at
        latest = latest_cursor(con)
        if cursor is None:
            return {"cursor": latest, "events": [], "reset": False, "has_more": False}
        pruned_row = con.execute("SELECT value FROM user_event_meta WHERE key = 'pruned'").fetchone()
        pruned = int(pruned_row[0]) if pruned_row else 0
        if cursor < 0 or cursor > latest or cursor < pruned:
            return {"cursor": latest, "events": [], "reset": True, "has_more": False}
        rows = con.execute(
            "SELECT id, type, entity_id, extra FROM user_events "
            "WHERE owner_id = ? AND id > ? AND id <= ? ORDER BY id LIMIT ?",
            (owner, cursor, latest, PAGE_SIZE + 1),
        ).fetchall()
        has_more = len(rows) > PAGE_SIZE
        rows = rows[:PAGE_SIZE]

        if any(r["type"] == "_session_revoked" for r in rows):
            if not session_valid(con, user):
                return {"unauthorized": True}

        # Coalesce repeated changes to the same entity within one delivery.
        # The latest row describes the current state, but preserve distinct
        # lifecycle transitions for media (trash/restore).
        kept: list[Any] = []
        last_for_key: dict[tuple, int] = {}
        for i, r in enumerate(rows):
            typ = r["type"]
            if typ in ("download_changed", "storage_changed", "people_changed",
                       "download_batch_changed", "background_job_changed", "media_updated"):
                key = (typ, r["entity_id"], r["extra"] if typ == "background_job_changed" else "")
                last_for_key[key] = i
        status_downloads = {
            r["entity_id"] for r in rows
            if r["type"] == "download_changed" and r["extra"] == "status"
        }
        for i, r in enumerate(rows):
            typ = r["type"]
            if typ in ("download_changed", "storage_changed", "people_changed",
                       "download_batch_changed", "background_job_changed", "media_updated"):
                key = (typ, r["entity_id"], r["extra"] if typ == "background_job_changed" else "")
                if last_for_key[key] != i:
                    continue
            kept.append(r)

        events = []
        cached_counts = None
        for r in kept:
            typ, eid, extra = r["type"], str(r["entity_id"]), str(r["extra"])
            if typ == "_session_revoked":
                continue
            data: dict[str, Any] = {
                "id": int(r["id"]),
                "user_id": owner,
                "type": typ,
                "entity_id": eid,
            }
            if typ == "studio_silence_done":
                try:
                    data["result"] = json.loads(extra) if extra else {}
                except Exception:
                    data["result"] = {}
            elif typ.startswith("media_"):
                data["item"] = None if typ == "media_removed" else get_media_delta(con, owner, eid)
            elif typ in ("download_changed", "download_removed"):
                from .downloader_engine import serialize_job as _serialize_job

                job = con.execute(
                    "SELECT * FROM download_jobs WHERE id = ? AND owner_id = ?", (eid, owner)
                ).fetchone()
                data["job"] = _serialize_job(job) if job else None
                bid = (job["batch_id"] if job else extra if typ == "download_removed" else None)
                if bid:
                    data["batch_id"] = str(bid)
                    data["batch"] = batch_delta(con, owner, str(bid))
                if typ == "download_removed" or eid in status_downloads:
                    if cached_counts is None:
                        cached_counts = download_counts(con, owner)
                    data["counts"] = cached_counts
                    worker = app.state.download_worker
                    data["all_paused"] = worker.is_all_paused(owner)
                    data["yt_cooldown_remaining_sec"] = round(worker.get_youtube_cooldown_remaining(), 1)
            elif typ == "download_batch_changed":
                data["batch"] = batch_delta(con, owner, eid)
            elif typ in ("background_job_changed", "background_job_completed", "background_job_removed"):
                data["kind"] = extra
                if extra == "face_scan":
                    data["media_id"] = eid
                else:
                    data["job"] = job_delta(con, owner, extra, eid)
            elif typ == "people_changed":
                data["person"] = people_delta(con, owner, eid)
            elif typ == "collection_changed":
                data["collection"] = collection_delta(con, owner, eid)
                if extra:
                    data["media"] = get_media_delta(con, owner, extra)
            elif typ == "storage_changed":
                from .quotas import get_effective_quota_bytes, get_user_used_bytes

                data["used_bytes"] = get_user_used_bytes(con, owner)
                data["effective_quota_bytes"] = get_effective_quota_bytes(con, owner)
            events.append(data)

        next_cursor = int(rows[-1]["id"]) if has_more else latest
        return {"cursor": next_cursor, "events": events, "reset": False, "has_more": has_more}


def encode(name: str, data: dict, cursor: int | None = None) -> str:
    prefix = f"id: {cursor}\n" if cursor is not None else ""
    return prefix + f"event: {name}\ndata: " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n\n"


@router.get("/api/v1/events/since")
async def events_since(
    request: Request,
    since: int = Query(ge=0),
    user: AuthenticatedUser = Depends(require_user),
) -> JSONResponse:
    result = await asyncio.to_thread(read_events, request.app, user, since)
    if result.get("unauthorized"):
        raise HTTPException(status_code=401, detail="세션이 유효하지 않습니다.")
    return JSONResponse(result, headers={"Cache-Control": "private, no-store"})


@router.get("/api/v1/events")
async def stream_events(
    request: Request,
    since: int | None = Query(default=None, ge=0),
    user: AuthenticatedUser = Depends(require_user),
) -> StreamingResponse:
    last_id = request.headers.get("last-event-id")
    cursor = since
    if last_id is not None:
        try:
            cursor = int(last_id)
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid event cursor")
        if cursor < 0:
            raise HTTPException(status_code=422, detail="Invalid event cursor")

    hub = hub_for(request.app)
    # Admit before sending headers so a full server can return HTTP 429.
    sub = hub.subscribe(user.id)

    # Only bytes written to this client reset the heartbeat deadline.
    last_write = [time.monotonic()]

    async def generate():
        current = cursor
        try:
            if sub.evicted:
                yield encode("connection_replaced", {})
                return
            if current is None:
                initial = await asyncio.to_thread(read_events, request.app, user, None)
                if initial.get("unauthorized"):
                    yield encode("session_expired", {})
                    return
                current = initial["cursor"]
            yield encode("ready", {"cursor": current, "user_id": user.id}, current)
            while not sub.closing:
                sub.event.clear()
                if getattr(request.app.state, "vault_locked", False):
                    yield encode("session_expired", {})
                    return
                result = await asyncio.to_thread(read_events, request.app, user, current, sub)
                if sub.evicted:
                    break
                if result.get("unauthorized"):
                    yield encode("session_expired", {})
                    return
                if result["reset"]:
                    current = result["cursor"]
                    yield encode("reset", {"cursor": current, "user_id": user.id}, current)
                for event in result["events"]:
                    yield encode("delta", event, event["id"])
                current = result["cursor"]
                # Other users' writes also wake this loop; they must not delay heartbeats.
                if time.monotonic() - last_write[0] >= HEARTBEAT_SEC:
                    yield "event: heartbeat\ndata: {}\n\n"
                    expired = sub.expires_at is not None and sub.expires_at <= utc_now_iso()
                    if expired or getattr(request.app.state, "vault_locked", False):
                        yield encode("session_expired", {})
                        return
                if result["has_more"]:
                    continue
                while True:
                    try:
                        remaining = HEARTBEAT_SEC - (time.monotonic() - last_write[0])
                        if remaining <= 0:
                            raise asyncio.TimeoutError
                        await asyncio.wait_for(sub.event.wait(), timeout=remaining)
                        break
                    except asyncio.TimeoutError:
                        # Heartbeats are transport-only and do not query the database.
                        yield "event: heartbeat\ndata: {}\n\n"
                        expired = sub.expires_at is not None and sub.expires_at <= utc_now_iso()
                        if expired or getattr(request.app.state, "vault_locked", False):
                            break
            if sub.evicted:
                yield encode("connection_replaced", {})
        finally:
            hub.unsubscribe(sub)

    class AdmittedStreamingResponse(StreamingResponse):
        async def __call__(self, scope, receive, send):
            async def tracked_send(message):
                await send(message)
                if message["type"] == "http.response.body" and message.get("body"):
                    last_write[0] = time.monotonic()

            try:
                await super().__call__(scope, receive, tracked_send)
            finally:
                # Also release the slot if the client disconnected before iteration began.
                hub.unsubscribe(sub)

    return AdmittedStreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "private, no-store, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


from .db import register_commit_listener as _register_commit_listener
_register_commit_listener(notify_commit)
