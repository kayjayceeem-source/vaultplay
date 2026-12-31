"""Batch listing uses stored cookies only when the site asks for login."""
from __future__ import annotations

import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth import create_user, utc_now_iso
from app.config import Settings
from app.crypto import generate_master_key
from app.db import db_conn, init_db
from app.downloader_options import save_user_cookies
from app.main import create_app

COOKIE_TEXT = (
    "# Netscape HTTP Cookie File\n"
            ".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tinstagram-session\n"
)


@pytest.fixture()
def env(tmp_path: Path):
    db_path = tmp_path / "cookies.db"
    vault_dir = tmp_path / "vault"
    inbox_dir = tmp_path / "inbox"
    vault_dir.mkdir()
    inbox_dir.mkdir()
    init_db(db_path)
    uid = create_user(db_path, "alice", "AlicePass123!", is_admin=True)
    mk = generate_master_key()
    settings = Settings(
        db_path=db_path,
        inbox_dir=inbox_dir,
        vault_dir=vault_dir,
        enable_worker=False,
        cookie_secure=False,
    )
    app = create_app(settings=settings, master_key=mk)
    with TestClient(app) as client:
        yield {
            "app": app,
            "client": client,
            "settings": settings,
            "db_path": db_path,
            "tmp_path": tmp_path,
            "uid": uid,
            "mk": mk,
        }


def _run_batch_listing(env, monkeypatch, *, use_cookies: bool) -> dict:
    import app.downloader as downloader

    worker = env["app"].state.download_worker
    assert worker._batch_expander is None
    worker._url_resolver = lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", port))]
    worker.pause_all(env["uid"])

    seen: dict = {"called": False, "cookie_path": None, "cookie_text": None}

    def fake_expand(settings, source_url, *, max_items=None, cookie_path=None, timeout_sec=120.0):
        seen["called"] = True
        seen["cookie_path"] = cookie_path
        if cookie_path is not None:
            seen["cookie_text"] = Path(cookie_path).read_text(encoding="utf-8")
        return "@creator_demo", [
            {
                "url": "https://www.tiktok.com/@creator_demo/video/7300000000000000001",
                "title": "clip",
                "video_id": "7300000000000000001",
            }
        ]

    monkeypatch.setattr(downloader, "expand_collection_url", fake_expand)

    batch_id = uuid.uuid4().hex
    now = utc_now_iso()
    source = "https://www.tiktok.com/@creator_demo"
    with db_conn(env["db_path"]) as con:
        con.execute(
            "INSERT INTO download_batches "
            "(id, owner_id, title, source_url, status, error_message, total_expected, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'expanding', '', 0, ?, ?)",
            (batch_id, env["uid"], source, source, now, now),
        )
    worker._expand_batch_worker(
        batch_id,
        env["uid"],
        source,
        "best",
        {"allow_playlist": True, "use_cookies": use_cookies},
        None,
        None,
    )
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not seen["called"]:
        time.sleep(0.01)
    with db_conn(env["db_path"]) as con:
        row = con.execute(
            "SELECT status, error_message FROM download_batches WHERE id = ?",
            (batch_id,),
        ).fetchone()
    seen["batch_status"] = row["status"]
    seen["batch_error"] = row["error_message"]
    return seen


def test_tiktok_batch_listing_skips_cookies_when_listing_succeeds(env, monkeypatch):
    save_user_cookies(
        env["settings"],
        env["mk"],
        env["uid"],
        COOKIE_TEXT.encode("utf-8"),
        env["tmp_path"],
    )
    listed = _run_batch_listing(env, monkeypatch, use_cookies=True)
    assert listed["called"], listed
    assert listed["cookie_path"] is None, "public listing must not receive cookies"


def test_tiktok_batch_listing_retries_once_with_matching_cookies(env, monkeypatch):
    import app.downloader as downloader

    save_user_cookies(
        env["settings"],
        env["mk"],
        env["uid"],
        (
            "# Netscape HTTP Cookie File\n"
            ".tiktok.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\ttiktok-session\n"
            ".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tinstagram-session\n"
        ).encode("utf-8"),
        env["tmp_path"],
    )
    worker = env["app"].state.download_worker
    worker._url_resolver = lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", port))]
    worker.pause_all(env["uid"])
    calls = []

    def fake_expand(settings, source_url, *, max_items=None, cookie_path=None, timeout_sec=120.0):
        text = Path(cookie_path).read_text(encoding="utf-8") if cookie_path else ""
        calls.append(text)
        if cookie_path is None:
            raise RuntimeError("Sign in to confirm you're not a bot")
        return "@creator_demo", [
            {
                "url": "https://www.tiktok.com/@creator_demo/video/7300000000000000001",
                "title": "clip",
                "video_id": "7300000000000000001",
            }
        ]

    monkeypatch.setattr(downloader, "expand_collection_url", fake_expand)
    batch_id = uuid.uuid4().hex
    now = utc_now_iso()
    source = "https://www.tiktok.com/@creator_demo"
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
    assert len(calls) == 2, calls
    assert calls[0] == ""
    assert "tiktok-session" in calls[1]
    assert "instagram-session" not in calls[1]
