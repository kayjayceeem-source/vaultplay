"""Stage 1 regression tests: SQLite POSIX lock safety (F012), atomic people reset (F013),
face_scanned_at backfill (F014), source_video_id index (F141), monotonic edit duration_ms (F142)."""
from __future__ import annotations

import builtins
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from app.auth import create_user
from app.db import _db_file_key, db_conn, init_db, open_connection
from app.duplicates import get_owner_library_video_ids
from app.editor_ffmpeg import serialize_edit_job


def test_db_file_key_never_calls_open(tmp_path: Path):
    """F012: _db_file_key must never open() the SQLite file outside sqlite3."""
    db_path = tmp_path / "lock_test.db"
    init_db(db_path)
    real_open = builtins.open

    def guarded_open(file, *args, **kwargs):
        if Path(str(file)).resolve() == db_path.resolve():
            raise AssertionError("_db_file_key must not open() the SQLite DB file!")
        return real_open(file, *args, **kwargs)

    with patch("builtins.open", side_effect=guarded_open):
        k = _db_file_key(db_path)
        assert k is not None
        con = open_connection(db_path)
        try:
            mode = con.execute("PRAGMA journal_mode").fetchone()[0]
            assert str(mode).lower() == "wal"
        finally:
            con.close()


def test_external_reader_preserves_wal_and_commits(tmp_path: Path):
    """F012: Opening connections in-process while an external reader queries does not drop commits."""
    db_path = tmp_path / "wal_lock.db"
    init_db(db_path)
    uid = create_user(db_path, "alice", "SecretPass123!", is_admin=True)
    # Keep a live write connection open while opening additional connections + external reader
    con1 = open_connection(db_path)
    try:
        con1.execute("BEGIN IMMEDIATE")
        con1.execute(
            "INSERT INTO collections (id, owner_id, name, description, created_at) "
            "VALUES ('c1', ?, 'KeepMe', '', '2026-12-28T00:00:00Z')",
            (uid,),
        )
        # Open another connection in-process (triggers _db_file_key)
        con2 = open_connection(db_path)
        con2.close()
        con1.commit()
    finally:
        con1.close()

    # External process reads the DB
    proc = subprocess.run(
        [sys.executable, "-c", f"import sqlite3; c=sqlite3.connect({str(db_path)!r}); print(c.execute('SELECT name FROM collections').fetchall())"],
        capture_output=True, text=True, check=True,
    )
    assert "KeepMe" in proc.stdout


def test_face_scanned_at_backfill_prevents_full_rescan(tmp_path: Path):
    """F014: Already-processed items get face_scanned_at backfilled during migration."""
    db_path = tmp_path / "backfill.db"
    init_db(db_path)
    uid = create_user(db_path, "bob", "SecretPass123!", is_admin=True)
    with db_conn(db_path) as con:
        con.execute(
            "INSERT INTO media_items (id, owner_id, title, video_asset_id, thumb_asset_id, "
            "preview_asset_id, mime_type, created_at, ingested_at, face_scanned_at) "
            "VALUES ('m1', ?, 'P1', 'v1', 't1', 'p1', 'image/jpeg', '2026-12-28T00:00:00Z', '2026-12-28T00:00:00Z', NULL)",
            (uid,),
        )
        con.execute(
            "INSERT INTO media_faces (id, media_id, owner_id, bbox_x, bbox_y, bbox_w, bbox_h, score, created_at, updated_at) "
            "VALUES ('f1', 'm1', ?, 0.1, 0.1, 0.2, 0.2, 0.99, '2026-12-28T00:00:00Z', '2026-12-28T00:00:00Z')",
            (uid,),
        )
    # Re-running init_db must backfill face_scanned_at for m1
    init_db(db_path)
    with db_conn(db_path) as con:
        row = con.execute("SELECT face_scanned_at FROM media_items WHERE id = 'm1'").fetchone()
        assert row["face_scanned_at"] is not None


def test_source_video_id_indexed_lookup(tmp_path: Path):
    """F141: get_owner_library_video_ids uses indexed source_video_id + fallback."""
    db_path = tmp_path / "vidid.db"
    init_db(db_path)
    uid = create_user(db_path, "carol", "SecretPass123!", is_admin=True)
    with db_conn(db_path) as con:
        con.execute(
            "INSERT INTO media_items (id, owner_id, title, video_asset_id, thumb_asset_id, "
            "preview_asset_id, source_name, source_video_id, created_at, ingested_at) "
            "VALUES ('m1', ?, 'T1', 'v1', 't1', 'p1', 'Clip [dQw4w9WgXcQ].mp4', 'dQw4w9WgXcQ', '2026-12-28T00:00:00Z', '2026-12-28T00:00:00Z')",
            (uid,),
        )
        con.execute(
            "INSERT INTO media_items (id, owner_id, title, video_asset_id, thumb_asset_id, "
            "preview_asset_id, source_name, source_video_id, created_at, ingested_at) "
            "VALUES ('m2', ?, 'T2', 'v2', 't2', 'p2', 'Legacy [abcdefghijk].mp4', '', '2026-12-28T00:00:00Z', '2026-12-28T00:00:00Z')",
            (uid,),
        )
        ids = get_owner_library_video_ids(con, uid)
        assert ids == {"dQw4w9WgXcQ", "abcdefghijk"}


def test_serialize_edit_job_prefers_subsecond_duration_ms():
    """F142: serialize_edit_job returns recorded duration_ms when present."""
    row = {
        "id": "j1",
        "source_media_id": "m1",
        "result_media_id": "m2",
        "save_mode": "copy",
        "params_json": "{}",
        "status": "done",
        "progress": 100,
        "error": "",
        "created_at": "2026-12-28T00:00:00Z",
        "updated_at": "2026-12-28T00:00:01Z",
        "duration_ms": 4532,
    }
    res = serialize_edit_job(row)
    assert res["duration_ms"] == 4532
