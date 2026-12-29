"""Studio "미디어 추가" picker window: real-click Playwright checks.

Covers: window opens over Studio, default type filter per entry point, Ctrl multi-select,
adding 3 videos + 1 audio to the right tracks, Esc / outside click / 취소 close without
changes, double-click adds, keyboard arrows + Enter, list view, and the Library
"send to Studio" path still working.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from test_v161_d_behavior_extra import _Server, _launch

TRACKS_JS = """() => ({
  v: document.querySelectorAll('#stVideoTrackLane .st-nle-clip').length,
  a: document.querySelectorAll('#stAudioTrackLane .st-nle-audio-clip').length,
  o: document.querySelectorAll('#stOverlayTrackLane .st-nle-ov-clip').length,
})"""


def _audio(path: Path, freq: int) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=4", "-c:a", "libmp3lame", str(path)],
        check=True,
    )


def _video(path: Path, color: str) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=320x180:r=24:d=2",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )


def _photo(path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=1:duration=1", "-frames:v", "1", str(path)],
        check=True,
    )


def _seed(srv, tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    files = []
    for i, color in enumerate(("red", "green", "blue", "orange")):
        p = tmp_path / f"pick_video_{i}.mp4"
        _video(p, color)
        files.append(p)
    for i, freq in enumerate((330, 523)):
        p = tmp_path / f"pick_audio_{i}.mp3"
        _audio(p, freq)
        files.append(p)
    p = tmp_path / "pick_photo.jpg"
    _photo(p)
    files.append(p)
    with TestClient(srv.app) as client:
        r = client.post("/api/auth/login", json={"username": "tester", "password": "Password123!"})
        assert r.status_code == 200, r.text
        csrf = r.json()["csrf_token"]
        for f in files:
            with f.open("rb") as fh:
                rr = client.post("/api/media/upload", files={"file": (f.name, fh)}, headers={"X-CSRF-Token": csrf})
            assert rr.status_code in (200, 201), rr.text


def _open_empty_studio(page, base: str) -> None:
    page.goto(base)
    page.wait_for_selector("#loginUsername", timeout=10000)
    page.fill("#loginUsername", "tester")
    page.fill("#loginPassword", "Password123!")
    page.click('[data-testid="login-submit"]')
    page.wait_for_selector('#mediaGrid [data-testid="media-card"]', timeout=15000)
    page.click('[data-testid="nav-studio"]')
    page.wait_for_selector("#stProjectsListView", timeout=10000)
    page.click("#stProjListNewBtn")
    page.wait_for_selector(".st-stage-empty", timeout=10000)


def _active_kind(page) -> str:
    return page.evaluate(
        "() => { const b = document.querySelector('.stp-window [data-stp-kind].active'); return b ? b.textContent : ''; }"
    )


def _cards(page, kind_word: str):
    return page.locator(f".stp-window .media-card:has-text('{kind_word}')")


def test_picker_window_add_three_videos_and_one_audio(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        _seed(srv, tmp_path)
        browser = _launch(p)
        page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        _open_empty_studio(page, srv.base)

        page.click(".st-stage-empty .st-primary-btn")
        win = page.locator(".stp-window")
        win.wait_for(state="visible", timeout=8000)
        assert page.locator("#studioView .st-nle-shell").count() == 1, "Studio left the screen"
        box = win.bounding_box()
        assert 0.84 <= box["width"] / 1440 <= 0.91, box
        assert 0.84 <= box["height"] / 900 <= 0.91, box
        assert page.locator(".stp-title").inner_text() == "미디어 추가"
        assert _active_kind(page) == "영상", "video entry should default to the 영상 filter"
        page.wait_for_selector(".stp-window .media-card")
        assert page.locator(".stp-window .media-card").count() == 4, "영상 filter should show 4 videos"
        for loc in ("보관함", "최근", "즐겨찾기", "컬렉션", "편집본"):
            assert page.locator(".stp-loc", has_text=loc).count() >= 1, loc

        vids = page.locator(".stp-window .media-card")
        vids.nth(0).click()
        vids.nth(1).click(modifiers=["Control"])
        vids.nth(2).click(modifiers=["Control"])
        assert page.locator(".stp-summary").inner_text() == "영상 3개 선택"

        page.click('[data-stp-kind="audio"]')
        page.wait_for_function("() => document.querySelectorAll('.stp-window .media-card').length === 2", timeout=8000)
        page.locator(".stp-window .media-card").nth(0).click(modifiers=["Control"])
        assert page.locator(".stp-summary").inner_text() == "영상 3개, 오디오 1개 선택"
        assert page.locator(".stp-add").inner_text() == "추가 (4)"

        page.click('[data-stp-view="list"]')
        page.wait_for_selector(".stp-list .stp-row[data-media-id]", timeout=5000)
        assert "오디오 1개 선택" in page.locator(".stp-summary").inner_text(), "selection lost when switching view"

        page.click(".stp-add")
        page.wait_for_selector(".stp-window", state="detached", timeout=5000)
        page.wait_for_function("() => document.querySelectorAll('#stVideoTrackLane .st-nle-clip').length === 3", timeout=8000)
        tracks = page.evaluate(TRACKS_JS)
        assert tracks["v"] == 3 and tracks["a"] == 1, tracks
        assert errors == [], errors
        browser.close()


def test_picker_close_paths_do_not_change_studio_and_audio_prefilter(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        _seed(srv, tmp_path)
        browser = _launch(p)
        page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        _open_empty_studio(page, srv.base)
        before = page.evaluate(TRACKS_JS)

        # Esc
        page.click(".st-stage-empty .st-primary-btn")
        page.wait_for_selector(".stp-window .media-card")
        page.locator(".stp-window .media-card").first.click()
        page.keyboard.press("Escape")
        page.wait_for_selector(".stp-window", state="detached", timeout=5000)
        assert page.evaluate(TRACKS_JS) == before

        # Outside click on the dimmed backdrop
        page.click(".st-stage-empty .st-primary-btn")
        page.wait_for_selector(".stp-window .media-card")
        page.locator(".stp-window .media-card").first.click()
        page.mouse.click(5, 450)
        page.wait_for_selector(".stp-window", state="detached", timeout=5000)
        assert page.evaluate(TRACKS_JS) == before

        # 취소 button
        page.click(".st-stage-empty .st-primary-btn")
        page.wait_for_selector(".stp-window .media-card")
        page.click(".stp-cancel")
        page.wait_for_selector(".stp-window", state="detached", timeout=5000)
        assert page.evaluate(TRACKS_JS) == before

        # Audio track entry pre-filters to audio; double-click adds to the audio track.
        page.click("#stAudioTrackLane .st-nle-audio-empty")
        page.wait_for_selector(".stp-window .media-card")
        assert _active_kind(page) == "오디오"
        page.locator(".stp-window .media-card").first.dblclick()
        page.wait_for_selector(".stp-window", state="detached", timeout=5000)
        page.wait_for_function("() => document.querySelectorAll('#stAudioTrackLane .st-nle-audio-clip').length === 1", timeout=8000)
        tracks = page.evaluate(TRACKS_JS)
        assert tracks["v"] == 0 and tracks["a"] == 1, tracks

        # Keyboard: arrows move, Enter adds the focused/selected item.
        page.click("#stVideoTrackEmpty") if page.locator("#stVideoTrackEmpty").count() else page.click(".st-stage-empty .st-primary-btn")
        page.wait_for_selector(".stp-window .media-card")
        assert _active_kind(page) == "영상"
        page.keyboard.press("ArrowRight")
        page.keyboard.press("Enter")
        page.wait_for_selector(".stp-window", state="detached", timeout=5000)
        page.wait_for_function("() => document.querySelectorAll('#stVideoTrackLane .st-nle-clip').length === 1", timeout=8000)
        browser.close()


def test_library_send_to_studio_still_works(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        _seed(srv, tmp_path)
        browser = _launch(p)
        page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        page.goto(srv.base)
        page.fill("#loginUsername", "tester")
        page.fill("#loginPassword", "Password123!")
        page.click('[data-testid="login-submit"]')
        page.wait_for_selector('#mediaGrid [data-testid="media-card"]', timeout=15000)
        cards = page.locator("#mediaGrid .media-card:not(.is-audio)")
        for i in range(2):
            cards.nth(i).hover()
            cards.nth(i).locator(".card-select-btn").click()
        page.click('[data-testid="btn-bulkstudio"]')
        page.wait_for_selector("#stVideoTrackLane", timeout=10000)
        page.wait_for_function("() => document.querySelectorAll('#stVideoTrackLane .st-nle-clip').length >= 1", timeout=8000)
        assert page.locator(".stp-window").count() == 0
        browser.close()
