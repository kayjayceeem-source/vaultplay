"""Real clicks for Instagram profile paste, cookie upload, and missing-cookie error."""
from __future__ import annotations

import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify119_downloads import download_env
from verify119_helpers import db_rows, wait_until

FAKE = Path(__file__).resolve().parent / "instagram_fake_guard.py"
COOKIE = (
    "# Netscape HTTP Cookie File\n"
    ".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tsynthetic-session\n"
)


def _mock_listing(monkeypatch):
    import app.instagram_batch as batch
    from app.instagram_limits import GATE

    # The cooldown is process-wide. An earlier rate-limit test must not pause this one.
    GATE._cooldown_until = 0.0
    GATE._cooldown_reason = ""
    GATE._busy = False
    GATE._last_end = 0.0
    GATE._pace = (0.0, 0.0)

    def fake_command(python_path, section, username, cookie_path):
        return [sys.executable, str(FAKE), "--section", section, "--mode", "ok"]

    monkeypatch.setattr(batch, "build_listing_command", fake_command)
    monkeypatch.setattr(batch, "resolve_ytdlp_python", lambda settings: (Path(sys.executable), True))


def _paste_profile(env, url: str):
    env.open_downloads()
    env.page.locator("#dlTabUrl").fill(url)
    env.page.locator('[data-testid="download-submit"]').click()


def test_profile_link_click_shows_batch_card_and_children(tmp_path, monkeypatch):
    _mock_listing(monkeypatch)
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(COOKIE, encoding="utf-8")
    with download_env(tmp_path) as env:
        page = env.page
        env.open_downloads()
        page.locator('[data-testid="btn-dltabmoretoggle"]').click()
        assert page.locator("#dlTabUseCookies").count() == 0
        page.locator("#dlTabCookiesInput").set_input_files(str(cookie_file))
        wait_until(page, lambda: "Instagram 쿠키 저장됨" in page.locator("#dlTabCookiesStatus").inner_text(), what="cookie stored")

        _paste_profile(env, "https://www.instagram.com/some.user/")
        card = page.locator("#dlBatchList .dl-batch-card")
        card.wait_for(state="visible", timeout=15000)
        wait_until(
            page,
            lambda: db_rows(env.srv, "SELECT COUNT(*) AS c FROM download_jobs WHERE batch_id IS NOT NULL")[0]["c"] >= 1,
            timeout=20,
            what="profile children inserted",
        )
        card.locator(".dl-batch-toggle").click()
        items = card.locator(".dl-batch-items .dl-job-row")
        items.first.wait_for(state="visible", timeout=10000)
        assert items.count() >= 1
        assert page.locator("#dlTabUseCookies").count() == 0


def test_instagram_profile_without_cookies_shows_plain_error(tmp_path, monkeypatch):
    _mock_listing(monkeypatch)
    with download_env(tmp_path) as env:
        page = env.page
        _paste_profile(env, "https://www.instagram.com/some.user/")
        card = page.locator("#dlBatchList .dl-batch-card")
        card.wait_for(state="visible", timeout=15000)
        wait_until(
            page,
            lambda: "인스타 로그인 쿠키가 필요해요" in card.inner_text(),
            timeout=20,
            what="plain cookie error",
        )
        text = card.inner_text()
        assert "gallery-dl" not in text
        assert "yt-dlp" not in text
        assert "cookies.txt 사용" not in text
