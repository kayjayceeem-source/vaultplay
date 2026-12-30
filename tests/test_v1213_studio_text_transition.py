"""KeepPlay v1.2.1.3: Studio text overlays, transition circle, layer selection, project delete."""

from __future__ import annotations

import base64
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import pytest
import uvicorn

from app import __version__
from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.main import create_app
from app.routes_system import PATCH_NOTES
from app.studio import StudioOverlay
from tests.conftest import login_client

ROOT = Path(__file__).resolve().parents[1]
PREVIEW = Path(__file__).resolve().parents[1] / "artifacts" / "kp-v1213-preview"


# ---------------------------------------------------------------- unit / API

def test_version_and_unique_patch_notes(vp_env) -> None:
    assert __version__ == "1.7.0.1"
    assert (ROOT / "VERSION").read_text().strip() == "1.7.0.1"
    versions = [n["version"] for n in PATCH_NOTES]
    assert versions[0] == __version__
    assert len(versions) == len(set(versions)), versions
    assert "1.2.1.1" in versions and "1.2.1.2" in versions
    login_client(vp_env["client"])
    notes = vp_env["client"].get("/api/system/patch-notes").json()["notes"]
    assert notes[0]["version"] == "1.7.0.1"


def test_overlay_color_and_opacity_validation() -> None:
    ov = StudioOverlay(kind="text", text="hi", end_sec=2)
    assert ov.color == "#ffffff" and ov.opacity == 1.0
    ov2 = StudioOverlay(kind="text", text="hi", end_sec=2, color="#fde047", opacity=0.5)
    assert ov2.color == "#fde047"
    with pytest.raises(Exception):
        StudioOverlay(kind="text", text="hi", end_sec=2, color="red; rm")
    with pytest.raises(Exception):
        StudioOverlay(kind="text", text="hi", end_sec=2, opacity=0.0)


def _state(mid: str) -> dict:
    return {"clips": [{"media_id": mid, "in_sec": 0, "out_sec": 2}]}


def test_deleting_last_project_does_not_resurrect_it(vp_env) -> None:
    client = vp_env["client"]
    csrf = login_client(client)
    h = {"X-CSRF-Token": csrf}
    a = client.post("/api/v1/studio/projects/from-state", json={"state": _state("m1")}, headers=h)
    b = client.post("/api/v1/studio/projects/from-state", json={"state": _state("m1")}, headers=h)
    assert a.status_code == 201 and b.status_code == 201
    ids = [it["id"] for it in client.get("/api/v1/studio/projects").json()["items"]]
    assert len(ids) >= 2
    for pid in ids:
        r = client.delete(f"/api/v1/studio/projects/{pid}", headers=h)
        assert r.status_code == 200, r.text
    assert client.get("/api/v1/studio/projects").json()["items"] == []
    # Reading the legacy draft must not bring the deleted project back either.
    client.get("/api/v1/studio/draft")
    assert client.get("/api/v1/studio/projects").json()["items"] == []


def test_delete_project_is_owner_scoped(vp_env) -> None:
    client = vp_env["client"]
    csrf = login_client(client)
    made = client.post("/api/v1/studio/projects/from-state", json={"state": _state("m1")}, headers={"X-CSRF-Token": csrf})
    pid = made.json()["id"]
    create_user(vp_env["settings"].db_path, "mallory", "MalloryPass123!", is_admin=False)
    bob_csrf = login_client(client, username="mallory", password="MalloryPass123!")
    assert client.delete(f"/api/v1/studio/projects/{pid}", headers={"X-CSRF-Token": bob_csrf}).status_code == 404
    csrf = login_client(client)
    ids = [it["id"] for it in client.get("/api/v1/studio/projects").json()["items"]]
    assert pid in ids


def test_studio_js_wires_text_button_to_overlay_layer() -> None:
    js = (ROOT / "app/static/studio.js").read_text()
    assert "migrateClipSubtitlesToOverlays" in js
    assert "openOverlayInspectorPopover" in js
    css = (ROOT / "app/static/studio.css").read_text()
    assert "translate(-50%, -50%)" in css


# ---------------------------------------------------------------- Playwright E2E

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def studio_page():
    sync_api = pytest.importorskip("playwright.sync_api")
    with tempfile.TemporaryDirectory(prefix="vp1213-e2e-") as td:
        root = Path(td)
        cfg = Settings(
            db_path=root / "vp.db", vault_dir=root / "vault", inbox_dir=root / "inbox",
            tmp_dir=root / "tmp", enable_worker=False, cookie_secure="off",
        )
        for d in (cfg.vault_dir, cfg.inbox_dir, cfg.tmp_dir):
            d.mkdir(parents=True, exist_ok=True)
        init_db(cfg.db_path)
        create_user(cfg.db_path, "alice", "AlicePass1234!", is_admin=True)
        app = create_app(settings=cfg, master_key=generate_master_key())
        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if urllib.request.urlopen(base + "/healthz", timeout=1).status == 200:
                    break
            except Exception:
                time.sleep(0.1)
        vids = []
        for i, src in enumerate(["testsrc2=size=640x360:rate=24", "smptebars=size=640x360:rate=24"]):
            v = root / f"clip{i}.mp4"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", src, "-f", "lavfi", "-i",
                 "sine=frequency=440:sample_rate=48000", "-t", "6", "-c:v", "libx264", "-preset",
                 "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(v)],
                check=True,
            )
            vids.append(v)
        wav = root / "bgm.wav"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000",
             "-t", "5", str(wav)],
            check=True,
        )
        with sync_api.sync_playwright() as p:
            chrome = Path("/usr/bin/google-chrome")
            browser = p.chromium.launch(headless=True, executable_path=str(chrome)) if chrome.exists() else p.chromium.launch(headless=True)
            page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page._vp_db_path = cfg.db_path  # type: ignore[attr-defined]
            page.goto(base, wait_until="networkidle")
            page.fill("#loginUsername", "alice")
            page.fill("#loginPassword", "AlicePass1234!")
            page.click("#loginForm button[type=submit]")
            page.wait_for_selector("#appShell:not([hidden])", timeout=10000)
            for i, v in enumerate(vids):
                _upload(page, v, f"clip{i}.mp4", "video/mp4")
            _upload(page, wav, "bgm.wav", "audio/wav")
            page.reload(wait_until="networkidle")
            page.wait_for_selector("#mediaGrid .media-card", timeout=15000)
            page.wait_for_timeout(600)
            yield page, errors
            browser.close()
        server.should_exit = True
        thread.join(timeout=5)


def _upload(page, path: Path, name: str, mime: str) -> str:
    return page.evaluate(
        """async ([b64, name, mime]) => {
            const csrf = window.VP_API.getCsrfToken();
            const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
            const fd = new FormData();
            fd.append("file", new Blob([bytes], {type: mime}), name);
            const r = await fetch("/api/media/upload", {method: "POST", headers: {"X-CSRF-Token": csrf}, body: fd});
            if (!r.ok) throw new Error("upload " + r.status);
            return (await r.json()).item.id;
        }""",
        [base64.b64encode(path.read_bytes()).decode(), name, mime],
    )


def _api(page, method: str, url: str, body=None):
    return page.evaluate(
        """async ([m, u, b]) => {
            const csrf = window.VP_API.getCsrfToken();
            const opt = {method: m, headers: {"X-CSRF-Token": csrf}};
            if (b !== null) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(b); }
            const r = await fetch(u, opt);
            let j = null;
            try { j = await r.json(); } catch (e) {}
            return {status: r.status, body: j};
        }""",
        [method, url, body],
    )


def _open_studio_with_two_clips(page) -> None:
    cards = page.locator("#mediaGrid .media-card:has(video), #mediaGrid .media-card")
    vids = page.locator("#mediaGrid .media-card").filter(has_text="clip")
    if vids.count() < 2:
        vids = cards
    vids.nth(0).locator(".card-select-btn").click(force=True)
    vids.nth(1).locator(".card-select-btn").click(force=True)
    page.wait_for_selector("#bulkStudioBtn", timeout=5000)
    page.locator("#bulkStudioBtn").click()
    page.wait_for_timeout(300)
    page.locator("[data-view='studio']").click()
    page.wait_for_selector("#appShell.studio-mode", timeout=8000)
    page.wait_for_function("() => document.querySelectorAll('.st-nle-clip').length === 2", timeout=10000)
    page.wait_for_timeout(800)


def _shot(page, name: str) -> None:
    if PREVIEW.parent.exists():
        PREVIEW.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(PREVIEW / name))


def _overlay_state(page):
    return page.evaluate(
        """() => {
            const key = Object.keys(localStorage).find(k => k.startsWith('kp_studio_draft:'));
            const draft = key ? JSON.parse(localStorage.getItem(key)) : null;
            return draft ? (draft.overlays || []) : [];
        }"""
    )


def test_e2e_text_button_shows_movable_overlay_with_snap(studio_page) -> None:
    page, errors = studio_page
    _open_studio_with_two_clips(page)

    # Track order: video clips on top, audio second, overlays last.
    tops = page.evaluate(
        """() => ({
            video: document.getElementById('stVideoTrackLane').getBoundingClientRect().top,
            audio: document.getElementById('stAudioTrackLane').getBoundingClientRect().top,
            overlay: document.getElementById('stOverlayTrackLane').getBoundingClientRect().top,
            labels: Array.from(document.querySelectorAll('.st-nle-h-row')).map(e => e.textContent.trim()),
        })"""
    )
    assert tops["video"] < tops["audio"] < tops["overlay"], tops
    assert tops["labels"] == ["영상", "오디오", "오버레이"], tops

    # "T 텍스트" adds a real overlay layer item visible on the preview and on the overlay track.
    page.locator("#stSubPopBtn").click()
    page.wait_for_selector("#stOverlayTextInput", timeout=5000)
    page.fill("#stOverlayTextInput", "움직이는 텍스트")
    page.wait_for_timeout(300)
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    info = page.evaluate(
        """() => {
            const it = document.querySelector('#stOverlayStageLayer .st-ov-item.is-text');
            const frame = document.querySelector('.st-stage-frame').getBoundingClientRect();
            if (!it) return null;
            const r = it.getBoundingClientRect();
            return {hidden: it.hidden, text: it.textContent, box: [r.x, r.y, r.width, r.height],
                    frame: [frame.x, frame.y, frame.width, frame.height],
                    lane: document.querySelectorAll('#stOverlayTrackLane .st-nle-ov-clip').length};
        }"""
    )
    assert info is not None, "text overlay not rendered on preview layer"
    assert not info["hidden"] and "움직이는 텍스트" in info["text"]
    x, y, w, h = info["box"]
    fx, fy, fw, fh = info["frame"]
    assert w > 10 and h > 10
    assert x >= fx - 1 and y >= fy - 1 and x + w <= fx + fw + 1 and y + h <= fy + fh + 1, info
    assert info["lane"] == 1, "text overlay missing from overlay timeline track"
    _shot(page, "studio-text-added.png")

    # Drag by (+80, +50) and check it moved and persisted.
    ov = page.locator("#stOverlayStageLayer .st-ov-item.is-text").first
    b0 = ov.bounding_box()
    cx, cy = b0["x"] + b0["width"] / 2, b0["y"] + b0["height"] / 2
    page.mouse.move(cx, cy)
    page.mouse.down()
    page.keyboard.down("Alt")  # free move, no snapping, for an exact delta check
    page.mouse.move(cx + 80, cy + 50, steps=10)
    page.mouse.up()
    page.keyboard.up("Alt")
    page.wait_for_timeout(400)
    b1 = page.locator("#stOverlayStageLayer .st-ov-item.is-text").first.bounding_box()
    dx = (b1["x"] + b1["width"] / 2) - cx
    dy = (b1["y"] + b1["height"] / 2) - cy
    assert abs(dx - 80) < 4 and abs(dy - 50) < 4, (dx, dy)
    saved = _overlay_state(page)
    assert saved and saved[0]["text"] == "움직이는 텍스트"
    moved_x, moved_y = saved[0]["x"], saved[0]["y"]
    _shot(page, "studio-text-moved.png")

    # Snap: drag so the center lands near 50% horizontally; it should snap to exactly 0.5
    # and show a guide while dragging, which disappears after release.
    fr = page.locator(".st-stage-frame").bounding_box()
    b2 = page.locator("#stOverlayStageLayer .st-ov-item.is-text").first.bounding_box()
    sx, sy = b2["x"] + b2["width"] / 2, b2["y"] + b2["height"] / 2
    target_x = fr["x"] + fr["width"] * 0.5 + 5  # 5px off center -> within snap threshold
    page.mouse.move(sx, sy)
    page.mouse.down()
    page.mouse.move(target_x, sy + 30, steps=10)
    page.wait_for_timeout(100)
    guide_visible = page.evaluate(
        "() => Array.from(document.querySelectorAll('.st-snap-guide')).some(g => !g.hidden)"
    )
    _shot(page, "studio-text-snap-guide.png")
    page.mouse.up()
    page.wait_for_timeout(400)
    guide_after = page.evaluate(
        "() => Array.from(document.querySelectorAll('.st-snap-guide')).some(g => !g.hidden)"
    )
    snapped = _overlay_state(page)[0]
    assert guide_visible, "snap guide not shown while dragging near center"
    assert not guide_after, "snap guide still visible after drag end"
    assert abs(snapped["x"] - 0.5) < 1e-6, snapped
    assert (moved_x, moved_y) != (snapped["x"], snapped["y"])
    assert errors == [], errors


def test_e2e_transition_circle_centered_and_opens_picker(studio_page) -> None:
    page, errors = studio_page
    _open_studio_with_two_clips(page)
    m = page.evaluate(
        """() => {
            const s = document.querySelector('.st-nle-seam').getBoundingClientRect();
            const clips = Array.from(document.querySelectorAll('.st-nle-clip')).map(c => c.getBoundingClientRect());
            const seamX = clips[0].right;
            const cx = s.left + s.width / 2, cy = s.top + s.height / 2;
            const top = document.elementFromPoint(cx, cy);
            return {w: s.width, h: s.height, cy, clipCy: clips[0].top + clips[0].height / 2,
                    cx, seamX, hit: top ? top.closest('.st-nle-seam') !== null : false};
        }"""
    )
    assert m["w"] >= 28 and m["h"] >= 28, m
    assert abs(m["w"] - m["h"]) < 1.5, m
    assert abs(m["cy"] - m["clipCy"]) <= 2, m
    assert abs(m["cx"] - m["seamX"]) <= 2, m
    assert m["hit"], "transition circle is covered by another element"
    lane = page.locator(".st-nle-timeline")
    _shot(page, "studio-transition-btn.png")
    if PREVIEW.exists():
        lane.screenshot(path=str(PREVIEW / "studio-transition-btn-crop.png"))
    page.locator(".st-nle-seam").click()
    page.wait_for_selector(".st-trans-popover .st-trans-opt", timeout=5000)
    assert page.locator(".st-trans-popover .st-trans-opt").count() >= 2
    _shot(page, "studio-transition-open.png")
    assert errors == [], errors


def test_e2e_overlay_block_snaps_to_clip_boundary(studio_page) -> None:
    page, errors = studio_page
    _open_studio_with_two_clips(page)
    page.locator("#stSubPopBtn").click()
    page.wait_for_selector("#stOverlayTextInput", timeout=5000)
    page.fill("#stOverlayTextInput", "스냅")
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    geo = page.evaluate(
        """() => {
            const clips = Array.from(document.querySelectorAll('.st-nle-clip')).map(c => c.getBoundingClientRect());
            const lane = document.getElementById('stOverlayTrackLane').getBoundingClientRect();
            const ob = document.querySelector('#stOverlayTrackLane .st-nle-ov-clip').getBoundingClientRect();
            return {boundary: clips[0].right, laneLeft: lane.left, obLeft: ob.left, obW: ob.width, obY: ob.top + ob.height / 2};
        }"""
    )
    # Drag the block so its start is ~5px before the boundary between the two clips.
    start_x = geo["obLeft"] + geo["obW"] / 2
    delta = (geo["boundary"] - 5) - geo["obLeft"]
    page.mouse.move(start_x, geo["obY"])
    page.mouse.down()
    page.mouse.move(start_x + delta, geo["obY"], steps=10)
    page.wait_for_timeout(100)
    guide = page.evaluate("() => { const g = document.querySelector('.st-timeline-snap-guide'); return !!g && !g.hidden; }")
    page.mouse.up()
    page.wait_for_timeout(400)
    after = page.evaluate(
        """() => {
            const clips = Array.from(document.querySelectorAll('.st-nle-clip')).map(c => c.getBoundingClientRect());
            const ob = document.querySelector('#stOverlayTrackLane .st-nle-ov-clip').getBoundingClientRect();
            const g = document.querySelector('.st-timeline-snap-guide');
            return {boundary: clips[0].right, obLeft: ob.left, guideHidden: !g || g.hidden};
        }"""
    )
    saved = _overlay_state(page)[0]
    assert guide, "timeline snap guide not shown"
    assert abs(after["obLeft"] - after["boundary"]) <= 1.5, after
    assert after["guideHidden"]
    assert abs(saved["start_sec"] - 6.0) < 0.05, saved
    assert errors == [], errors


def test_e2e_select_edit_delete_any_layer(studio_page) -> None:
    page, errors = studio_page
    _open_studio_with_two_clips(page)
    # Add the uploaded BGM through the audio track's "+ 배경 음악 추가" picker.
    page.locator("#stAudioTrackLane .st-nle-audio-empty").click()
    page.wait_for_selector(".stp-window .media-card", timeout=8000)
    page.locator(".stp-window .media-card").first.dblclick()
    page.wait_for_function("() => document.querySelectorAll('.st-nle-audio-clip').length === 1", timeout=8000)
    page.wait_for_timeout(300)
    if page.locator("#stStageVideoTab").count() and page.locator("#stStageVideoTab").first.is_visible():
        page.locator("#stStageVideoTab").first.click()
        page.wait_for_timeout(300)
    page.locator("#stSubPopBtn").click()
    page.wait_for_selector("#stOverlayTextInput", timeout=5000)
    page.fill("#stOverlayTextInput", "레이어 텍스트")
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)

    # Select text overlay from timeline track -> inspector shows it; edit text.
    page.locator("#stOverlayTrackLane .st-nle-ov-clip").first.click()
    page.wait_for_timeout(300)
    assert page.get_attribute("#stLayerInspector", "data-selected-kind") == "text"
    page.keyboard.press("Escape")
    page.fill("#stLayerInspectorText", "수정된 텍스트")
    page.wait_for_timeout(200)
    assert "수정된 텍스트" in page.locator("#stOverlayStageLayer .st-ov-item.is-text").inner_text()

    # Delete overlay with keyboard Delete.
    page.locator("#stOverlayTrackLane .st-nle-ov-clip").first.click()
    page.wait_for_timeout(200)
    page.keyboard.press("Escape")
    page.locator("#stLayerInspector").click(position={"x": 5, "y": 5})
    page.keyboard.press("Delete")
    page.wait_for_timeout(300)
    assert page.locator("#stOverlayTrackLane .st-nle-ov-clip").count() == 0
    assert page.locator("#stOverlayStageLayer .st-ov-item").count() == 0

    # Select the audio clip -> inspector shows audio + volume; delete with Backspace.
    page.locator(".st-nle-audio-clip").first.click()
    page.wait_for_timeout(300)
    assert page.get_attribute("#stLayerInspector", "data-selected-kind") == "audio"
    page.locator("#stLayerInspectorVolume").fill("0.4")
    page.locator("#stLayerInspectorVolume").dispatch_event("input")
    page.wait_for_timeout(200)
    audio_state = page.evaluate("""() => {
        const key = Object.keys(localStorage).find(k => k.startsWith('kp_studio_draft:'));
        return JSON.parse(localStorage.getItem(key)).audioClips[0].volume;
    }""")
    assert abs(float(audio_state) - 0.4) < 1e-6, audio_state
    page.locator("#stLayerInspectorLabel").click()
    page.keyboard.press("Backspace")
    page.wait_for_timeout(300)
    assert page.locator(".st-nle-audio-clip").count() == 0

    # Select a video clip, delete with inspector delete button.
    page.locator(".st-nle-clip").nth(1).click()
    page.wait_for_timeout(300)
    assert page.get_attribute("#stLayerInspector", "data-selected-kind") == "video"
    page.locator("#stLayerInspectorDelete").click()
    page.wait_for_timeout(300)
    assert page.locator(".st-nle-clip").count() == 1

    # Typing in an input must not delete via Backspace.
    page.locator("#stSubPopBtn").click()
    page.wait_for_selector("#stOverlayTextInput", timeout=5000)
    page.locator("#stOverlayTextInput").press("Backspace")
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    assert page.locator("#stOverlayTrackLane .st-nle-ov-clip").count() == 1
    assert page.locator(".st-nle-clip").count() == 1
    assert errors == [], errors


def test_e2e_project_delete_from_list_persists(studio_page) -> None:
    page, errors = studio_page
    ids = page.evaluate("() => Array.from(document.querySelectorAll('#mediaGrid .media-card')).map(c => c.dataset.mediaId)")
    mid = ids[0]
    for _ in range(2):
        r = _api(page, "POST", "/api/v1/studio/projects/from-state", {"state": {"clips": [{"media_id": mid, "in_sec": 0, "out_sec": 3}]}})
        assert r["status"] == 201, r
    page.locator("[data-view='studio']").click()
    page.wait_for_selector("#stProjectsListView", timeout=8000)
    page.wait_for_function("() => document.querySelectorAll('.st-proj-card').length >= 2", timeout=8000)
    before = page.locator(".st-proj-card").count()
    for _ in range(before):
        page.locator(".st-proj-card .st-proj-act-btn.danger").first.click()
        # v1.6.0 F008: project delete asks for confirmation first.
        page.locator('[data-testid="confirm-ok"]').click()
        page.wait_for_timeout(700)
    assert page.locator(".st-proj-card").count() == 0, "deleted projects reappeared in the list"
    page.reload(wait_until="networkidle")
    page.wait_for_timeout(800)
    page.locator("[data-view='studio']").click()
    page.wait_for_selector("#stProjectsListView", timeout=8000)
    page.wait_for_timeout(800)
    assert page.locator(".st-proj-card").count() == 0
    assert _api(page, "GET", "/api/v1/studio/projects")["body"]["items"] == []
    if PREVIEW.parent.exists():
        PREVIEW.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(PREVIEW / "studio-projects-deleted.png"))
    assert errors == [], errors

# ---------------------------------------------------------------- frames -> editable photo

def _first_video_id(page) -> str:
    items = _api(page, "GET", "/api/media")["body"]["items"]
    return [it["id"] for it in items if str(it.get("mime_type", "")).startswith("video/")][0]


def _seed_legacy_frame(page) -> str:
    """Capture a frame, then unlink it from the Library to mimic a pre-v1.2.1.2 frame."""
    from app.db import db_conn
    mid = _first_video_id(page)
    res = _api(page, "POST", f"/api/videos/{mid}/frames/extract", {"at_sec": 1.5})
    assert res["status"] == 201, res
    fid = res["body"]["id"]
    lib = res["body"]["library_media_id"]
    db_path = page._vp_db_path  # type: ignore[attr-defined]
    with db_conn(db_path) as con:
        con.execute("UPDATE video_frames SET library_media_id = NULL WHERE id = ?", (fid,))
        con.execute("DELETE FROM media_items WHERE id = ?", (lib,))
    return fid


def _open_frames_collection(page) -> None:
    page.locator("[data-view='collections']").click()
    page.wait_for_timeout(800)
    page.locator(".col-card[data-collection-id='__frames__']").click()
    page.wait_for_selector(".frame-tile", timeout=8000)


def _assert_photo_edit_opens(page) -> None:
    btn = page.locator("#qlPhotoEditBtn")
    page.wait_for_selector("#quickLookOverlay:not([hidden])", timeout=8000)
    page.wait_for_timeout(500)
    assert btn.is_visible(), "photo Edit button missing in frame viewer"
    btn.click()
    page.wait_for_timeout(800)
    assert page.locator("#qlPhotoEditDock").is_visible(), "photo edit dock did not open"


def test_e2e_legacy_and_new_frames_are_editable(studio_page) -> None:
    from app.db import db_conn
    page, errors = studio_page
    legacy_id = _seed_legacy_frame(page)
    mid = _first_video_id(page)
    new_frame = _api(page, "POST", f"/api/videos/{mid}/frames/extract", {"at_sec": 3.0})
    assert new_frame["status"] == 201
    page.reload(wait_until="networkidle")
    page.wait_for_timeout(600)

    _open_frames_collection(page)
    tiles = page.locator(".frame-tile")
    assert tiles.count() == 2
    listed = _api(page, "GET", "/api/frames")["body"]["items"]
    legacy_idx = [f["id"] for f in listed].index(legacy_id)
    new_idx = 1 - legacy_idx
    tiles.nth(legacy_idx).click()
    _assert_photo_edit_opens(page)
    if PREVIEW.parent.exists():
        PREVIEW.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(PREVIEW / "legacy-frame-edit.png"))
    with db_conn(page._vp_db_path) as con:  # type: ignore[attr-defined]
        row = con.execute("SELECT library_media_id FROM video_frames WHERE id = ?", (legacy_id,)).fetchone()
    assert row["library_media_id"], "legacy frame was not promoted to a Library photo"
    promoted = row["library_media_id"]
    # Opening again reuses the same photo (idempotent).
    again = _api(page, "POST", f"/api/videos/frames/{legacy_id}/promote", {})
    assert again["status"] == 200 and again["body"]["library_media_id"] == promoted
    assert again["body"]["promoted"] is False

    page.keyboard.press("Escape")
    page.wait_for_timeout(500)
    page.reload(wait_until="networkidle")
    page.wait_for_timeout(600)
    _open_frames_collection(page)
    page.locator(".frame-tile").nth(new_idx).click()
    _assert_photo_edit_opens(page)
    if PREVIEW.parent.exists():
        page.screenshot(path=str(PREVIEW / "new-frame-edit.png"))
    assert errors == [], errors


def test_promote_legacy_frame_owner_scoped_and_quota(vp_env, tmp_path: Path) -> None:
    import hashlib
    from fastapi.testclient import TestClient
    from app.db import db_conn
    from app.ingest import encrypt_and_register_video
    from tests.conftest import make_synthetic_video

    src = make_synthetic_video(tmp_path / "clip.mp4", duration_sec=4)
    mid = encrypt_and_register_video(
        settings=vp_env["settings"], master_key=vp_env["master_key"], owner_id=vp_env["user_id"],
        src_path=src, source_name=src.name, file_size=src.stat().st_size,
        sha256_hex=hashlib.sha256(src.read_bytes()).hexdigest(),
    )
    client = vp_env["client"]
    csrf = login_client(client)
    made = client.post(f"/api/videos/{mid}/frames/extract", json={"at_sec": 1.0}, headers={"X-CSRF-Token": csrf}).json()
    fid, lib = made["id"], made["library_media_id"]
    db_path = vp_env["settings"].db_path
    with db_conn(db_path) as con:
        con.execute("UPDATE video_frames SET library_media_id = NULL WHERE id = ?", (fid,))
        con.execute("DELETE FROM media_items WHERE id = ?", (lib,))

    create_user(db_path, "bob", "BobPass123!", is_admin=False)
    bob = TestClient(vp_env["app"])
    bob_csrf = login_client(bob, "bob", "BobPass123!")
    assert bob.post(f"/api/videos/frames/{fid}/promote", json={}, headers={"X-CSRF-Token": bob_csrf}).status_code == 404

    with db_conn(db_path) as con:
        con.execute(
            "INSERT INTO user_quotas (user_id, quota_bytes, updated_at) VALUES (?, 1, 't') "
            "ON CONFLICT(user_id) DO UPDATE SET quota_bytes = 1",
            (vp_env["user_id"],),
        )
    assert client.post(f"/api/videos/frames/{fid}/promote", json={}, headers={"X-CSRF-Token": csrf}).status_code == 413
    with db_conn(db_path) as con:
        con.execute("DELETE FROM user_quotas WHERE user_id = ?", (vp_env["user_id"],))
        assert con.execute("SELECT library_media_id FROM video_frames WHERE id = ?", (fid,)).fetchone()[0] is None

    ok = client.post(f"/api/videos/frames/{fid}/promote", json={}, headers={"X-CSRF-Token": csrf})
    assert ok.status_code == 200, ok.text
    new_lib = ok.json()["library_media_id"]
    assert ok.json()["promoted"] is True
    assert client.get(f"/api/media/{new_lib}/stream").status_code == 200
    frames = client.get("/api/frames").json()["items"]
    assert [f for f in frames if f["id"] == fid][0]["library_media_id"] == new_lib


# ---------------------------------------------------------------- review fixes: L1 / I2 / I3

def _mk_project(client, h, title: str, mid: str) -> str:
    st = _state(mid)
    st["title"] = title
    r = client.post("/api/v1/studio/projects/from-state", json={"state": st}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _projects(client) -> dict:
    return {it["id"]: it for it in client.get("/api/v1/studio/projects").json()["items"]}


def test_l1_late_save_with_deleted_project_id_does_not_resurrect(vp_env) -> None:
    client = vp_env["client"]
    h = {"X-CSRF-Token": login_client(client)}
    pid = _mk_project(client, h, "삭제될 프로젝트", "m1")
    assert client.delete(f"/api/v1/studio/projects/{pid}", headers=h).status_code == 200
    assert _projects(client) == {}
    late = {"title": "삭제될 프로젝트", "clips": [{"media_id": "m1", "in_sec": 0, "out_sec": 2}]}
    r = client.put("/api/v1/studio/draft", json={"draft": late, "project_id": pid}, headers=h)
    assert r.status_code == 404, r.text
    assert _projects(client) == {}
    # Same via query param.
    r = client.put(f"/api/v1/studio/draft?project_id={pid}", json={"draft": late}, headers=h)
    assert r.status_code == 404, r.text
    assert _projects(client) == {}
    client.get("/api/v1/studio/draft")
    assert _projects(client) == {}


def test_l1_late_save_does_not_overwrite_remaining_project(vp_env) -> None:
    client = vp_env["client"]
    h = {"X-CSRF-Token": login_client(client)}
    a = _mk_project(client, h, "프로젝트 A", "mA")
    b = _mk_project(client, h, "프로젝트 B", "mB")  # B becomes active
    assert client.delete(f"/api/v1/studio/projects/{b}", headers=h).status_code == 200
    before = client.get(f"/api/v1/studio/projects/{a}").json()
    late = {"title": "프로젝트 B", "clips": [{"media_id": "mB", "in_sec": 0, "out_sec": 2}]}
    r = client.put("/api/v1/studio/draft", json={"draft": late, "project_id": b}, headers=h)
    assert r.status_code == 404, r.text
    items = _projects(client)
    assert set(items) == {a}
    after = client.get(f"/api/v1/studio/projects/{a}").json()
    assert after["state"] == before["state"]
    assert after["title"] == before["title"]


def test_l1_named_save_targets_its_own_project_and_legacy_still_works(vp_env) -> None:
    client = vp_env["client"]
    h = {"X-CSRF-Token": login_client(client)}
    a = _mk_project(client, h, "프로젝트 A", "mA")
    b = _mk_project(client, h, "프로젝트 B", "mB")  # active
    # A save naming the non-active project A updates A, not the active B.
    r = client.put("/api/v1/studio/draft", json={"draft": {"title": "A 수정", "clips": []}, "project_id": a}, headers=h)
    assert r.status_code == 200 and r.json()["project_id"] == a, r.text
    assert client.get(f"/api/v1/studio/projects/{a}").json()["title"] == "A 수정"
    assert client.get(f"/api/v1/studio/projects/{b}").json()["title"] == "프로젝트 B"
    # Backward compatible: no project_id -> active project.
    r = client.put("/api/v1/studio/draft", json={"draft": {"title": "B 수정", "clips": []}}, headers=h)
    assert r.status_code == 200 and r.json()["project_id"] == b, r.text
    assert client.get(f"/api/v1/studio/projects/{b}").json()["title"] == "B 수정"
    # Another user's project id is treated as gone.
    create_user(vp_env["settings"].db_path, "carol", "CarolPass123!", is_admin=False)
    ch = {"X-CSRF-Token": login_client(client, "carol", "CarolPass123!")}
    assert client.put("/api/v1/studio/draft", json={"draft": {"clips": []}, "project_id": a}, headers=ch).status_code == 404


def test_l1_studio_js_settles_saves_before_delete_and_sends_project_id() -> None:
    js = (ROOT / "app/static/studio.js").read_text()
    assert js.count("settleSavesBeforeDelete().then(") == 2
    assert "saveStudioDraft(snapshot, sendId)" in js
    api = (ROOT / "app/static/api.js").read_text()
    assert "body.project_id = String(projectId)" in api


def _seed_video(vp_env, tmp_path: Path) -> str:
    import hashlib
    from app.ingest import encrypt_and_register_video
    from tests.conftest import make_synthetic_video

    src = make_synthetic_video(tmp_path / "clip.mp4", duration_sec=4)
    return encrypt_and_register_video(
        settings=vp_env["settings"], master_key=vp_env["master_key"], owner_id=vp_env["user_id"],
        src_path=src, source_name=src.name, file_size=src.stat().st_size,
        sha256_hex=hashlib.sha256(src.read_bytes()).hexdigest(),
    )


def test_i2_promote_rejects_contact_sheet_and_trashed_parent(vp_env, tmp_path: Path) -> None:
    from app.db import db_conn

    client = vp_env["client"]
    h = {"X-CSRF-Token": login_client(client)}
    mid = _seed_video(vp_env, tmp_path)
    db_path = vp_env["settings"].db_path

    sheet = client.post(f"/api/videos/{mid}/frames/contact-sheet", json={}, headers=h)
    assert sheet.status_code == 201, sheet.text
    sid = sheet.json()["id"]
    assert client.post(f"/api/videos/frames/{sid}/promote", json={}, headers=h).status_code == 404

    made = client.post(f"/api/videos/{mid}/frames/extract", json={"at_sec": 1.0}, headers=h).json()
    fid, lib = made["id"], made["library_media_id"]
    with db_conn(db_path) as con:
        con.execute("UPDATE video_frames SET library_media_id = NULL WHERE id = ?", (fid,))
        con.execute("DELETE FROM media_items WHERE id = ?", (lib,))
        con.execute("UPDATE media_items SET deleted_at = '2026-12-27T00:00:00Z' WHERE id = ?", (mid,))
    assert client.post(f"/api/videos/frames/{fid}/promote", json={}, headers=h).status_code == 404
    with db_conn(db_path) as con:
        assert con.execute("SELECT library_media_id FROM video_frames WHERE id = ?", (fid,)).fetchone()[0] is None
        con.execute("UPDATE media_items SET deleted_at = NULL WHERE id = ?", (mid,))
    # Restored parent: the legacy frame promotes normally again.
    ok = client.post(f"/api/videos/frames/{fid}/promote", json={}, headers=h)
    assert ok.status_code == 200 and ok.json()["promoted"] is True, ok.text


def test_i3_subtitle_migration_clamps_to_30_overlays(tmp_path: Path) -> None:
    import json
    import shutil

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    js = (ROOT / "app/static/studio.js").read_text()

    def grab(name: str) -> str:
        start = js.index(f"function {name}(")
        depth = 0
        for i in range(js.index("{", start), len(js)):
            depth += {"{": 1, "}": -1}.get(js[i], 0)
            if depth == 0:
                return js[start:i + 1]
        raise AssertionError(name)

    harness = (
        "function clipDuration(c) { return Math.max(0.1, (c.out_sec || 1) - (c.in_sec || 0)); }\n"
        + "var MAX_STUDIO_OVERLAYS = 30;\n"
        + grab("computeTimelineLayoutFor") + "\n" + grab("migrateClipSubtitlesToOverlays") + "\n"
        + """
function mk(nClips, nExisting) {
  var p = { clips: [], overlays: [] };
  for (var i = 0; i < nExisting; i++) p.overlays.push({ uid: "e" + i, kind: "text", text: "x" });
  for (var j = 0; j < nClips; j++) p.clips.push({ media_id: "m", in_sec: 0, out_sec: 2, subtitle: { text: "s" + j } });
  return p;
}
var a = mk(40, 0); migrateClipSubtitlesToOverlays(a);
var b = mk(28, 5); migrateClipSubtitlesToOverlays(b);
var c = mk(10, 0); migrateClipSubtitlesToOverlays(c);
function left(p) { return p.clips.filter(function (x) { return x.subtitle; }).length; }
console.log(JSON.stringify({ a: [a.overlays.length, left(a)], b: [b.overlays.length, left(b)], c: [c.overlays.length, left(c)] }));
"""
    )
    f = tmp_path / "mig.js"
    f.write_text(harness)
    out = json.loads(subprocess.check_output([node, str(f)], text=True))
    assert out["a"] == [30, 10]
    assert out["b"] == [30, 3]
    assert out["c"] == [10, 0]

