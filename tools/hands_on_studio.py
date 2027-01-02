"""Hands-on check for KeepPlay Studio: all screens and every Studio flow at 3 viewports.
Isolated temp DB/vault/cookies/yt-dlp. Synthetic media only. Never touches live.
"""
from __future__ import annotations

from dataclasses import fields
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

REPO = Path(os.environ.get("KP_REPO", str(Path(__file__).resolve().parents[1])))
RUN = os.environ.get("KP_RUN", "after")
OUT_DIR = Path(os.environ.get("KP_HANDSON_OUT", str(Path(tempfile.gettempdir()) / "keepplay-hands-on")))
SHOTS = OUT_DIR / RUN
PRODUCTION_ROOT = Path("/opt/vaultplay")


def refuse_production_paths(**paths) -> None:
    # Check before creating files: this checker must only run from a separate source copy.
    production = (PRODUCTION_ROOT, PRODUCTION_ROOT.resolve())
    for name, value in paths.items():
        if value is None:
            continue
        path = Path(value)
        for candidate in (Path(os.path.abspath(path)), path.resolve()):
            if any(candidate == root or root in candidate.parents for root in production):
                raise SystemExit(f"hands-on check refused: {name} is under production path {PRODUCTION_ROOT}: {path}")


def check_output_paths() -> None:
    refuse_production_paths(
        repo=REPO,
        checker=Path(__file__),
        output=OUT_DIR,
        screenshots=SHOTS,
        results=OUT_DIR / f"{RUN}-results.json",
    )


check_output_paths()
SHOTS.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(REPO))

from app.config import Settings
from app.crypto import generate_master_key
from app.auth import create_user
from app.db import init_db
from app.ffmpeg_bin import ffmpeg_bin
from app.main import create_app
from tests.studio_browser_actions import StudioActions
from tests.layout_checks import layout_probe, layout_errors
from tests.test_v190_gap_fixes_browser import _open_studio

VIEWS = ["library", "shorts", "edited", "studio", "shorts", "people", "downloads", "jobs", "trash"]


def isolated_settings(tmp: Path) -> Settings:
    # Settings.tmp_dir defaults to the vault's parent; use the checker's own temp directory.
    return Settings(
        db_path=tmp / "db" / "vaultplay.db",
        vault_dir=tmp / "vault",
        inbox_dir=tmp / "inbox",
        tmp_dir=tmp / "tmp",
        ytdlp_python=tmp / "ytdlp-venv" / "bin" / "python",
        poll_interval_sec=60.0,
        stable_checks=2,
        cookie_secure=False,
        enable_worker=False,
    )


def check_isolated_settings(settings: Settings) -> None:
    from app.downloader import resolve_ytdlp_python

    paths = {f.name: getattr(settings, f.name) for f in fields(settings)
             if isinstance(getattr(settings, f.name), (Path, os.PathLike))}
    paths["resolved_ytdlp_python"] = resolve_ytdlp_python(settings)[0]
    refuse_production_paths(**paths)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_synth_video(dst: Path, color: str, dur: float = 2.0) -> None:
    subprocess.run(
        [
            ffmpeg_bin(), "-hide_banner", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"color=c={color}:s=640x360:r=24:d={dur}",
            "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={dur}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(dst),
        ],
        check=True,
    )


def click_view(page, view: str) -> None:
    page.evaluate(
        """(view) => {
          const btns = Array.from(document.querySelectorAll('[data-view="' + view + '"]'));
          const inVp = btns.find(b => {
            const r = b.getBoundingClientRect();
            return r.width > 0 && r.height > 0 && r.left >= 0 && r.right <= window.innerWidth && r.top >= 0;
          });
          if (inVp) { inVp.click(); return "direct"; }
          const more = Array.from(document.querySelectorAll('button, a')).find(b => (b.textContent || '').trim() === '더보기' && b.getBoundingClientRect().width > 0);
          if (more) more.click();
          const again = btns.find(b => b.getBoundingClientRect().width > 0) || btns[0];
          if (again) again.click();
          return "more";
        }""",
        view,
    )
    page.wait_for_timeout(700)


def close_overlays(page) -> None:
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    page.evaluate(
        """() => {
          const side = document.getElementById('sidebar');
          const back = document.getElementById('sidebarBackdrop');
          const sr = side ? side.getBoundingClientRect() : null;
          const visible = sr && sr.width > 40 && sr.left >= -2 && sr.right > 40 && getComputedStyle(side).visibility !== 'hidden';
          if (visible && window.innerWidth < 800) {
            if (back && !back.hidden) back.click();
            else {
              const toggle = document.getElementById('sidebarCollapseBtn');
              if (toggle) toggle.click();
            }
          }
        }"""
    )
    page.wait_for_timeout(300)


def assert_on_top(page, selector):
    # Temporary notifications disappear on their own; check the panel afterwards.
    page.wait_for_function("""() => !Array.from(document.querySelectorAll('.toast')).some(el => {
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden';
    })""", timeout=12000)
    page.wait_for_timeout(400)
    info = page.evaluate("""(selector) => {
      const el = document.querySelector(selector);
      if (!el) return {ok: false, reason: 'missing'};
      const r = el.getBoundingClientRect();
      const x = r.left + r.width / 2;
      const y = r.top + Math.min(20, r.height / 2);
      const hit = document.elementFromPoint(x, y);
      const inside = r.width >= 2 && r.height >= 2 &&
        r.left >= -1 && r.top >= -1 && r.right <= innerWidth + 1 && r.bottom <= innerHeight + 1;
      return {
        ok: inside && !!hit && el.contains(hit),
        rect: [r.left, r.top, r.right, r.bottom].map(Math.round),
        viewport: [innerWidth, innerHeight],
        hit: hit ? (hit.id || hit.className || hit.tagName).toString() : null,
      };
    }""", selector)
    if not info["ok"]:
        raise AssertionError(f"{selector} is clipped or covered: {info}")


def studio_header_click(page, selector):
    control = page.locator(selector)
    if control.count() and control.is_visible():
        control.click()
        return
    menu = page.locator("#stProjectMoreMenu")
    if not menu.is_visible():
        page.locator("#stProjectMoreBtn").click()
        menu.wait_for(state="visible")
    menu.locator(f'[data-target="{selector[1:]}"]').click()


def check_overflow_menu(page, label, shots) -> dict:
    """Open the project menu and every secondary panel available from the header."""
    page.locator("#stProjectMoreBtn").click()
    page.locator("#stProjectMoreMenu").wait_for(state="visible")
    assert_on_top(page, "#stProjectMoreMenu")
    page.screenshot(path=str(shots / f"{label}_screen_studio_empty_menu.png"))
    probe = layout_probe(page)

    if page.locator("#stRecentProjectsBtn").is_visible():
        page.locator("#stProjectMoreBtn").click()
    studio_header_click(page, "#stRecentProjectsBtn")
    page.locator("#stProjectsPanel").wait_for(state="visible")
    page.wait_for_function("""() => document.querySelectorAll('#stProjectsList .st-project-row').length > 0""")
    assert_on_top(page, "#stProjectsPanel")
    studio_header_click(page, "#stRecentProjectsBtn")
    page.locator("#stProjectsPanel").wait_for(state="hidden")

    studio_header_click(page, "#stShortcutsBtn")
    page.locator("#stShortcutsPopover").wait_for(state="visible")
    assert_on_top(page, "#stShortcutsPopover")
    page.evaluate("() => document.body.click()")
    page.locator("#stShortcutsPopover").wait_for(state="hidden")

    studio_header_click(page, "#activityBtn")
    page.locator("#activityPopover").wait_for(state="visible")
    assert_on_top(page, "#activityPopover")
    page.keyboard.press("Escape")
    page.locator("#activityPopover").wait_for(state="hidden")

    title = page.locator(".st-title-input").input_value()
    page.locator("#stBackToProjectsBtn").click()
    page.locator("#stProjectsListView").wait_for(state="visible")
    open_listed_project(page, title)
    if page.locator(".st-title-input").input_value() != title:
        raise AssertionError("could not reopen the empty project")
    return probe


def open_listed_project(page, title):
    card = page.locator("#stProjectsListView .st-proj-card").filter(
        has=page.get_by_text(title, exact=True)
    ).first
    card.get_by_role("button", name="열기", exact=True).click()
    page.wait_for_selector(".st-title-input")
    page.wait_for_timeout(600)


def check_populated_header(page):
    studio_header_click(page, "#stExportOptsBtn")
    page.locator("#stExportPopover").wait_for(state="visible")
    assert_on_top(page, "#stExportPopover")
    page.evaluate("() => document.body.click()")
    page.locator("#stExportPopover").wait_for(state="hidden")

    if page.evaluate("innerWidth <= 768"):
        toolbar = page.locator("#stNleToolbar")
        last = toolbar.locator("button:visible").last
        last.scroll_into_view_if_needed()
        page.wait_for_timeout(200)
        box = last.bounding_box()
        bar = toolbar.bounding_box()
        if not box or not bar or box["x"] < bar["x"] - 1 or box["x"] + box["width"] > bar["x"] + bar["width"] + 1:
            raise AssertionError(f"last Studio tool is outside the toolbar: {box} {bar}")
        toolbar.evaluate("(el) => { el.scrollLeft = 0; }")
        page.wait_for_timeout(200)


def main() -> int:
    check_output_paths()
    import app as app_package
    refuse_production_paths(
        temp_root=tempfile.gettempdir(),
        app=app_package.__file__,
    )
    tmp = Path(tempfile.mkdtemp(prefix="kp19-handson2-"))
    results: dict = {"viewports": {}, "errors": []}
    try:
        settings = isolated_settings(tmp)
        refuse_production_paths(temp=tmp)
        check_isolated_settings(settings)
        db_path = settings.db_path
        vault_dir = settings.vault_dir
        inbox_dir = settings.inbox_dir
        tmp_dir = settings.tmp_dir
        for d in (db_path.parent, vault_dir, inbox_dir, tmp_dir, tmp / "ytdlp-venv"):
            d.mkdir(parents=True, exist_ok=True)
        os.environ["VAULTPLAY_YTDLP_PYTHON"] = str(settings.ytdlp_python)
        os.environ["VAULTPLAY_TMP_DIR"] = str(tmp_dir)
        init_db(db_path)
        create_user(db_path, "testadmin", "TestPassword123!", is_admin=True)
        app = create_app(settings=settings, master_key=generate_master_key())
        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        base_url = f"http://127.0.0.1:{port}"
        import urllib.request
        for _ in range(80):
            try:
                with urllib.request.urlopen(f"{base_url}/healthz", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.1)

        v1 = tmp / "synth-green.mp4"
        v2 = tmp / "synth-blue.mp4"
        _make_synth_video(v1, "0x00ff00", dur=2.0)
        _make_synth_video(v2, "0x1d4ed8", dur=2.0)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, executable_path=("/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").exists() else None))
            ctx0 = browser.new_context(viewport={"width": 1280, "height": 800})
            p0 = ctx0.new_page()
            p0.goto(base_url, wait_until="networkidle")
            setup = p0.evaluate(
                """async () => {
                  const r = await fetch('/api/auth/login', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({username: 'testadmin', password: 'TestPassword123!'})
                  });
                  const j = await r.json().catch(() => ({}));
                  return { ok: r.ok, csrf: j.csrf_token || '' };
                }"""
            )
            assert setup["ok"], setup
            csrf = setup["csrf"]
            for vp in (v1, v2):
                up = ctx0.request.post(
                    f"{base_url}/api/v1/media/upload",
                    headers={"X-CSRF-Token": csrf},
                    multipart={"file": {"name": vp.name, "mimeType": "video/mp4", "buffer": vp.read_bytes()}},
                )
                assert up.ok, f"upload failed: {up.status} {up.text()}"
            with sqlite3.connect(str(db_path)) as con:
                con.execute("UPDATE media_items SET edited_at = '2027-01-02T00:00:00Z'")
                con.execute("UPDATE media_items SET title = ? WHERE id = (SELECT MIN(id) FROM media_items)", ("아주 긴 미디어 제목 " + "긴제목" * 20,))
                con.commit()
            media_list = ctx0.request.get(f"{base_url}/api/v1/media").json()
            items = media_list.get("items") or []
            assert len(items) >= 2, items
            m1, m2 = items[0], items[1]
            proj = ctx0.request.post(
                f"{base_url}/api/v1/studio/projects/from-state",
                headers={"X-CSRF-Token": csrf},
                data={
                    "state": {
                        "title": "Synthetic v1.9 Test",
                        "aspect_ratio": "16:9",
                        "fill_mode": "blur",
                        "clips": [
                            {"uid": "c1", "media_id": m1["id"], "title": "Clip A", "in_sec": 0, "out_sec": 2.0, "duration": 2.0, "transition": "cut", "transition_duration": 0},
                            {"uid": "c2", "media_id": m2["id"], "title": "Clip B", "in_sec": 0, "out_sec": 2.0, "duration": 2.0, "transition": "cut", "transition_duration": 0},
                        ],
                        "audio_clips": [],
                        "overlays": [],
                    }
                },
            )
            assert proj.ok, proj.text()

            long_title = "아주 긴 프로젝트 제목 " + "가나다라마바사아자차카타파하" * 3
            for title, clips in ((long_title, [{"uid": "lc1", "media_id": m1["id"], "title": "Clip A", "in_sec": 0, "out_sec": 2.0, "duration": 2.0, "transition": "cut", "transition_duration": 0}]),):
                p = ctx0.request.post(
                    f"{base_url}/api/v1/studio/projects/from-state",
                    headers={"X-CSRF-Token": csrf},
                    data={"state": {"title": title, "aspect_ratio": "16:9", "fill_mode": "blur",
                                    "clips": clips, "audio_clips": [], "overlays": []}},
                )
                assert p.ok, f"seed project failed: {p.status} {p.text()}"
            storage = ctx0.storage_state()
            ctx0.close()

            viewports = [
                ("phone_390x844", {"width": 390, "height": 844}, 1),
                ("scale200_960x540", {"width": 960, "height": 540}, 2),
                ("uhd_3840x2160", {"width": 3840, "height": 2160}, 1),
            ]
            if os.environ.get('KP_HANDSON_VIEWPORT'):
                viewports = [v for v in viewports if v[0] == os.environ['KP_HANDSON_VIEWPORT']]
            for label, vp_size, dpr in viewports:
                ctx = browser.new_context(viewport=vp_size, device_scale_factor=dpr, storage_state=storage, accept_downloads=True)
                page = ctx.new_page()
                actions = StudioActions(page, base_url, tmp)
                errs: list[str] = []
                page.on("pageerror", lambda e: errs.append("pageerror: " + str(e)))
                page.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
                page.goto(base_url, wait_until="networkidle")
                page.wait_for_selector(".media-card", timeout=15000)
                screens = {}
                flows = {}
                for view in VIEWS:
                    try:
                        click_view(page, view)
                        if view == "studio":
                            open_btn = page.get_by_role("button", name="열기").first
                            if open_btn.count() > 0 and open_btn.is_visible():
                                open_btn.click()
                                page.wait_for_timeout(900)
                            close_overlays(page)
                        probe = layout_probe(page)
                        page.screenshot(path=str(SHOTS / f"{label}_screen_{view}.png"))
                        screens[view] = probe
                    except Exception as e:
                        screens[view] = {"error": str(e)[:240]}
                        results["errors"].append(f"{label} {view}: {e}")

                # Empty and long-title projects are checked before executing every Studio action.
                for state, wanted in (("studio_empty", "Empty Studio Test"), ("studio_long_title", long_title)):
                    try:
                        page.goto(base_url, wait_until="networkidle")
                        click_view(page, "studio")
                        page.wait_for_timeout(500)
                        back = page.locator("#stBackToProjectsBtn")
                        if back.count() and back.is_visible():
                            back.click()
                            page.wait_for_timeout(500)
                        if state == "studio_empty":
                            # A seeded blank project is reused by the next project, so create it through the UI.
                            page.locator("#stProjListNewBtn").click()
                            page.locator('[data-testid="studio-picker-cancel"]').click()
                            page.locator(".stp-window").wait_for(state="hidden")
                            title_input = page.locator(".st-title-input")
                            title_input.fill(wanted)
                            title_input.press("Tab")
                            page.wait_for_timeout(800)
                            actual = title_input.input_value()
                            if actual != wanted:
                                raise AssertionError(f"empty project title: {actual!r}")
                            if page.locator(".st-nle-stage .st-stage-frame").count() != 0:
                                raise AssertionError("empty project unexpectedly contains a clip")
                            if not page.locator("#stExportSaveBtn").is_disabled():
                                raise AssertionError("empty project export should be disabled")
                            screens[state] = layout_probe(page)
                            page.screenshot(path=str(SHOTS / f"{label}_screen_{state}.png"))
                            screens["studio_empty_menu"] = check_overflow_menu(page, label, SHOTS)
                            continue
                        opened = page.evaluate("""(wanted) => {
                          const buttons = Array.from(document.querySelectorAll('#stProjectsListView button'))
                            .filter(x => (x.textContent || '').trim() === '열기' && x.getBoundingClientRect().width > 0);
                          for (const b of buttons) {
                            let row = b.parentElement;
                            while (row && row.id !== 'stProjectsListView') {
                              const opens = Array.from(row.querySelectorAll('button')).filter(x => (x.textContent || '').trim() === '열기');
                              if (opens.length > 1) break;
                              if ((row.textContent || '').includes(wanted)) { b.click(); return true; }
                              row = row.parentElement;
                            }
                          }
                          return false;
                        }""", wanted)
                        if not opened:
                            raise AssertionError("project not found in Studio list")
                        page.wait_for_selector(".st-title-input", timeout=8000)
                        page.wait_for_timeout(800)
                        actual = page.locator(".st-title-input").input_value()
                        if actual != wanted:
                            raise AssertionError(f"opened wrong project: {actual!r}")
                        screens[state] = layout_probe(page)
                        page.screenshot(path=str(SHOTS / f"{label}_screen_{state}.png"))
                    except Exception as e:
                        screens[state] = {"error": str(e)[:240]}
                        results["errors"].append(f"{label} {state}: {e}")

                # Execute every Studio action and require a successful server result.
                try:
                    page.goto(base_url, wait_until="networkidle")
                    page.wait_for_selector(".media-card", timeout=15000)
                    click_view(page, "studio")
                    back = page.locator("#stBackToProjectsBtn")
                    if back.count() and back.is_visible():
                        back.click()
                    page.locator("#stProjectsListView").wait_for(state="visible")
                    open_listed_project(page, "Synthetic v1.9 Test")
                    close_overlays(page)
                    page.wait_for_selector("#stPreviewVideoA", state="attached", timeout=10000)
                    if page.locator(".st-title-input").input_value() != "Synthetic v1.9 Test":
                        raise AssertionError("could not open the populated Studio project")
                    check_populated_header(page)
                    flows["studio_populated"] = layout_probe(page)
                    page.screenshot(path=str(SHOTS / f"{label}_studio_open.png"))
                    actions.menu()
                    page.screenshot(path=str(SHOTS / f"{label}_flow_overlay_menu.png"))
                    flows["overlay_menu"] = layout_probe(page)
                    actions.run_all()
                    actions.assert_network_ok(label)
                    page.screenshot(path=str(SHOTS / f"{label}_studio_rendered.png"))
                    flows["executed_actions"] = actions.results
                    dialog = page.locator('[data-st-modal="export"] .st-modal-card')
                    dialog.wait_for(state="visible")
                    page.wait_for_timeout(250)
                    dialog_box = dialog.bounding_box()
                    if (not dialog_box or dialog_box["x"] < -1 or dialog_box["y"] < -1
                            or dialog_box["x"] + dialog_box["width"] > vp_size["width"] + 1
                            or dialog_box["y"] + dialog_box["height"] > vp_size["height"] + 1):
                        raise AssertionError(f"export dialog is outside the viewport: {dialog_box}")
                    flows["studio_rendered"] = layout_probe(page)
                    dialog.get_by_role("button", name="계속 편집", exact=True).click()
                    dialog.wait_for(state="hidden")
                except Exception as e:
                    flows["executed_actions"] = actions.results
                    flows["error"] = str(e)[:1000]
                    results["errors"].append(f"{label} flows: {e}")
                    try:
                        page.screenshot(path=str(SHOTS / f"{label}_flow_error.png"))
                    except Exception:
                        pass

                results["viewports"][label] = {
                    "screens": screens,
                    "flows": flows,
                    "console_errors": errs[:12],
                    "http_errors": [e for e in actions.events if e["status"] >= 400],
                }
                if any(e["status"] >= 400 for e in actions.events) or actions.page_errors:
                    results["errors"].append(f"{label}: HTTP or JavaScript error")
                phone = vp_size["width"] <= 768
                for view, probe in list(screens.items()):
                    if "error" not in probe:
                        results["errors"].extend(layout_errors(f"{label} {view}", probe, phone=phone))
                if "studio_populated" in flows:
                    results["errors"].extend(layout_errors(f"{label} studio_populated", flows["studio_populated"], phone=phone))
                if "studio_rendered" in flows:
                    results["errors"].extend(layout_errors(f"{label} studio_rendered", flows["studio_rendered"], phone=phone))
                if "overlay_menu" in flows:
                    results["errors"].extend(layout_errors(f"{label} overlay_menu", flows["overlay_menu"], phone=phone))
                ctx.close()
            browser.close()
        server.should_exit = True
        t.join(timeout=3)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    out = OUT_DIR / f"{RUN}-results.json"
    out.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(out), "errors": results["errors"]}, indent=2, ensure_ascii=False))
    return 1 if results["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
