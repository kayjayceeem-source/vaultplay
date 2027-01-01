"""KeepPlay v1.1.0 — auto-saved Editing Studio projects and persisted export jobs.

Design intent:
- Every user has at most one *active* project. The legacy `/studio/draft` API is a
  thin view over that active project, so older clients keep working unchanged.
- Starting a new edit or re-opening an export snapshot never overwrites another
  project: the caller saves the active project first, then a new row becomes active.
- Export jobs live in SQLite so the 작업 tab keeps history (and each export's exact
  timeline snapshot) across server restarts.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Optional

from ..auth import utc_now_iso
from ..db import db_conn
from ..thumb_urls import media_thumb_url

MAX_PROJECT_JSON_BYTES = 200 * 1024
MAX_PROJECTS_PER_USER = 30
MAX_STUDIO_JOB_HISTORY_PER_USER = 100
DEFAULT_PROJECT_TITLE = "새 편집 프로젝트"


class InvalidProjectState(ValueError):
    """Raised when project state is not valid JSON (e.g. NaN/Infinity) (HTTP 422)."""


class ProjectPayloadTooLarge(ValueError):
    """Raised when a project state exceeds MAX_PROJECT_JSON_BYTES (HTTP 413)."""


def default_project_state() -> dict[str, Any]:
    return {
        "title": DEFAULT_PROJECT_TITLE,
        "aspectRatio": "16:9",
        "fillMode": "blur",
        "bgmDucking": False,
        "originalVolume": 1.0,
        "bgmVolume": 0.8,
        "clips": [],
        "audioClips": [],
    }


def _encode_state(state: dict[str, Any]) -> str:
    try:
        # allow_nan=False rejects NaN/Infinity hidden inside the free-form state dict.
        raw = json.dumps(state, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except ValueError as exc:
        raise InvalidProjectState("편집 프로젝트 데이터 형식이 올바르지 않습니다.") from exc
    if len(raw.encode("utf-8")) > MAX_PROJECT_JSON_BYTES:
        raise ProjectPayloadTooLarge("편집 프로젝트 데이터 크기가 한도를 초과했습니다.")
    return raw


def _decode_state(raw: Optional[str]) -> Optional[dict[str, Any]]:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _clip_count(state: Optional[dict[str, Any]]) -> int:
    if not state:
        return 0
    clips = state.get("clips")
    audio = state.get("audioClips", state.get("audio_clips"))
    return (len(clips) if isinstance(clips, list) else 0) + (len(audio) if isinstance(audio, list) else 0)


def _title_of(state: Optional[dict[str, Any]]) -> str:
    title = str((state or {}).get("title") or "").strip()
    return title[:120] or DEFAULT_PROJECT_TITLE


def _is_blank(state: Optional[dict[str, Any]]) -> bool:
    return _clip_count(state) == 0


def _insert_project(con: sqlite3.Connection, user_id: int, state: dict[str, Any], active: bool) -> str:
    project_id = uuid.uuid4().hex
    now = utc_now_iso()
    con.execute(
        "INSERT INTO studio_projects (id, user_id, title, state_json, clip_count, is_active, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (project_id, user_id, _title_of(state), _encode_state(state), _clip_count(state), 1 if active else 0, now, now),
    )
    return project_id


def _active_row(con: sqlite3.Connection, user_id: int) -> Optional[sqlite3.Row]:
    return con.execute(
        "SELECT * FROM studio_projects WHERE user_id = ? AND is_active = 1 ORDER BY updated_at DESC LIMIT 1",
        (user_id,),
    ).fetchone()


def _migrate_legacy_draft(con: sqlite3.Connection, user_id: int) -> None:
    """Turn a pre-projects `studio_drafts` row into the user's first project (once)."""
    has_any = con.execute("SELECT 1 FROM studio_projects WHERE user_id = ? LIMIT 1", (user_id,)).fetchone()
    if has_any:
        return
    legacy = con.execute(
        "SELECT draft_json FROM studio_drafts WHERE owner_id = ?", (user_id,)
    ).fetchone()
    if legacy is None:
        return
    state = _decode_state(str(legacy["draft_json"]))
    if state is not None:
        _insert_project(con, user_id, state, active=True)


def _ensure_active(con: sqlite3.Connection, user_id: int) -> Optional[sqlite3.Row]:
    """Return the active project, promoting the newest one if none is flagged active."""
    _migrate_legacy_draft(con, user_id)
    row = _active_row(con, user_id)
    if row is not None:
        return row
    newest = con.execute(
        "SELECT * FROM studio_projects WHERE user_id = ? ORDER BY updated_at DESC LIMIT 1",
        (user_id,),
    ).fetchone()
    if newest is None:
        return None
    con.execute("UPDATE studio_projects SET is_active = 1 WHERE id = ?", (newest["id"],))
    return _active_row(con, user_id)


def _prune_projects(con: sqlite3.Connection, user_id: int) -> None:
    """Keep at most MAX_PROJECTS_PER_USER projects; drop blank leftovers first, then oldest."""
    rows = con.execute(
        "SELECT id FROM studio_projects WHERE user_id = ? AND is_active = 0 "
        "ORDER BY (clip_count = 0) DESC, updated_at ASC",
        (user_id,),
    ).fetchall()
    total = con.execute("SELECT COUNT(*) FROM studio_projects WHERE user_id = ?", (user_id,)).fetchone()[0]
    excess = int(total) - MAX_PROJECTS_PER_USER
    for row in rows[: max(0, excess)]:
        con.execute("DELETE FROM studio_projects WHERE id = ? AND user_id = ?", (row["id"], user_id))


def _activate(con: sqlite3.Connection, user_id: int, project_id: str) -> None:
    con.execute("UPDATE studio_projects SET is_active = 0 WHERE user_id = ? AND id != ?", (user_id, project_id))
    con.execute("UPDATE studio_projects SET is_active = 1 WHERE user_id = ? AND id = ?", (user_id, project_id))


def _mirror_legacy(con: sqlite3.Connection, user_id: int, raw: str, updated_at: str) -> None:
    # Mirror into the legacy table so a downgrade still finds the latest draft.
    con.execute(
        "INSERT INTO studio_drafts (owner_id, draft_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(owner_id) DO UPDATE SET draft_json = excluded.draft_json, updated_at = excluded.updated_at",
        (user_id, raw, updated_at),
    )


def _summary(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "clip_count": int(row["clip_count"]),
        "updated_at": str(row["updated_at"]),
        "created_at": str(row["created_at"]),
        "is_active": bool(row["is_active"]),
    }


def _detail(row: sqlite3.Row) -> dict[str, Any]:
    out = _summary(row)
    out["state"] = _decode_state(str(row["state_json"])) or default_project_state()
    return out


# ===== Legacy draft API (views the active project) =====

def get_active_draft(db_path: Path, user_id: int) -> Optional[dict[str, Any]]:
    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row = _ensure_active(con, user_id)
        if row is None:
            return None
        return {
            "draft": _decode_state(str(row["state_json"])),
            "updated_at": str(row["updated_at"]),
            "project_id": str(row["id"]),
        }


class ProjectGone(LookupError):
    """A save named a project_id that no longer exists for this user (e.g. deleted)."""


def save_active_draft(
    db_path: Path, user_id: int, state: dict[str, Any], project_id: Optional[str] = None
) -> dict[str, Any]:
    """Auto-save into the active project, or into ``project_id`` when the client names one.

    v1.2.1.3 L1: a late auto-save that names a deleted project raises ProjectGone
    instead of re-creating it or overwriting whichever project is active now.
    """
    raw = _encode_state(state)  # size check before opening a write transaction
    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        if project_id is not None:
            return _save_named_project(con, user_id, state, raw, project_id)
        row = _ensure_active(con, user_id)
        now = utc_now_iso()
        if row is None:
            project_id = _insert_project(con, user_id, state, active=True)
        else:
            project_id = str(row["id"])
            con.execute(
                "UPDATE studio_projects SET title = ?, state_json = ?, clip_count = ?, updated_at = ? "
                "WHERE id = ? AND user_id = ?",
                (_title_of(state), raw, _clip_count(state), now, project_id, user_id),
            )
        _mirror_legacy(con, user_id, raw, now)
    return {"ok": True, "updated_at": now, "project_id": project_id}


def _save_named_project(
    con: sqlite3.Connection, user_id: int, state: dict[str, Any], raw: str, project_id: str
) -> dict[str, Any]:
    row = con.execute(
        "SELECT id, is_active FROM studio_projects WHERE id = ? AND user_id = ?",
        (project_id, user_id),
    ).fetchone()
    if row is None:
        raise ProjectGone(project_id)
    now = utc_now_iso()
    con.execute(
        "UPDATE studio_projects SET title = ?, state_json = ?, clip_count = ?, updated_at = ? "
        "WHERE id = ? AND user_id = ?",
        (_title_of(state), raw, _clip_count(state), now, project_id, user_id),
    )
    # Only the active project is mirrored to the legacy draft table.
    if bool(row["is_active"]):
        _mirror_legacy(con, user_id, raw, now)
    return {"ok": True, "updated_at": now, "project_id": project_id}


def clear_active_draft(db_path: Path, user_id: int) -> None:
    """Legacy DELETE /draft: empty the active project (the row itself is kept)."""
    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row = _ensure_active(con, user_id)
        if row is not None:
            blank = default_project_state()
            con.execute(
                "UPDATE studio_projects SET title = ?, state_json = ?, clip_count = 0, updated_at = ? WHERE id = ?",
                (blank["title"], _encode_state(blank), utc_now_iso(), row["id"]),
            )
        con.execute("DELETE FROM studio_drafts WHERE owner_id = ?", (user_id,))


# ===== Project list / switch / create / delete =====

def _estimate_duration(state: Optional[dict[str, Any]]) -> float:
    if not state or not isinstance(state.get("clips"), list):
        return 0.0
    total = 0.0
    for c in state["clips"]:
        if not isinstance(c, dict):
            continue
        if c.get("is_photo"):
            total += max(0.5, float(c.get("photo_duration") or 3.0))
        else:
            in_s = float(c.get("in_sec") or 0.0)
            out_s = float(c.get("out_sec") or c.get("duration_sec") or 0.0)
            spd = max(0.2, float(c.get("speed") or 1.0))
            total += max(0.0, (out_s - in_s) / spd)
    return round(total, 1)


def list_projects(db_path: Path, user_id: int) -> list[dict[str, Any]]:
    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        _ensure_active(con, user_id)
        rows = con.execute(
            "SELECT * FROM studio_projects WHERE user_id = ? ORDER BY updated_at DESC, created_at DESC",
            (user_id,),
        ).fetchall()
        job_rows = con.execute(
            "SELECT job_id, project_id, mode, status, progress, error, output_media_id, updated_at "
            "FROM studio_jobs WHERE user_id = ? AND project_id IS NOT NULL "
            "ORDER BY updated_at DESC, created_at DESC LIMIT 60",
            (user_id,),
        ).fetchall()
    latest_by_pid: dict[str, dict[str, Any]] = {}
    for jr in job_rows:
        pid = str(jr["project_id"] or "")
        if pid and pid not in latest_by_pid:
            latest_by_pid[pid] = {
                "job_id": str(jr["job_id"]),
                "mode": str(jr["mode"]),
                "status": str(jr["status"]),
                "progress": int(jr["progress"] or 0),
                "error": str(jr["error"] or ""),
                "output_media_id": jr["output_media_id"],
                "updated_at": str(jr["updated_at"]),
            }
    out: list[dict[str, Any]] = []
    with db_conn(db_path) as lookup:
        thumb_by_media = {
            str(m["id"]): m["thumb_asset_id"]
            for m in lookup.execute(
                "SELECT id, thumb_asset_id FROM media_items WHERE owner_id = ?", (user_id,)
            )
        } if rows else {}
    for r in rows:
        item = _summary(r)
        st_data = _decode_state(str(r["state_json"] or ""))
        item["duration_sec"] = _estimate_duration(st_data)
        first_thumb = ""
        if st_data and isinstance(st_data.get("clips"), list) and st_data["clips"]:
            c0 = st_data["clips"][0]
            if isinstance(c0, dict) and c0.get("media_id"):
                first_media_id = str(c0["media_id"])
                first_thumb = media_thumb_url(user_id, first_media_id, thumb_by_media.get(first_media_id))
        item["thumb_url"] = first_thumb
        item["latest_job"] = latest_by_pid.get(str(r["id"]))
        out.append(item)
    return out


def rename_project(db_path: Path, user_id: int, project_id: str, title: str) -> Optional[dict[str, Any]]:
    clean = str(title or "").strip()[:120] or DEFAULT_PROJECT_TITLE
    now = utc_now_iso()
    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT * FROM studio_projects WHERE id = ? AND user_id = ?", (project_id, user_id)
        ).fetchone()
        if row is None:
            return None
        state = _decode_state(str(row["state_json"])) or default_project_state()
        state["title"] = clean
        encoded = _encode_state(state)
        con.execute(
            "UPDATE studio_projects SET title = ?, state_json = ?, updated_at = ? WHERE id = ? AND user_id = ?",
            (clean, encoded, now, project_id, user_id),
        )
        if int(row["is_active"]):
            _mirror_legacy(con, user_id, encoded, now)
        updated = con.execute("SELECT * FROM studio_projects WHERE id = ?", (project_id,)).fetchone()
    return _summary(updated)


def create_blank_project(db_path: Path, user_id: int) -> dict[str, Any]:
    """'+ 새 편집': keep the previous project saved and make a fresh blank one active.

    If the active project is already blank, reuse it instead of piling up empty rows.
    """
    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        current = _ensure_active(con, user_id)
        if current is not None and _is_blank(_decode_state(str(current["state_json"]))):
            return _detail(current)
        project_id = _insert_project(con, user_id, default_project_state(), active=True)
        _activate(con, user_id, project_id)
        _prune_projects(con, user_id)
        blank = default_project_state()
        _mirror_legacy(con, user_id, _encode_state(blank), utc_now_iso())
        row = con.execute("SELECT * FROM studio_projects WHERE id = ?", (project_id,)).fetchone()
    return _detail(row)


def open_project(db_path: Path, user_id: int, project_id: str) -> Optional[dict[str, Any]]:
    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT * FROM studio_projects WHERE id = ? AND user_id = ?", (project_id, user_id)
        ).fetchone()
        if row is None:
            return None
        _activate(con, user_id, project_id)
        _mirror_legacy(con, user_id, str(row["state_json"]), str(row["updated_at"]))
        row = con.execute("SELECT * FROM studio_projects WHERE id = ?", (project_id,)).fetchone()
    return _detail(row)


def delete_project(db_path: Path, user_id: int, project_id: str) -> Optional[dict[str, Any]]:
    """Delete an owned project. Returns the (possibly new) active project summary or {}."""
    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT is_active FROM studio_projects WHERE id = ? AND user_id = ?", (project_id, user_id)
        ).fetchone()
        if row is None:
            return None
        con.execute("DELETE FROM studio_projects WHERE id = ? AND user_id = ?", (project_id, user_id))
        remaining = con.execute(
            "SELECT COUNT(*) FROM studio_projects WHERE user_id = ?", (user_id,)
        ).fetchone()[0]
        if int(remaining) == 0:
            # v1.2.1.3: the legacy studio_drafts mirror still holds this project's state.
            # Drop it BEFORE _ensure_active(), otherwise _migrate_legacy_draft() would
            # resurrect the deleted project as a brand-new row.
            con.execute("DELETE FROM studio_drafts WHERE owner_id = ?", (user_id,))
            active = None
        else:
            active = _ensure_active(con, user_id)
            if active is not None:
                _mirror_legacy(con, user_id, str(active["state_json"]), str(active["updated_at"]))
    return _summary(active) if active is not None else {}


def create_project_from_state(db_path: Path, user_id: int, state: dict[str, Any]) -> dict[str, Any]:
    """Save `state` as a brand-new active project; every existing project is kept as-is.

    Exception: if the active project is blank it holds no work, so it is reused.
    """
    raw = _encode_state(state)
    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        current = _ensure_active(con, user_id)
        now = utc_now_iso()
        if current is not None and _is_blank(_decode_state(str(current["state_json"]))):
            project_id = str(current["id"])
            con.execute(
                "UPDATE studio_projects SET title = ?, state_json = ?, clip_count = ?, updated_at = ? WHERE id = ?",
                (_title_of(state), raw, _clip_count(state), now, project_id),
            )
        else:
            project_id = _insert_project(con, user_id, state, active=True)
            _activate(con, user_id, project_id)
            _prune_projects(con, user_id)
        _mirror_legacy(con, user_id, raw, now)
        row = con.execute("SELECT * FROM studio_projects WHERE id = ?", (project_id,)).fetchone()
    return _detail(row)


# ===== Persisted export jobs =====

def record_job_created(
    db_path: Path,
    user_id: int,
    job_id: str,
    title: str,
    mode: str,
    snapshot: dict[str, Any],
    project_id: Optional[str] = None,
) -> None:
    now = utc_now_iso()
    raw = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    with db_conn(db_path) as con:
        con.execute(
            "INSERT INTO studio_jobs (job_id, user_id, title, mode, status, progress, output_media_id, error, "
            "project_snapshot_json, project_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'queued', 0, NULL, '', ?, ?, ?, ?)",
            (job_id, user_id, title, mode, raw, project_id, now, now),
        )
        stale = con.execute(
            "SELECT job_id FROM studio_jobs WHERE user_id = ? AND status NOT IN ('queued', 'running') "
            "ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?",
            (user_id, MAX_STUDIO_JOB_HISTORY_PER_USER),
        ).fetchall()
        for s in stale:
            con.execute("DELETE FROM studio_jobs WHERE job_id = ?", (s["job_id"],))


def record_job_update(
    db_path: Path,
    job_id: str,
    *,
    status: Optional[str] = None,
    progress: Optional[int] = None,
    error: Optional[str] = None,
    output_media_id: Optional[str] = None,
) -> None:
    sets: list[str] = ["updated_at = ?"]
    args: list[Any] = [utc_now_iso()]
    columns = (("status", status), ("progress", progress), ("error", error), ("output_media_id", output_media_id))
    for column, value in columns:
        if value is not None:
            sets.append(f"{column} = ?")
            args.append(value)
    args.append(job_id)
    with db_conn(db_path) as con:
        con.execute(f"UPDATE studio_jobs SET {', '.join(sets)} WHERE job_id = ?", args)


def mark_interrupted_jobs(db_path: Path) -> None:
    """On startup, jobs left queued/running by a previous process can never finish."""
    with db_conn(db_path) as con:
        con.execute(
            "UPDATE studio_jobs SET status = 'failed', error = ?, updated_at = ? "
            "WHERE status IN ('queued', 'running')",
            ("서버가 다시 시작되어 내보내기가 중단되었습니다. 다시 편집에서 다시 내보내 주세요.", utc_now_iso()),
        )


def list_jobs(db_path: Path, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
    with db_conn(db_path) as con:
        rows = con.execute(
            "SELECT job_id, title, mode, status, progress, output_media_id, error, created_at, updated_at, "
            "(project_snapshot_json IS NOT NULL AND project_snapshot_json != '') AS has_snapshot "
            "FROM studio_jobs WHERE user_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (user_id, max(1, min(200, limit))),
        ).fetchall()
    return [
        {
            "job_id": str(r["job_id"]),
            "title": str(r["title"]),
            "mode": str(r["mode"]),
            "status": str(r["status"]),
            "progress": int(r["progress"]),
            "output_media_id": r["output_media_id"],
            "error": str(r["error"] or ""),
            "has_snapshot": bool(r["has_snapshot"]),
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }
        for r in rows
    ]


def get_job_row(db_path: Path, user_id: int, job_id: str) -> Optional[dict[str, Any]]:
    with db_conn(db_path) as con:
        r = con.execute(
            "SELECT * FROM studio_jobs WHERE job_id = ? AND user_id = ?", (job_id, user_id)
        ).fetchone()
    return dict(r) if r is not None else None


def _snapshot_to_project(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Accept either the client project shape (audioClips) or a render-request shape (audio_clips)."""
    project = default_project_state()
    project["title"] = str(snapshot.get("title") or DEFAULT_PROJECT_TITLE)[:120]
    if "audioClips" in snapshot or "aspectRatio" in snapshot:
        for key in ("aspectRatio", "fillMode", "bgmDucking", "originalVolume", "bgmVolume"):
            if key in snapshot:
                project[key] = snapshot[key]
        project["clips"] = [c for c in (snapshot.get("clips") or []) if isinstance(c, dict)]
        project["audioClips"] = [a for a in (snapshot.get("audioClips") or []) if isinstance(a, dict)]
        return project
    project["aspectRatio"] = snapshot.get("aspect_ratio", "16:9")
    project["fillMode"] = snapshot.get("fill_mode", "blur")
    project["bgmDucking"] = bool(snapshot.get("bgm_ducking", False))
    project["originalVolume"] = snapshot.get("original_volume", 1.0)
    project["bgmVolume"] = snapshot.get("bgm_volume", 0.8)
    clips = []
    for c in snapshot.get("clips") or []:
        if not isinstance(c, dict):
            continue
        clip = dict(c)
        clip.setdefault("uid", "vc_" + uuid.uuid4().hex[:10])
        if not isinstance(clip.get("subtitle"), dict):
            clip["subtitle"] = {"text": "", "position": "bottom", "size": "medium"}
        clips.append(clip)
    audio = []
    for a in snapshot.get("audio_clips") or []:
        if not isinstance(a, dict):
            continue
        clip = dict(a)
        clip.setdefault("uid", "ac_" + uuid.uuid4().hex[:10])
        audio.append(clip)
    project["clips"] = clips
    project["audioClips"] = audio
    return project


def load_job_snapshot(db_path: Path, user_id: int, job_id: str) -> Optional[dict[str, Any]]:
    """Return the export snapshot with clips whose media was deleted/trashed removed."""
    row = get_job_row(db_path, user_id, job_id)
    if row is None:
        return None
    snapshot = _decode_state(row.get("project_snapshot_json"))
    if snapshot is None:
        return {"job_id": job_id, "snapshot": None, "skipped_count": 0, "title": row["title"]}
    export_project = _snapshot_to_project(snapshot)
    latest, source = resolve_latest_state(db_path, user_id, row.get("project_id"), export_project)
    project = _snapshot_to_project(latest)
    ids = {
        str(c.get("media_id"))
        for c in [*project["clips"], *project["audioClips"]]
        if c.get("media_id")
    }
    alive: set[str] = set()
    if ids:
        with db_conn(db_path) as con:
            placeholders = ",".join("?" for _ in ids)
            found = con.execute(
                f"SELECT id FROM media_items WHERE owner_id = ? AND deleted_at IS NULL AND id IN ({placeholders})",
                [user_id, *sorted(ids)],
            ).fetchall()
            alive = {str(f["id"]) for f in found}
    skipped = 0

    def keep(items: list[Any]) -> list[Any]:
        nonlocal skipped
        kept = []
        for item in items:
            if str(item.get("media_id")) in alive:
                kept.append(item)
            else:
                skipped += 1
        return kept

    project["clips"] = keep(project["clips"])
    project["audioClips"] = keep(project["audioClips"])
    return {
        "job_id": job_id,
        "snapshot": project,
        "skipped_count": skipped,
        "title": row["title"],
        "source": source,
    }


# ===== Saved baseline + 2-tier latest rule =====

def _canonical(state: Optional[dict[str, Any]]) -> str:
    clean = dict(state or {})
    clean.pop("_projectId", None)
    return json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def active_project_id(db_path: Path, user_id: int) -> Optional[str]:
    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row = _ensure_active(con, user_id)
    return str(row["id"]) if row is not None else None


def mark_project_saved(
    db_path: Path, user_id: int, project_id: Optional[str], snapshot: dict[str, Any]
) -> Optional[str]:
    """Record ``snapshot`` as the project's saved baseline (after 보관함에 저장)."""
    raw = _encode_state(snapshot)
    with db_conn(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row = None
        if project_id:
            row = con.execute(
                "SELECT id FROM studio_projects WHERE id = ? AND user_id = ?", (project_id, user_id)
            ).fetchone()
        if row is None:
            row = _ensure_active(con, user_id)
        if row is None:
            return None
        con.execute(
            "UPDATE studio_projects SET saved_snapshot_json = ?, saved_at = ? WHERE id = ? AND user_id = ?",
            (raw, utc_now_iso(), row["id"], user_id),
        )
        return str(row["id"])


def resolve_latest_state(
    db_path: Path, user_id: int, project_id: Optional[str], export_snapshot: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """2-tier latest rule for 다시 편집.

    - Project edited after its last 보관함에 저장 (auto-save differs from baseline): latest auto-save.
    - Not edited since save (auto-save equals baseline): the saved baseline.
    - Never saved: latest auto-save if the project still exists, else the export snapshot.
    Returns (state, source) where source is one of autosave|baseline|export.
    """
    if not project_id:
        return export_snapshot, "export"
    with db_conn(db_path) as con:
        row = con.execute(
            "SELECT state_json, saved_snapshot_json FROM studio_projects WHERE id = ? AND user_id = ?",
            (project_id, user_id),
        ).fetchone()
    if row is None:
        return export_snapshot, "export"
    current = _decode_state(str(row["state_json"]))
    baseline = _decode_state(row["saved_snapshot_json"])
    if current is None:
        return (baseline, "baseline") if baseline is not None else (export_snapshot, "export")
    if baseline is None:
        return current, "autosave"
    if _canonical(current) == _canonical(baseline):
        return baseline, "baseline"
    return current, "autosave"
