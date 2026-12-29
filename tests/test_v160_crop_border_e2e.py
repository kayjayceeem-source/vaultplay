"""Scope addition 4: crop box is measured on the real video content, including after rotation."""
from __future__ import annotations

import socket
import subprocess
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.main import create_app
from tests.crop_border import new_black_border

CONTENT_RECT = """() => {
  const vp = document.getElementById('qlVideoViewport').getBoundingClientRect();
  const v = document.getElementById('qlVideoEl');
  const box = document.getElementById('edCropBox').getBoundingClientRect();
  return {
    vp: {x: vp.x, y: vp.y, w: vp.width, h: vp.height},
    vw: v.videoWidth, vh: v.videoHeight,
    box: {x: box.x, y: box.y, w: box.width, h: box.height},
    transform: v.style.transform,
  };
}"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make(path: Path, kind: str) -> None:
    if kind == "landscape":
        args = ["-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=2"]
    elif kind == "portrait":
        args = ["-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=30:duration=2"]
    else:
        args = ["-f", "lavfi", "-i", "testsrc2=size=1920x804:rate=30:duration=2", "-vf", "pad=1920:1080:0:138:black"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args, "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True)


def _content_rect(info: dict, rot: int) -> tuple[float, float, float, float]:
    vp = info["vp"]
    vw, vh = info["vw"], info["vh"]
    if rot in (90, 270):
        vw, vh = vh, vw
    vr = vw / vh
    pr = vp["w"] / vp["h"]
    if vr > pr:
        rw = vp["w"]
        rh = rw / vr
    else:
        rh = vp["h"]
        rw = rh * vr
    return vp["x"] + (vp["w"] - rw) / 2, vp["y"] + (vp["h"] - rh) / 2, rw, rh


def test_crop_box_tracks_video_content_and_export_has_no_new_border(tmp_path: Path):
    settings = Settings(
        db_path=tmp_path / "vp.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        poll_interval_sec=60.0,
        stable_checks=2,
        cookie_secure=False,
        enable_worker=False,
    )
    init_db(settings.db_path)
    create_user(settings.db_path, "kayjaycee", "TestPass1234!", is_admin=True)
    app = create_app(settings, master_key=generate_master_key())
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=srv.run, daemon=True).start()
    time.sleep(0.6)
    base = f"http://127.0.0.1:{port}"
    sources = {}
    for kind in ("landscape", "portrait", "letterbox"):
        sources[kind] = tmp_path / f"{kind}.mp4"
        _make(sources[kind], kind)

    problems = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path="/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").exists() else None)
            page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
            page.goto(base, wait_until="domcontentloaded")
            page.fill('[data-testid="login-username"]', "kayjaycee")
            page.fill('[data-testid="login-password"]', "TestPass1234!")
            page.click('[data-testid="login-submit"]')
            page.wait_for_selector("#appShell:not([hidden])", timeout=15000)
            ids = {}
            for kind, path in sources.items():
                ids[kind] = page.evaluate(
                    """async ({b64, name}) => {
                      const bin = atob(b64); const arr = new Uint8Array(bin.length);
                      for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
                      const f = new File([arr], name, {type: 'video/mp4'});
                      const res = await window.VP_API.uploadMedia(f, () => {}).promise;
                      return (res.item || res).id;
                    }""",
                    {"b64": __import__("base64").b64encode(path.read_bytes()).decode(), "name": path.name},
                )
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector('[data-testid="media-card"]', timeout=15000)

            for kind, mid in ids.items():
                for rot in (0, 90):
                    page.locator(f'[data-testid="media-card"][data-media-id="{mid}"]').first.click()
                    page.locator('[data-testid="ql-video-edit"]').click()
                    page.locator('[data-testid="video-tool-rotate"]').wait_for(state="visible", timeout=10000)
                    if rot == 90:
                        page.locator('[data-testid="video-tool-rotate"]').click()
                        page.wait_for_timeout(250)
                    page.locator('[data-testid="video-tool-crop"]').click()
                    page.wait_for_selector("#edCropOverlay:not([hidden])", timeout=5000)
                    for label, aspect in (("4:3", "4:3"), ("1:1", "1:1"), ("free", "free")):
                        page.click(f'[data-crop-aspect="{aspect}"]')
                        page.wait_for_timeout(200)
                        info = page.evaluate(CONTENT_RECT)
                        cx, cy, cw, ch = _content_rect(info, rot)
                        box = info["box"]
                        inside = (
                            box["x"] >= cx - 3
                            and box["y"] >= cy - 3
                            and box["x"] + box["w"] <= cx + cw + 3
                            and box["y"] + box["h"] <= cy + ch + 3
                        )
                        if not inside:
                            problems.append((kind, rot, label, "crop box outside content", box, (cx, cy, cw, ch)))
                        if label != "free":
                            want = 4 / 3 if label == "4:3" else 1.0
                            got = box["w"] / max(1, box["h"])
                            if abs(got - want) > 0.04:
                                problems.append((kind, rot, label, "aspect", round(got, 3), want))
                        if label == "free":
                            page.locator('[data-testid="video-tool-mute"]').click()
                        if False:
                            box0 = page.locator("#edCropBox").bounding_box()
                            se = page.locator("#edCropBox .crop-h.se").bounding_box()
                            page.mouse.move(se["x"] + se["width"] / 2, se["y"] + se["height"] / 2)
                            page.mouse.down()
                            page.mouse.move(box0["x"] + box0["width"] * 0.7, box0["y"] + box0["height"] * 0.7, steps=8)
                            page.mouse.up()
                            page.wait_for_timeout(150)
                        with page.expect_response(lambda r: r.url.endswith("/edit") and r.request.method == "POST") as resp_info:
                            page.locator('[data-testid="video-edit-export"]').click()
                        job = resp_info.value.json()
                        job_id = job.get("id") or job.get("job_id")
                        out_id = None
                        for _ in range(80):
                            jr = page.request.get(f"{base}/api/v1/jobs/edit").json()
                            items = jr if isinstance(jr, list) else (jr.get("jobs") or jr.get("items") or [])
                            jd = next((x for x in items if x.get("id") == job_id), None)
                            if jd and jd.get("status") == "done":
                                out_id = jd.get("result_media_id")
                                break
                            if jd and jd.get("status") in ("failed", "canceled"):
                                raise AssertionError(jd)
                            time.sleep(0.25)
                        assert out_id, (kind, rot, label, job, page.request.get(f'{base}/api/v1/jobs/edit').json())
                        dl = page.request.get(f"{base}/api/media/{out_id}/download")
                        out = tmp_path / f"out_{kind}_{rot}_{label}.mp4"
                        out.write_bytes(dl.body())
                        if new_black_border(sources[kind], out) > 0:
                            problems.append((kind, rot, label, "new black border"))
                        # export closes or stays; reopen editor for next aspect
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(200)
                        if page.locator('[data-testid="confirm-ok"]').count() and page.locator('[data-testid="confirm-ok"]').first.is_visible():
                            page.locator('[data-testid="confirm-ok"]').first.click()
                            page.wait_for_timeout(200)
                        page.locator(f'[data-testid="media-card"][data-media-id="{mid}"]').first.click()
                        page.locator('[data-testid="ql-video-edit"]').click()
                        page.locator('[data-testid="video-tool-rotate"]').wait_for(state="visible", timeout=10000)
                        if rot == 90:
                            page.locator('[data-testid="video-tool-rotate"]').click()
                            page.wait_for_timeout(200)
                        page.locator('[data-testid="video-tool-crop"]').click()
                        page.wait_for_selector("#edCropOverlay:not([hidden])", timeout=5000)
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(200)
                    if page.locator('[data-testid="confirm-ok"]').count() and page.locator('[data-testid="confirm-ok"]').first.is_visible():
                        page.locator('[data-testid="confirm-ok"]').first.click()
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(200)
            browser.close()
    finally:
        srv.should_exit = True
    assert problems == [], problems
