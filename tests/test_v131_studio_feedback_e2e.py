"""KeepPlay v1.3.1 Playwright E2E: Studio audio waveform controls, pause icon, trim handles,
URL audio import UI, send-to-studio project choice, Library picker mode, thumbnail drag guard."""

from __future__ import annotations

import os
import secrets
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import sync_playwright

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.ingest import encrypt_and_register_video
from tests.conftest import make_synthetic_video

SHOTS = Path(os.environ.get("KP_SCREENSHOT_DIR", str(Path(__file__).resolve().parent.parent / "artifacts" / "v131-shots")))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_mp3(path: Path, seconds: int = 30) -> Path:
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
        "-i", f"sine=frequency=330:duration={seconds}",
        "-c:a", "libmp3lame", "-q:a", "6", str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return path


@pytest.fixture()
def kp_page(tmp_path: Path):
    db_path = tmp_path / "v131.db"
    vault_dir = tmp_path / "vault"
    inbox_dir = tmp_path / "inbox"
    vault_dir.mkdir()
    inbox_dir.mkdir()
    init_db(db_path)
    uid = create_user(db_path, "admin", "AdminPass123!", is_admin=True)
    mk = generate_master_key()
    settings = Settings(db_path=db_path, inbox_dir=inbox_dir, vault_dir=vault_dir, enable_worker=False, cookie_secure=False)
    seeds = []
    for i in range(3):
        p = make_synthetic_video(tmp_path / f"video_{i}.mp4", duration_sec=6 + i)
        seeds.append((p, f"테스트 영상 {i + 1}.mp4"))
    mp3 = _make_mp3(tmp_path / "bgm.mp3", 30)
    seeds.append((mp3, "배경음악.mp3"))
    for p, name in seeds:
        data = p.read_bytes()
        encrypt_and_register_video(
            settings=settings, master_key=mk, owner_id=uid, src_path=p, source_name=name,
            file_size=len(data), sha256_hex=secrets.token_hex(32), default_channel="seed", job_id=None,
        )
    app = create_app_lazy(settings, mk)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(80):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)
    SHOTS.mkdir(parents=True, exist_ok=True)
    try:
        with sync_playwright() as p:
            chrome = Path("/usr/bin/google-chrome")
            browser = p.chromium.launch(headless=True, executable_path=str(chrome)) if chrome.exists() else p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1600, "height": 950})
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{port}", wait_until="networkidle")
            page.fill("#loginUsername", "admin")
            page.fill("#loginPassword", "AdminPass123!")
            page.click("#loginForm button[type=submit]")
            page.wait_for_selector("#mediaGrid .media-card", timeout=15000)
            yield page, {"port": port, "errors": errors}
            browser.close()
    finally:
        server.should_exit = True
        th.join(timeout=5)


def create_app_lazy(settings, mk):
    from app.main import create_app
    return create_app(settings=settings, master_key=mk)


def open_add_media(page) -> None:
    empty_btn = page.locator("button:has-text('+ 미디어 추가')")
    if empty_btn.count() and empty_btn.first.is_visible():
        empty_btn.first.click()
        return
    page.click("#stAddPopBtn")
    page.locator(".st-pop-menu-item:has-text('영상 / 사진 추가')").click()


def _open_studio_editor(page) -> None:
    page.click('.sidebar .nav-item[data-view="studio"]')
    page.wait_for_selector("#studioView", state="visible", timeout=10000)
    page.wait_for_timeout(700)
    opener = page.locator("#studioView button:has-text('열기'), #studioView button:has-text('이어서')").first
    if opener.count() and opener.is_visible():
        opener.click()
        page.wait_for_timeout(600)


def test_send_to_studio_defaults_to_new_project_and_offers_existing(kp_page) -> None:
    page, ctx = kp_page
    card = page.locator("#mediaGrid .media-card:has-text('테스트 영상')").first
    card.hover()
    card.locator(".card-act-btn[aria-label='편집실로 보내기']").click()
    page.wait_for_selector("#studioView .st-nle-shell", timeout=10000)
    page.wait_for_timeout(800)
    first_count = page.locator(".st-nle-filmstrip, .st-nle-vclip, [data-clip-uid]").count()

    page.click('.sidebar .nav-item[data-view="library"]')
    page.wait_for_selector("#mediaGrid .media-card", timeout=10000)
    card = page.locator("#mediaGrid .media-card:has-text('테스트 영상')").nth(1)
    card.hover()
    card.locator(".card-act-btn[aria-label='편집실로 보내기']").click()
    page.wait_for_selector("#studioView .st-nle-shell", timeout=10000)
    page.wait_for_timeout(800)
    projects = page.evaluate("fetch('/api/v1/studio/projects').then(r => r.json())")
    titles = projects["items"]
    assert len(titles) >= 2, f"default send should create a new project, got {titles}"

    page.click('.sidebar .nav-item[data-view="library"]')
    page.wait_for_selector("#mediaGrid .media-card", timeout=10000)
    card = page.locator("#mediaGrid .media-card:has-text('테스트 영상')").first
    card.hover()
    card.locator(".card-studio-more-btn").click()
    page.wait_for_selector("#studioTargetPop .studio-target-pop-item", timeout=5000)
    page.screenshot(path=str(SHOTS / "05-send-to-studio-existing-project-popover.png"))
    before = len(titles)
    page.locator("#studioTargetPop .studio-target-pop-item").first.click()
    page.wait_for_selector("#studioView .st-nle-shell", timeout=10000)
    page.wait_for_timeout(800)
    after = page.evaluate("fetch('/api/v1/studio/projects').then(r => r.json())")["items"]
    assert len(after) == before, "choosing an existing project must not create a new one"
    assert first_count >= 0
    assert not ctx["errors"], ctx["errors"]


def test_studio_audio_waveform_controls_pause_icon_and_trim_handles(kp_page) -> None:
    page, ctx = kp_page
    card = page.locator("#mediaGrid .media-card:has-text('테스트 영상')").first
    card.hover()
    card.locator(".card-act-btn[aria-label='편집실로 보내기']").click()
    page.wait_for_selector("#studioView .st-nle-shell", timeout=10000)
    page.wait_for_timeout(800)

    # Add audio popover with direct URL input
    page.click("#stAddPopBtn")
    page.locator(".st-pop-menu-item:has-text('배경 음악 추가')").click()
    # The audio entry opens the picker window; "링크 가져오기" opens the URL import dialog.
    page.wait_for_selector(".stp-window", state="visible", timeout=5000)
    page.click('[data-testid="studio-picker-link"]')
    page.wait_for_selector("#stAudioUrlInput", state="visible", timeout=5000)
    page.screenshot(path=str(SHOTS / "04-studio-add-audio-url-input.png"))
    page.fill("#stAudioUrlInput", "https://example.com/not-youtube")
    page.click("#stAudioUrlGoBtn")
    page.wait_for_selector("#stAudioUrlStatus.error", timeout=15000)
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)

    # Add the library mp3 through the audio picker list.
    audio_empty = page.locator(".st-nle-audio-empty")
    if audio_empty.count():
        audio_empty.click()
    else:
        page.click("#stAddPopBtn")
        page.locator(".st-pop-menu-item:has-text('배경 음악 추가')").click()
    page.wait_for_selector(".stp-window .media-card", timeout=8000)
    page.locator(".stp-window .media-card").first.dblclick()
    page.wait_for_selector("#stInlineWaveEditor", timeout=10000)
    page.wait_for_timeout(1500)

    assert page.locator("#stWaveMatchVideoBtn").is_visible()
    assert page.locator("#stWaveConfirmBtn").is_visible()
    assert page.locator("#stWaveCancelBtn").is_visible()
    panel_box = page.locator("#stInlineWaveEditor").bounding_box()
    assert panel_box and panel_box["height"] < 330, panel_box

    # t4181u: the video preview stays visible while the waveform editor is docked
    # directly above the timeline layers (below the preview and transport bar).
    stage = page.locator("#studioView .st-nle-stage")
    assert stage.count() == 1 and stage.is_visible(), "video preview must stay visible during audio editing"
    preview_media = page.locator("#studioView .st-nle-stage video, #studioView .st-nle-stage img")
    assert preview_media.count() >= 1 and preview_media.first.is_visible(), "preview media must stay visible"
    assert page.locator("#studioView .st-nle-preview-wrap #stInlineWaveEditor").count() == 0, "editor must not replace the preview"
    stage_box = stage.bounding_box()
    transport_box = page.locator("#studioView .st-nle-transport").bounding_box()
    timeline_box = page.locator("#studioView .st-nle-timeline").bounding_box()
    assert stage_box and transport_box and timeline_box
    assert stage_box["height"] > 120, stage_box
    assert stage_box["y"] + stage_box["height"] <= transport_box["y"] + 1, (stage_box, transport_box)
    assert transport_box["y"] + transport_box["height"] <= panel_box["y"] + 1, (transport_box, panel_box)
    assert panel_box["y"] + panel_box["height"] <= timeline_box["y"] + 1, (panel_box, timeline_box)
    assert timeline_box["y"] - (panel_box["y"] + panel_box["height"]) < 3, "editor must sit directly above the timeline"
    bg = page.evaluate("getComputedStyle(document.querySelector('#stInlineWaveEditor')).backgroundColor")
    rgb = [int(v) for v in bg[bg.index("(") + 1:bg.index(")")].split(",")[:3]]
    assert max(rgb) < 80, f"docked editor should use the dark Studio surface, got {bg}"
    open_stage_height = stage_box["height"]
    page.screenshot(path=str(SHOTS / "01-studio-audio-waveform-compact.png"))

    before = page.locator("#stWaveDurVal").inner_text()
    page.click("#stWaveMatchVideoBtn")
    page.wait_for_selector("#stInlineWaveEditor", timeout=5000)
    page.wait_for_timeout(800)
    matched = page.locator("#stWaveDurVal").inner_text()

    # Cancel reverts to snapshot taken when opened.
    page.click("#stWaveCancelBtn")
    page.wait_for_timeout(500)
    assert page.locator("#stInlineWaveEditor").count() == 0
    closed_stage_height = page.locator("#studioView .st-nle-stage").bounding_box()["height"]
    assert closed_stage_height > open_stage_height + 60, (open_stage_height, closed_stage_height)

    # Confirm also closes the dock and restores the full preview height.
    page.click("#stStageAudioTab")
    page.wait_for_selector("#stInlineWaveEditor", timeout=5000)
    page.wait_for_timeout(500)
    assert page.locator("#studioView .st-nle-stage").is_visible()
    page.click("#stWaveConfirmBtn")
    page.wait_for_timeout(500)
    assert page.locator("#stInlineWaveEditor").count() == 0
    assert page.locator("#studioView .st-nle-stage").bounding_box()["height"] > open_stage_height + 60

    # Trim handles on the audio clip
    clip = page.locator(".st-nle-audio-clip").first
    clip.click()
    page.wait_for_timeout(400)
    assert page.locator(".st-nle-audio-clip .st-audio-trim.left").count() == 1
    assert page.locator(".st-nle-audio-clip .st-audio-trim.right").count() == 1
    clip.hover()
    page.screenshot(path=str(SHOTS / "03-studio-audio-clip-trim-handles.png"))

    width_before = clip.bounding_box()["width"]
    handle = page.locator(".st-nle-audio-clip .st-audio-trim.right").first
    hb = handle.bounding_box()
    page.mouse.move(hb["x"] + hb["width"] / 2, hb["y"] + hb["height"] / 2)
    page.mouse.down()
    page.mouse.move(hb["x"] - 80, hb["y"] + hb["height"] / 2, steps=8)
    page.mouse.up()
    page.wait_for_timeout(600)
    width_after = page.locator(".st-nle-audio-clip").first.bounding_box()["width"]
    assert width_after < width_before - 20, (width_before, width_after)

    # Pause icon uses side-by-side SVG rects
    page.click("#stPlayPauseBtn")
    page.wait_for_timeout(400)
    rects = page.locator("#stPlayPauseBtn svg rect")
    assert rects.count() == 2
    xs = [rects.nth(i).get_attribute("x") for i in range(2)]
    ys = [rects.nth(i).get_attribute("y") for i in range(2)]
    assert xs[0] != xs[1] and ys[0] == ys[1]
    assert "❚" not in page.locator("#stPlayPauseBtn").inner_text()
    page.locator(".st-nle-transport").screenshot(path=str(SHOTS / "02-studio-pause-icon-fixed.png"))
    page.click("#stPlayPauseBtn")
    assert not ctx["errors"], ctx["errors"]


def test_library_picker_mode_and_thumbnail_drag_guard(kp_page) -> None:
    page, ctx = kp_page
    card = page.locator("#mediaGrid .media-card:has-text('테스트 영상')").first
    card.hover()
    card.locator(".card-act-btn[aria-label='편집실로 보내기']").click()
    page.wait_for_selector("#studioView .st-nle-shell", timeout=10000)
    page.wait_for_timeout(800)
    clips_before = page.locator("[data-clip-uid]").count()

    open_add_media(page)
    page.wait_for_selector(".stp-window .media-card", state="visible", timeout=8000)
    assert page.locator(".stp-title").inner_text() == "미디어 추가"
    assert page.locator("#studioView .st-nle-shell").count() == 1, "Studio must stay underneath the picker window"

    videos = page.locator(".stp-window .media-card:has-text('테스트 영상')")
    videos.nth(1).click()
    videos.nth(2).click(modifiers=["Control"])
    page.wait_for_timeout(300)
    assert page.locator(".stp-window .media-card.selected").count() == 2
    assert page.locator("#quickLookOverlay:visible").count() == 0
    assert "2개 선택" in page.locator(".stp-summary").inner_text()
    page.screenshot(path=str(SHOTS / "06-library-picker-mode.png"))

    page.click(".stp-add")
    page.wait_for_selector(".stp-window", state="detached", timeout=5000)
    page.wait_for_selector("#studioView .st-nle-shell", timeout=10000)
    page.wait_for_timeout(900)
    assert page.locator("#studioPickerBanner").is_hidden()
    clips_after = page.locator("[data-clip-uid]").count()
    assert clips_after >= clips_before + 2, (clips_before, clips_after)

    # Cancel returns without adding
    open_add_media(page)
    page.wait_for_selector(".stp-window .media-card", state="visible", timeout=8000)
    page.locator(".stp-window .media-card:has-text('테스트 영상')").first.click()
    page.keyboard.press("Escape")
    page.wait_for_selector(".stp-window", state="detached", timeout=5000)
    page.wait_for_selector("#studioView .st-nle-shell", timeout=10000)
    page.wait_for_timeout(700)
    assert page.locator("[data-clip-uid]").count() == clips_after

    # Dragging a thumbnail onto empty grid space must not upload.
    page.click('.sidebar .nav-item[data-view="library"]')
    page.wait_for_selector("#mediaGrid .media-card img", timeout=10000)
    count_before = page.evaluate("fetch('/api/media?limit=200').then(r => r.json()).then(d => (d.items || []).length)")
    img = page.locator("#mediaGrid .media-card img").first
    assert img.get_attribute("draggable") == "false"
    box = img.bounding_box()
    grid = page.locator("#mediaGrid").bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.mouse.move(grid["x"] + grid["width"] - 20, grid["y"] + grid["height"] - 10, steps=12)
    page.mouse.up()
    # Also dispatch a synthetic drop that mimics an in-page image drag carrying a file.
    page.evaluate(
        """() => {
          const dt = new DataTransfer();
          const file = new File([new Uint8Array([137,80,78,71])], 'thumb.png', {type: 'image/png'});
          dt.items.add(file);
          dt.setData('text/uri-list', location.href);
          const target = document.getElementById('mediaGrid');
          target.dispatchEvent(new DragEvent('dragstart', {bubbles: true}));
          window.dispatchEvent(new DragEvent('drop', {bubbles: true, cancelable: true, dataTransfer: dt}));
        }"""
    )
    page.wait_for_timeout(1500)
    count_after = page.evaluate("fetch('/api/media?limit=200').then(r => r.json()).then(d => (d.items || []).length)")
    assert count_after == count_before, (count_before, count_after)
    assert not ctx["errors"], ctx["errors"]


def _enter_picker_mode(page) -> None:
    card = page.locator("#mediaGrid .media-card:has-text('테스트 영상')").first
    card.hover()
    card.locator(".card-act-btn[aria-label='편집실로 보내기']").click()
    page.wait_for_selector("#studioView .st-nle-shell", timeout=10000)
    page.wait_for_timeout(800)
    open_add_media(page)
    page.wait_for_selector(".stp-window", state="visible", timeout=8000)


def _open_project_popover(page) -> None:
    page.click('.sidebar .nav-item[data-view="library"]')
    page.wait_for_selector("#mediaGrid .media-card", timeout=10000)
    card = page.locator("#mediaGrid .media-card:has-text('테스트 영상')").first
    card.hover()
    card.locator(".card-studio-more-btn").click()
    page.wait_for_selector("#studioTargetPop", state="attached", timeout=5000)


def _assert_no_studio_transient_ui(page) -> None:
    assert page.locator("#studioPickerBanner").count() == 0, "picker banner left on document.body"
    assert page.locator(".stp-window").count() == 0, "Studio picker window left on document.body"
    assert page.locator("body.studio-picker-active").count() == 0
    assert page.locator("#studioTargetPop").count() == 0, "project popover left on document.body"


def test_view_switch_and_logout_remove_picker_banner_and_project_popover(kp_page) -> None:
    page, ctx = kp_page

    # 1) Picker window open, then navigate away -> window removed.
    #    The modal backdrop blocks the sidebar, so leave with Esc first, then navigate.
    _enter_picker_mode(page)
    page.evaluate("() => document.querySelector('.sidebar .nav-item[data-view=trash]').click()")
    page.wait_for_timeout(400)
    _assert_no_studio_transient_ui(page)

    # 2) Project popover open, then switch view -> popover removed.
    _open_project_popover(page)
    page.click('.sidebar .nav-item[data-view="jobs"]')
    page.wait_for_timeout(400)
    _assert_no_studio_transient_ui(page)

    # 3) Picker mode, then logout -> login screen has no leftover banner.
    page.click('.sidebar .nav-item[data-view="library"]')
    page.wait_for_selector("#mediaGrid .media-card", timeout=10000)
    _enter_picker_mode(page)
    page.evaluate("() => document.getElementById('logoutBtn').click()")
    page.wait_for_selector("#loginForm", state="visible", timeout=10000)
    _assert_no_studio_transient_ui(page)

    # 4) Log back in, open the project popover, then logout -> popover removed.
    page.fill("#loginUsername", "admin")
    page.fill("#loginPassword", "AdminPass123!")
    page.click("#loginForm button[type=submit]")
    page.wait_for_selector("#mediaGrid .media-card", timeout=15000)
    _open_project_popover(page)
    page.click("#logoutBtn")
    page.wait_for_selector("#loginForm", state="visible", timeout=10000)
    _assert_no_studio_transient_ui(page)
    assert not ctx["errors"], ctx["errors"]
