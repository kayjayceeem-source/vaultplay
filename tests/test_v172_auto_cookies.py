"""Stored cookies are used for Instagram without the per-download checkbox."""
from __future__ import annotations

import uuid
from pathlib import Path

from app.db import db_conn
from app.downloader_options import save_user_cookies
from app.engine_packages import ENGINE_PACKAGES, install_args

from test_v172_batch_cookies import COOKIE_TEXT, _run_batch_listing, env  # noqa: F401
from test_v172_instagram_batch import COOKIE, _insert_batch, _prepare


def test_instagram_profile_uses_stored_cookies_without_checkbox(env, monkeypatch):
    import app.downloader as downloader

    worker = env["app"].state.download_worker
    worker.pause_all(env["uid"])
    save_user_cookies(env["settings"], env["mk"], env["uid"], COOKIE, env["tmp_path"])
    seen = {}

    def fake_expand(worker, batch_id, owner_id, source_url, preset, opts, collection_id, cookie_path):
        seen["cookie_path"] = cookie_path
        seen["text"] = Path(cookie_path).read_text(encoding="utf-8") if cookie_path else ""

    monkeypatch.setattr("app.instagram_batch.expand_instagram_batch", fake_expand)
    batch_id = uuid.uuid4().hex
    from app.auth import utc_now_iso
    now = utc_now_iso()
    source = "https://www.instagram.com/some.user/"
    with db_conn(env["db_path"]) as con:
        con.execute(
            "INSERT INTO download_batches "
            "(id, owner_id, title, source_url, status, error_message, total_expected, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'expanding', '', 0, ?, ?)",
            (batch_id, env["uid"], source, source, now, now),
        )
    worker._expand_batch_worker(
        batch_id, env["uid"], source, "best",
        {"allow_playlist": True, "use_cookies": False}, None, None,
    )
    assert seen.get("cookie_path") is not None
    assert "synthetic-session" in seen.get("text", "")


def test_tiktok_batch_still_skips_cookies_when_checkbox_is_off(env, monkeypatch):
    save_user_cookies(
        env["settings"], env["mk"], env["uid"], COOKIE_TEXT.encode("utf-8"), env["tmp_path"]
    )
    opted_out = _run_batch_listing(env, monkeypatch, use_cookies=False)
    assert opted_out["called"], opted_out
    assert opted_out["cookie_path"] is None


def test_missing_instagram_cookies_message_has_no_engine_or_checkbox(env, monkeypatch):
    from app.instagram_batch import expand_instagram_batch
    from app.instagram_listing import ERROR_MESSAGES

    worker = _prepare(env, monkeypatch)
    batch_id = _insert_batch(env, "https://www.instagram.com/some.user/")
    expand_instagram_batch(
        worker, batch_id, env["uid"], "https://www.instagram.com/some.user/",
        "best", {"use_cookies": False}, None, None,
    )
    with db_conn(env["db_path"]) as con:
        batch = con.execute(
            "SELECT status, error_message FROM download_batches WHERE id = ?",
            (batch_id,),
        ).fetchone()
    assert batch["status"] == "failed"
    assert batch["error_message"] == ERROR_MESSAGES["cookies_required"]
    text = batch["error_message"]
    assert "쿠키" in text
    for banned in ("gallery-dl", "yt-dlp", "cookies.txt", "선택"):
        assert banned not in text


def test_update_button_installs_both_download_engines():
    args = install_args()
    assert "yt-dlp[default]" in args
    assert "gallery-dl" in args
    assert ENGINE_PACKAGES == ("yt-dlp[default]", "gallery-dl")
