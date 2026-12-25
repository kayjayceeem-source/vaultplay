"""SQLite database schema, migrations, and leak-free connection helper."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    user_agent TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    attempted_at REAL NOT NULL,
    succeeded INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_login_attempts_key_time
    ON login_attempts(key, attempted_at);

CREATE TABLE IF NOT EXISTS media_items (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    duration_sec REAL NOT NULL DEFAULT 0,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    fps REAL NOT NULL DEFAULT 0,
    codec TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT 'video/mp4',
    plain_size INTEGER NOT NULL DEFAULT 0,
    video_asset_id TEXT NOT NULL,
    thumb_asset_id TEXT NOT NULL,
    preview_asset_id TEXT NOT NULL,
    source_name TEXT NOT NULL DEFAULT '',
    source_sha256 TEXT,
    parent_media_id TEXT REFERENCES media_items(id) ON DELETE SET NULL,
    edited_at TEXT,
    deleted_at TEXT,
    favorite INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_media_owner_ingested
    ON media_items(owner_id, ingested_at DESC);
CREATE INDEX IF NOT EXISTS idx_media_owner_source_sha
    ON media_items(owner_id, source_sha256);

CREATE TABLE IF NOT EXISTS collections (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collection_items (
    collection_id TEXT NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL,
    PRIMARY KEY (collection_id, media_id)
);

CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    UNIQUE(owner_id, name)
);

CREATE TABLE IF NOT EXISTS media_tags (
    media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (media_id, tag_id)
);

CREATE TABLE IF NOT EXISTS watch_progress (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    position_sec REAL NOT NULL DEFAULT 0,
    duration_sec REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, media_id)
);

CREATE TABLE IF NOT EXISTS watch_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    watched_at TEXT NOT NULL,
    position_sec REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_watch_history_user_time
    ON watch_history(user_id, watched_at DESC);

CREATE TABLE IF NOT EXISTS ingest_jobs (
    id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending', 'processing', 'done', 'failed', 'skipped')),
    media_id TEXT REFERENCES media_items(id) ON DELETE SET NULL,
    error TEXT NOT NULL DEFAULT '',
    file_size INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ingest_jobs_updated
    ON ingest_jobs(updated_at DESC);

CREATE TABLE IF NOT EXISTS edit_jobs (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    source_media_id TEXT REFERENCES media_items(id) ON DELETE SET NULL,
    result_media_id TEXT REFERENCES media_items(id) ON DELETE SET NULL,
    save_mode TEXT NOT NULL CHECK(save_mode IN ('copy', 'replace')),
    params_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL CHECK(status IN ('queued', 'running', 'done', 'failed', 'canceled')),
    progress INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_edit_jobs_owner_updated
    ON edit_jobs(owner_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS video_comments (
    id TEXT PRIMARY KEY,
    media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    at_sec REAL,
    body_ct BLOB NOT NULL,
    body_nonce BLOB NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_video_comments_media
    ON video_comments(media_id, created_at ASC);

CREATE TABLE IF NOT EXISTS video_frames (
    id TEXT PRIMARY KEY,
    media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('frame', 'contact_sheet')),
    at_sec REAL,
    frame_count INTEGER NOT NULL DEFAULT 1,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    asset_id TEXT NOT NULL,
    timestamps_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_video_frames_media
    ON video_frames(media_id, created_at DESC);
"""


def _restrict_db_permissions(db_path: Path) -> None:
    """Keep the DB directory 0700 and the DB plus WAL/SHM sidecars 0600."""
    os.chmod(db_path.parent, 0o700)
    for suffix in ("", "-wal", "-shm"):
        target = Path(str(db_path) + suffix)
        if target.exists():
            os.chmod(target, 0o600)


def open_connection(db_path: Path) -> sqlite3.Connection:
    """Open a configured SQLite connection (caller must close in finally)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(db_path.parent, 0o700)
    con = sqlite3.connect(str(db_path), timeout=15.0, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=15000")
    # WAL sidecar files are created by the pragma above; lock them down too.
    _restrict_db_permissions(db_path)
    return con


@contextmanager
def db_conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Context manager guaranteeing commit/rollback and connection close."""
    con = open_connection(db_path)
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _migrate_schema(con: sqlite3.Connection) -> None:
    """Apply non-destructive idempotent migrations for pre-v0.2.0 databases."""
    cols = {
        str(r["name"])
        for r in con.execute("PRAGMA table_info(media_items)").fetchall()
    }
    if "parent_media_id" not in cols:
        con.execute(
            "ALTER TABLE media_items ADD COLUMN parent_media_id TEXT "
            "REFERENCES media_items(id) ON DELETE SET NULL"
        )
    if "edited_at" not in cols:
        con.execute("ALTER TABLE media_items ADD COLUMN edited_at TEXT")
    if "deleted_at" not in cols:
        con.execute("ALTER TABLE media_items ADD COLUMN deleted_at TEXT")
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_media_owner_source_sha "
        "ON media_items(owner_id, source_sha256)"
    )

    # Upgrade legacy ingest_jobs CHECK constraint if it lacks 'skipped'.
    ij_sql_row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'ingest_jobs'"
    ).fetchone()
    ij_sql = str(ij_sql_row["sql"]) if ij_sql_row and ij_sql_row["sql"] else ""
    if ij_sql and "'skipped'" not in ij_sql:
        con.execute(
            """
            CREATE TABLE ingest_jobs_new (
                id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending', 'processing', 'done', 'failed', 'skipped')),
                media_id TEXT REFERENCES media_items(id) ON DELETE SET NULL,
                error TEXT NOT NULL DEFAULT '',
                file_size INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            "INSERT INTO ingest_jobs_new "
            "(id, filename, status, media_id, error, file_size, updated_at, created_at) "
            "SELECT id, filename, status, media_id, error, file_size, updated_at, created_at "
            "FROM ingest_jobs"
        )
        con.execute("DROP TABLE ingest_jobs")
        con.execute("ALTER TABLE ingest_jobs_new RENAME TO ingest_jobs")
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_ingest_jobs_updated "
            "ON ingest_jobs(updated_at DESC)"
        )


def init_db(db_path: Path) -> None:
    """Create schema tables, indexes, and non-destructive migrations idempotently."""
    with db_conn(db_path) as con:
        con.executescript(SCHEMA_SQL)
        _migrate_schema(con)
