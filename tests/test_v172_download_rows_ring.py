"""Downloads page rows on a fresh account, and the header activity ring."""
from __future__ import annotations

import io
import pytest
from pathlib import Path

from test_v161_d_behavior_extra import _Server, _launch
from test_v172_library_load_abort import _insert_paused_job


@pytest.mark.parametrize("status", ["queued", "sleeping", "downloading"])
def test_fresh_account_sees_download_row_and_round_ring(tmp_path: Path, status: str):
    from playwright.sync_api import sync_playwright
    from PIL import Image

    # Queued/downloading jobs would be picked up by a real worker; insert before
    # the browser opens, and only drive the UI through the browser routes below.
    with _Server(tmp_path) as srv, sync_playwright() as p:
        job = {"id": "synthetic-job", "url": "https://example.invalid/v", "title": "Sample download",
               "status": status, "preset": "1080p", "progress_pct": 50 if status == "downloading" else 0,
               "wake_at": None}
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        def downloads(route):
            active = "status=history" not in route.request.url
            items = [job] if active else []
            route.fulfill(json={
                "items": items, "jobs": items, "batches": [],
                "active_count": 1, "queue_count": 1 if status != "downloading" else 0,
                "completed_count": 0, "failed_count": 0, "paused_count": 0,
                "total_history": 0, "total_count": 1, "has_more": False,
                "youtube_cooldown_sec": 60, "yt_cooldown_remaining_sec": 60,
            })

        page.route("**/api/downloads?*", downloads)
        page.goto(srv.base + "/")
        page.fill("#loginUsername", "tester")
        page.fill("#loginPassword", "Password123!")
        page.click("#loginSubmit")
        page.wait_for_selector("#appShell:not([hidden])")
        page.click('.sidebar .nav-item[data-view="downloads"]')

        container = "#dlActiveList" if status == "downloading" else "#dlQueueList"
        row = page.locator(container + ' [data-download-id="synthetic-job"]')
        row.wait_for(state="visible", timeout=10000)
        assert "Sample download" in row.inner_text()
        if status == "sleeping":
            assert page.locator("#dlQueueCount").inner_text() == "1"

        page.wait_for_selector("#activityBtn.is-running")
        page.evaluate("""() => {
          document.querySelector('.uk-activity-ring').style.animation = 'none';
        }""")
        g = page.evaluate("""() => {
          const svg = document.querySelector('#activityBtn .uk-activity-ring');
          const r = svg.getBoundingClientRect();
          const circles = [...svg.querySelectorAll('circle')].map(c => ({
            cx: +c.getAttribute('cx'), cy: +c.getAttribute('cy'), r: +c.getAttribute('r'),
            sw: parseFloat(getComputedStyle(c).strokeWidth),
            dash: getComputedStyle(c).strokeDasharray,
            offset: getComputedStyle(c).strokeDashoffset,
          }));
          return {w: r.width, h: r.height, vb: [svg.viewBox.baseVal.width, svg.viewBox.baseVal.height],
                  circles, display: getComputedStyle(svg).display};
        }""")
        assert g["display"] != "none"
        assert abs(g["w"] - g["h"]) < 0.5
        assert g["vb"] == [36, 36]
        assert len(g["circles"]) == 2
        for c in g["circles"]:
            extent = c["r"] + c["sw"] / 2
            assert c["cx"] - extent >= 0 and c["cx"] + extent <= 36
            assert c["cy"] - extent >= 0 and c["cy"] + extent <= 36
        if status == "downloading":
            assert float(g["circles"][1]["offset"].replace("px", "")) == 50

        # Hide only the download icon and count badge; every quadrant must still
        # contain ring pixels (accent arc or its full circular track).
        page.evaluate("""() => {
          document.querySelector('#activityBtn .uk-activity-icon > svg:not(.uk-activity-ring)').style.visibility = 'hidden';
          document.getElementById('activityCount').style.visibility = 'hidden';
        }""")
        png = page.locator("#activityBtn .uk-activity-ring").screenshot()
        im = Image.open(io.BytesIO(png)).convert("RGB")
        w, h = im.size
        bg = im.getpixel((w // 2, h // 2))
        import math
        hits = [0, 0, 0, 0]
        for y in range(h):
            for x in range(w):
                dx, dy = x - w / 2 + .5, y - h / 2 + .5
                dist = math.hypot(dx, dy)
                radius = w * 15 / 36
                if abs(dist - radius) <= w * .075:
                    px = im.getpixel((x, y))
                    if sum(abs(px[i] - bg[i]) for i in range(3)) > 24:
                        q = (0 if dx >= 0 else 1) + (0 if dy >= 0 else 2)
                        hits[q] += 1
        assert all(n > 10 for n in hits), hits

        page.click('[data-testid="activity-open"]')
        page.wait_for_function("() => document.getElementById('activityBtn').getAttribute('aria-expanded') === 'true'")
        assert not errors, errors
        browser.close()
