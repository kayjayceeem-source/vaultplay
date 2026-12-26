"""v0.2.6: GET /api/media/random-similar for the Shorts bar (same aspect, similar length)."""

from __future__ import annotations

from app.auth import create_user
from app.db import db_conn
from app.routes_media import similar_duration_bounds
from tests.conftest import login_client

URL = "/api/v1/media/random-similar"


def _add(db, owner, mid, w, h, dur, mime="video/mp4", deleted=None):
    with db_conn(db) as con:
        con.execute(
            "INSERT INTO media_items (id, owner_id, title, mime_type, width, height, duration_sec, video_asset_id, "
            "thumb_asset_id, preview_asset_id, deleted_at, created_at, ingested_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'v', 't', 'p', ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            (mid, owner, mid, mime, w, h, dur, deleted),
        )


def _seed(vp_env):
    db = vp_env["settings"].db_path
    uid = vp_env["user_id"]
    _add(db, uid, "p_cur", 1080, 1920, 20)
    _add(db, uid, "p_ok1", 720, 1280, 22)
    _add(db, uid, "p_ok2", 1080, 1920, 35)
    _add(db, uid, "p_long", 1080, 1920, 600)
    _add(db, uid, "l_cur", 1920, 1080, 20)
    _add(db, uid, "l_ok", 1280, 720, 18)
    _add(db, uid, "l_long", 1920, 1080, 600)
    _add(db, uid, "sq", 800, 800, 20)
    _add(db, uid, "photo_p", 1080, 1920, 20, mime="image/jpeg")
    _add(db, uid, "trash_p", 1080, 1920, 20, deleted="2026-01-02T00:00:00Z")
    other = create_user(db, "other", "OtherPass123!", is_admin=False)
    _add(db, other, "other_p", 1080, 1920, 20)
    return uid, other


def _ids(client, **params):
    seen = set()
    for _ in range(60):
        r = client.get(URL, params=params)
        assert r.status_code == 200, r.text
        item = r.json()["item"]
        if item:
            seen.add(item["id"])
    return seen


def test_requires_auth(vp_env):
    assert vp_env["client"].get(URL, params={"media_id": "x"}).status_code == 401


def test_duration_bounds_formula():
    assert similar_duration_bounds(20) == (5.0, 40.0)
    assert similar_duration_bounds(600) == (300.0, 1200.0)
    assert similar_duration_bounds(0) is None


def test_portrait_20s_only_matches_portrait_similar_length(vp_env):
    _seed(vp_env)
    client = vp_env["client"]
    login_client(client)
    seen = _ids(client, media_id="p_cur")
    assert seen == {"p_ok1", "p_ok2"}


def test_landscape_20s_only_matches_landscape_similar_length(vp_env):
    _seed(vp_env)
    client = vp_env["client"]
    login_client(client)
    assert _ids(client, media_id="l_cur") == {"l_ok"}


def test_exclude_ids_then_fallback_to_current_only(vp_env):
    _seed(vp_env)
    client = vp_env["client"]
    login_client(client)
    assert _ids(client, media_id="p_cur", exclude_ids="p_cur,p_ok1") == {"p_ok2"}
    # All matches excluded -> fall back to excluding only the current video.
    assert _ids(client, media_id="p_cur", exclude_ids="p_cur,p_ok1,p_ok2") == {"p_ok1", "p_ok2"}


def test_no_match_returns_null(vp_env):
    db = vp_env["settings"].db_path
    uid = vp_env["user_id"]
    _add(db, uid, "lonely", 1080, 1920, 20)
    _add(db, uid, "land", 1920, 1080, 20)
    client = vp_env["client"]
    login_client(client)
    r = client.get(URL, params={"media_id": "lonely"})
    assert r.status_code == 200 and r.json()["item"] is None


def test_ownership_and_collection_scope(vp_env):
    uid, other = _seed(vp_env)
    db = vp_env["settings"].db_path
    with db_conn(db) as con:
        con.execute("INSERT INTO collections (id, owner_id, name, created_at) VALUES ('c1', ?, '세로', 't')", (uid,))
        for mid in ("p_cur", "p_ok1", "l_ok"):
            con.execute("INSERT INTO collection_items (collection_id, media_id, added_at) VALUES ('c1', ?, 't')", (mid,))
        con.execute("INSERT INTO collections (id, owner_id, name, created_at) VALUES ('oc', ?, '남의', 't')", (other,))
    client = vp_env["client"]
    login_client(client)
    assert _ids(client, media_id="p_cur", collection_id="c1") == {"p_ok1"}
    assert client.get(URL, params={"media_id": "other_p"}).status_code == 404
    assert client.get(URL, params={"media_id": "missing"}).status_code == 404
    assert client.get(URL, params={"media_id": "p_cur", "collection_id": "oc"}).status_code == 404
    assert client.get(URL, params={"media_id": "p_cur", "collection_id": "nope"}).status_code == 404
