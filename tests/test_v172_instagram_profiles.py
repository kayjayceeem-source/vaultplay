"""Instagram profile listing, pacing, and shortcode dedupe on synthetic fixtures."""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from app.db import db_conn, init_db
from app.downloader_engine import canonical_download_url
from app.instagram_limits import InstagramGate
from app.instagram_listing import (
    canonical_post_url,
    cookies_have_sessionid,
    filter_instagram_cookies,
    instagram_shortcode,
    parse_instagram_profile,
    parse_listing_line,
)


def test_profile_urls_and_shortcodes():
    assert parse_instagram_profile("https://www.instagram.com/some.user/") == {
        "username": "some.user",
        "section": "profile",
    }
    assert parse_instagram_profile("https://instagram.com/some.user/reels/")["section"] == "reels"
    assert parse_instagram_profile("https://www.instagram.com/p/AbC123/") is None
    assert parse_instagram_profile("https://www.instagram.com/reel/AbC123/") is None
    assert instagram_shortcode("https://www.instagram.com/p/AbC123/") == "AbC123"
    assert instagram_shortcode("https://www.instagram.com/reel/AbC123/") == "AbC123"
    assert instagram_shortcode("https://www.instagram.com/tv/AbC123/") == "AbC123"
    assert instagram_shortcode("https://www.instagram.com/some.user/reel/AbC123/") == "AbC123"
    assert canonical_download_url("https://www.instagram.com/reel/AbC123/") == "instagram:AbC123"
    assert canonical_download_url("https://www.instagram.com/p/AbC123/") == "instagram:AbC123"
    assert canonical_download_url("https://www.instagram.com/tv/AbC123/") == "instagram:AbC123"
    assert canonical_post_url("AbC123") == "https://www.instagram.com/p/AbC123/"


def test_cookie_filter_keeps_instagram_session_only():
    raw = (
        "# Netscape HTTP Cookie File\n"
        ".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tsynthetic-session\n"
        "#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t2147483647\tcsrftoken\tabc\n"
        ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tyoutube-secret\n"
    ).encode()
    filtered = filter_instagram_cookies(raw)
    text = filtered.decode()
    assert "synthetic-session" in text
    assert "csrftoken" in text
    assert "youtube-secret" not in text
    assert cookies_have_sessionid(filtered)
    assert not cookies_have_sessionid(b"# Netscape HTTP Cookie File\n")


def test_error_record_is_detected_even_when_exit_code_is_zero():
    record = parse_listing_line(json.dumps({"type": "error", "category": "rate_limit"}))
    assert record is not None
    assert record["category"] == "rate_limit"


def test_gate_allows_one_instagram_operation_and_honors_cooldown():
    now = {"t": 100.0}
    gate = InstagramGate(
        pace=(0.0, 0.0),
        clock=lambda: now["t"],
        sleeper=lambda _s: None,
        wall_clock=lambda: now["t"],
    )
    assert gate.acquire()
    assert gate._busy is True
    gate.release()
    gate.note_block("rate_limit", seconds=30)
    assert gate.acquire() is False
    assert gate.cooldown_reason() == "rate_limit"
    now["t"] += 31
    assert gate.acquire()
    gate.release()


def _write_fake_gallery(root: Path) -> None:
    pkg = root / "gallery_dl"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "config.py").write_text(
        "def clear():\n    pass\n"
        "def set(*_a, **_k):\n    pass\n"
    )
    (pkg / "extractor.py").write_text(
        '''
class Api:
    def __init__(self):
        self.detail_calls = 0

    def user_reels(self, handle):
        for i in range(3):
            yield {"media": {"code": f"Reel{i}", "product_type": "clips"}}

    def user_feed(self, handle):
        yield {"code": "PostA", "media_type": 2}
        yield {"code": "PhotoB", "media_type": 1}

    def media(self, code):
        self.detail_calls += 1
        raise AssertionError("per-reel detail request")


class Extr:
    def __init__(self):
        self.item = "some.user"
        self.api = Api()
        self._logged_in = True

    def initialize(self):
        pass

    def login(self):
        pass


def find(url):
    return Extr()
'''
    )


def test_guard_lists_codes_without_detail_requests(tmp_path: Path):
    fake = tmp_path / "fake"
    fake.mkdir()
    _write_fake_gallery(fake)
    guard = Path(__file__).resolve().parents[1] / "app" / "gallerydl_guard.py"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(fake)
    import subprocess

    proc = subprocess.run(
        [sys.executable, str(guard), "--section", "reels", "--url", "https://www.instagram.com/some.user/reels/"],
        input="",
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    records = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    codes = [r["code"] for r in records if r.get("type") == "item"]
    assert codes == ["Reel0", "Reel1", "Reel2"]
    assert any(r.get("type") == "done" for r in records)


def test_schema_has_instagram_media_sources(tmp_path: Path):
    db = tmp_path / "schema.db"
    init_db(db)
    with db_conn(db) as con:
        names = {r["name"] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "instagram_media_sources" in names
