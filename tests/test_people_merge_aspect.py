"""People merge dialog: sample thumbnails keep their source aspect ratio."""
from __future__ import annotations

import io
import os
import re
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest
import uvicorn
from PIL import Image, ImageDraw
from playwright.sync_api import expect, sync_playwright

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.main import create_app

LEFT = [
    (1080, 1920), (1920, 1080), (1080, 1350), (1200, 1200),
    (1920, 1080), (2160, 3840), (1440, 1080), (1080, 1920),
    (1920, 1080), (1080, 1920), (1920, 1080), (2160, 3840),
]
RIGHT = [
    (1920, 1080), (2160, 3840), (1080, 1920), (1440, 1080),
    (1200, 1200), (1920, 1080), (1080, 1920), (1080, 1350),
    (1920, 1080), (1080, 1920), (1920, 1080), (1080, 1920),
]
PALETTE = [
    (48, 104, 154), (56, 132, 116), (173, 104, 70), (111, 91, 157),
    (53, 119, 139), (155, 83, 113), (91, 126, 70), (75, 94, 148),
]


def synthetic_image(width: int, height: int, index: int) -> bytes:
    scale = 480 / max(width, height)
    w, h = round(width * scale), round(height * scale)
    base = PALETTE[index % len(PALETTE)]
    im = Image.new("RGB", (w, h))
    draw = ImageDraw.Draw(im)
    for y in range(h):
        f = 0.75 + 0.45 * y / h
        draw.line((0, y, w, y), fill=tuple(min(255, int(c * f)) for c in base))
    m = min(w, h)
    r = int(m * 0.13)
    cx, cy = int(w * 0.7), int(h * 0.27)
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(246, 226, 177))
    draw.polygon([(0, h * .72), (w * .3, h * .38), (w * .66, h * .75),
                  (w * .84, h * .52), (w, h * .68), (w, h), (0, h)],
                 fill=tuple(int(c * .72) for c in base))
    draw.polygon([(0, h * .9), (w * .42, h * .66), (w, h * .88), (w, h), (0, h)],
                 fill=tuple(int(c * .48) for c in base))
    # Border makes any cropping visible in screenshots.
    draw.rectangle((2, 2, w - 3, h - 3), outline=(255, 255, 255), width=4)
    out = io.BytesIO()
    im.save(out, format="PNG")
    return out.getvalue()


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("people-aspect")
    settings = Settings(
        db_path=tmp / "vp.db",
        inbox_dir=tmp / "inbox",
        vault_dir=tmp / "vault",
        poll_interval_sec=60.0,
        stable_checks=2,
        cookie_secure=False,
        enable_worker=False,
    )
    init_db(settings.db_path)
    create_user(settings.db_path, "tester", "TestPass1234!", is_admin=True)
    app = create_app(settings, master_key=generate_master_key())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not srv.started and time.monotonic() < deadline:
        time.sleep(.05)
    assert srv.started
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        thread.join(timeout=5)


def fixture_data():
    people, details, images = [], {}, {}
    for pi, (pid, dims) in enumerate((("pa", LEFT), ("pb", RIGHT))):
        name = f"테스트 인물 {'A' if pi == 0 else 'B'}"
        person = {
            "id": pid, "name": name, "cover_face_id": None, "is_hidden": False,
            "is_favorite": False, "birthday": None, "media_count": len(dims),
            "face_count": len(dims), "thumbnail_url": f"/api/people/{pid}/thumbnail",
        }
        people.append(person)
        images[person["thumbnail_url"]] = synthetic_image(240, 240, pi + 2)
        items = []
        for i, (w, h) in enumerate(dims):
            mid = f"{pid}_{i}"
            video = i % 3 != 2
            items.append({
                "id": mid, "title": f"예시 {'영상' if video else '사진'} {i + 1}",
                "source_name": f"sample-{i + 1}", "mime_type": "video/mp4" if video else "image/png",
                "width": w, "height": h, "duration_sec": 15 + i if video else 0,
                "favorite": 0, "taken_at": f"2026-12-{28 - i:02d}T12:00:00Z",
                "ingested_at": f"2026-12-{28 - i:02d}T12:00:00Z", "camera_model": "",
            })
            images[f"/api/media/{mid}/thumb"] = synthetic_image(w, h, i + pi)
        details[pid] = {"person": person, "faces": [], "items": items, "total": len(items)}
    listing = {
        "named": people, "unnamed": [], "top_people": people, "hidden_count": 0,
        "min_faces": 1,
        "merge_suggestions": [{
            "target_id": "pa", "source_id": "pb",
            "target_name": people[0]["name"], "source_name": people[1]["name"],
            "target_count": len(LEFT), "source_count": len(RIGHT), "similarity": .87,
        }],
    }
    return listing, details, images


def assert_ratios(page, selector: str, dimensions: dict, expected_count: int):
    tiles = page.locator(selector)
    expect(tiles).to_have_count(expected_count)
    measured = tiles.evaluate_all("""els => els.map(el => {
        const img = el.matches('img') ? el : el.querySelector('img');
        const target = el.matches('img') ? el : (el.querySelector('.uk-mg-thumb') || el);
        const r = target.getBoundingClientRect();
        const ir = img.getBoundingClientRect();
        return {src: img.getAttribute('src'), w: r.width, h: r.height,
                iw: ir.width, ih: ir.height, nw: img.naturalWidth, nh: img.naturalHeight,
                fit: getComputedStyle(img).objectFit};
    })""")
    failures = []
    for m in measured:
        match = re.search(r"/api/media/([^/]+)/thumb", m["src"] or "")
        assert match, m
        w, h = dimensions[match.group(1)]
        expected = w / h
        for key_w, key_h in (("w", "h"), ("iw", "ih")):
            actual = m[key_w] / max(m[key_h], .001)
            if abs(actual / expected - 1) > .03:
                failures.append(f"{m['src']} {w}x{h}: displayed {m[key_w]:.1f}x{m[key_h]:.1f} ratio {actual:.3f}, expected {expected:.3f}")
                break
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_people_merge_thumbnails_keep_aspect_ratio(server, theme):
    listing, details, images = fixture_data()
    dimensions = {it["id"]: (it["width"], it["height"]) for d in details.values() for it in d["items"]}

    def mock_people(route):
        path = urlparse(route.request.url).path
        image_path = path.split("/account/", 1)[0]
        if image_path in images:
            path = image_path
        if path in images:
            route.fulfill(status=200, content_type="image/png", body=images[path])
        elif path == "/api/people":
            route.fulfill(json=listing)
        elif path.startswith("/api/people/") and path.split("/")[-1] in details:
            route.fulfill(json=details[path.split("/")[-1]])
        else:
            route.fallback()

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path="/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").exists() else None)
        try:
            ctx = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme=theme,
                                      timezone_id="America/New_York", reduced_motion="reduce")
            ctx.add_init_script(f"localStorage.setItem('vp_theme', '{theme}');")
            page = ctx.new_page()
            page.route(lambda url: "/api/people" in str(url), mock_people)
            page.route(lambda url: "/api/media/" in str(url) and "/thumb" in str(url), mock_people)
            page.goto(server, wait_until="domcontentloaded")
            page.fill('[data-testid="login-username"]', "tester")
            page.fill('[data-testid="login-password"]', "TestPass1234!")
            page.click('[data-testid="login-submit"]')
            page.wait_for_selector("#appShell:not([hidden])", timeout=15000)
            page.locator('[data-testid="nav-people"]').click()
            page.locator("#peopleMergeBanner").get_by_role("button", name="비교하기", exact=True).click()
            dialog = page.locator(".kp-compare-dialog")
            expect(dialog.locator(".kp-compare-media-grid img")).to_have_count(24)
            # Make every tile visible once so lazy images load.
            for grid_index in range(2):
                grid = dialog.locator(".kp-compare-media-grid").nth(grid_index)
                for img in grid.locator("img").all():
                    img.scroll_into_view_if_needed()
            page.wait_for_function("""() => [...document.querySelectorAll('.kp-compare-dialog img')]
                .every(i => i.complete && i.naturalWidth > 0)""")
            page.evaluate("""() => {
                document.querySelectorAll('.kp-compare-dialog, .kp-compare-media-grid')
                    .forEach(e => { e.scrollTop = 0; });
            }""")
            page.mouse.move(0, 0)
            shot_dir = os.environ.get("KP_PEOPLE_SHOTS")
            stage = os.environ.get("KP_PEOPLE_SHOT_STAGE", "after")

            def capture(name):
                if shot_dir:
                    Path(shot_dir).mkdir(parents=True, exist_ok=True)
                    page.evaluate("""() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))""")
                    page.screenshot(path=str(Path(shot_dir) / f"{stage}-{theme}-{name}.png"), animations="disabled")

            capture("merge")

            failures = []
            def check(selector, count):
                try:
                    assert_ratios(page, selector, dimensions, count)
                except AssertionError as exc:
                    failures.append(str(exc))

            check(".kp-compare-dialog .kp-compare-media", 24)

            box = dialog.bounding_box()
            assert abs(box["width"] - min(1440 * .88, 1520)) <= 2
            assert abs(box["height"] - 900 * .86) <= 2
            for grid in dialog.locator(".kp-compare-media-grid").all():
                metrics = grid.evaluate("""e => ({overflow: getComputedStyle(e).overflowY,
                    scroll: e.scrollHeight, client: e.clientHeight,
                    sw: e.scrollWidth, cw: e.clientWidth})""")
                assert metrics["overflow"] == "auto", metrics
                assert metrics["scroll"] > metrics["client"], metrics
                assert metrics["sw"] <= metrics["cw"] + 1, metrics

            # One shared slider controls both sides and persists with the Library preference.
            expect(dialog.get_by_test_id("media-grid")).to_have_count(2)
            expect(dialog.get_by_test_id("media-grid-search")).to_have_count(0)
            slider = dialog.get_by_test_id("people-compare-size")
            expect(slider).to_have_count(1)
            thumbs = dialog.locator(".kp-compare-media .uk-mg-thumb")
            before = [thumbs.nth(i).bounding_box()["height"] for i in (0, 12)]
            slider.fill("3")
            slider.dispatch_event("input")
            after = [thumbs.nth(i).bounding_box()["height"] for i in (0, 12)]
            assert all(a < b for a, b in zip(after, before)), (before, after)
            check(".kp-compare-dialog .kp-compare-media", 24)
            saved = page.evaluate("""() => Object.keys(localStorage)
                .filter(k => k.startsWith('vp_gallery_cols:'))
                .map(k => localStorage.getItem(k))""")
            assert saved == ["10"], saved
            assert page.locator("#densitySlider").input_value() == "3"
            page.evaluate("window.VP_GALLERY_ZOOM.setCols(5)")

            page.keyboard.press("Escape")
            expect(page.locator("#modalLayer")).to_be_hidden()
            page.locator('.kp-person-card[data-person-id="pa"]').click()
            expect(page.locator('[data-testid="person-media-card"]')).to_have_count(12)
            for img in page.locator('[data-testid="person-media-card"] img').all():
                img.scroll_into_view_if_needed()
            page.wait_for_function("""() => [...document.querySelectorAll('[data-testid="person-media-card"] img')]
                .every(i => i.complete && i.naturalWidth > 0)""")
            page.locator('[data-testid="person-media-card"]').first.scroll_into_view_if_needed()
            page.mouse.move(0, 0)
            capture("detail")
            check('[data-testid="person-media-card"] img', 12)

            # Narrow screens still use the same layout without horizontal overflow.
            page.locator("#personDetailBackBtn").click()
            page.set_viewport_size({"width": 390, "height": 844})
            page.locator("#peopleMergeBanner").get_by_role("button", name="비교하기", exact=True).click()
            expect(page.locator(".kp-compare-dialog .kp-compare-media")).to_have_count(24)
            check(".kp-compare-dialog .kp-compare-media", 24)
            overflow = page.locator(".kp-compare-media-grid").evaluate_all(
                "els => els.map(e => e.scrollWidth - e.clientWidth)")
            assert all(n <= 1 for n in overflow), overflow
            assert not failures, "\n".join(failures)
        finally:
            browser.close()
