"""Uploaded cookies are chosen automatically and limited to the matching domain."""
from __future__ import annotations

import json

from app.cookie_pick import filter_cookies_for_url, looks_like_auth_error, prefers_cookies_up_front
from app.db import db_conn, init_db
from app.downloader_options import normalize_options
from app.instagram_dedupe import backfill_instagram_media_sources


def test_cookie_filter_keeps_only_matching_domain():
    raw = (
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t1\tSID\tyt\n"
        ".instagram.com\tTRUE\t/\tTRUE\t1\tsessionid\tig\n"
    ).encode()
    yt = filter_cookies_for_url(raw, "https://www.youtube.com/watch?v=abc").decode()
    assert "yt" in yt and "ig" not in yt
    assert prefers_cookies_up_front("https://www.instagram.com/some.user/")
    assert not prefers_cookies_up_front("https://www.youtube.com/watch?v=abc")
    assert looks_like_auth_error("Sign in to confirm you're not a bot")
    assert not looks_like_auth_error("network timeout")


def test_old_use_cookies_field_is_not_stored():
    opts = normalize_options("best", {"use_cookies": True})
    assert "use_cookies" not in opts


def test_backfill_instagram_sources_is_idempotent(tmp_path):
    db = tmp_path / "b.db"
    init_db(db)
    from app.auth import create_user, utc_now_iso

    uid = create_user(db, "alice", "AlicePass123!", is_admin=True)
    now = utc_now_iso()
    with db_conn(db) as con:
        con.execute(
            "INSERT INTO media_items "
            "(id, owner_id, title, video_asset_id, thumb_asset_id, preview_asset_id, source_name, source_video_id, created_at, ingested_at) "
            "VALUES ('m1', ?, 'old', 'a', 't', 'p', 'old.mp4', '', ?, ?)",
            (uid, now, now),
        )
        con.execute(
            "INSERT INTO download_jobs "
            "(id, owner_id, url, preset, status, media_ids_json, created_at, updated_at) "
            "VALUES ('j1', ?, 'https://www.instagram.com/reel/OldCode1/', 'best', 'done', ?, ?, ?)",
            (uid, json.dumps(["m1"]), now, now),
        )
        first = backfill_instagram_media_sources(con)
        second = backfill_instagram_media_sources(con)
        rows = con.execute(
            "SELECT post_code, media_item_id FROM instagram_media_sources WHERE owner_id = ?",
            (uid,),
        ).fetchall()
    assert first == 1
    assert second == 0
    assert [(r["post_code"], r["media_item_id"]) for r in rows] == [("OldCode1", "m1")]
