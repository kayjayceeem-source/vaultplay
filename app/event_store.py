"""Transactional per-user change log for the unified SSE stream.

SQLite triggers capture changes from every worker and API route in the same
transaction as the change itself. The log stores only identifiers; payloads are
serialized when delivered, using the same serializers as the pull APIs.
"""
from __future__ import annotations

import sqlite3

RETENTION = 20000

SCHEMA = """
CREATE TABLE IF NOT EXISTS user_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL,
    type TEXT NOT NULL,
    entity_id TEXT NOT NULL DEFAULT '',
    extra TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_user_events_owner ON user_events(owner_id, id);
"""


def ensure_event_schema(con: sqlite3.Connection) -> None:
    for statement in SCHEMA.split(";"):
        if statement.strip():
            con.execute(statement)
    triggers: list[str] = []

    def add(name: str, when: str, body: str, condition: str = "") -> None:
        cond = f"WHEN {condition}" if condition else ""
        triggers.append(
            f"CREATE TRIGGER IF NOT EXISTS kp_ev_{name} {when} {cond} BEGIN {body} END"
        )

    def emit(owner: str, typ: str, entity: str = "''", extra: str = "''", where: str = "") -> str:
        t = typ if typ.startswith("CASE ") else "'" + typ + "'"
        condition = f" WHERE {where}" if where else ""
        # INSERT ... SELECT needs a WHERE clause before nothing; SQLite accepts it.
        return (
            "INSERT INTO user_events(owner_id, type, entity_id, extra) "
            f"SELECT {owner}, {t}, COALESCE({entity}, ''), COALESCE({extra}, ''){condition};"
        )

    def changed(cols: list[str]) -> str:
        return " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in cols)

    ready = "COALESCE({0}.video_asset_id, '') <> '' AND COALESCE({0}.thumb_asset_id, '') <> ''"

    add("media_insert", "AFTER INSERT ON media_items",
        emit("NEW.owner_id", "media_added", "NEW.id", where=ready.format("NEW") + " AND NEW.deleted_at IS NULL")
        + emit("NEW.owner_id", "storage_changed"))
    media_cols = [
        "title", "channel", "description", "duration_sec", "width", "height", "fps", "codec",
        "mime_type", "plain_size", "video_asset_id", "thumb_asset_id", "preview_asset_id",
        "edited_at", "favorite", "proxy_relpath", "taken_at", "camera_model",
    ]
    add("media_update", "AFTER UPDATE ON media_items",
        emit("NEW.owner_id",
             "CASE WHEN NOT (" + ready.format("OLD") + ") THEN 'media_added' ELSE 'media_updated' END",
             "NEW.id", where=ready.format("NEW")),
        f"OLD.deleted_at IS NEW.deleted_at AND ({changed(media_cols)})")
    add("media_trash", "AFTER UPDATE OF deleted_at ON media_items",
        emit("NEW.owner_id", "media_trashed", "NEW.id"),
        "OLD.deleted_at IS NULL AND NEW.deleted_at IS NOT NULL")
    add("media_restore", "AFTER UPDATE OF deleted_at ON media_items",
        emit("NEW.owner_id", "media_restored", "NEW.id"),
        "OLD.deleted_at IS NOT NULL AND NEW.deleted_at IS NULL")
    add("media_delete", "AFTER DELETE ON media_items",
        emit("OLD.owner_id", "media_removed", "OLD.id")
        + emit("OLD.owner_id", "storage_changed"))
    add("media_size", "AFTER UPDATE OF plain_size ON media_items",
        emit("NEW.owner_id", "storage_changed"),
        "OLD.plain_size IS NOT NEW.plain_size")
    add("face_scan", "AFTER UPDATE OF face_scanned_at ON media_items",
        emit("NEW.owner_id", "background_job_completed", "NEW.id", "'face_scan'"),
        "NEW.face_scanned_at IS NOT NULL AND OLD.face_scanned_at IS NOT NEW.face_scanned_at")

    for op in ("INSERT", "UPDATE", "DELETE"):
        row = "OLD" if op == "DELETE" else "NEW"
        add(f"quota_{op.lower()}", f"AFTER {op} ON user_quotas",
            emit(f"{row}.user_id", "storage_changed"))

    add("download_insert", "AFTER INSERT ON download_jobs",
        emit("NEW.owner_id", "download_changed", "NEW.id", "'status'"))
    add("download_delete", "AFTER DELETE ON download_jobs",
        emit("OLD.owner_id", "download_removed", "OLD.id", "OLD.batch_id"))
    add("download_update", "AFTER UPDATE ON download_jobs",
        emit("NEW.owner_id", "download_changed", "NEW.id",
             "CASE WHEN OLD.status IS NOT NEW.status THEN 'status' ELSE 'progress' END"),
        changed(["status", "progress_pct", "speed_text", "eta_text", "title", "format_label",
                 "media_ids_json", "error_message", "wake_at", "pause_reason", "queue_priority",
                 "batch_id", "collection_id", "preset"]))

    for op in ("INSERT", "UPDATE", "DELETE"):
        row = "OLD" if op == "DELETE" else "NEW"
        add(f"batch_{op.lower()}", f"AFTER {op} ON download_batches",
            emit(f"{row}.owner_id", "download_batch_changed", f"{row}.id"))

    for table, owner, key, kind in (
        ("edit_jobs", "owner_id", "id", "edit"),
        ("studio_jobs", "user_id", "job_id", "studio"),
    ):
        add(f"{table}_insert", f"AFTER INSERT ON {table}",
            emit(f"NEW.{owner}", "background_job_changed", f"NEW.{key}", f"'{kind}'"))
        add(f"{table}_update", f"AFTER UPDATE ON {table}",
            emit(f"NEW.{owner}",
                 "CASE WHEN OLD.status IS NOT NEW.status AND NEW.status IN ('done','failed','canceled') "
                 "THEN 'background_job_completed' ELSE 'background_job_changed' END",
                 f"NEW.{key}", f"'{kind}'"),
            changed(["status", "progress", "error"]))
        add(f"{table}_delete", f"AFTER DELETE ON {table}",
            emit(f"OLD.{owner}", "background_job_removed", f"OLD.{key}", f"'{kind}'"))

    for op in ("INSERT", "DELETE"):
        row = "OLD" if op == "DELETE" else "NEW"
        add(f"people_{op.lower()}", f"AFTER {op} ON people",
            emit(f"{row}.owner_id", "people_changed", f"{row}.id"))
    add("people_update", "AFTER UPDATE ON people",
        emit("NEW.owner_id", "people_changed", "NEW.id"),
        changed(["name", "cover_face_id", "is_hidden", "is_favorite", "birthday"]))

    add("faces_insert", "AFTER INSERT ON media_faces",
        emit("NEW.owner_id", "people_changed", "NEW.person_id", where="NEW.person_id IS NOT NULL"))
    add("faces_delete", "AFTER DELETE ON media_faces",
        emit("OLD.owner_id", "people_changed", "OLD.person_id", where="OLD.person_id IS NOT NULL"))
    add("faces_update", "AFTER UPDATE OF person_id ON media_faces",
        emit("OLD.owner_id", "people_changed", "OLD.person_id", where="OLD.person_id IS NOT NULL")
        + emit("NEW.owner_id", "people_changed", "NEW.person_id", where="NEW.person_id IS NOT NULL"),
        "OLD.person_id IS NOT NEW.person_id")

    for op in ("INSERT", "UPDATE", "DELETE"):
        row = "OLD" if op == "DELETE" else "NEW"
        add(f"collections_{op.lower()}", f"AFTER {op} ON collections",
            emit(f"{row}.owner_id", "collection_changed", f"{row}.id"))
    for op in ("INSERT", "DELETE"):
        row = "OLD" if op == "DELETE" else "NEW"
        owner = f"(SELECT owner_id FROM collections WHERE id = {row}.collection_id)"
        add(f"collection_items_{op.lower()}", f"AFTER {op} ON collection_items",
            emit(owner, "collection_changed", f"{row}.collection_id", f"{row}.media_id",
                 where=f"{owner} IS NOT NULL"))

    for name, when, ref, cond in (
        ("media_collection_delete", "BEFORE DELETE ON media_items", "OLD", ""),
        ("media_collection_trash", "AFTER UPDATE OF deleted_at ON media_items", "NEW",
         "OLD.deleted_at IS NOT NEW.deleted_at"),
    ):
        add(name, when,
            "INSERT INTO user_events(owner_id, type, entity_id) "
            f"SELECT {ref}.owner_id, 'collection_changed', collection_id FROM collection_items "
            f"WHERE media_id = {ref}.id;",
            cond)

    for op in ("INSERT", "DELETE"):
        row = "OLD" if op == "DELETE" else "NEW"
        owner = f"(SELECT owner_id FROM media_items WHERE id = {row}.media_id)"
        add(f"media_tags_{op.lower()}", f"AFTER {op} ON media_tags",
            emit(owner, "media_updated", f"{row}.media_id", where=f"{owner} IS NOT NULL"))

    # Internal revocation marker. It is consumed by the server and never sent as data.
    add("session_delete", "AFTER DELETE ON sessions",
        emit("OLD.user_id", "_session_revoked"))
    add("user_disable", "AFTER UPDATE OF is_active ON users",
        emit("NEW.id", "_session_revoked"), "NEW.is_active = 0")

    for sql in triggers:
        con.execute(sql)

    con.execute(
        "CREATE TABLE IF NOT EXISTS user_event_meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
    )
    con.execute(
        "CREATE TRIGGER IF NOT EXISTS kp_ev_prune AFTER INSERT ON user_events "
        f"WHEN NEW.id % 1000 = 0 BEGIN "
        f"DELETE FROM user_events WHERE id <= NEW.id - {RETENTION}; "
        f"INSERT INTO user_event_meta(key, value) VALUES ('pruned', NEW.id - {RETENTION}) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value; END"
    )
