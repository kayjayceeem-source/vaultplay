"""End-to-end Studio clicks against a real isolated server and its CSRF checks."""
from __future__ import annotations

from contextlib import contextmanager

from pathlib import Path

from playwright.sync_api import sync_playwright

from tests import test_v190_gap_fixes_browser as gap
from tests.studio_browser_actions import StudioActions, tid

studio_server = gap.studio_server


@contextmanager
def _studio(studio_server):
    base, tmp = studio_server
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path="/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").exists() else None
        )
        try:
            ctx = browser.new_context(viewport={"width": 1280, "height": 800}, accept_downloads=True)
            gap._login_and_seed(ctx, base, tmp)
            page = ctx.new_page()
            gap._open_studio(page, base)
            yield StudioActions(page, base, tmp)
        finally:
            browser.close()


def test_every_new_studio_action_succeeds_in_browser(studio_server):
    with _studio(studio_server) as s:
        results = s.run_all()
        assert list(results) == [
            "overlay_add", "video_chroma", "layout", "pen_save",
            "animation", "transition", "template_export_import", "render",
        ]


def test_template_export_and_reimport_downloaded_file(studio_server):
    with _studio(studio_server) as s:
        s.step("overlay_add", s.add_text, autosave=True)
        s.step("template_export_import", s.templates, autosave=True)
        # The server, not the test, enforces CSRF: the same session without a token is refused.
        for route in ("export", "import"):
            r = s.page.context.request.post(f"{s.base}/api/v1/studio/templates/{route}", data={})
            assert r.status == 403


def test_browser_blocks_oversized_template_and_limits_pen_strokes(studio_server):
    with _studio(studio_server) as s:
        page = s.page
        s.menu("template")
        start = len(s.events)
        page.locator(tid("st-template-file-input")).set_input_files({
            "name": "big.json", "mimeType": "application/json", "buffer": b" " * (64 * 1024 + 1),
        })
        page.get_by_text("템플릿 파일이 너무 큽니다.", exact=False).first.wait_for(timeout=5000)
        assert not any("/templates/import" in e["path"] for e in s.events[start:])
        page.locator(tid("st-template-modal")).get_by_role("button", name="닫기").click()

        s.menu("pen")
        canvas = page.locator(tid("st-pen-canvas"))
        canvas.wait_for()
        limit = page.locator(tid("st-pen-limit"))
        fire = """(el, arg) => {
          const r = el.getBoundingClientRect();
          el.setPointerCapture = () => {};
          const send = (type, i) => el.dispatchEvent(new PointerEvent(type, {
            bubbles: true, pointerId: 1, clientX: r.left + 10 + (i % 100), clientY: r.top + 10
          }));
          if (arg === 'points') {
            send('pointerdown', 0);
            for (let i = 0; i < 2000; i++) send('pointermove', i);
            send('pointerup', 0);
          } else {
            for (let i = 0; i < arg; i++) { send('pointerdown', i); send('pointerup', i); }
          }
        }"""
        canvas.evaluate(fire, "points")
        assert "2000" in limit.inner_text()

        # 499 more strokes fill the 500-stroke limit; the next one must be refused.
        # Use incremental drawing-independent checks: clear, then create enough strokes.
        s.click("st-pen-clear")
        assert limit.inner_text() == ""
        canvas.evaluate(fire, 500)
        assert limit.inner_text() == ""
        canvas.evaluate(fire, 1)
        assert "500" in limit.inner_text()
        s.click("st-pen-undo")
        canvas.evaluate(fire, 1)
        assert limit.inner_text() == ""
        s.assert_network_ok("client limits")
