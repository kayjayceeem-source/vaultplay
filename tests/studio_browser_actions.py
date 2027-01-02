"""Shared real-browser Studio actions. No mocked network: requests reach the real server.

Used by tests/test_v190_studio_actions_browser.py and by hands-on scripts.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.parse import urlsplit


def tid(name: str) -> str:
    return f'[data-testid="{name}"]'


class StudioActions:
    def __init__(self, page, base: str, tmp: Path):
        self.page = page
        self.base = base.rstrip("/")
        self.tmp = Path(tmp)
        self.events: list[dict] = []
        self.page_errors: list[str] = []
        self.results: dict[str, dict] = {}
        page.on("response", self._response)
        page.on("pageerror", lambda e: self.page_errors.append(str(e)))

    def _response(self, response) -> None:
        url = urlsplit(response.url)
        self.events.append({
            "method": response.request.method,
            "path": url.path,
            "status": response.status,
        })

    def click(self, target: str) -> None:
        selector = target if target.startswith("#") else tid(target)
        loc = self.page.locator(selector).first
        # Compact Studio headers move secondary controls into the project menu.
        if loc.count() and not loc.is_visible() and loc.evaluate("(el) => el.classList.contains('st-header-collapsed')"):
            source_id = loc.get_attribute("id")
            self.page.locator("#stProjectMoreBtn").click(timeout=8000)
            self.page.locator(f'#stProjectMoreMenu [data-target="{source_id}"]').click(timeout=8000)
            return
        # Narrow desktop moves toolbar buttons into the "⋯ 더보기" menu.
        in_more = self.page.locator("#stToolbarMoreMenu " + selector).count() > 0
        if in_more and not loc.is_visible():
            self.page.locator("#stToolbarMoreBtn").click(timeout=8000)
        loc.click(timeout=8000)

    def draft(self) -> dict:
        found = self.page.evaluate("""() => {
          const out = [];
          for (let i = 0; i < localStorage.length; i++) {
            try {
              const v = JSON.parse(localStorage.getItem(localStorage.key(i)));
              if (v && v.title === 'Synthetic v1.9 Test' && Array.isArray(v.overlays) && Array.isArray(v.clips)) out.push(v);
            } catch (_) {}
          }
          return out;
        }""")
        assert found, "Studio project was not saved in the browser"
        return found[-1]

    def menu(self, item: str | None = None) -> None:
        if self.page.locator(tid("studio-overlay-menu")).count():
            self.click("#stOverlayPopBtn")
            self.page.wait_for_selector(tid("studio-overlay-menu"), state="detached", timeout=5000)
        self.click("#stOverlayPopBtn")
        self.page.wait_for_selector(tid("studio-overlay-menu-tools"), timeout=6000)
        self.page.wait_for_timeout(150)
        if item:
            self.click("st-ov-menu-" + item)

    def wait_until(self, predicate, message: str, timeout: float = 10.0):
        end = time.time() + timeout
        while time.time() < end:
            value = predicate()
            if value:
                return value
            self.page.wait_for_timeout(100)
        raise AssertionError(f"{message}; network since failure check: {self.events[-12:]}")

    def assert_network_ok(self, name: str, start: int = 0) -> None:
        bad = [e for e in self.events[start:] if e["status"] >= 400]
        assert not bad, f"{name}: HTTP errors: {bad}"
        assert not self.page_errors, f"{name}: JavaScript errors: {self.page_errors}"

    def step(self, name: str, action, *, autosave: bool = False) -> None:
        start = len(self.events)
        try:
            action()
            if autosave:
                def saved():
                    self.assert_network_ok(name, start)
                    return any(
                        e["method"] in ("POST", "PUT", "PATCH")
                        and "/api/" in e["path"]
                        and "/templates/" not in e["path"]
                        and not e["path"].endswith("/overlays/png")
                        and 200 <= e["status"] < 300
                        for e in self.events[start:]
                    )
                self.wait_until(saved, f"{name}: no successful autosave request")
            self.page.wait_for_timeout(150)
            self.assert_network_ok(name, start)
        finally:
            self.results[name] = {"requests": [e for e in self.events[start:] if "/api/" in e["path"]]}

    def overlay_count(self) -> int:
        try:
            return len(self.draft()["overlays"])
        except AssertionError:
            return 0

    def wait_overlays(self, count: int) -> dict:
        def ready():
            try:
                d = self.draft()
            except AssertionError:
                return None
            return d if len(d["overlays"]) == count else None
        return self.wait_until(ready, f"expected {count} overlays")

    def add_text(self) -> None:
        before = self.overlay_count()
        self.menu()
        self.page.locator(tid("studio-overlay-menu")).get_by_role("button", name="+ 텍스트 오버레이").click()
        d = self.wait_overlays(before + 1)
        assert d["overlays"][-1]["kind"] == "text"
        if self.page.locator("#stNlePopover").count():
            self.page.keyboard.press("Escape")
        # The text button itself opens a menu; dismiss any remaining popover before continuing.
        if self.page.locator(".st-float-popover").count():
            self.page.mouse.click(5, 5)

    def close_popovers(self) -> None:
        if self.page.locator(".st-float-popover").count():
            self.page.keyboard.press("Escape")
            self.page.wait_for_timeout(100)
        if self.page.locator(".st-float-popover").count():
            # Clicking outside dismisses floating popovers in the editor.
            self.page.evaluate("() => document.body.click()")

    def video_chroma(self) -> None:
        before = self.overlay_count()
        self.menu("video")
        self.page.wait_for_selector(tid("st-video-overlay-modal"))
        self.page.locator(tid("st-chromakey-toggle")).uncheck()
        self.page.locator(tid("st-chromakey-toggle")).check()
        self.click("st-video-ov-confirm")
        ov = self.wait_overlays(before + 1)["overlays"][-1]
        assert ov["kind"] == "video" and ov["chroma_key"]["enabled"] is True, ov

    def layout(self) -> None:
        before = self.overlay_count()
        self.menu("layout")
        self.click("st-layout-split_lr")
        self.click("st-layout-apply")
        ov = self.wait_overlays(before + 1)["overlays"][-1]
        assert ov.get("layout") == "split_lr", ov

    def pen(self) -> None:
        before = self.overlay_count()
        self.menu("pen")
        canvas = self.page.locator(tid("st-pen-canvas"))
        canvas.wait_for()
        box = canvas.bounding_box()
        self.page.mouse.move(box["x"] + 20, box["y"] + 20)
        self.page.mouse.down()
        self.page.mouse.move(box["x"] + box["width"] - 20, box["y"] + box["height"] - 20, steps=6)
        self.page.mouse.up()
        with self.page.expect_response(
            lambda r: urlsplit(r.url).path == "/api/v1/studio/overlays/png" and r.request.method == "POST"
        ) as info:
            self.click("st-pen-save")
        assert info.value.status == 201, f"pen save returned {info.value.status}"
        d = self.wait_overlays(before + 1)
        assert d["overlays"][-1].get("overlay_asset_id") == info.value.json()["asset_id"]

    def animation(self) -> None:
        self.menu("anim")
        self.click("st-anim-pop")
        self.click("st-anim-apply")
        self.wait_until(
            lambda: any(o.get("animation") == "pop" for o in self.draft()["overlays"]),
            "animation was not applied",
        )

    def transition(self) -> None:
        self.click("#stTransPopBtn")
        self.click("st-trans-opt-crossfade")
        self.click("#stTransPopBtn")
        self.click("st-transition-apply-all")
        self.wait_until(
            lambda: all(c.get("transition") == "crossfade" for c in self.draft()["clips"]),
            "transition was not applied to every clip",
        )
        if self.page.locator(".st-float-popover").count():
            self.page.keyboard.press("Escape")

    def templates(self) -> None:
        self.click("#stAspectPopBtn")
        self.click("st-fill-mode-letterbox")
        self.menu("template")
        with self.page.expect_response(lambda r: urlsplit(r.url).path == "/api/v1/studio/templates/export") as ex:
            with self.page.expect_download(timeout=10000) as dl:
                self.click("st-template-export-btn")
        assert ex.value.status == 200, f"template export returned {ex.value.status}"
        assert ex.value.request.headers.get("x-csrf-token"), "template export sent no CSRF token"
        path = self.tmp / dl.value.suggested_filename
        dl.value.save_as(str(path))
        exported = json.loads(path.read_text(encoding="utf-8"))
        assert exported["fill_mode"] == "letterbox", exported
        assert exported["overlays"], exported
        self.page.wait_for_selector(tid("st-template-modal"), state="detached")

        before = self.overlay_count()
        self.menu("template")
        with self.page.expect_file_chooser() as chooser:
            self.click("st-template-import-btn")
        with self.page.expect_response(lambda r: urlsplit(r.url).path == "/api/v1/studio/templates/import") as im:
            chooser.value.set_files(str(path))
        assert im.value.status == 200, f"template import returned {im.value.status}"
        assert im.value.request.headers.get("x-csrf-token"), "template import sent no CSRF token"
        d = self.wait_overlays(before + len(exported["overlays"]))
        assert d["fillMode"] == "letterbox"
        self.page.wait_for_selector(tid("st-template-modal"), state="detached")

    def render(self) -> None:
        self.close_popovers()
        with self.page.expect_response(
            lambda r: urlsplit(r.url).path == "/api/v1/studio/render" and r.request.method == "POST",
            timeout=15000,
        ) as info:
            self.click("studio-export-download")
        resp = info.value
        assert resp.status == 202, f"render returned {resp.status}: {resp.text()}"
        job = resp.json()
        jid = job.get("job_id") or (job.get("job") or {}).get("id")
        assert jid, job

        def finished():
            r = self.page.context.request.get(f"{self.base}/api/v1/studio/jobs/{jid}")
            assert r.ok, f"job status returned {r.status}"
            data = r.json()
            status = data.get("status")
            if status in ("failed", "error", "canceled"):
                raise AssertionError(f"render failed: {data}")
            return data if status in ("done", "completed") else None

        self.wait_until(finished, "render did not finish", timeout=90)
        download = self.page.context.request.get(f"{self.base}/api/v1/studio/jobs/{jid}/download")
        assert download.status == 200, f"render download returned {download.status}"
        assert len(download.body()) > 1000

    def run_all(self) -> dict:
        actions = [
            ("overlay_add", self.add_text, True),
            ("video_chroma", self.video_chroma, True),
            ("layout", self.layout, True),
            ("pen_save", self.pen, True),
            ("animation", self.animation, True),
            ("transition", self.transition, True),
            ("template_export_import", self.templates, True),
            ("render", self.render, False),
        ]
        for name, action, autosave in actions:
            self.step(name, action, autosave=autosave)
        self.assert_network_ok("all Studio actions")
        return self.results
