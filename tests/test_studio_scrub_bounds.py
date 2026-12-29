"""Studio playhead scrubbing must paint only inside the displayed video."""
from __future__ import annotations

import base64
import io
import os
import subprocess
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from test_v161_d_behavior_extra import _Server, _launch, _login_upload


def _make_video(path: Path, duration: int, size: str, color: str) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
            "-i", f"color=c={color}:s={size}:r=30:d={duration}",
            "-vf", "drawbox=x=0:y=0:w=iw:h=ih/8:color=yellow:t=fill",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-g", "60",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path),
        ],
        check=True,
        timeout=60,
    )
    return path


@pytest.fixture(scope="module")
def scrub_media(tmp_path_factory):
    root = tmp_path_factory.mktemp("scrub-media")
    return (
        _make_video(root / "portrait153.mp4", 153, "270x480", "magenta"),
        _make_video(root / "landscape12.mp4", 12, "480x270", "cyan"),
    )


INSTRUMENT_JS = r"""() => {
  const log = {step: 0, start: performance.now(), events: [], shown: false, boxes: []};
  window.scrubLog = log;
  window.addEventListener('pointermove', () => { log.step++; }, true);

  function record() {
    const el = document.querySelector('.st-scrub-preview');
    const shown = !!el && !el.hidden && getComputedStyle(el).display !== 'none';
    if (shown) {
      const r = el.getBoundingClientRect();
      log.boxes.push({x:r.x, y:r.y, w:r.width, h:r.height});
    }
    if (shown === log.shown) return;
    log.shown = shown;
    const video = document.querySelector('.st-stage-frame video.is-active');
    log.events.push({
      type: shown ? 'show' : 'hide',
      ms: Math.round(performance.now() - log.start),
      step: log.step,
      videoTime: video ? Number(video.currentTime.toFixed(3)) : null
    });
  }
  new MutationObserver(record).observe(document.body, {
    subtree:true, childList:true, attributes:true, attributeFilter:['hidden','style','class']
  });

  // Simulate a long video whose requested ranges have not buffered yet.
  // The browser still performs every real seek on the synthetic media.
  window.simulateUnbuffered = enabled => {
    for (const v of document.querySelectorAll('.st-stage-frame video')) {
      if (enabled) {
        Object.defineProperty(v, 'buffered', {
          configurable:true,
          get:() => ({length:0, start:() => 0, end:() => 0})
        });
      } else {
        delete v.buffered;
      }
    }
  };
}"""


def _contained(frame, aspect):
    width = min(frame["width"], frame["height"] * aspect)
    height = width / aspect
    return {
        "x": frame["x"] + (frame["width"] - width) / 2,
        "y": frame["y"] + (frame["height"] - height) / 2,
        "width": width,
        "height": height,
    }


def _outside_pixels(raw, frame, players):
    image = np.asarray(Image.open(io.BytesIO(raw)).convert("RGB")).astype(np.int16)
    left, top = round(frame["x"]), round(frame["y"])
    right, bottom = round(frame["x"] + frame["width"]), round(frame["y"] + frame["height"])
    area = image[top:bottom, left:right]
    r, g, b = area[..., 0], area[..., 1], area[..., 2]
    colors = {
        "portrait": (r > 60) & (b > 60) & (r > g + 35) & (b > g + 35),
        "landscape": (g > 60) & (b > 60) & (g > r + 35) & (b > r + 35),
    }
    total = 0
    inside = 0
    # Crossfades between the two clips blend magenta and cyan inside the player.
    blended = (np.maximum(np.maximum(r, g), b) > 75) & (
        (np.maximum(np.maximum(r, g), b) - np.minimum(np.minimum(r, g), b)) > 45
    )
    portrait = players["portrait"]
    px0 = max(0, int(np.floor(portrait["x"])) - left)
    px1 = min(area.shape[1], int(np.ceil(portrait["x"] + portrait["width"])) - left)
    py0 = max(0, int(np.floor(portrait["y"])) - top)
    py1 = min(area.shape[0], int(np.ceil(portrait["y"] + portrait["height"])) - top)
    blended_inside = int(np.count_nonzero(blended[py0:py1, px0:px1]))

    for kind, pixels in colors.items():
        box = players[kind]
        # Allow three pixels for antialiasing at the video edges.
        x0 = max(0, int(np.floor(box["x"])) - left - 3)
        x1 = max(0, int(np.ceil(box["x"] + box["width"])) - left + 3)
        y0 = max(0, int(np.floor(box["y"])) - top - 3)
        y1 = max(0, int(np.ceil(box["y"] + box["height"])) - top + 3)
        mask = pixels.copy()
        inside += int(mask[y0:y1, x0:x1].sum())
        mask[y0:y1, x0:x1] = False
        total += int(mask.sum())
    return total, max(inside, blended_inside)


def _point(page, seconds):
    return page.evaluate(
        """t => {
          const canvas = document.querySelector('.st-nle-canvas').getBoundingClientRect();
          const ruler = document.querySelector('#stNleRuler').getBoundingClientRect();
          const px = Number(document.querySelector('.st-nle-scroll').dataset.pxPerSec);
          return {x:canvas.left + t * px, y:ruler.top + Math.min(8, ruler.height / 2), px:px};
        }""",
        seconds,
    )


def _settle(page):
    page.wait_for_function(
        """() => {
          const v = document.querySelector('.st-stage-frame video.is-active');
          const p = document.querySelector('.st-scrub-preview');
          return v && !v.seeking && v.readyState >= 2 && (!p || p.hidden);
        }""",
        timeout=15000,
    )


class _ScrubBrowser:
    def __init__(self, page, capture_dir=None):
        self.page = page
        self.capture_dir = capture_dir
        self.cdp = page.context.new_cdp_session(page)
        self.frames = []
        self.recording = False
        self.cdp.on("Page.screencastFrame", self._on_frame)
        self.cdp.send(
            "Page.startScreencast",
            {"format": "png", "maxWidth": 1440, "maxHeight": 900, "everyNthFrame": 1},
        )

    def _on_frame(self, event):
        if self.recording:
            self.frames.append((time.perf_counter(), base64.b64decode(event["data"])))
        self.cdp.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]})

    def position(self, seconds):
        page = self.page
        page.evaluate(
            """t => {
              const scroll = document.querySelector('.st-nle-scroll');
              scroll.scrollLeft = Math.max(0, t * Number(scroll.dataset.pxPerSec) - 80);
            }""",
            seconds,
        )
        p = _point(page, seconds)
        page.mouse.click(p["x"], p["y"])
        _settle(page)
        return _point(page, seconds)

    def drag(self, name, start, step_seconds, interval_ms, steps, frame, players, capture):
        page = self.page
        p = self.position(start)
        # Wait for the existing clip crossfade before recording the next drag.
        page.wait_for_function(
            """() => [...document.querySelectorAll('.st-stage-frame video')]
              .every(v => v.getAnimations().every(a => a.playState !== 'running'))"""
        )
        page.evaluate(
            """capture => {
              window.simulateUnbuffered(capture);
              Object.assign(window.scrubLog, {step:0, start:performance.now(), events:[], shown:false, boxes:[]});
            }""",
            capture,
        )
        self.frames = []
        self.recording = True
        page.mouse.move(p["x"], p["y"])
        page.mouse.down()
        begin = time.perf_counter()
        try:
            for i in range(1, steps + 1):
                delay = begin + i * interval_ms / 1000 - time.perf_counter()
                if delay > 0:
                    # Pace pointer input to represent fast, moderate and slow user drags.
                    page.wait_for_timeout(delay * 1000)
                page.mouse.move(p["x"] + i * step_seconds * p["px"], p["y"])
            # Include the current painted state while the pointer is still down.
            holding = page.screenshot()
            self.frames.append((time.perf_counter(), holding))
            log = page.evaluate("() => window.scrubLog")
        finally:
            self.recording = False
            page.mouse.up()
            page.evaluate("() => window.simulateUnbuffered(false)")

        results = []
        for index, (timestamp, raw) in enumerate(self.frames):
            outside, inside = _outside_pixels(raw, frame, players)
            results.append(
                {
                    "frame": index,
                    "ms": round((timestamp - begin) * 1000),
                    "outside": outside,
                    "inside": inside,
                }
            )
        if self.capture_dir and self.frames:
            worst = max(range(len(results)), key=lambda i: results[i]["outside"])
            overlay_events = [e for e in log["events"] if e["type"] == "show"]
            chosen = worst
            if results[worst]["outside"] <= 100 and overlay_events:
                # Keep a frame from while the thumbnail overlay was visible.
                event = overlay_events[len(overlay_events) // 2]
                following = [
                    e for e in log["events"]
                    if e["type"] == "hide" and e["ms"] >= event["ms"]
                ]
                end = following[0]["ms"] if following else event["ms"] + 1
                candidates = [i for i, q in enumerate(results) if event["ms"] <= q["ms"] <= end]
                if candidates:
                    chosen = candidates[len(candidates) // 2]
            (self.capture_dir / f"{name}.png").write_bytes(self.frames[chosen][1])

        _settle(page)
        return {"name": name, "events": log["events"], "boxes": log["boxes"], "frames": results}


def _open_studio(page, base, media):
    _login_upload(page, base, [(path, "video/mp4") for path in media])
    page.goto(base)
    page.wait_for_selector("#mediaGrid .media-card", timeout=15000)
    for i in range(len(media)):
        card = page.locator("#mediaGrid .media-card").nth(i)
        card.hover()
        card.locator(".card-select-btn").click()
    page.click('[data-testid="btn-bulkstudio"]')
    page.wait_for_function(
        """() => {
          const v = document.querySelector('.st-stage-frame video.is-active');
          return document.querySelectorAll('#stVideoTrackLane .st-nle-clip').length === 2
            && v && v.readyState >= 2 && v.videoWidth > 0;
        }""",
        timeout=20000,
    )
    _settle(page)
    page.evaluate(INSTRUMENT_JS)
    # Ensure both filmstrips are decoded before starting the drag.
    urls = page.evaluate(
        """() => [...document.querySelectorAll('#stVideoTrackLane .st-nle-filmstrip')]
          .map(e => getComputedStyle(e).backgroundImage)
        """
    )
    assert len(urls) == 2
    page.evaluate(
        """async urls => {
          await Promise.all(urls.map(async css => {
            const img = new Image();
            img.src = css.slice(5, -2);
            await img.decode();
          }));
        }""",
        urls,
    )
    clips = page.locator("#stVideoTrackLane .st-nle-clip").all_text_contents()
    portrait_first = "portrait153" in clips[0]
    return {
        "portrait": 0 if portrait_first else 12,
        "boundary": 153 if portrait_first else 12,
    }


def test_studio_playhead_drag_never_paints_outside_video(tmp_path: Path, scrub_media):
    from playwright.sync_api import TimeoutError, sync_playwright

    capture = os.environ.get("KP_SCRUB_CAPTURE_DIR")
    capture_dir = Path(capture) if capture else None
    if capture_dir:
        capture_dir.mkdir(parents=True, exist_ok=True)

    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            timeline = _open_studio(page, srv.base, scrub_media)
            browser_drag = _ScrubBrowser(page, capture_dir)
            frame = page.locator(".st-stage-frame").bounding_box()
            players = {
                "portrait": _contained(frame, 270 / 480),
                "landscape": _contained(frame, 480 / 270),
            }
            offset = timeline["portrait"]

            # First drag normally, then repeat while simulating unbuffered long-video ranges.
            cases = [
                ("natural", offset + 5, 0.5, 33, 12, False),
                ("fast", offset + 10, 1.0, 16, 24, True),
                ("moderate", offset + 35, 0.5, 33, 24, True),
                ("slow", offset + 60, 0.25, 80, 16, True),
                ("boundary", timeline["boundary"] - 2, 0.25, 33, 16, True),
                ("boundary-back", timeline["boundary"] + 2, -0.25, 33, 16, True),
                ("landscape", (158 if offset == 0 else 2), 0.25, 33, 12, True),
            ]
            failures = []
            reports = []
            for name, start, step, interval, count, unbuffered in cases:
                report = browser_drag.drag(
                    name, start, step, interval, count, frame, players, unbuffered
                )
                shows = [e for e in report["events"] if e["type"] == "show"]
                bad = [f for f in report["frames"] if f["outside"] > 100]
                blank = [f for f in report["frames"] if f["inside"] < 1000]
                summary = {
                    "name": name,
                    "frames": len(report["frames"]),
                    "bad": len(bad),
                    "max_outside": max((f["outside"] for f in report["frames"]), default=0),
                    "blank": len(blank),
                    "events": report["events"],
                }
                reports.append(summary)
                print("SCRUB", summary)
                if not report["frames"]:
                    failures.append(f"{name}: no frames captured")
                if bad:
                    failures.append(f"{name}: {len(bad)} frames painted outside the video")
                if blank:
                    failures.append(f"{name}: {len(blank)} frames lost the video")
                if name == "landscape" and not shows:
                    failures.append(f"{name}: scrub preview never appeared")
                # Every overlay must stay within one of the two displayed video rectangles.
                for box in report["boxes"]:
                    contained = any(
                        box["x"] >= player["x"] - 1
                        and box["y"] >= player["y"] - 1
                        and box["x"] + box["w"] <= player["x"] + player["width"] + 1
                        and box["y"] + box["h"] <= player["y"] + player["height"] + 1
                        for player in players.values()
                    )
                    if not contained:
                        failures.append(f"{name}: preview overlay exceeds the video bounds: {box}")
                        break

            if capture_dir:
                import json

                (capture_dir / "report.json").write_text(json.dumps(reports, indent=2))

            # Resize while a landscape thumbnail preview remains visible.
            landscape_start = 158 if offset == 0 else 2
            p0 = browser_drag.position(landscape_start)
            page.evaluate(
                """() => {
                  window.simulateUnbuffered(true);
                  // Hold the preview open as if decoding were still pending.
                  window.holdScrub = e => e.stopImmediatePropagation();
                  window.addEventListener('seeked', window.holdScrub, true);
                }"""
            )
            page.mouse.move(p0["x"], p0["y"])
            page.mouse.down()
            try:
                page.mouse.move(p0["x"] + p0["px"], p0["y"])
                page.wait_for_selector(".st-scrub-preview:not([hidden])", state="visible")
                page.set_viewport_size({"width": 1200, "height": 800})
                try:
                    page.wait_for_function(
                        """() => {
                          const f = document.querySelector('.st-stage-frame').getBoundingClientRect();
                          const p = document.querySelector('.st-scrub-preview');
                          if (!p || p.hidden) return false;
                          const r = p.getBoundingClientRect();
                          const width = Math.min(f.width, f.height * 480 / 270);
                          const height = width * 270 / 480;
                          return Math.abs(r.width - width) < 2
                            && Math.abs(r.height - height) < 2
                            && Math.abs(r.x - (f.x + (f.width - width) / 2)) < 2
                            && Math.abs(r.y - (f.y + (f.height - height) / 2)) < 2;
                        }""",
                        timeout=5000,
                    )
                except TimeoutError:
                    failures.append("resize: preview overlay did not align with the video")
                resized = page.locator(".st-stage-frame").bounding_box()
                resized_players = {
                    "portrait": _contained(resized, 270 / 480),
                    "landscape": _contained(resized, 480 / 270),
                }
                raw = page.screenshot()
                if capture_dir:
                    (capture_dir / "resized-preview.png").write_bytes(raw)
                outside, _ = _outside_pixels(raw, resized, resized_players)
                if outside > 100:
                    failures.append(f"resize: {outside} pixels painted outside the video")
            finally:
                page.mouse.up()
                page.evaluate(
                    """() => {
                      window.removeEventListener('seeked', window.holdScrub, true);
                      window.simulateUnbuffered(false);
                    }"""
                )

            assert errors == []
            assert not failures, "\n".join(failures)
        finally:
            browser.close()
