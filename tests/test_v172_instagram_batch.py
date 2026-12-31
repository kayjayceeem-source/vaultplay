"""Batch expansion inserts Instagram children in chunks and dedupes shortcodes."""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth import create_user, utc_now_iso
from app.config import Settings
from app.crypto import generate_master_key
from app.db import db_conn, init_db
from app.downloader_options import save_user_cookies
from app.instagram_limits import GATE
from app.main import create_app

FAKE = Path(__file__).resolve().parent / "instagram_fake_guard.py"
COOKIE = (
    "# Netscape HTTP Cookie File\n"
    ".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tsynthetic-session\n"
).encode()


@pytest.fixture()
def env(tmp_path: Path):
    db_path = tmp_path / "ig.db"
    vault = tmp_path / "vault"
    inbox = tmp_path / "inbox"
    vault.mkdir()
    inbox.mkdir()
    init_db(db_path)
    uid = create_user(db_path, "alice", "AlicePass123!", is_admin=True)
    mk = generate_master_key()
    settings = Settings(
        db_path=db_path,
        inbox_dir=inbox,
        vault_dir=vault,
        enable_worker=False,
        cookie_secure=False,
    )
    app = create_app(settings=settings, master_key=mk)
    with TestClient(app) as client:
        yield {"app": app, "settings": settings, "db_path": db_path, "tmp_path": tmp_path, "uid": uid, "mk": mk}


def _prepare(env, monkeypatch, mode: str = "ok"):
    import app.instagram_batch as batch
    import app.instagram_listing as listing

    GATE._pace = (0.0, 0.0)
    GATE._cooldown_until = 0.0
    GATE._busy = False
    GATE._last_end = 0.0

    def fake_command(python_path, section, username, cookie_path):
        return [sys.executable, str(FAKE), "--section", section, "--mode", mode]

    monkeypatch.setattr(batch, "build_listing_command", fake_command)
    monkeypatch.setattr(batch, "resolve_ytdlp_python", lambda settings: (Path(sys.executable), True))
    worker = env["app"].state.download_worker
    worker.pause_all(env["uid"])
    return worker


def _insert_batch(env, url: str) -> str:
    batch_id = uuid.uuid4().hex
    now = utc_now_iso()
    with db_conn(env["db_path"]) as con:
        con.execute(
            "INSERT INTO download_batches "
            "(id, owner_id, title, source_url, status, error_message, total_expected, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'expanding', '', 0, ?, ?)",
            (batch_id, env["uid"], url, url, now, now),
        )
    return batch_id


def test_profile_expansion_inserts_reels_and_posts_and_skips_existing_shortcode(env, monkeypatch):
    worker = _prepare(env, monkeypatch)
    save_user_cookies(env["settings"], env["mk"], env["uid"], COOKIE, env["tmp_path"])
    from app.config import make_private_tempdir
    from app.downloader_options import materialize_user_cookies

    cookie_dir = Path(make_private_tempdir(env["settings"], prefix="kp-bck-"))
    cookie_path = materialize_user_cookies(env["settings"], env["mk"], env["uid"], cookie_dir)
    assert cookie_path is not None

    with db_conn(env["db_path"]) as con:
        con.execute(
            "INSERT INTO media_items "
            "(id, owner_id, title, video_asset_id, thumb_asset_id, preview_asset_id, source_name, source_video_id, created_at, ingested_at) "
            "VALUES ('m1', ?, 'old', 'a', 't', 'p', 'old [R00].mp4', 'R00', ?, ?)",
            (env["uid"], utc_now_iso(), utc_now_iso()),
        )

    batch_id = _insert_batch(env, "https://www.instagram.com/some.user/")
    from app.instagram_batch import expand_instagram_batch

    expand_instagram_batch(
        worker,
        batch_id,
        env["uid"],
        "https://www.instagram.com/some.user/",
        "best",
        {"allow_playlist": True, "use_cookies": True},
        None,
        cookie_path,
    )
    with db_conn(env["db_path"]) as con:
        rows = con.execute(
            "SELECT url, status FROM download_jobs WHERE batch_id = ? ORDER BY url",
            (batch_id,),
        ).fetchall()
        batch = con.execute(
            "SELECT status, error_message FROM download_batches WHERE id = ?",
            (batch_id,),
        ).fetchone()
    urls = [r["url"] for r in rows]
    assert "https://www.instagram.com/p/R00/" not in urls
    assert "https://www.instagram.com/p/R01/" in urls
    assert "https://www.instagram.com/p/P00/" in urls
    assert batch["status"] == "ready"
    assert len(urls) == 15


def test_listing_rate_limit_with_exit_zero_fails_batch(env, monkeypatch):
    worker = _prepare(env, monkeypatch, mode="rate_zero")
    save_user_cookies(env["settings"], env["mk"], env["uid"], COOKIE, env["tmp_path"])
    from app.config import make_private_tempdir
    from app.downloader_options import materialize_user_cookies

    cookie_dir = Path(make_private_tempdir(env["settings"], prefix="kp-bck-"))
    cookie_path = materialize_user_cookies(env["settings"], env["mk"], env["uid"], cookie_dir)
    batch_id = _insert_batch(env, "https://www.instagram.com/some.user/reels/")
    from app.instagram_batch import expand_instagram_batch

    expand_instagram_batch(
        worker,
        batch_id,
        env["uid"],
        "https://www.instagram.com/some.user/reels/",
        "best",
        {"use_cookies": True},
        None,
        cookie_path,
    )
    with db_conn(env["db_path"]) as con:
        batch = con.execute(
            "SELECT status, error_message FROM download_batches WHERE id = ?",
            (batch_id,),
        ).fetchone()
    assert batch["status"] == "failed"
    assert "요청 제한" in batch["error_message"]
    assert GATE.cooldown_remaining() > 0
