"""SQLite database schema, migrations, and leak-free connection helper."""

from __future__ import annotations

import os
import re
import random
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, TypeVar

T = TypeVar("T")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1,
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

CREATE INDEX IF NOT EXISTS idx_collection_items_media_id
    ON collection_items(media_id);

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
CREATE TABLE IF NOT EXISTS user_quotas (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    quota_bytes INTEGER,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS studio_drafts (
    owner_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    draft_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- v1.1.0: auto-saved Editing Studio projects (one active project per user).
CREATE TABLE IF NOT EXISTS studio_projects (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    state_json TEXT NOT NULL,
    clip_count INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 0,
    saved_snapshot_json TEXT,
    saved_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_studio_projects_user_updated
    ON studio_projects(user_id, updated_at DESC);

-- v1.1.0: Editing Studio export history + the exact timeline snapshot behind each export.
CREATE TABLE IF NOT EXISTS studio_jobs (
    job_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'save',
    status TEXT NOT NULL DEFAULT 'queued',
    progress INTEGER NOT NULL DEFAULT 0,
    output_media_id TEXT,
    error TEXT NOT NULL DEFAULT '',
    project_snapshot_json TEXT,
    project_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_studio_jobs_user_created
    ON studio_jobs(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS download_batches (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'expanding'
        CHECK(status IN ('expanding', 'ready', 'done', 'failed', 'canceled')),
    error_message TEXT NOT NULL DEFAULT '',
    total_expected INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS instagram_media_sources (
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    post_code TEXT NOT NULL,
    media_id TEXT NOT NULL DEFAULT '',
    media_item_id TEXT REFERENCES media_items(id) ON DELETE CASCADE,
    PRIMARY KEY (owner_id, post_code, media_id)
);
CREATE INDEX IF NOT EXISTS idx_instagram_media_sources_media
    ON instagram_media_sources(media_item_id);

CREATE TABLE IF NOT EXISTS instagram_profile_syncs (
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    username TEXT NOT NULL,
    section TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, username, section)
);

CREATE TABLE IF NOT EXISTS download_jobs (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    preset TEXT NOT NULL DEFAULT 'best',
    options_json TEXT NOT NULL DEFAULT '{}',
    collection_id TEXT REFERENCES collections(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK(status IN ('queued', 'paused', 'sleeping', 'downloading', 'ingesting', 'done', 'failed', 'canceled')),
    progress_pct REAL NOT NULL DEFAULT 0,
    speed_text TEXT NOT NULL DEFAULT '',
    eta_text TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    format_label TEXT NOT NULL DEFAULT '',
    media_ids_json TEXT NOT NULL DEFAULT '[]',
    error_message TEXT NOT NULL DEFAULT '',
    dedup_key TEXT,
    pause_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_download_jobs_owner_created
    ON download_jobs(owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_download_jobs_owner_status
    ON download_jobs(owner_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS download_presets (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    preset TEXT NOT NULL DEFAULT 'best',
    audio_only INTEGER NOT NULL DEFAULT 0,
    collection_id TEXT REFERENCES collections(id) ON DELETE SET NULL,
    options_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(owner_id, name)
);
CREATE INDEX IF NOT EXISTS idx_download_presets_owner
    ON download_presets(owner_id, created_at DESC);
-- idx_download_jobs_owner_dedup is created in _ensure_download_dedup_key(),
-- after the dedup_key column is added to pre-v1.1.0 databases.

CREATE TABLE IF NOT EXISTS media_embeddings (
    media_id TEXT PRIMARY KEY REFERENCES media_items(id) ON DELETE CASCADE,
    owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_media_embeddings_owner
    ON media_embeddings(owner_user_id);

-- v1.2.1.2: cached local thumbnail fingerprints for "similar videos" (no ml-svc needed).
CREATE TABLE IF NOT EXISTS media_visual_features (
    media_id TEXT PRIMARY KEY REFERENCES media_items(id) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    thumb_asset_id TEXT NOT NULL,
    vector BLOB NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_media_visual_features_owner
    ON media_visual_features(owner_id);

CREATE TABLE IF NOT EXISTS media_ocr (
    media_id TEXT PRIMARY KEY REFERENCES media_items(id) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    text TEXT NOT NULL DEFAULT '',
    bigrams TEXT NOT NULL DEFAULT '',
    lang TEXT NOT NULL DEFAULT 'ko',
    status TEXT NOT NULL DEFAULT 'done',
    box_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS media_ocr_fts USING fts5(
    media_id UNINDEXED,
    owner_id UNINDEXED,
    text,
    bigrams,
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS people (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL DEFAULT '',
    cover_face_id TEXT,
    is_hidden INTEGER NOT NULL DEFAULT 0,
    is_favorite INTEGER NOT NULL DEFAULT 0,
    birthday TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_faces (
    id TEXT PRIMARY KEY,
    media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    person_id TEXT REFERENCES people(id) ON DELETE SET NULL,
    bbox_x REAL NOT NULL,
    bbox_y REAL NOT NULL,
    bbox_w REAL NOT NULL,
    bbox_h REAL NOT NULL,
    score REAL NOT NULL DEFAULT 0.0,
    embedding BLOB,
    thumb_asset_id TEXT,
    is_manual INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_keyframes (
    id TEXT PRIMARY KEY,
    media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    at_sec REAL NOT NULL,
    vector BLOB NOT NULL,
    ocr_text TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_settings (
    owner_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    face_min_score REAL NOT NULL DEFAULT 0.7,
    face_max_distance REAL NOT NULL DEFAULT 0.5,
    face_min_faces INTEGER NOT NULL DEFAULT 3,
    ocr_mode TEXT NOT NULL DEFAULT 'smart',
    ocr_min_detection_score REAL NOT NULL DEFAULT 0.5,
    ocr_min_recognition_score REAL NOT NULL DEFAULT 0.8,
    ocr_max_resolution INTEGER NOT NULL DEFAULT 736,
    duplicate_max_distance REAL NOT NULL DEFAULT 0.01,
    idle_unload_seconds INTEGER NOT NULL DEFAULT 300,
    updated_at TEXT NOT NULL
);

"""


def _restrict_db_permissions(db_path: Path) -> None:
    """Keep the DB directory 0700 and the DB plus WAL/SHM sidecars 0600."""
    os.chmod(db_path.parent, 0o700)
    for suffix in ("", "-wal", "-shm"):
        target = Path(str(db_path) + suffix)
        if target.exists():
            os.chmod(target, 0o600)


_INIT_DB_LOCK = threading.Lock()
# Keys are (resolved path, st_dev, st_ino) so a DB file replaced at the same
# path (restore/copy) is re-initialized: WAL mode + chmod 0600 (L2).
_INITIALIZED_DBS: set[tuple[str, int, int]] = set()


def _db_file_key(db_path: Path) -> tuple[str, int, int] | None:
    """Identity of the DB file on disk using os.stat() only.

    NEVER call open() on the SQLite file outside sqlite3 in-process: closing any
    file descriptor on the same inode releases all POSIX fcntl locks held by
    SQLite in this process, allowing external readers to delete -wal/-shm and
    silently drop committed writes. WAL mode is verified via PRAGMA on the
    sqlite3 connection itself.
    """
    try:
        st = os.stat(db_path)
        if (st.st_mode & 0o777) != 0o600:
            return None
    except OSError:
        return None
    return (str(db_path.resolve()), st.st_dev, st.st_ino)


def open_connection(db_path: Path) -> sqlite3.Connection:
    """Open a configured SQLite connection (caller must close in finally).

    One-time WAL mode + directory/sidecar chmod run once per DB file identity
    instead of acquiring a WAL lock + 4 chmod syscalls on every thumbnail/API read.
    """
    key = str(db_path)
    file_key = _db_file_key(db_path)
    with _INIT_DB_LOCK:
        needs_init = file_key is None or file_key not in _INITIALIZED_DBS
    if needs_init:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(db_path.parent, 0o700)
        except OSError:
            pass
    con = sqlite3.connect(key, timeout=30.0, check_same_thread=False)
    con.row_factory = sqlite3.Row
    if needs_init:
        con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=ON")
    # v1.7.1: FK cascades must fire the People cache triggers (media/person deletes).
    con.execute("PRAGMA recursive_triggers=ON")
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA temp_store=MEMORY")
    con.execute("PRAGMA cache_size=-32000")
    con.execute("PRAGMA mmap_size=268435456")
    if needs_init:
        _restrict_db_permissions(db_path)
        # Stat after init: SQLite may have just created the file.
        new_key = _db_file_key(db_path)
        if new_key is not None:
            resolved = new_key[0]
            with _INIT_DB_LOCK:
                # Forget older identities of the same path (replaced files).
                for old in [k for k in _INITIALIZED_DBS if k[0] == resolved]:
                    _INITIALIZED_DBS.discard(old)
                _INITIALIZED_DBS.add(new_key)
    return con


_THREAD_CONNS = threading.local()
_MAX_CACHED_CONNS_PER_THREAD = 4


def close_thread_connections() -> None:
    """Close any thread-local cached SQLite connections for the current thread."""
    cache: dict | None = getattr(_THREAD_CONNS, "cache", None)
    if not cache:
        return
    for entry in list(cache.values()):
        try:
            entry[0].close()
        except Exception:
            pass
    cache.clear()


def _borrow_thread_connection(db_path: Path) -> tuple[sqlite3.Connection, bool, tuple | None]:
    """Return (conn, is_cached, cache_key). Re-entrant calls get a fresh non-cached conn."""
    file_key = _db_file_key(db_path)
    if file_key is None:
        return open_connection(db_path), False, None
    cache: dict[tuple, list] | None = getattr(_THREAD_CONNS, "cache", None)
    if cache is None:
        cache = {}
        _THREAD_CONNS.cache = cache
    entry = cache.get(file_key)
    if entry is not None:
        con, in_use = entry
        if in_use:
            return open_connection(db_path), False, None
        entry[1] = True
        return con, True, file_key
    # Evict stale entries for the same resolved path (file replaced) or oldest if over cap
    resolved = file_key[0]
    for old_k in [k for k in cache if k[0] == resolved and not cache[k][1]]:
        try:
            cache.pop(old_k)[0].close()
        except Exception:
            pass
    while len(cache) >= _MAX_CACHED_CONNS_PER_THREAD:
        evict_k = next((k for k, v in cache.items() if not v[1]), None)
        if evict_k is None:
            break
        try:
            cache.pop(evict_k)[0].close()
        except Exception:
            pass
    con = open_connection(db_path)
    # Re-stat in case open_connection just created the DB file
    actual_key = _db_file_key(db_path) or file_key
    cache[actual_key] = [con, True]
    return con, True, actual_key


@contextmanager
def db_conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Context manager guaranteeing commit/rollback with thread-local connection reuse."""
    con, cached, cache_key = _borrow_thread_connection(db_path)
    before_changes = con.total_changes
    broken = False
    try:
        yield con
        changed = con.total_changes - before_changes
        con.commit()
        if changed > 0:
            _notify_events(db_path)
    except Exception as exc:
        try:
            con.rollback()
        except Exception:
            broken = True
        if isinstance(exc, (sqlite3.ProgrammingError, sqlite3.DatabaseError)):
            broken = True
        raise
    finally:
        if cached and cache_key is not None:
            cache = getattr(_THREAD_CONNS, "cache", None)
            if broken:
                if cache is not None:
                    cache.pop(cache_key, None)
                try:
                    con.close()
                except Exception:
                    pass
            elif cache is not None and cache_key in cache:
                cache[cache_key][1] = False
        else:
            con.close()


# Set only inside the ingest child, which forwards commits to its parent.
_forward_commit = None
_COMMIT_LISTENERS: list[Callable[[Path], None]] = []


def register_commit_listener(fn: Callable[[Path], None]) -> None:
    """Register a callback invoked after a DB transaction commits changes."""
    if fn not in _COMMIT_LISTENERS:
        _COMMIT_LISTENERS.append(fn)


def _notify_events(db_path: Path) -> None:
    for fn in list(_COMMIT_LISTENERS):
        try:
            fn(db_path)
        except Exception:
            pass
    if _forward_commit is not None:
        _forward_commit()


def is_locked_error(exc: BaseException) -> bool:
    """True for sqlite3.OperationalError caused by a locked/busy database."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def db_write_retry(fn: Callable[[], T], *, attempts: int = 5, base_delay: float = 0.05, max_delay: float = 0.4) -> T:
    """Run a whole write operation, retrying on 'database is locked/busy' with jittered backoff.

    fn must be idempotent-safe to re-run (it opens and closes its own connection).
    Delays grow 50ms -> 400ms with +/-25% jitter.
    """
    last: BaseException | None = None
    for attempt in range(max(1, attempts)):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not is_locked_error(exc) or attempt == attempts - 1:
                raise
            last = exc
            delay = min(max_delay, base_delay * (2 ** attempt))
            time.sleep(delay * random.uniform(0.75, 1.25))
    assert last is not None
    raise last


@contextmanager
def db_write_conn(db_path: Path, *, attempts: int = 5) -> Iterator[sqlite3.Connection]:
    """Write transaction that takes the RESERVED lock up front (BEGIN IMMEDIATE).

    Unlike a deferred transaction (SELECT then UPDATE), BEGIN IMMEDIATE waits up to
    busy_timeout for other writers instead of failing at once with
    SQLITE_BUSY_SNAPSHOT. Acquiring the lock is retried with jittered backoff.
    Commits on success, rolls back on error, always closes.
    """
    def _begin() -> sqlite3.Connection:
        con = open_connection(db_path)
        try:
            con.execute("BEGIN IMMEDIATE")
        except BaseException:
            con.close()
            raise
        return con

    con = db_write_retry(_begin, attempts=attempts)
    try:
        yield con
        changed = con.total_changes
        con.commit()
        if changed:
            _notify_events(db_path)
    except BaseException:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        con.close()


def _quote_ident(name: str) -> str:
    """Quote a SQLite identifier read from the schema itself."""
    return '"' + name.replace('"', '""') + '"'


def _relax_source_sha256_not_null(db_path: Path) -> None:
    """Rebuild media_items when a pre-v0.2.0 DB still has source_sha256 NOT NULL.

    v0.1.x created `source_sha256 TEXT NOT NULL DEFAULT ''`; v0.2.0 stores NULL
    for edited copies, which then fails with an IntegrityError. SQLite cannot
    drop NOT NULL in place, so copy every row into a rebuilt table atomically.
    Runs on its own connection because PRAGMA foreign_keys cannot change inside
    a transaction.
    """
    con = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        info = con.execute("PRAGMA table_info(media_items)").fetchall()
        sha = next((r for r in info if str(r["name"]) == "source_sha256"), None)
        if sha is None or int(sha["notnull"]) == 0:
            return
        columns = [str(r["name"]) for r in info]
        defs: list[str] = []
        for r in info:
            name = str(r["name"])
            decl = f"{_quote_ident(name)} {r['type'] or ''}".strip()
            if int(r["pk"]):
                decl += " PRIMARY KEY"
            elif int(r["notnull"]) and name != "source_sha256":
                decl += " NOT NULL"
            if r["dflt_value"] is not None and name != "source_sha256":
                decl += f" DEFAULT {r['dflt_value']}"
            defs.append(decl)
        # Keep every declared foreign key (owner, parent) exactly as before.
        for fk in con.execute("PRAGMA foreign_key_list(media_items)").fetchall():
            target = f"REFERENCES {_quote_ident(str(fk['table']))}({_quote_ident(str(fk['to']))})"
            if fk["on_delete"] and str(fk["on_delete"]) != "NO ACTION":
                target += f" ON DELETE {fk['on_delete']}"
            if fk["on_update"] and str(fk["on_update"]) != "NO ACTION":
                target += f" ON UPDATE {fk['on_update']}"
            col = str(fk["from"])
            for i, r in enumerate(info):
                if str(r["name"]) == col:
                    defs[i] += " " + target
        index_sql = [
            str(r["sql"])
            for r in con.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = 'media_items' AND sql IS NOT NULL"
            ).fetchall()
        ]
        col_list = ", ".join(_quote_ident(c) for c in columns)

        con.execute("PRAGMA foreign_keys=OFF")
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DROP TABLE IF EXISTS media_items__mig")
            con.execute("CREATE TABLE media_items__mig (" + ", ".join(defs) + ")")
            con.execute(
                f"INSERT INTO media_items__mig ({col_list}) "
                f"SELECT {col_list} FROM media_items"
            )
            before = con.execute("SELECT COUNT(*) FROM media_items").fetchone()[0]
            after = con.execute("SELECT COUNT(*) FROM media_items__mig").fetchone()[0]
            if before != after:
                raise RuntimeError("media_items migration row count mismatch")
            # SQLite revalidates other triggers during RENAME. Preserve and
            # restore dependent triggers. Triggers on media_items are recreated later.
            trigger_rows = [
                (str(r["name"]), str(r["sql"]))
                for r in con.execute(
                    "SELECT name, tbl_name, sql FROM sqlite_master "
                    "WHERE type = 'trigger' AND sql IS NOT NULL ORDER BY rowid"
                ).fetchall()
                if str(r["tbl_name"]) != "media_items"
                and re.search(r"\bmedia_items\b", str(r["sql"]), re.IGNORECASE)
            ]
            for name, _ in trigger_rows:
                con.execute(f"DROP TRIGGER {_quote_ident(name)}")
            con.execute("DROP TABLE media_items")
            con.execute("ALTER TABLE media_items__mig RENAME TO media_items")
            for sql in index_sql:
                con.execute(sql)
            for _, sql in trigger_rows:
                con.execute(sql)
            con.execute("COMMIT")
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        finally:
            con.execute("PRAGMA foreign_keys=ON")
        problems = con.execute("PRAGMA foreign_key_check").fetchall()
        if problems:
            raise RuntimeError("media_items migration left foreign key violations")
    finally:
        con.close()


def _ensure_source_sha256_unique_index(con: sqlite3.Connection) -> None:
    """Per-owner partial unique index on source hashes (security review M1).

    Older builds created a GLOBAL unique index on source_sha256, so a second
    user uploading identical bytes hit UNIQUE and learned that someone else
    owns the same file. Drop every legacy global unique index first (a name
    clash would otherwise make CREATE ... IF NOT EXISTS keep the old one),
    then create UNIQUE(owner_id, source_sha256) unless one owner already has
    duplicate rows.
    """
    for idx in con.execute("PRAGMA index_list(media_items)").fetchall():
        if not int(idx["unique"]):
            continue
        name = str(idx["name"])
        cols = [
            str(c["name"])
            for c in con.execute(f"PRAGMA index_info({_quote_ident(name)})").fetchall()
        ]
        if cols == ["source_sha256"]:
            con.execute(f"DROP INDEX IF EXISTS {_quote_ident(name)}")
    dup = con.execute(
        "SELECT 1 FROM media_items "
        "WHERE source_sha256 IS NOT NULL AND source_sha256 != '' "
        "GROUP BY owner_id, source_sha256 HAVING COUNT(*) > 1 LIMIT 1"
    ).fetchone()
    if dup is None:
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_media_owner_source_sha256_unique "
            "ON media_items(owner_id, source_sha256) "
            "WHERE source_sha256 IS NOT NULL AND source_sha256 != ''"
        )


def _migrate_schema(con: sqlite3.Connection) -> None:
    """Apply non-destructive idempotent migrations for pre-v0.2.0 databases."""
    # v1.2.1.2: captured frames link to the Library photo created from them.
    frame_cols = {str(r["name"]) for r in con.execute("PRAGMA table_info(video_frames)").fetchall()}
    if frame_cols and "library_media_id" not in frame_cols:
        con.execute("ALTER TABLE video_frames ADD COLUMN library_media_id TEXT")
    # v1.1.0: saved baseline per Studio project + project link per export job.
    proj_cols = {str(r["name"]) for r in con.execute("PRAGMA table_info(studio_projects)").fetchall()}
    if proj_cols and "saved_snapshot_json" not in proj_cols:
        con.execute("ALTER TABLE studio_projects ADD COLUMN saved_snapshot_json TEXT")
    if proj_cols and "saved_at" not in proj_cols:
        con.execute("ALTER TABLE studio_projects ADD COLUMN saved_at TEXT")
    job_cols = {str(r["name"]) for r in con.execute("PRAGMA table_info(studio_jobs)").fetchall()}
    if job_cols and "project_id" not in job_cols:
        con.execute("ALTER TABLE studio_jobs ADD COLUMN project_id TEXT")

    user_cols = {
        str(r["name"])
        for r in con.execute("PRAGMA table_info(users)").fetchall()
    }
    if "is_active" not in user_cols:
        con.execute("ALTER TABLE users ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")

    cols = {
        str(r["name"])
        for r in con.execute("PRAGMA table_info(media_items)").fetchall()
    }
    if "proxy_relpath" not in cols:
        con.execute("ALTER TABLE media_items ADD COLUMN proxy_relpath TEXT")
    if "proxy_size_bytes" not in cols:
        con.execute("ALTER TABLE media_items ADD COLUMN proxy_size_bytes INTEGER")
    recover_compressed = "compress_settled_asset_id" not in cols
    if "compress_settled_asset_id" not in cols:
        # v1.7.2: video asset id of an edit copy after the bloated-edit compression ran on it.
        # While it equals video_asset_id, the copy is not offered for compression again.
        con.execute("ALTER TABLE media_items ADD COLUMN compress_settled_asset_id TEXT")
    if "parent_media_id" not in cols:
        con.execute(
            "ALTER TABLE media_items ADD COLUMN parent_media_id TEXT "
            "REFERENCES media_items(id) ON DELETE SET NULL"
        )
    if "edited_at" not in cols:
        con.execute("ALTER TABLE media_items ADD COLUMN edited_at TEXT")
    if "deleted_at" not in cols:
        con.execute("ALTER TABLE media_items ADD COLUMN deleted_at TEXT")
    if "preview_summary" not in cols:
        # v0.2.3: 1 when the sm preview is the summary-style clip; 0 = legacy, upgraded lazily.
        con.execute("ALTER TABLE media_items ADD COLUMN preview_summary INTEGER NOT NULL DEFAULT 0")
    if "taken_at" not in cols:
        con.execute("ALTER TABLE media_items ADD COLUMN taken_at TEXT")
    if "exif_json" not in cols:
        con.execute("ALTER TABLE media_items ADD COLUMN exif_json TEXT NOT NULL DEFAULT '{}'")
    if "camera_model" not in cols:
        con.execute("ALTER TABLE media_items ADD COLUMN camera_model TEXT NOT NULL DEFAULT ''")
    _added_face_scanned = False
    if "face_scanned_at" not in cols:
        con.execute("ALTER TABLE media_items ADD COLUMN face_scanned_at TEXT")
        _added_face_scanned = True
    # F014: Backfill face_scanned_at for already-processed items so first boot
    # never re-scans the entire existing library.
    con.execute(
        "UPDATE media_items SET face_scanned_at = COALESCE(ingested_at, created_at) "
        "WHERE face_scanned_at IS NULL "
        "  AND id IN (SELECT DISTINCT media_id FROM media_faces)"
    )
    if _added_face_scanned:
        con.execute(
            "UPDATE media_items SET face_scanned_at = COALESCE(ingested_at, created_at) "
            "WHERE face_scanned_at IS NULL "
            "  AND owner_id IN (SELECT DISTINCT owner_id FROM media_faces)"
        )
    # F141: Indexed source_video_id column for fast duplicate [video_id] lookups.
    if "source_video_id" not in cols:
        con.execute("ALTER TABLE media_items ADD COLUMN source_video_id TEXT NOT NULL DEFAULT ''")
        from .duplicates import extract_bracket_video_id
        _vid_rows = con.execute(
            "SELECT id, source_name FROM media_items WHERE source_name LIKE '%[%]%'"
        ).fetchall()
        _vid_updates = []
        for _vr in _vid_rows:
            _vid = extract_bracket_video_id(_vr["source_name"])
            if _vid:
                _vid_updates.append((_vid, _vr["id"]))
        if _vid_updates:
            con.executemany("UPDATE media_items SET source_video_id = ? WHERE id = ?", _vid_updates)
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_media_owner_video_id "
        "ON media_items(owner_id, source_video_id)"
    )
    # F142: Sub-second monotonic edit job duration_ms column.
    ej_cols = {row["name"] for row in con.execute("PRAGMA table_info(edit_jobs)").fetchall()}
    if ej_cols and "duration_ms" not in ej_cols:
        con.execute("ALTER TABLE edit_jobs ADD COLUMN duration_ms INTEGER")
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

    # Upgrade download_jobs CHECK constraint if it lacks 'paused' (v1.0.0 Pause All).
    dj_sql_row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'download_jobs'"
    ).fetchone()
    dj_sql = str(dj_sql_row["sql"]) if dj_sql_row and dj_sql_row["sql"] else ""
    if dj_sql and "'paused'" not in dj_sql:
        con.execute(
            """
            CREATE TABLE download_jobs_new (
                id TEXT PRIMARY KEY,
                owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                url TEXT NOT NULL,
                preset TEXT NOT NULL DEFAULT 'best',
                options_json TEXT NOT NULL DEFAULT '{}',
                collection_id TEXT REFERENCES collections(id) ON DELETE SET NULL,
                status TEXT NOT NULL DEFAULT 'queued'
                    CHECK(status IN ('queued', 'paused', 'sleeping', 'downloading', 'ingesting', 'done', 'failed', 'canceled')),
                progress_pct REAL NOT NULL DEFAULT 0,
                speed_text TEXT NOT NULL DEFAULT '',
                eta_text TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                format_label TEXT NOT NULL DEFAULT '',
                media_ids_json TEXT NOT NULL DEFAULT '[]',
                error_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        con.execute(
            "INSERT INTO download_jobs_new "
            "(id, owner_id, url, preset, options_json, collection_id, status, "
            " progress_pct, speed_text, eta_text, title, format_label, "
            " media_ids_json, error_message, created_at, updated_at) "
            "SELECT id, owner_id, url, preset, options_json, collection_id, status, "
            " progress_pct, speed_text, eta_text, title, format_label, "
            " media_ids_json, error_message, created_at, updated_at "
            "FROM download_jobs"
        )
        con.execute("DROP TABLE download_jobs")
        con.execute("ALTER TABLE download_jobs_new RENAME TO download_jobs")
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_download_jobs_owner_created "
            "ON download_jobs(owner_id, created_at DESC)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_download_jobs_owner_status "
            "ON download_jobs(owner_id, status, created_at DESC)"
        )


    # Old databases receive the referenced columns earlier in this migration.
    if recover_compressed:
        # Recover earlier default-mode compressions: compressed copies keep the _compressed.mp4 name.
        # Overwrites before v1.7.2 left no history; one more run settles those.
        con.execute(
            "UPDATE media_items SET compress_settled_asset_id = video_asset_id "
            "WHERE mime_type = 'video/mp4' AND parent_media_id IS NOT NULL "
            "  AND source_name LIKE '%\\_compressed.mp4' ESCAPE '\\'"
        )
        con.execute(
            "UPDATE media_items AS src SET compress_settled_asset_id = src.video_asset_id "
            "WHERE src.compress_settled_asset_id IS NULL AND EXISTS ("
            "  SELECT 1 FROM media_items cp WHERE cp.parent_media_id = src.id "
            "    AND cp.owner_id = src.owner_id AND cp.deleted_at IS NULL "
            "    AND cp.compress_settled_asset_id = cp.video_asset_id "
            "    AND cp.source_name LIKE '%\\_compressed.mp4' ESCAPE '\\' "
            "    AND (src.edited_at IS NULL OR src.edited_at <= cp.created_at)"
            ")"
        )




def _rebuild_download_jobs_with_sleeping(con: sqlite3.Connection) -> None:
    """Recreate download_jobs so its status CHECK accepts 'sleeping' (잠시 휴식)."""
    cols = [str(r["name"]) for r in con.execute("PRAGMA table_info(download_jobs)").fetchall()]
    col_list = ", ".join(_quote_ident(c) for c in cols)
    con.execute(
        """
        CREATE TABLE download_jobs_sleep (
            id TEXT PRIMARY KEY,
            owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            url TEXT NOT NULL,
            preset TEXT NOT NULL DEFAULT 'best',
            options_json TEXT NOT NULL DEFAULT '{}',
            collection_id TEXT REFERENCES collections(id) ON DELETE SET NULL,
            status TEXT NOT NULL DEFAULT 'queued'
                CHECK(status IN ('queued', 'paused', 'sleeping', 'downloading', 'ingesting', 'done', 'failed', 'canceled')),
            progress_pct REAL NOT NULL DEFAULT 0,
            speed_text TEXT NOT NULL DEFAULT '',
            eta_text TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            format_label TEXT NOT NULL DEFAULT '',
            media_ids_json TEXT NOT NULL DEFAULT '[]',
            error_message TEXT NOT NULL DEFAULT '',
            dedup_key TEXT,
            pause_reason TEXT,
            wake_at TEXT,
            sleep_attempts INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    con.execute(f"INSERT INTO download_jobs_sleep ({col_list}) SELECT {col_list} FROM download_jobs")
    con.execute("DROP TABLE download_jobs")
    con.execute("ALTER TABLE download_jobs_sleep RENAME TO download_jobs")
    con.execute("CREATE INDEX IF NOT EXISTS idx_download_jobs_owner_created ON download_jobs(owner_id, created_at DESC)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_download_jobs_owner_status ON download_jobs(owner_id, status, created_at DESC)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_download_jobs_owner_dedup ON download_jobs(owner_id, dedup_key, status)")


def _ensure_download_dedup_key(con: sqlite3.Connection) -> None:
    """v1.1.0: indexed dedup_key (canonical URL + preset/quality) for O(log N) duplicate checks."""
    cols = {str(r["name"]) for r in con.execute("PRAGMA table_info(download_jobs)").fetchall()}
    if not cols:
        return
    if "dedup_key" not in cols:
        con.execute("ALTER TABLE download_jobs ADD COLUMN dedup_key TEXT")
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_download_jobs_owner_dedup "
        "ON download_jobs(owner_id, dedup_key, status)"
    )
    if "pause_reason" not in cols:
        con.execute("ALTER TABLE download_jobs ADD COLUMN pause_reason TEXT")
    if "wake_at" not in cols:
        con.execute("ALTER TABLE download_jobs ADD COLUMN wake_at TEXT")
    if "sleep_attempts" not in cols:
        con.execute("ALTER TABLE download_jobs ADD COLUMN sleep_attempts INTEGER NOT NULL DEFAULT 0")
    row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='download_jobs'").fetchone()
    sql = str(row["sql"]) if row and row["sql"] else ""
    if sql and "'sleeping'" not in sql:
        _rebuild_download_jobs_with_sleeping(con)
        cols = {str(r["name"]) for r in con.execute("PRAGMA table_info(download_jobs)").fetchall()}
    if "batch_id" not in cols:
        con.execute("ALTER TABLE download_jobs ADD COLUMN batch_id TEXT")
    if "queue_priority" not in cols:
        con.execute("ALTER TABLE download_jobs ADD COLUMN queue_priority INTEGER NOT NULL DEFAULT 0")
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_download_batches_owner_created "
        "ON download_batches(owner_id, created_at DESC)"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_download_jobs_owner_batch "
        "ON download_jobs(owner_id, batch_id, status, created_at ASC)"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_download_jobs_owner_queue "
        "ON download_jobs(owner_id, status, queue_priority DESC, created_at ASC)"
    )
    missing = con.execute(
        "SELECT id, url, preset, options_json FROM download_jobs WHERE dedup_key IS NULL"
    ).fetchall()
    if missing:
        from .hooks import call_hook
        make_dedup_key = call_hook("get_make_dedup_key")
        if make_dedup_key is None:
            make_dedup_key = lambda url, preset="best", opts="{}": f"{url}|{preset}"

        for row in missing:
            con.execute(
                "UPDATE download_jobs SET dedup_key = ? WHERE id = ?",
                (make_dedup_key(str(row["url"]), str(row["preset"]), str(row["options_json"] or "{}")), row["id"]),
            )




def _ensure_ai_schema(con: sqlite3.Connection) -> None:
    """v1.3.0 M2B / v1.5.1: migrate AI/OCR/Faces/People columns and create indexes AFTER ALTER TABLE."""
    face_cols = {str(r["name"]) for r in con.execute("PRAGMA table_info(media_faces)").fetchall()}
    if face_cols and "quality_score" not in face_cols:
        con.execute("ALTER TABLE media_faces ADD COLUMN quality_score REAL NOT NULL DEFAULT 0.0")
    people_cols = {str(r["name"]) for r in con.execute("PRAGMA table_info(people)").fetchall()}
    if people_cols and "cover_pinned" not in people_cols:
        con.execute("ALTER TABLE people ADD COLUMN cover_pinned INTEGER NOT NULL DEFAULT 0")
    ai_cols = {str(r["name"]) for r in con.execute("PRAGMA table_info(ai_settings)").fetchall()}
    if ai_cols and "face_min_area_ratio" not in ai_cols:
        con.execute("ALTER TABLE ai_settings ADD COLUMN face_min_area_ratio REAL NOT NULL DEFAULT 0.005")
    if ai_cols and "face_reset_gen" not in ai_cols:
        # L1: per-owner monotonic face-reset generation (bumped by POST /api/ai/faces/reset).
        con.execute("ALTER TABLE ai_settings ADD COLUMN face_reset_gen INTEGER NOT NULL DEFAULT 0")
    con.execute("CREATE INDEX IF NOT EXISTS idx_media_ocr_owner ON media_ocr(owner_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_people_owner ON people(owner_id, is_hidden, name)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_media_faces_owner_media ON media_faces(owner_id, media_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_media_faces_owner_person ON media_faces(owner_id, person_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_media_keyframes_owner_media ON media_keyframes(owner_id, media_id)")
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_media_owner_face_scanned "
        "ON media_items(owner_id, deleted_at, face_scanned_at)"
    )


def init_db(db_path: Path) -> None:
    """Create schema tables, indexes, and non-destructive migrations idempotently."""
    resolved = str(db_path.resolve()) if db_path.exists() else str(db_path)
    with _INIT_DB_LOCK:
        for old in [k for k in _INITIALIZED_DBS if k[0] == resolved]:
            _INITIALIZED_DBS.discard(old)
    with db_conn(db_path) as con:
        con.executescript(SCHEMA_SQL)
    # Table rebuild needs foreign_keys=OFF, so it uses a dedicated connection.
    _relax_source_sha256_not_null(db_path)
    with db_conn(db_path) as con:
        _migrate_schema(con)
        _ensure_download_dedup_key(con)
        _ensure_source_sha256_unique_index(con)
        _ensure_ai_schema(con)
        from .people_cache_schema import ensure_people_cache_schema

        ensure_people_cache_schema(con)
        # v1.2.1: composite performance indexes for fast 3k+ library listing & counts
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_owner_del_ingested "
            "ON media_items(owner_id, deleted_at, ingested_at DESC)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_owner_del_edited "
            "ON media_items(owner_id, deleted_at, edited_at)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_watch_progress_user_media "
            "ON watch_progress(user_id, media_id)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_tags_media_id "
            "ON media_tags(media_id)"
        )
        # v1.3.0 M2A: indexes on migrated metadata columns (always created AFTER _migrate_schema)
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_owner_taken "
            "ON media_items(owner_id, deleted_at, taken_at DESC)"
        )
        # v1.7.2 first load: matches the default "newest" order
        # COALESCE(NULLIF(taken_at, ''), ingested_at) DESC, ingested_at DESC, id DESC
        # so keyset pages read in index order without a temp B-tree sort.
        # v1.7.2: persisted per-person media/face counts for the People list.
        # dirty is set by triggers on media_faces and media_items changes.
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS people_list_counts (
                person_id TEXT PRIMARY KEY REFERENCES people(id) ON DELETE CASCADE,
                owner_id INTEGER NOT NULL,
                media_count INTEGER NOT NULL DEFAULT 0,
                face_count INTEGER NOT NULL DEFAULT 0,
                dirty INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_people_list_counts_owner "
            "ON people_list_counts(owner_id, dirty)"
        )
        for trg, event in (
            ("trg_plc_faces_insert", "AFTER INSERT ON media_faces"),
            ("trg_plc_faces_delete", "AFTER DELETE ON media_faces"),
        ):
            ref = "NEW" if "insert" in trg else "OLD"
            con.execute(
                f"CREATE TRIGGER IF NOT EXISTS {trg} {event} "
                f"WHEN {ref}.person_id IS NOT NULL BEGIN "
                f"UPDATE people_list_counts SET dirty = 1 WHERE person_id = {ref}.person_id; END"
            )
        con.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_plc_faces_update AFTER UPDATE ON media_faces
            BEGIN
                UPDATE people_list_counts SET dirty = 1
                WHERE person_id IN (OLD.person_id, NEW.person_id);
            END
            """
        )
        con.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_plc_media_trash AFTER UPDATE OF deleted_at ON media_items
            WHEN OLD.deleted_at IS NOT NEW.deleted_at
            BEGIN
                UPDATE people_list_counts SET dirty = 1 WHERE person_id IN (
                    SELECT person_id FROM media_faces WHERE media_id = NEW.id AND person_id IS NOT NULL
                );
            END
            """
        )
        con.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_plc_media_delete BEFORE DELETE ON media_items
            BEGIN
                UPDATE people_list_counts SET dirty = 1 WHERE person_id IN (
                    SELECT person_id FROM media_faces WHERE media_id = OLD.id AND person_id IS NOT NULL
                );
            END
            """
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_owner_del_sortdate "
            "ON media_items(owner_id, deleted_at, "
            "COALESCE(NULLIF(taken_at, ''), ingested_at) DESC, ingested_at DESC, id DESC)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_media_owner_camera "
            "ON media_items(owner_id, deleted_at, camera_model)"
        )
        # v0.2.6: one-time backfill of existing direct uploads into "업로드".
        from .hooks import call_hook

        call_hook("backfill_uploads_collection_once", con)

        from .instagram_dedupe import backfill_instagram_media_sources

        backfill_instagram_media_sources(con)

        from .event_store import ensure_event_schema

        ensure_event_schema(con)


# Public aliases for cross-module use
notify_events = _notify_events
def set_forward_commit(fn):
    global _forward_commit
    _forward_commit = fn
