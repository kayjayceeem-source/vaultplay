"""Headless browser tests for quick-download defaults and cookie drop/paste."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from app.downloader_options import user_cookies_path
from verify119_downloads import download_env, unique_video_bytes
from verify119_helpers import db_rows, nav

SECRET = "synthetic-cookie-value-do-not-display"
EXPIRY = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) + timedelta(days=90)
EXPIRY_TEXT = f"{EXPIRY.year}-{EXPIRY.month:02d}-{EXPIRY.day:02d}"


def cookies(domain: str) -> str:
    return (
        "# Netscape HTTP Cookie File\n"
        f".{domain}\tTRUE\t/\tTRUE\t{int(EXPIRY.timestamp())}\tSID\t{SECRET}\n"
    )


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("VAULTPLAY_YTDLP_PYTHON", str(tmp_path / "ytdlp-venv" / "bin" / "python"))
    monkeypatch.setenv("VAULTPLAY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("VAULTPLAY_VAULT_DIR", str(tmp_path / "vault"))
    with download_env(tmp_path) as e:
        e.page.route(
            lambda url: not url.startswith(e.srv.base) and not url.startswith(("data:", "blob:")),
            lambda route: route.abort(),
        )
        settings = e.srv.app.state.settings
        assert str(settings.db_path).startswith(str(tmp_path))
        assert str(settings.vault_dir).startswith(str(tmp_path))
        e.posts = []
        e.page.on(
            "request",
            lambda r: e.posts.append(r.url[len(e.srv.base):])
            if r.method == "POST" and r.url.startswith(e.srv.base) else None,
        )
        yield e


def drop(page, selector: str, data: bytes, name: str, mime: str) -> None:
    page.locator(selector).evaluate(
        """(target, f) => {
          const bytes = Uint8Array.from(atob(f.data), c => c.charCodeAt(0));
          const dt = new DataTransfer();
          dt.items.add(new File([bytes], f.name, {type: f.mime}));
          for (const type of ['dragenter', 'dragover', 'drop']) {
            target.dispatchEvent(new DragEvent(type, {
              bubbles: true, cancelable: true, composed: true, dataTransfer: dt
            }));
          }
        }""",
        {"data": base64.b64encode(data).decode(), "name": name, "mime": mime},
    )


def cookie_posts(e):
    return [p for p in e.posts if p == "/api/downloads/cookies"]


def cookie_state(e):
    r = e.page.request.get(e.srv.base + "/api/downloads/cookies")
    assert r.ok
    assert SECRET not in r.text()
    return r.json()


def is_cookie_upload(response):
    return response.url.endswith("/api/downloads/cookies") and response.request.method == "POST"


def test_quick_download_defaults_to_best_and_sends_best(env):
    page = env.page
    url = env.dl.add(youtube=True)
    page.locator("#quickDownloadBtn").click()
    popup = page.locator("#quickDownloadPopover")
    expect(popup).to_be_visible()
    selected = popup.locator(".quick-dl-preset.active")
    expect(selected).to_have_count(1)
    expect(selected).to_have_attribute("data-dl-preset", "best")
    expect(selected).to_contain_text("최고")

    popup.locator("#quickDlUrl").fill(url)
    with page.expect_response(
        lambda r: r.request.method == "POST"
        and r.url.split("?")[0].endswith(("/api/downloads", "/api/downloads/batch"))
    ) as response:
        popup.locator("#quickDlStartBtn").click()
    assert response.value.ok, response.value.text()
    assert response.value.request.post_data_json["preset"] == "best"
    rows = db_rows(env.srv, "SELECT preset FROM download_jobs WHERE url = ?", (url,))
    assert [r["preset"] for r in rows] == ["best"]
    env.wait_status([url], "done")


def test_quick_download_click_before_downloads_load_opens_when_ready(env):
    page = env.page
    held = []
    holding = True
    pattern = "**/static/downloads.js*"

    def hold(route):
        if holding:
            held.append(route)
        else:
            route.continue_()

    page.route(pattern, hold)
    page.reload(wait_until="domcontentloaded")
    page.locator("#appShell").wait_for(state="visible", timeout=15000)
    button = page.locator("#quickDownloadBtn")
    popup = page.locator("#quickDownloadPopover")
    button.click()
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)
    assert held
    expect(popup).to_be_hidden()

    holding = False
    for route in held:
        route.continue_()
    expect(popup).to_be_visible()
    expect(popup.locator(".quick-dl-preset.active")).to_have_attribute("data-dl-preset", "best")

    # Once loaded, the normal toggle still opens and closes exactly once per click.
    button.click()
    expect(popup).to_be_hidden()
    button.click()
    expect(popup).to_be_visible()


def test_download_submitted_before_downloads_load_starts_once_ready(env):
    page = env.page
    urls = [env.dl.add(), env.dl.add()]
    held = []
    holding = True

    def hold(route):
        if holding:
            held.append(route)
        else:
            route.continue_()

    page.route("**/static/downloads.js*", hold)
    page.reload(wait_until="domcontentloaded")
    page.locator("#appShell").wait_for(state="visible", timeout=15000)
    env.open_downloads()
    page.locator("#dlTabUrl").fill("\n".join(urls))
    page.locator('[data-testid="download-submit"]').click()
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)
    assert held
    assert env.jobs() == []

    holding = False
    for route in held:
        route.continue_()
    env.wait_status(urls, "done")
    assert len(env.jobs()) == 2
    assert db_rows(env.srv, "SELECT COUNT(*) AS n FROM download_jobs")[0]["n"] == 2


@pytest.mark.parametrize("location", ["#mediaGrid", "#studioView", "#downloadsView"])
def test_cookie_file_dropped_anywhere_is_detected_by_content(env, location, caplog):
    page = env.page
    views = {"#mediaGrid": "nav-library", "#studioView": "nav-studio", "#downloadsView": "nav-downloads"}
    nav(page, views[location])
    page.locator(location).wait_for(state="attached")

    # Detection must follow content, whatever the file is called.
    with page.expect_response(is_cookie_upload) as response:
        drop(page, location, cookies("youtube.com").encode(), "export.dat", "")
    assert response.value.ok, response.value.text()
    expect(page.locator(".toast", has_text="YouTube 쿠키 저장됨")).to_contain_text(EXPIRY_TEXT)
    expect(page.locator("#dlTabCookiesStatus")).to_have_text(f"YouTube 쿠키 저장됨 · {EXPIRY_TEXT}까지")

    state = cookie_state(env)
    assert state["has_cookies"] is True
    assert [s["site"] for s in state["sites"]] == ["YouTube"]
    owner = db_rows(env.srv, "SELECT id FROM users WHERE username = 'tester'")[0]["id"]
    stored = user_cookies_path(env.srv.app.state.settings, owner)
    assert stored.is_file()
    assert SECRET.encode() not in stored.read_bytes()

    env.open_downloads()
    status = page.locator("#dlTabCookiesStatus")
    expect(status).to_contain_text("YouTube")
    expect(status).to_contain_text(EXPIRY_TEXT)
    page.reload()
    env.open_downloads()
    expect(status).to_contain_text("YouTube")
    expect(status).to_contain_text(EXPIRY_TEXT)
    assert cookie_posts(env) == ["/api/downloads/cookies"]
    assert SECRET not in page.locator("body").inner_text()
    assert SECRET not in caplog.text


def test_pasted_cookie_text_uploads_and_normal_paste_still_works(env):
    page = env.page
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=env.srv.base)
    page.locator("#quickDownloadBtn").click()
    field = page.locator("#quickDlUrl")
    field.click()

    page.evaluate("text => navigator.clipboard.writeText(text)", "https://example.com/video")
    page.keyboard.press("Control+V")
    expect(field).to_have_value("https://example.com/video")
    assert cookie_posts(env) == []

    page.evaluate("text => navigator.clipboard.writeText(text)", cookies("instagram.com"))
    with page.expect_response(is_cookie_upload) as response:
        page.keyboard.press("Control+V")
    assert response.value.ok, response.value.text()
    expect(field).to_have_value("https://example.com/video")
    expect(page.locator(".toast", has_text="Instagram 쿠키 저장됨")).to_contain_text(EXPIRY_TEXT)
    expect(page.locator("#dlTabCookiesStatus")).to_have_text(f"Instagram 쿠키 저장됨 · {EXPIRY_TEXT}까지")
    assert [s["site"] for s in cookie_state(env)["sites"]] == ["Instagram"]

    page.locator("#quickDlCloseBtn").click()
    env.open_downloads()
    expect(page.locator("#dlTabCookiesStatus")).to_contain_text("Instagram")
    expect(page.locator("#dlTabCookiesStatus")).to_contain_text(EXPIRY_TEXT)
    assert len(cookie_posts(env)) == 1
    assert SECRET not in page.locator("body").inner_text()


def test_non_cookie_drop_preserves_studio_media_upload(env):
    page = env.page
    nav(page, "nav-studio")
    page.locator("#studioView").wait_for(state="visible")

    # A file named cookies.txt is not a cookie file unless its content says so.
    drop(page, "#studioView", b"ordinary notes, not credentials\n", "cookies.txt", "text/plain")
    expect(page.locator(".toast", has_text="업로드할 영상·사진이 없습니다")).to_be_visible()
    assert cookie_posts(env) == []
    assert cookie_state(env)["has_cookies"] is False
    assert db_rows(env.srv, "SELECT COUNT(*) AS n FROM media_items")[0]["n"] == 0

    page.evaluate("""() => {
      window.__mediaDrops = 0;
      window.addEventListener('drop', e => {
        if ([...e.dataTransfer.files].some(f => f.type === 'video/mp4')) window.__mediaDrops++;
      });
    }""")
    drop(page, "#studioView", unique_video_bytes(), "studio-sample.mp4", "video/mp4")
    from verify119_helpers import wait_until
    wait_until(
        page,
        lambda: db_rows(env.srv, "SELECT COUNT(*) AS n FROM media_items")[0]["n"] == 1,
        timeout=15,
        what="Studio media drop stored in the library",
    )
    assert page.evaluate("() => window.__mediaDrops") == 1
    assert cookie_posts(env) == []
    assert cookie_state(env)["has_cookies"] is False
