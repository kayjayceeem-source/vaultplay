"""v1.6.1 browser behavior: C4 auto black-bar removal saved output, and D4 Studio wheel."""
from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from tests.crop_border import probe_size
from test_v161_d_behavior_extra import _Server, _launch, _login_upload


def _ffmpeg(*args: str) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args],
        check=True,
    )


# Bright content avoids the dark edges present in some synthetic test patterns.
def _make_barred_video(path: Path, size: str, vf: str | None) -> None:
    args = ["-f", "lavfi", "-i", f"color=c=0xd8a040:size={size}:rate=24:duration=2"]
    if vf:
        args += ["-vf", vf]
    _ffmpeg(*args, "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", str(path))


def _cropdetect(path: Path) -> tuple[int, int, int, int]:
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(path), "-vf", "cropdetect=24:2:0", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    found = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", proc.stderr)
    assert found, "ffmpeg cropdetect returned no crop"
    return tuple(int(v) for v in found[-1])  # type: ignore[return-value]


def _first_frame(path: Path):
    import io
    from PIL import Image

    data = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(path), "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"]
    )
    return Image.open(io.BytesIO(data)).convert("RGB")


@pytest.fixture
def browser_server(tmp_path: Path):
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        try:
            yield srv, page, errors
        finally:
            browser.close()


@pytest.mark.parametrize(
    "source_size,vf,expected",
    [
        ("640x280", "pad=640:480:0:100:black", (640, 280, 0, 100)),
        ("320x360", "pad=640:360:160:0:black", (320, 360, 160, 0)),
    ],
    ids=["letterbox", "pillarbox"],
)
def test_c4_auto_remove_black_bars_saves_cropped_video(browser_server, tmp_path, source_size, vf, expected):
    srv, page, errors = browser_server
    src = tmp_path / "barred.mp4"
    _make_barred_video(src, source_size, vf)
    _, (mid,) = _login_upload(page, srv.base, [(src, "video/mp4")])
    original = page.request.get(f"{srv.base}/api/media/{mid}/download").body()
    expected_crop = _cropdetect(src)
    assert expected_crop == expected

    page.goto(srv.base, wait_until="domcontentloaded")
    page.locator(f'[data-testid="media-card"][data-media-id="{mid}"]').first.click()
    page.locator('[data-testid="ql-video-edit"]').click()
    page.locator('[data-testid="video-tool-crop"]').click()
    page.wait_for_selector("#edCropOverlay:not([hidden])", timeout=5000)
    with page.expect_response(lambda r: r.url.endswith("/detect-crop") and r.request.method == "POST") as detected:
        page.locator('[data-testid="video-tool-auto-crop"]').click()
    assert detected.value.ok, f"black-bar detection failed: {detected.value.status} {detected.value.text()}"
    body = detected.value.json()
    assert body["detected"] is True, body
    page.wait_for_function("() => !document.getElementById('edAutoCropBtn').disabled")

    with page.expect_response(lambda r: r.url.endswith("/edit") and r.request.method == "POST") as saved:
        page.locator('[data-testid="video-edit-export"]').click()
    assert saved.value.ok, saved.value.text()
    job = saved.value.json()
    job_id = job.get("id") or job.get("job_id")
    out_id = None
    for _ in range(120):
        jobs = page.request.get(f"{srv.base}/api/v1/jobs/edit").json()
        items = jobs if isinstance(jobs, list) else (jobs.get("jobs") or jobs.get("items") or [])
        jd = next((x for x in items if x.get("id") == job_id), None)
        if jd and jd.get("status") == "done":
            out_id = jd.get("result_media_id")
            break
        if jd and jd.get("status") in ("failed", "canceled"):
            raise AssertionError(jd)
        time.sleep(0.25)
    assert out_id and out_id != mid, job

    out = tmp_path / "saved.mp4"
    dl = page.request.get(f"{srv.base}/api/media/{out_id}/download")
    assert dl.ok
    out.write_bytes(dl.body())
    w, h = probe_size(out)
    ew, eh, ex, ey = expected_crop
    assert abs(w - ew) <= 2 and abs(h - eh) <= 2, (w, h, expected_crop)
    assert w < probe_size(src)[0] or h < probe_size(src)[1]

    # The saved file itself must contain no remaining black bars.
    assert _cropdetect(out) == (w, h, 0, 0)
    frame = _first_frame(out)
    from PIL import Image

    edges = [
        frame.crop((0, 0, w, 1)),
        frame.crop((0, h - 1, w, h)),
        frame.crop((0, 0, 1, h)),
        frame.crop((w - 1, 0, w, h)),
    ]
    for edge in edges:
        lo, _hi = edge.convert("L").getextrema()
        assert lo > 60, "saved video edge is black"

    # Compare pixels with an independent ffmpeg crop of the source.
    reference = tmp_path / "reference.mp4"
    _ffmpeg(
        "-i", str(src), "-vf", f"crop={ew}:{eh}:{ex}:{ey}",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p",
        str(reference),
    )
    from PIL import ImageChops, ImageStat

    diff = ImageChops.difference(frame, _first_frame(reference).resize((w, h), Image.Resampling.BILINEAR))
    assert max(ImageStat.Stat(diff).mean) < 12
    assert page.request.get(f"{srv.base}/api/media/{mid}/download").body() == original
    assert errors == [], errors


def test_c4_auto_remove_leaves_video_without_bars_unchanged(browser_server, tmp_path):
    srv, page, errors = browser_server
    src = tmp_path / "clean.mp4"
    _make_barred_video(src, "640x360", None)
    _, (mid,) = _login_upload(page, srv.base, [(src, "video/mp4")])
    page.goto(srv.base, wait_until="domcontentloaded")
    page.locator(f'[data-testid="media-card"][data-media-id="{mid}"]').first.click()
    page.locator('[data-testid="ql-video-edit"]').click()
    page.locator('[data-testid="video-tool-crop"]').click()
    with page.expect_response(lambda r: r.url.endswith("/detect-crop") and r.request.method == "POST") as detected:
        page.locator('[data-testid="video-tool-auto-crop"]').click()
    assert detected.value.ok, detected.value.text()
    assert detected.value.json()["detected"] is False
    page.get_by_text("감지된 검은 띠가 없습니다.", exact=True).wait_for(state="visible", timeout=5000)
    assert errors == [], errors


STUDIO_STATE = """() => {
  const s = document.getElementById('stNleScroll');
  const canvas = s.querySelector('.st-nle-canvas');
  const clip = s.querySelector('.st-nle-clip');
  const scrolls = [];
  for (let el = s; el; el = el.parentElement) {
    scrolls.push({name: el.id || String(el.className) || el.tagName, top: el.scrollTop,
                  left: el.scrollLeft, height: el.clientHeight, full: el.scrollHeight,
                  overflow: getComputedStyle(el).overflowY});
  }
  return {
    canvasWidth: parseFloat(canvas.style.width),
    clipWidth: clip ? clip.getBoundingClientRect().width : 0,
    y: s.getBoundingClientRect().top,
    pageY: window.scrollY,
    visualScale: window.visualViewport ? window.visualViewport.scale : 1,
    scrolls,
  };
}"""


def test_d4_studio_ctrl_wheel_zooms_and_plain_wheel_scrolls_vertically(browser_server, tmp_path):
    srv, page, errors = browser_server
    src = tmp_path / "studio_source.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=30",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(src),
    )
    _login_upload(page, srv.base, [(src, "video/mp4")])
    page.goto(srv.base, wait_until="domcontentloaded")
    card = page.locator("#mediaGrid .media-card").first
    card.hover()
    card.locator(".card-act-btn[aria-label='편집실로 보내기']").click()
    page.wait_for_selector("#studioView #stNleScroll", state="visible", timeout=10000)
    page.wait_for_timeout(800)
    # A short window makes the Studio overflow vertically, as on a laptop.
    page.set_viewport_size({"width": 1280, "height": 560})
    page.wait_for_timeout(400)

    def hover_timeline():
        page.locator("#stNleScroll").scroll_into_view_if_needed()
        point = page.evaluate("""() => {
            const s = document.getElementById('stNleScroll');
            const r = s.getBoundingClientRect();
            for (const fy of [0.5, 0.25, 0.15, 0.75, 0.85]) {
                const x = r.left + Math.min(r.width / 2, 250);
                const y = r.top + r.height * fy;
                const hit = document.elementFromPoint(x, y);
                if (hit && s.contains(hit)) return {x, y};
            }
            return null;
        }""")
        assert point, "Studio timeline is not reachable with the mouse"
        page.mouse.move(point["x"], point["y"])

    def ctrl_wheel(dy):
        hover_timeline()
        page.keyboard.down("Control")
        try:
            page.mouse.wheel(0, dy)
            page.wait_for_timeout(350)
        finally:
            page.keyboard.up("Control")

    initial = page.evaluate(STUDIO_STATE)
    ctrl_wheel(-120)
    zoomed = page.evaluate(STUDIO_STATE)
    assert zoomed["canvasWidth"] > initial["canvasWidth"] * 1.1, (initial, zoomed)
    assert zoomed["clipWidth"] > initial["clipWidth"] * 1.1, (initial, zoomed)
    assert zoomed["visualScale"] == 1, "Ctrl+wheel must zoom the timeline, not the browser page"

    ctrl_wheel(120)
    unzoomed = page.evaluate(STUDIO_STATE)
    assert unzoomed["canvasWidth"] < zoomed["canvasWidth"], (zoomed, unzoomed)

    # v1.7.3 fits the whole Studio into a short window without scrolling.
    fitted = page.evaluate(STUDIO_STATE)
    assert all(s["full"] <= s["height"] + 5 for s in fitted["scrolls"] if s["name"] == "studioView"), fitted
    # Shrink the timeline with its splitter so it has vertical overflow to scroll.
    splitter = page.locator(".st-nle-resizer").bounding_box()
    assert splitter
    sx, sy = splitter["x"] + splitter["width"] / 2, splitter["y"] + splitter["height"] / 2
    page.mouse.move(sx, sy)
    page.mouse.down()
    page.mouse.move(sx, sy + 100, steps=5)
    page.mouse.up()
    page.wait_for_timeout(200)

    # Start every vertical ancestor at the top so downward scrolling has room.
    hover_timeline()
    page.evaluate("""() => {
        for (let el = document.getElementById('stNleScroll'); el; el = el.parentElement) {
            el.scrollTop = 0;
        }
    }""")
    page.wait_for_timeout(150)
    before = page.evaluate(STUDIO_STATE)
    # Keep the pointer over the timeline after resetting the scroll positions.
    point = page.evaluate("""() => {
        const s = document.getElementById('stNleScroll');
        const r = s.getBoundingClientRect();
        const top = Math.max(r.top, 0), bottom = Math.min(r.bottom, innerHeight);
        return {x: r.left + Math.min(r.width / 2, 250), y: (top + bottom) / 2};
    }""")
    page.mouse.move(point["x"], point["y"])
    under = page.evaluate(
        "p => document.getElementById('stNleScroll').contains(document.elementFromPoint(p.x, p.y))",
        point,
    )
    assert under, before
    page.mouse.wheel(0, 240)
    page.wait_for_timeout(500)
    after = page.evaluate(STUDIO_STATE)
    assert after["canvasWidth"] == before["canvasWidth"], (before, after)
    assert after["clipWidth"] == before["clipWidth"], (before, after)
    previous = {s["name"]: s["top"] for s in before["scrolls"]}
    moved = [
        s for s in after["scrolls"]
        if s["top"] > previous.get(s["name"], 0) + 5
    ]
    assert moved, ("plain wheel must scroll the Studio vertically", before, after)

    # Scrolling back up restores the vertical position without changing zoom.
    page.mouse.wheel(0, -240)
    page.wait_for_timeout(500)
    back = page.evaluate(STUDIO_STATE)
    assert back["canvasWidth"] == before["canvasWidth"], (before, back)
    name = moved[0]["name"]
    back_top = next(sc["top"] for sc in back["scrolls"] if sc["name"] == name)
    assert back_top < moved[0]["top"], (after, back)
    assert errors == [], errors
