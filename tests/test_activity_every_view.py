"""The single activity button is reachable by real clicks in every view."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from PIL import Image
from playwright.sync_api import expect

from test_download_retry_feedback import RetryEnv, login
from test_v161_d_behavior_extra import _Server, _launch, _login_upload


VIEWS = [
    ("library", "#libraryView"),
    ("shorts", "#shortsView"),
    ("edited", "#libraryView"),
    ("collections", "#collectionsView"),
    ("people", "#peopleView"),
    ("downloads", "#downloadsView"),
    ("jobs", "#jobsView"),
    ("trash", "#trashView"),
    ("ai-settings", "#aiSettingsView"),
    ("admin", "#adminView"),
    ("studio", ".st-proj-list-head"),
]


def test_activity_button_is_shared_across_every_view(tmp_path: Path, monkeypatch):
    from playwright.sync_api import sync_playwright

    folder = os.environ.get("KP_ACTIVITY_VIEW_SHOTS")
    with _Server(tmp_path) as srv, sync_playwright() as p:
        env = RetryEnv(srv, tmp_path, monkeypatch, count=2)
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        button = page.get_by_test_id("activity-open")
        panel = page.get_by_test_id("activity-popover")

        def check(label, host, shot=None):
            try:
                expect(page.locator(host + " > #activityBtn")).to_have_count(1)
                expect(button).to_be_visible()
                assert page.locator("#activityBtn").count() == 1
                assert page.locator("#activityPopover").count() == 1
                assert page.evaluate("""() => {
                    const b = document.getElementById('activityBtn');
                    return b === window.__sharedActivityButton;
                }""")
                expect(page.locator("#activityCount")).to_have_text("2")
                box = button.bounding_box()
                viewport = page.viewport_size
                assert box and box["x"] >= 0 and box["y"] >= 0, (label, box)
                assert box["x"] + box["width"] <= viewport["width"] + 1, (label, box)
                assert box["y"] + box["height"] <= viewport["height"] + 1, (label, box)
                page.wait_for_function("""() => {
                    const b = document.getElementById('activityBtn');
                    const r = b.getBoundingClientRect();
                    const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                    return hit && b.contains(hit);
                }""")
                button.click()
                expect(panel).to_be_visible()
                expect(panel.get_by_test_id("activity-group-failed")).to_be_visible()
                assert panel.evaluate("""el => {
                    const r = el.getBoundingClientRect();
                    const hit = document.elementFromPoint(r.x + r.width / 2, r.y + 20);
                    return !!hit && el.contains(hit) &&
                        r.left >= 0 && r.right <= innerWidth + 1 &&
                        r.top >= 0 && r.bottom <= innerHeight + 1;
                }""")
                if folder and shot:
                    expect(page.locator(".toast").filter(has_text="새 편집")).to_have_count(0, timeout=10000)
                    expect(page.get_by_text("불러오는 중", exact=False).filter(visible=True)).to_have_count(0)
                    Path(folder).mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(Path(folder) / shot), animations="disabled")

                # Escape closes only the popover, leaving the underlying view open.
                page.keyboard.press("Escape")
                expect(panel).to_be_hidden()

                button.click()
                expect(panel).to_be_visible()
                # Click a neutral outside point; the underlying QuickView must remain open.
                if "#qlPhoto" in host or "#qlVideo" in host:
                    outside = page.locator(host.split(" >")[0] + " .ql-top-left .ql-title")
                elif "st-topbar" in host:
                    outside = page.locator(".st-topbar .st-autosave-dot")
                elif "st-proj" in host:
                    outside = page.locator(".st-proj-list-title")
                elif page.locator("#viewTitle").is_visible():
                    outside = page.locator("#viewTitle")
                else:
                    outside = page.locator("#shortsVideoTitle")
                if outside.is_visible():
                    outside.click(position={"x": 3, "y": 3})
                else:
                    page.mouse.click(400, 28)
                expect(panel).to_be_hidden()
            except Exception as exc:
                raise AssertionError(f"Activity check failed in {label}") from exc

        try:
            photo = tmp_path / "sample-photo.png"
            Image.new("RGB", (640, 480), (60, 120, 160)).save(photo)
            video = tmp_path / "sample-short.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                "testsrc2=size=180x320:rate=12:duration=1",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video),
            ], check=True)
            _, ids = _login_upload(page, srv.base, [(photo, "image/png"), (video, "video/mp4")])
            login(page, srv.base)
            page.evaluate("""() => {
                document.documentElement.setAttribute('data-theme', 'dark');
                window.__sharedActivityButton = document.getElementById('activityBtn');
            }""")

            for view, content in VIEWS:
                page.get_by_test_id("nav-" + view).click()
                expect(page.locator(content)).to_be_visible()
                if view == "shorts":
                    expect(page.locator("#shortsPlayerWrap")).to_be_visible()
                host = ".st-proj-list-head" if view == "studio" else ".topbar-actions"
                check(view, host, "after-activity-library-dark.png" if view == "library" else None)

            page.locator("#stProjListNewBtn").click()
            expect(page.locator("#studioView .st-topbar")).to_be_visible()
            expect(page.locator(".stp-window")).to_be_visible()
            page.locator('[data-testid="studio-picker-cancel"]').click()
            expect(page.locator(".stp-window")).to_have_count(0)
            assert page.evaluate("""() =>
                document.querySelector('.st-topbar-right').lastElementChild.id === 'activityBtn'""")
            check("studio editor", ".st-topbar-right", "after-activity-studio-dark.png")

            # Rebuilding the Studio toolbar must retain the same button.
            page.locator("#stNewProjectBtn").click()
            expect(page.locator(".st-topbar-right > #activityBtn")).to_be_visible()
            check("studio rerender", ".st-topbar-right")

            page.set_viewport_size({"width": 1024, "height": 640})
            check("studio small desktop", ".st-topbar-right")
            page.set_viewport_size({"width": 1440, "height": 900})

            page.locator("#stBackToProjectsBtn").click()
            expect(page.locator(".st-proj-list-head")).to_be_visible()
            check("studio projects again", ".st-proj-list-head")

            for media_id, stage in [(ids[0], "qlPhotoStage"), (ids[1], "qlVideoStage")]:
                page.get_by_test_id("nav-library").click()
                page.locator(f'#libraryView .media-card[data-media-id="{media_id}"]').click()
                expect(page.locator("#" + stage)).to_be_visible()
                page.mouse.move(720, 110)
                check(stage, f"#{stage} > .ql-top-right",
                      "after-activity-quickview-dark.png" if stage == "qlPhotoStage" else None)
                expect(page.locator("#quickLookOverlay")).to_be_visible()
                page.keyboard.press("Escape")
                expect(page.locator("#quickLookOverlay")).to_be_hidden()
                expect(page.locator(".topbar-actions > #activityBtn")).to_have_count(1)

            assert errors == [], errors
        finally:
            env.release()
            browser.close()
