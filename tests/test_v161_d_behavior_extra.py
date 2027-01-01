"""v1.6.1 D1-D4 user-behavior gaps found while finishing the release.

- D1 UI: viewer '용량 줄이기' opens the modal, shows the estimate, defaults to copy + H.264, offers HEVC,
  saves a copy, and the already-compressed case says '이미 충분히 압축됨'.
- D2 UI: bloated edit banner shows '편집본 N개, 약 ... 절약'; one click compresses and replaces the edit copy.
- D2 parity: a phone video stored landscape with rotation metadata keeps its display orientation after replacement.
- D3/D4: wheel zooms around the cursor, handles/playhead stay aligned after other UI updates, - button,
  scrollbar drag, horizontal trackpad pan, snap + drag time badge, edit-mode only, reset on leaving edit,
  filmstrip uses real frames, Studio plain wheel does not zoom but Ctrl+wheel does.
"""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

from test_v161_d_features import (
    _compute_ssim,
    _make_app,
    _make_high_bitrate_video,
    _make_tiny_compressed_video,
)


def _make_normal_video(path: Path, *, dur: float = 3.0) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=24:duration={dur}",
            "-c:v", "libx264", "-preset", "medium", "-crf", "23", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
    )


def _probe_display(path: Path) -> tuple[int, int, float]:
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    data = json.loads(res.stdout)
    st = data["streams"][0]
    w, h = int(st["width"]), int(st["height"])
    rot = 0
    for sd in st.get("side_data_list") or []:
        if "rotation" in sd:
            rot = int(round(float(sd["rotation"])))
    if abs(rot) % 180 == 90:
        w, h = h, w
    return w, h, float(data["format"]["duration"])


class _Server:
    def __init__(self, tmp_path: Path):
        import uvicorn

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.app = _make_app(tmp_path)
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.base = f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                return self
            if not self.thread.is_alive():
                break
            time.sleep(0.05)
        raise RuntimeError("test server did not start")

    def __exit__(self, *exc):
        hub = getattr(self.app.state, "event_hub", None)
        if hub is not None:
            hub.close_all()
        self.server.should_exit = True
        self.thread.join(timeout=5)


def _launch(p):
    exe = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
    return p.chromium.launch(headless=True, executable_path=exe)


def _login_upload(page, base: str, files: list[tuple[Path, str]]) -> tuple[str, list[str]]:
    lr = page.request.post(base + "/api/auth/login", data={"username": "tester", "password": "Password123!"})
    csrf = lr.json()["csrf_token"]
    ids = []
    for path, mime in files:
        ur = page.request.post(
            base + "/api/media/upload",
            headers={"X-CSRF-Token": csrf},
            multipart={"file": {"name": path.name, "mimeType": mime, "buffer": path.read_bytes()}},
        )
        assert ur.status in (200, 201), ur.text()
        ids.append(ur.json()["item"]["id"])
    return csrf, ids


def _api_json(page, base, path, csrf=None, body=None):
    headers = {"X-CSRF-Token": csrf} if csrf else {}
    if body is None:
        r = page.request.get(base + path, headers=headers)
    else:
        r = page.request.post(base + path, headers={**headers, "Content-Type": "application/json"}, data=json.dumps(body))
    assert r.ok, r.text()
    return r.json()


def test_d1_compress_ui_estimate_copy_and_skip(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    big = tmp_path / "big_phone.mp4"
    tiny = tmp_path / "tiny_short.mp4"
    _make_high_bitrate_video(big, dur=3.0)
    _make_tiny_compressed_video(tiny, dur=3.0)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        csrf, (big_id, tiny_id) = _login_upload(page, srv.base, [(big, "video/mp4"), (tiny, "video/mp4")])
        before_count = len(_api_json(page, srv.base, "/api/media")["items"])

        page.goto(srv.base, wait_until="networkidle")
        page.locator(f'[data-testid="media-card"][data-media-id="{big_id}"]').first.click()
        page.locator('[data-testid="ql-compress-btn"]').wait_for(state="visible", timeout=8000)
        page.locator('[data-testid="ql-compress-btn"]').click()
        modal = page.locator('[data-testid="compress-modal"]')
        modal.wait_for(state="visible", timeout=5000)
        summary = page.locator('[data-testid="compress-estimate-summary"]')
        page.wait_for_function(
            "() => !document.getElementById('compressEstimateSummary').textContent.includes('계산 중')", timeout=8000
        )
        text = summary.inner_text()
        assert "예상" in text and "절약" in text, text
        assert page.locator("#compressModeCopy").is_checked(), "default save mode must be copy"
        assert page.locator('[data-testid="compress-codec-select"]').input_value() == "h264"
        hevc_estimate = _api_json(page, srv.base, "/api/media/compress/estimate", csrf, {"media_ids": [big_id], "codec": "hevc"})
        assert hevc_estimate["items"][0]["codec"] == "hevc"
        page.locator('[data-testid="compress-codec-select"]').select_option("hevc")
        page.wait_for_timeout(600)
        page.locator('[data-testid="compress-codec-select"]').select_option("h264")
        page.wait_for_timeout(600)

        with page.expect_response(lambda r: r.url.endswith("/api/media/compress/batch")) as resp:
            page.locator('[data-testid="compress-run-btn"]').click()
        body = resp.value.json()
        assert body["compressed"] == 1, body
        result = body["results"][0]
        assert result["save_mode"] == "copy" and result["result_media_id"] != big_id
        assert result["width"] == 640 and result["height"] == 360
        modal.wait_for(state="hidden", timeout=5000)
        page.wait_for_timeout(800)
        items = _api_json(page, srv.base, "/api/media")["items"]
        assert len(items) == before_count + 1, "copy mode must add one new item"
        src_after = next(it for it in items if it["id"] == big_id)
        assert int(src_after["plain_size"]) == big.stat().st_size, "source must be untouched in copy mode"

        # Already well-compressed video: modal says it will be skipped and disables run.
        if page.locator('[data-testid="ql-close"]').is_visible():
            page.locator('[data-testid="ql-close"]').click()
        page.goto(srv.base, wait_until="networkidle")
        page.locator(f'[data-testid="media-card"][data-media-id="{tiny_id}"]').first.click()
        page.locator('[data-testid="ql-compress-btn"]').wait_for(state="visible", timeout=8000)
        page.locator('[data-testid="ql-compress-btn"]').click()
        modal.wait_for(state="visible", timeout=5000)
        page.wait_for_function(
            "() => !document.getElementById('compressEstimateSummary').textContent.includes('계산 중')", timeout=8000
        )
        assert "이미 충분히 압축됨" in summary.inner_text()
        assert page.locator('[data-testid="compress-run-btn"]').is_disabled()
        assert errors == [], errors
        browser.close()


def test_d1_hevc_option_same_resolution(tmp_path: Path):
    from fastapi.testclient import TestClient

    app = _make_app(tmp_path)
    big = tmp_path / "big.mp4"
    _make_high_bitrate_video(big, dur=3.0)
    with TestClient(app) as client:
        lr = client.post("/api/auth/login", json={"username": "tester", "password": "Password123!"})
        client.headers["X-CSRF-Token"] = lr.json()["csrf_token"]
        with big.open("rb") as f:
            item = client.post("/api/media/upload", files={"file": (big.name, f, "video/mp4")}).json()["item"]
        r = client.post(f"/api/media/{item['id']}/compress", json={"codec": "hevc", "save_mode": "copy"})
        assert r.status_code == 200, r.text
        body = r.json()
        if body.get("skipped"):
            return
        assert body["codec"] == "hevc"
        assert body["width"] == item["width"] and body["height"] == item["height"]
        assert body["savings_pct"] >= 15.0
        dl = client.get(f"/api/media/{body['result_media_id']}/download")
        out = tmp_path / "hevc_out.mp4"
        out.write_bytes(dl.content)
        codec = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(out)],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert codec == "hevc", codec
        assert _compute_ssim(big, out) >= 0.85


def test_d2_banner_click_replaces_bloated_edit_and_keeps_rotation(tmp_path: Path):
    from playwright.sync_api import sync_playwright
    from app.db import db_write_conn

    parent = tmp_path / "parent_small.mp4"
    bloated = tmp_path / "bloated_edit.mp4"
    rotated = tmp_path / "bloated_rot90.mp4"
    # Parent is a normally sized clip; the edit copy is the same content saved at a bloated bitrate.
    _make_normal_video(parent, dur=3.0)
    _make_high_bitrate_video(bloated, dur=3.0)
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-display_rotation", "90", "-i", str(bloated), "-c", "copy", str(rotated)],
        check=True,
    )
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        csrf, (pid, eid) = _login_upload(page, srv.base, [(parent, "video/mp4"), (rotated, "video/mp4")])
        rot_w, rot_h, _ = _probe_display(rotated)
        assert rot_h > rot_w, "fixture must display as portrait"
        with db_write_conn(srv.app.state.settings.db_path) as conn:
            conn.execute("UPDATE media_items SET parent_media_id = ? WHERE id = ?", (pid, eid))
        parent_before = next(it for it in _api_json(page, srv.base, "/api/media")["items"] if it["id"] == pid)

        page.goto(srv.base, wait_until="networkidle")
        banner = page.locator('[data-testid="bloated-edits-banner"]')
        banner.wait_for(state="visible", timeout=8000)
        text = page.locator("#bloatedEditsText").inner_text()
        assert "편집본 1개" in text and "절약" in text, text
        edit_before = next(it for it in _api_json(page, srv.base, "/api/media")["items"] if it["id"] == eid)
        # L1: replacing bloated edits now asks for confirmation first.
        page.locator('[data-testid="bloated-edits-compress-btn"]').click()
        page.locator('[data-testid="confirm-ok"]').wait_for(state="visible", timeout=5000)
        with page.expect_response(lambda r: r.url.endswith("/api/media/bloated-edits/compress")) as resp:
            page.locator('[data-testid="confirm-ok"]').click()
        data = resp.value.json()
        assert data["replaced"] == 1, data
        banner.wait_for(state="hidden", timeout=8000)

        items = _api_json(page, srv.base, "/api/media")["items"]
        edit_after = next(it for it in items if it["id"] == eid)
        parent_after = next(it for it in items if it["id"] == pid)
        assert int(edit_after["plain_size"]) < int(edit_before["plain_size"])
        assert parent_after["plain_size"] == parent_before["plain_size"]
        dl = page.request.get(f"{srv.base}/api/media/{eid}/download")
        out = tmp_path / "edit_after.mp4"
        out.write_bytes(dl.body())
        w, h, dur = _probe_display(out)
        assert (w, h) == (rot_w, rot_h), f"display orientation changed: {(rot_w, rot_h)} -> {(w, h)}"
        assert h > w
        browser.close()


TL_JS = """() => {
  const tr = document.getElementById('edTrimTrack').getBoundingClientRect();
  const mid = (id) => { const r = document.getElementById(id).getBoundingClientRect(); return (r.left + r.width / 2 - tr.left) / tr.width; };
  const ph = document.getElementById('edTrimPlayhead').getBoundingClientRect();
  const sb = document.getElementById('edTimelineScrollBar');
  const cells = Array.from(document.querySelectorAll('#edTrimFilmstrip .ed-trim-filmstrip-cell'));
  return {
    zoom: parseFloat(document.getElementById('edZoomLabel').textContent),
    start: mid('edTrimStartHandle'),
    playhead: (ph.left - tr.left) / tr.width,
    viewStart: parseFloat(sb.value) || 0,
    viewMax: parseFloat(sb.max) || 0,
    duration: document.getElementById('qlVideoEl').duration,
    current: document.getElementById('qlVideoEl').currentTime,
    trimStart: (() => { const v = document.getElementById('edTrimStartInput').value.split(':').map(Number); return v.length === 2 ? v[0] * 60 + v[1] : v[0] * 3600 + v[1] * 60 + v[2]; })(),
    cells: cells.length,
    stripFrames: cells.map(c => c.dataset.frameIdx === undefined ? null : Number(c.dataset.frameIdx)),
    stripSrc: cells.length ? cells[0].style.backgroundImage : '',
    badgeHidden: document.getElementById('edDragTimeBadge').hidden,
    badge: document.getElementById('edDragTimeBadge').textContent,
    editing: document.getElementById('quickLookOverlay').classList.contains('editing-mode'),
  };
}"""


def _expected_pct(t: float, st: dict) -> float:
    vdur = st["duration"] / max(1.0, st["zoom"])
    return min(1.0, max(0.0, (t - st["viewStart"]) / vdur))


def test_d3_d4_timeline_zoom_behavior_playwright(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    vid = tmp_path / "timeline.mp4"
    _make_high_bitrate_video(vid, dur=20.0)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        _login_upload(page, srv.base, [(vid, "video/mp4")])
        page.goto(srv.base, wait_until="networkidle")
        page.locator(".media-card").first.click()
        page.wait_for_selector("#quickLookOverlay:not([hidden])")
        page.wait_for_timeout(500)
        # Edit-mode only: ruler and zoom bar are not shown while just watching.
        assert not page.locator('[data-testid="ed-timeline-ruler"]').is_visible()
        assert not page.locator('[data-testid="ed-zoom-bar"]').is_visible()

        page.locator('[data-testid="ql-video-edit"]').first.click()
        page.locator('[data-testid="ed-timeline-ruler"]').wait_for(state="visible", timeout=5000)
        page.wait_for_timeout(1200)
        st = page.evaluate(TL_JS)
        assert st["editing"] and st["zoom"] == 1.0
        assert "filmstrip" in st["stripSrc"], f"filmstrip should use real frames, got {st['stripSrc']}"
        cells_1x = st["cells"]

        # Trim start to ~40% and note drag badge shows while dragging.
        track = page.locator("#edTrimTrack").bounding_box()
        hs = page.locator("#edTrimStartHandle").bounding_box()
        page.mouse.move(hs["x"] + hs["width"] / 2, hs["y"] + hs["height"] / 2)
        page.mouse.down()
        page.mouse.move(track["x"] + track["width"] * 0.40, hs["y"] + hs["height"] / 2, steps=6)
        dragging = page.evaluate(TL_JS)
        assert not dragging["badgeHidden"] and dragging["badge"], "drag time badge must show while dragging a handle"
        page.mouse.up()
        page.wait_for_timeout(300)
        st = page.evaluate(TL_JS)
        assert page.evaluate("document.getElementById('edDragTimeBadge').hidden") is True
        trim_start = st["trimStart"]
        assert abs(trim_start - 8.0) <= 1.0, trim_start
        # Snap: at 1x the snap step is 1s, so the handle lands on a whole second.
        assert abs(trim_start - round(trim_start)) < 0.05, f"handle did not snap: {trim_start}"

        # Wheel zoom around cursor at 45% of the track: the time under the cursor stays put.
        cursor_frac = 0.45
        before_t = st["viewStart"] + cursor_frac * (st["duration"] / st["zoom"])
        page.mouse.move(track["x"] + track["width"] * cursor_frac, track["y"] + track["height"] / 2)
        for _ in range(3):
            page.mouse.wheel(0, -120)
            page.wait_for_timeout(150)
        page.wait_for_timeout(500)
        st = page.evaluate(TL_JS)
        assert st["zoom"] > 1.5, st["zoom"]
        after_t = st["viewStart"] + cursor_frac * (st["duration"] / st["zoom"])
        assert abs(after_t - before_t) < 0.35, f"cursor anchor moved: {before_t:.2f}s -> {after_t:.2f}s"
        assert st["cells"] > cells_1x, f"zoomed filmstrip should sample denser: {cells_1x} -> {st['cells']}"
        assert abs(st["start"] - _expected_pct(trim_start, st)) < 0.02, st

        # Another UI sync (committing the trim end input) must not move handles back to unzoomed positions.
        # Pause playback so the measured video time cannot advance between playhead updates.
        page.evaluate("() => document.getElementById('qlVideoEl').pause()")
        page.wait_for_function("() => { const v = document.getElementById('qlVideoEl'); return v.paused && !v.seeking; }")
        page.locator("#edTrimEndInput").click()
        page.keyboard.press("Enter")
        page.wait_for_timeout(400)
        st2 = page.evaluate(TL_JS)
        assert st2["zoom"] == st["zoom"]
        assert abs(st2["start"] - _expected_pct(trim_start, st2)) < 0.02, f"handle drifted after sync: {st2}"
        assert abs(st2["playhead"] - _expected_pct(st2["current"], st2)) < 0.02, f"playhead drifted: {st2}"

        # Minus button zooms out.
        page.locator('[data-testid="ed-zoom-out"]').click()
        page.wait_for_timeout(300)
        st3 = page.evaluate(TL_JS)
        assert st3["zoom"] < st2["zoom"]

        # Horizontal trackpad swipe pans.
        vs_before = st3["viewStart"]
        page.mouse.move(track["x"] + track["width"] * 0.5, track["y"] + track["height"] / 2)
        page.mouse.wheel(150, 0)
        page.wait_for_timeout(300)
        st4 = page.evaluate(TL_JS)
        assert st4["viewStart"] != vs_before, "horizontal trackpad scroll should pan"

        # Scrollbar drag pans to the end.
        sb = page.locator('[data-testid="ed-timeline-scroll"]')
        assert sb.is_visible()
        box = sb.bounding_box()
        # Click the track at 20% (thumb jumps there), then drag the thumb to 80%.
        y = box["y"] + box["height"] / 2
        page.mouse.click(box["x"] + box["width"] * 0.2, y)
        page.wait_for_timeout(200)
        st4 = page.evaluate(TL_JS)
        page.mouse.move(box["x"] + box["width"] * 0.2, y)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] * 0.8, y, steps=8)
        page.mouse.up()
        page.wait_for_timeout(300)
        st5 = page.evaluate(TL_JS)
        assert abs(st5["viewStart"] - st4["viewStart"]) > 0.5, f"scrollbar drag should pan: {st4['viewStart']} -> {st5['viewStart']}"

        # Leaving edit mode hides the ruler; re-entering starts at 1.0x.
        page.locator("#edMoreBtn").click()
        page.locator("#qlOverflowMenu button", has_text="취소").filter(has_not_text="버리기").first.click()
        page.wait_for_timeout(400)
        if page.locator('[data-testid="confirm-ok"]').is_visible():
            page.locator('[data-testid="confirm-ok"]').click()
            page.wait_for_timeout(400)
        assert not page.locator('[data-testid="ed-timeline-ruler"]').is_visible()
        page.locator('[data-testid="ql-video-edit"]').first.click()
        page.locator('[data-testid="ed-timeline-ruler"]').wait_for(state="visible", timeout=5000)
        page.wait_for_timeout(500)
        assert page.evaluate(TL_JS)["zoom"] == 1.0, "zoom must reset when leaving edit mode"
        assert errors == [], errors
        browser.close()
