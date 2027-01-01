"""Stored People merge suggestions (v1.7.1).

Schema part: additive tables plus triggers that mark derived data dirty.

Why triggers: every write path (routes, clustering, scans, trash, purge, cascades)
changes media_faces, people or media_items.deleted_at through SQL. Triggers catch
all of them inside the same transaction, so no app write path can be missed.
"""

from __future__ import annotations

import sqlite3

# Bump when the stored format or the suggestion algorithm changes; forces one rebuild.
CACHE_FORMAT = 2  # 2: suggestion pairs stored as rows

_BUMP = (
    "INSERT INTO people_suggestion_state(owner_id, data_version) VALUES ({owner}, 1) "
    "ON CONFLICT(owner_id) DO UPDATE SET data_version = data_version + 1"
)
_DIRTY = (
    "INSERT INTO people_centroids(person_id, owner_id, dirty) VALUES ({pid}, {owner}, 1) "
    "ON CONFLICT(person_id) DO UPDATE SET dirty = 1"
)


def _face_change(pid: str, owner: str) -> str:
    return (
        f"INSERT INTO people_centroids(person_id, owner_id, dirty) "
        f"SELECT {pid}, {owner}, 1 WHERE {pid} IS NOT NULL "
        f"ON CONFLICT(person_id) DO UPDATE SET dirty = 1; "
        + _BUMP.format(owner=owner) + ";"
    )


def _media_people_change(media: str, owner: str) -> str:
    return (
        "INSERT INTO people_centroids(person_id, owner_id, dirty) "
        f"SELECT DISTINCT person_id, owner_id, 1 FROM media_faces "
        f"WHERE media_id = {media} AND person_id IS NOT NULL "
        "ON CONFLICT(person_id) DO UPDATE SET dirty = 1; "
        + _BUMP.format(owner=owner) + ";"
    )


PEOPLE_CACHE_SQL = f"""
CREATE TABLE IF NOT EXISTS people_centroids (
    person_id TEXT PRIMARY KEY REFERENCES people(id) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL,
    dim INTEGER NOT NULL DEFAULT 0,
    face_count INTEGER NOT NULL DEFAULT 0,
    visible_face_count INTEGER NOT NULL DEFAULT 0,
    centroid BLOB,
    dirty INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_people_centroids_owner ON people_centroids(owner_id, dirty);

CREATE TABLE IF NOT EXISTS people_suggestion_state (
    owner_id INTEGER PRIMARY KEY,
    data_version INTEGER NOT NULL DEFAULT 0,
    built_version INTEGER NOT NULL DEFAULT -1,
    built_max_distance REAL,
    built_format INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL DEFAULT '[]',
    built_at TEXT,
    build_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TRIGGER IF NOT EXISTS trg_pc_faces_insert AFTER INSERT ON media_faces
BEGIN
    {_face_change("NEW.person_id", "NEW.owner_id")}
END;

CREATE TRIGGER IF NOT EXISTS trg_pc_faces_delete AFTER DELETE ON media_faces
BEGIN
    {_face_change("OLD.person_id", "OLD.owner_id")}
END;

CREATE TRIGGER IF NOT EXISTS trg_pc_faces_update
AFTER UPDATE OF person_id, embedding, media_id, owner_id ON media_faces
BEGIN
    {_face_change("OLD.person_id", "OLD.owner_id")}
    {_face_change("NEW.person_id", "NEW.owner_id")}
END;

CREATE TRIGGER IF NOT EXISTS trg_pc_people_insert AFTER INSERT ON people
BEGIN
    {_BUMP.format(owner="NEW.owner_id")};
END;

CREATE TRIGGER IF NOT EXISTS trg_pc_people_update
AFTER UPDATE OF name, is_hidden, owner_id ON people
BEGIN
    {_BUMP.format(owner="OLD.owner_id")};
    {_BUMP.format(owner="NEW.owner_id")};
END;

CREATE TRIGGER IF NOT EXISTS trg_pc_people_delete AFTER DELETE ON people
BEGIN
    {_BUMP.format(owner="OLD.owner_id")};
END;

CREATE TRIGGER IF NOT EXISTS trg_pc_media_trash
AFTER UPDATE OF deleted_at ON media_items
WHEN OLD.deleted_at IS NOT NEW.deleted_at
BEGIN
    {_media_people_change("NEW.id", "NEW.owner_id")}
END;

CREATE TRIGGER IF NOT EXISTS trg_pc_media_delete BEFORE DELETE ON media_items
BEGIN
    {_media_people_change("OLD.id", "OLD.owner_id")}
END;

CREATE TABLE IF NOT EXISTS people_suggestion_pairs (
    owner_id INTEGER NOT NULL,
    left_id TEXT NOT NULL,
    right_id TEXT NOT NULL,
    distance REAL NOT NULL,
    left_count INTEGER NOT NULL,
    right_count INTEGER NOT NULL,
    left_visible INTEGER NOT NULL,
    right_visible INTEGER NOT NULL,
    PRIMARY KEY (owner_id, left_id, right_id)
);
CREATE INDEX IF NOT EXISTS idx_psp_left ON people_suggestion_pairs(owner_id, left_id);
CREATE INDEX IF NOT EXISTS idx_psp_right ON people_suggestion_pairs(owner_id, right_id);
CREATE INDEX IF NOT EXISTS idx_psp_distance ON people_suggestion_pairs(owner_id, distance);

-- People whose name/hidden/owner changed or that were deleted: their pairs need a refresh.
CREATE TABLE IF NOT EXISTS people_suggestion_changed (
    owner_id INTEGER NOT NULL,
    person_id TEXT NOT NULL,
    PRIMARY KEY (owner_id, person_id)
);

CREATE TRIGGER IF NOT EXISTS trg_pc_people_changed
AFTER UPDATE OF name, is_hidden, owner_id ON people
BEGIN
    INSERT OR IGNORE INTO people_suggestion_changed(owner_id, person_id) VALUES (OLD.owner_id, OLD.id);
    INSERT OR IGNORE INTO people_suggestion_changed(owner_id, person_id) VALUES (NEW.owner_id, NEW.id);
END;

CREATE TRIGGER IF NOT EXISTS trg_pc_people_removed
AFTER DELETE ON people
BEGIN
    INSERT OR IGNORE INTO people_suggestion_changed(owner_id, person_id) VALUES (OLD.owner_id, OLD.id);
END;
"""


def ensure_people_cache_schema(con: sqlite3.Connection) -> None:
    """Create cache tables and triggers; mark the video-candidate column on media_faces."""
    cols = {str(r["name"]) for r in con.execute("PRAGMA table_info(media_faces)").fetchall()}
    media_cols = {str(r["name"]) for r in con.execute("PRAGMA table_info(media_items)").fetchall()}
    if media_cols and "video_face_rule" not in media_cols:
        # 0 = scanned with the old multi-frame rule; backfill rescans videos.
        con.execute("ALTER TABLE media_items ADD COLUMN video_face_rule INTEGER NOT NULL DEFAULT 0")
    if media_cols and "video_face_failures" not in media_cols:
        con.execute("ALTER TABLE media_items ADD COLUMN video_face_failures INTEGER NOT NULL DEFAULT 0")
    if cols and "video_core" not in cols:
        con.execute("ALTER TABLE media_faces ADD COLUMN video_core INTEGER NOT NULL DEFAULT 0")
    con.executescript(PEOPLE_CACHE_SQL)
    state_cols = {str(r["name"]) for r in con.execute("PRAGMA table_info(people_suggestion_state)").fetchall()}
    if state_cols and "build_seq" not in state_cols:
        con.execute("ALTER TABLE people_suggestion_state ADD COLUMN build_seq INTEGER NOT NULL DEFAULT 0")
