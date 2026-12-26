CREATE TABLE app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
CREATE TABLE collection_items (
    collection_id TEXT NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL,
    PRIMARY KEY (collection_id, media_id)
);
CREATE TABLE collections (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE download_jobs (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    preset TEXT NOT NULL DEFAULT 'best',
    options_json TEXT NOT NULL DEFAULT '{}',
    collection_id TEXT REFERENCES collections(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK(status IN ('queued', 'paused', 'downloading', 'ingesting', 'done', 'failed', 'canceled')),
    progress_pct REAL NOT NULL DEFAULT 0,
    speed_text TEXT NOT NULL DEFAULT '',
    eta_text TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    format_label TEXT NOT NULL DEFAULT '',
    media_ids_json TEXT NOT NULL DEFAULT '[]',
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE edit_jobs (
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
CREATE TABLE "ingest_jobs" (
                id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending', 'processing', 'done', 'failed', 'skipped')),
                media_id TEXT REFERENCES media_items(id) ON DELETE SET NULL,
                error TEXT NOT NULL DEFAULT '',
                file_size INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
CREATE TABLE login_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    attempted_at REAL NOT NULL,
    succeeded INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE media_embeddings (
    media_id TEXT PRIMARY KEY REFERENCES media_items(id) ON DELETE CASCADE,
    owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE "media_items" ("id" TEXT PRIMARY KEY, "owner_id" INTEGER NOT NULL REFERENCES "users"("id") ON DELETE CASCADE, "title" TEXT NOT NULL, "channel" TEXT NOT NULL DEFAULT '', "description" TEXT NOT NULL DEFAULT '', "duration_sec" REAL NOT NULL DEFAULT 0, "width" INTEGER NOT NULL DEFAULT 0, "height" INTEGER NOT NULL DEFAULT 0, "fps" REAL NOT NULL DEFAULT 0, "codec" TEXT NOT NULL DEFAULT '', "mime_type" TEXT NOT NULL DEFAULT 'video/mp4', "plain_size" INTEGER NOT NULL DEFAULT 0, "video_asset_id" TEXT NOT NULL, "thumb_asset_id" TEXT NOT NULL, "preview_asset_id" TEXT NOT NULL, "source_name" TEXT NOT NULL DEFAULT '', "source_sha256" TEXT, "favorite" INTEGER NOT NULL DEFAULT 0, "created_at" TEXT NOT NULL, "ingested_at" TEXT NOT NULL, "parent_media_id" TEXT REFERENCES "media_items"("id") ON DELETE SET NULL, "edited_at" TEXT, "deleted_at" TEXT, proxy_relpath TEXT, proxy_size_bytes INTEGER, preview_summary INTEGER NOT NULL DEFAULT 0);
CREATE TABLE media_tags (
    media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (media_id, tag_id)
);
CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    user_agent TEXT NOT NULL DEFAULT ''
);
CREATE TABLE studio_drafts (
    owner_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    draft_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE studio_jobs (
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
CREATE TABLE studio_projects (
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
CREATE TABLE tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    UNIQUE(owner_id, name)
);
CREATE TABLE user_quotas (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    quota_bytes INTEGER,
    updated_at TEXT NOT NULL
);
CREATE TABLE users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
, is_active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE video_comments (
    id TEXT PRIMARY KEY,
    media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    at_sec REAL,
    body_ct BLOB NOT NULL,
    body_nonce BLOB NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE video_frames (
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
CREATE TABLE watch_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    watched_at TEXT NOT NULL,
    position_sec REAL NOT NULL DEFAULT 0
);
CREATE TABLE watch_progress (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    position_sec REAL NOT NULL DEFAULT 0,
    duration_sec REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, media_id)
);
CREATE INDEX idx_collection_items_media_id
    ON collection_items(media_id);
CREATE INDEX idx_download_jobs_owner_created
    ON download_jobs(owner_id, created_at DESC);
CREATE INDEX idx_download_jobs_owner_status
    ON download_jobs(owner_id, status, created_at DESC);
CREATE INDEX idx_edit_jobs_owner_updated
    ON edit_jobs(owner_id, updated_at DESC);
CREATE INDEX idx_ingest_jobs_updated ON ingest_jobs(updated_at DESC);
CREATE INDEX idx_login_attempts_key_time
    ON login_attempts(key, attempted_at);
CREATE INDEX idx_media_embeddings_owner
    ON media_embeddings(owner_user_id);
CREATE INDEX idx_media_owner_ingested
    ON media_items(owner_id, ingested_at DESC);
CREATE INDEX idx_media_owner_source_sha
    ON media_items(owner_id, source_sha256);
CREATE UNIQUE INDEX idx_media_owner_source_sha256_unique ON media_items(owner_id, source_sha256) WHERE source_sha256 IS NOT NULL AND source_sha256 != '';
CREATE INDEX idx_studio_jobs_user_created
    ON studio_jobs(user_id, created_at DESC);
CREATE INDEX idx_studio_projects_user_updated
    ON studio_projects(user_id, updated_at DESC);
CREATE INDEX idx_video_comments_media
    ON video_comments(media_id, created_at ASC);
CREATE INDEX idx_video_frames_media
    ON video_frames(media_id, created_at DESC);
CREATE INDEX idx_watch_history_user_time
    ON watch_history(user_id, watched_at DESC);
