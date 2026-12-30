"""v1.7.1: safe video face rescan keeps existing faces and named-person links (mock DB)."""

import uuid

import numpy as np

from app import face_engine
from app.db import db_conn
from app.video_face_backup import (
    backup_video_faces,
    reattach_named_faces,
    restore_video_faces,
)

NOW = "2026-12-30T00:00:00"


def _media(con, owner):
    mid = uuid.uuid4().hex
    con.execute(
        "INSERT INTO media_items (id, owner_id, title, video_asset_id, thumb_asset_id, preview_asset_id, mime_type, created_at, ingested_at) "
        "VALUES (?, ?, 'v', 'v', 't', 'p', 'video/mp4', ?, ?)",
        (mid, owner, NOW, NOW),
    )
    return mid


def _person(con, owner, name):
    pid = uuid.uuid4().hex
    con.execute(
        "INSERT INTO people (id, owner_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (pid, owner, name, NOW, NOW),
    )
    return pid


def _face(con, owner, media, person, vec):
    fid = uuid.uuid4().hex
    con.execute(
        "INSERT INTO media_faces (id, media_id, owner_id, person_id, bbox_x, bbox_y, bbox_w, bbox_h, embedding, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 0, 0, 1, 1, ?, ?, ?)",
        (fid, media, owner, person, face_engine.pack_embedding(vec), NOW, NOW),
    )
    return fid


def _unit(seed):
    v = np.random.default_rng(seed).normal(size=64)
    return v / np.linalg.norm(v)


def test_backup_keeps_original_rows_and_is_idempotent(vp_env):
    db, owner = vp_env["settings"].db_path, vp_env["user_id"]
    with db_conn(db) as con:
        mid = _media(con, owner)
        pid = _person(con, owner, "Ann")
        _face(con, owner, mid, pid, _unit(1))
    assert backup_video_faces(db, owner, mid) == 1
    assert backup_video_faces(db, owner, mid) == 0
    with db_conn(db) as con:
        assert con.execute("SELECT COUNT(*) FROM media_faces WHERE media_id = ?", (mid,)).fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM media_faces_backup_v171 WHERE media_id = ?", (mid,)).fetchone()[0] == 1


def test_named_person_reattached_to_matching_new_face(vp_env):
    db, owner = vp_env["settings"].db_path, vp_env["user_id"]
    vec = _unit(2)
    with db_conn(db) as con:
        mid = _media(con, owner)
        pid = _person(con, owner, "Ben")
        _face(con, owner, mid, pid, vec)
    backup_video_faces(db, owner, mid)
    with db_conn(db) as con:
        con.execute("DELETE FROM media_faces WHERE media_id = ?", (mid,))
        new_id = _face(con, owner, mid, None, vec + 0.01)
    assert reattach_named_faces(db, owner, mid, 0.5) == 1
    with db_conn(db) as con:
        got = con.execute("SELECT person_id FROM media_faces WHERE id = ?", (new_id,)).fetchone()[0]
    assert got == pid


def test_named_face_kept_when_no_matching_new_face(vp_env):
    db, owner = vp_env["settings"].db_path, vp_env["user_id"]
    with db_conn(db) as con:
        mid = _media(con, owner)
        pid = _person(con, owner, "Cat")
        old_id = _face(con, owner, mid, pid, _unit(3))
    backup_video_faces(db, owner, mid)
    with db_conn(db) as con:
        con.execute("DELETE FROM media_faces WHERE media_id = ?", (mid,))
        _face(con, owner, mid, None, _unit(99))
    reattach_named_faces(db, owner, mid, 0.5)
    with db_conn(db) as con:
        row = con.execute("SELECT person_id FROM media_faces WHERE id = ?", (old_id,)).fetchone()
    assert row is not None and row[0] == pid


def test_failed_rescan_restores_backup(vp_env):
    db, owner = vp_env["settings"].db_path, vp_env["user_id"]
    with db_conn(db) as con:
        mid = _media(con, owner)
        pid = _person(con, owner, "Dan")
        old_id = _face(con, owner, mid, pid, _unit(4))
    backup_video_faces(db, owner, mid)
    with db_conn(db) as con:
        con.execute("DELETE FROM media_faces WHERE media_id = ?", (mid,))
        _face(con, owner, mid, None, _unit(5))
    assert restore_video_faces(db, owner, mid) == 1
    with db_conn(db) as con:
        rows = con.execute("SELECT id, person_id FROM media_faces WHERE media_id = ?", (mid,)).fetchall()
    assert [(r[0], r[1]) for r in rows] == [(old_id, pid)]
