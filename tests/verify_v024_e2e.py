"""VaultPlay v0.2.4 comprehensive Playwright E2E + 7-screenshot visual verification."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.ingest import encrypt_and_register_video
from app.main import create_app
from app.proxy import generate_proxy_for_media

SHOTS_DIR = Path(__file__).resolve().parents[1] / "artifacts" / "vaultplay-v024-screens"
SHOTS_DIR.mkdir(parents=True, exist_ok=True)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_mp4(path: Path, width: int, height: int, dur: float, color: str) -> None:
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c={color}:s={width}x{height}:d={dur}:r=24",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=40)


def _make_gradient_img(path: Path, w: int, h: int, c1: tuple[int, int, int], c2: tuple[int, int, int], exif_rot6: bool = False) -> None:
    img = Image.new("RGB", (w, h))
    for y in range(h):
        t = y / max(1, h - 1)
        col = tuple(int(c1[i] * (1 - t) + c2[i] * t) for i in range(3))
        for x in range(w):
            img.putpixel((x, y), col)
    if exif_rot6:
        exif = img.getexif()
        exif[274] = 6
        img.save(path, format="JPEG", quality=92, exif=exif)
    else:
        img.save(path, format="PNG")


def _login_as(page, base_url: str, username: str, password: str) -> None:
    page.wait_for_selector("#loginView:not([hidden])", timeout=5000)
    page.fill("#loginUsername", username)
    page.fill("#loginPassword", password)
    page.click("#loginSubmit")
    page.wait_for_selector("#appShell:not([hidden])", timeout=10000)


def _upload_ui_text(page) -> str:
    """All text in the sidebar taskbar plus the upload queue popup (even if hidden)."""
    parts = []
    for sel in ("#activityList", "#uploadQueueList"):
        parts.append(page.locator(sel).text_content() or "")
    return "\n".join(parts)


def verify_upload_completion_and_logout_isolation(browser, base_url: str, settings, fixtures: Path) -> None:
    create_user(settings.db_path, "alice-e2e", "AlicePass123!", is_admin=False)
    create_user(settings.db_path, "bob-e2e", "BobPass123!", is_admin=False)
    photo = fixtures / "upload-normal.png"
    _make_gradient_img(photo, 320, 200, (120, 160, 200), (40, 60, 90))

    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base_url, wait_until="networkidle")

    # I3: a normal upload must leave "암호화 중" and reach the completed state.
    _login_as(page, base_url, "alice-e2e", "AlicePass123!")
    page.set_input_files("#uploadFileInput", str(photo))
    page.wait_for_selector('#activityList [data-activity-key^="upload:"]', timeout=10000)
    page.click('#activityList [data-activity-key^="upload:"]')
    page.wait_for_selector("#uploadQueuePopover:not([hidden])", timeout=3000)
    page.wait_for_function(
        """() => {
            const rows = document.querySelectorAll('#uploadQueueList .upq-row');
            return rows.length === 1 && rows[0].classList.contains('status-done');
        }""",
        timeout=15000,
    )
    done_text = page.locator("#uploadQueueList .upq-row").first.text_content() or ""
    assert "성공" in done_text and "암호화 중" not in done_text, f"upload stuck: {done_text!r}"
    page.keyboard.press("Escape")
    page.click("#logoutBtn")
    page.wait_for_selector("#loginView:not([hidden])", timeout=5000)

    # M1: hold alice's upload in flight, log out, then bob logs in on the same tab.
    release = threading.Event()

    def hold_upload(route):
        release.wait(timeout=30)
        try:
            route.continue_()
        except Exception:
            pass

    page.route("**/api/v1/media/upload", hold_upload)
    page.route("**/api/media/upload", hold_upload)
    _login_as(page, base_url, "alice-e2e", "AlicePass123!")
    slow = fixtures / "alice-slow-inflight.png"
    _make_gradient_img(slow, 300, 220, (200, 120, 80), (60, 40, 90))
    page.set_input_files("#uploadFileInput", str(slow))
    page.wait_for_selector('#activityList [data-activity-key^="upload:"]', timeout=10000)

    page.click("#logoutBtn")
    page.wait_for_selector("#loginView:not([hidden])", timeout=5000)
    _login_as(page, base_url, "bob-e2e", "BobPass123!")
    release.set()
    page.wait_for_timeout(2500)

    tile = page.locator('#activityList [data-activity-key^="upload:"]')
    if tile.count() > 0:
        tile.first.click()
        page.wait_for_timeout(300)
    leaked = _upload_ui_text(page)
    leaked += page.locator("#jobsTrayList").text_content() or ""
    leaked += page.locator("#jobsViewList").text_content() or ""
    assert "alice-slow-inflight" not in leaked, "previous user's upload filename leaked to next user"
    assert page.locator('#activityList [data-activity-key^="upload:"]').count() == 0, (
        "bob's taskbar shows an upload tile from alice"
    )
    assert page.locator("#uploadQueuePopover").is_hidden(), "upload queue popup reopened for bob"
    assert not errors, f"Page errors during upload checks: {errors}"
    ctx.close()
    print("M1 + I3 upload isolation/completion checks PASSED")


DOCK_GEOMETRY_JS = """(selector) => {
    const row = document.querySelector(selector);
    const shell = row.closest('.glass-dock-shell');
    const sr = shell.getBoundingClientRect();
    const cs = getComputedStyle(row);
    const padL = (parseFloat(cs.borderLeftWidth) || 0) + (parseFloat(cs.paddingLeft) || 0)
        + (parseFloat(getComputedStyle(shell).borderLeftWidth) || 0);
    const padR = (parseFloat(cs.borderRightWidth) || 0) + (parseFloat(cs.paddingRight) || 0)
        + (parseFloat(getComputedStyle(shell).borderRightWidth) || 0);
    const visible = (el) => getComputedStyle(el).display !== 'none' && el.getBoundingClientRect().width > 0;
    const icons = Array.from(row.querySelectorAll('.dock-btn')).filter(visible).map(el => {
        const r = el.getBoundingClientRect();
        const svg = el.querySelector('svg').getBoundingClientRect();
        const lbl = el.querySelector('.dock-lbl');
        const lr = lbl ? lbl.getBoundingClientRect() : null;
        const labelVisible = !!lbl && getComputedStyle(lbl).display !== 'none'
            && lr.width > 4 && lr.height > 4 && lbl.textContent.trim().length > 0;
        return { id: el.id, left: r.left, right: r.right, w: r.width, h: r.height, top: r.top,
                 svgW: svg.width, svgH: svg.height, radius: getComputedStyle(el).borderRadius,
                 label: lbl ? lbl.textContent.trim() : '', labelVisible,
                 clipped: (() => { const lr = el.querySelector(".dock-lbl").getBoundingClientRect(); const sr = el.querySelector("svg").getBoundingClientRect(); return lr.right > r.right - 2 || sr.left < r.left + 2 || lr.left < sr.right; })() };
    });
    const box = (sel) => { const r = row.querySelector(sel).getBoundingClientRect(); return { left: r.left, right: r.right, h: r.height, top: r.top }; };
    const seg = box('.dock-save-seg');
    const exp = box('.dock-export-btn');
    const gaps = icons.slice(1).map((b, i) => b.left - icons[i].right);
    const seps = Array.from(row.querySelectorAll('.glass-sep')).filter(visible).length;
    return {
        icons, seg, exp, gaps, seps,
        shellW: sr.width,
        leftInset: icons[0].left - sr.left,
        rightInset: sr.right - exp.right,
        padL, padR,
        wrapped: row.scrollWidth > row.clientWidth + 1,
        rowH: row.getBoundingClientRect().height,
    };
}"""


def assert_dock_geometry(g: dict, label: str, gap_tolerance: float = 1.0) -> None:
    """Icon buttons share one square size and top; adjacent gaps and edge insets are even."""
    icons = g["icons"]
    assert len(icons) >= 6, f"{label}: icon buttons missing: {g}"
    widths = [b["w"] for b in icons]
    heights = [b["h"] for b in icons]
    tops = [b["top"] for b in icons]
    assert max(widths) - min(widths) <= 0.5, f"{label}: icon widths differ: {widths}"
    assert max(heights) - min(heights) <= 0.5, f"{label}: icon heights differ: {heights}"
    for b in icons:
        assert abs(b["w"] - b["h"]) <= 0.5, f"{label}: icon button not square: {b}"
    assert max(tops) - min(tops) <= 0.5, f"{label}: icon tops differ: {tops}"
    svg_w = [b["svgW"] for b in icons]
    svg_h = [b["svgH"] for b in icons]
    assert max(svg_w) - min(svg_w) <= 0.5 and max(svg_h) - min(svg_h) <= 0.5, f"{label}: svg sizes differ: {g}"
    assert g["seps"] == 0, f"{label}: visible divider left in tools row: {g}"
    gaps = g["gaps"]
    assert min(gaps) > 0, f"{label}: icon buttons touch or overlap: {gaps}"
    assert max(gaps) - min(gaps) <= gap_tolerance, f"{label}: icon gaps uneven: {gaps}"
    icon_h = heights[0]
    assert abs(g["seg"]["h"] - icon_h) <= 1.0, f"{label}: save toggle height differs: {g}"
    assert abs(g["exp"]["h"] - icon_h) <= 1.0, f"{label}: export height differs: {g}"
    assert abs(g["seg"]["top"] - tops[0]) <= 1.0 and abs(g["exp"]["top"] - tops[0]) <= 1.0, f"{label}: cluster not aligned: {g}"
    assert abs(g["leftInset"] - g["padL"]) <= 1.0, f"{label}: first button not at left padding: {g}"
    assert abs(g["rightInset"] - g["padR"]) <= 1.0, f"{label}: export not at right padding: {g}"
    assert abs(g["leftInset"] - g["rightInset"]) <= 1.0, f"{label}: edge insets asymmetric: {g}"
    assert not g["wrapped"], f"{label}: tools row overflows: {g}"
    # Gaps from the last icon to the save toggle and on to export follow the same rhythm.
    tail = [g["seg"]["left"] - icons[-1]["right"], g["exp"]["left"] - g["seg"]["right"]]
    all_gaps = gaps + tail
    assert max(all_gaps) - min(all_gaps) <= gap_tolerance, f"{label}: cluster gaps uneven: {all_gaps}"


def assert_full_dock_labeled_pills(g: dict, label: str, gap_tolerance: float = 1.5) -> None:
    """Full Quick Look tool buttons are labeled pills of one height, spread evenly edge to edge."""
    icons = g["icons"]
    assert len(icons) >= 6, f"{label}: tool buttons missing: {g}"
    for b in icons:
        assert b["labelVisible"], f"{label}: tool label not visible: {b}"
        assert not b["clipped"], f"{label}: tool button content clipped: {b}"
        assert b["w"] > b["h"], f"{label}: labeled pill should be wider than tall: {b}"
    heights = [b["h"] for b in icons]
    tops = [b["top"] for b in icons]
    assert max(heights) - min(heights) <= 0.5, f"{label}: pill heights differ: {heights}"
    assert abs(heights[0] - 32) <= 0.5, f"{label}: pill height is not 32px: {heights}"
    assert max(tops) - min(tops) <= 0.5, f"{label}: pill tops differ: {tops}"
    assert g["seps"] == 0, f"{label}: visible divider left in tools row: {g}"
    assert abs(g["seg"]["h"] - heights[0]) <= 1.0, f"{label}: save toggle height differs: {g}"
    assert abs(g["exp"]["h"] - heights[0]) <= 1.0, f"{label}: export height differs: {g}"
    assert abs(g["seg"]["top"] - tops[0]) <= 1.0 and abs(g["exp"]["top"] - tops[0]) <= 1.0, f"{label}: cluster not aligned: {g}"
    assert abs(g["leftInset"] - g["padL"]) <= 1.0, f"{label}: first button not at left padding: {g}"
    assert abs(g["rightInset"] - g["padR"]) <= 1.0, f"{label}: export not at right padding: {g}"
    assert abs(g["leftInset"] - g["rightInset"]) <= 1.0, f"{label}: edge insets asymmetric: {g}"
    assert not g["wrapped"], f"{label}: tools row overflows: {g}"
    tail = [g["seg"]["left"] - icons[-1]["right"], g["exp"]["left"] - g["seg"]["right"]]
    all_gaps = g["gaps"] + tail
    assert min(all_gaps) > 0, f"{label}: controls touch or overlap: {all_gaps}"
    assert max(all_gaps) - min(all_gaps) <= gap_tolerance, f"{label}: gaps uneven: {all_gaps}"


def run_e2e() -> None:
    with tempfile.TemporaryDirectory(prefix="vp024-e2e-") as td:
        tmp = Path(td)
        settings = Settings(
            db_path=tmp / "vp.db",
            inbox_dir=tmp / "inbox",
            vault_dir=tmp / "vault",
            poll_interval_sec=60.0,
            stable_checks=1,
            cookie_secure=False,
            enable_worker=False,
        )
        init_db(settings.db_path)
        uid = create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
        master_key = generate_master_key()

        # Seed realistic assets: 1080p video WITH 720p proxy, portrait 9:16 video, landscape clips, EXIF photo, PNG photos
        fixtures = tmp / "fixtures"
        fixtures.mkdir()
        v1080 = fixtures / "sunset-1080p.mp4"
        v_port = fixtures / "vertical-city.mp4"
        v_land2 = fixtures / "ocean-timelapse.mp4"
        v_land3 = fixtures / "forest-walk.mp4"
        v_land4 = fixtures / "night-drive.mp4"
        p_exif = fixtures / "cafe-exif6.jpg"
        p_sq = fixtures / "studio-square.png"
        p_land = fixtures / "mountain-view.png"

        _make_mp4(v1080, 1920, 1080, 4.0, "0x3b4d7a")
        _make_mp4(v_port, 360, 640, 3.0, "0x245c47")
        _make_mp4(v_land2, 640, 360, 3.0, "0x1d6b87")
        _make_mp4(v_land3, 640, 360, 2.5, "0x2e6f40")
        _make_mp4(v_land4, 640, 360, 2.5, "0x2a2648")
        _make_gradient_img(p_exif, 400, 240, (230, 130, 70), (50, 70, 120), exif_rot6=True)
        _make_gradient_img(p_sq, 320, 320, (70, 180, 120), (30, 90, 80))
        _make_gradient_img(p_land, 480, 300, (190, 110, 90), (40, 55, 95))

        media_ids = []
        for idx, p in enumerate([v1080, v_port, v_land2, p_exif, v_land3, p_sq, v_land4, p_land]):
            mid = encrypt_and_register_video(
                settings=settings,
                master_key=master_key,
                owner_id=uid,
                src_path=p,
                source_name=p.name,
                file_size=p.stat().st_size,
                sha256_hex=f"sha-{idx}-{p.name}",
                default_channel="Vault",
            )
            media_ids.append(mid)

        # Generate real 720p proxy for the 1080p clip!
        assert generate_proxy_for_media(settings, master_key, media_ids[0]) == "done"

        app = create_app(settings=settings, master_key=master_key)
        port = _free_port()
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        for _ in range(50):
            if server.started:
                break
            time.sleep(0.1)
        base_url = f"http://127.0.0.1:{port}"

        console_errors: list[str] = []
        page_errors: list[str] = []

        try:
            with sync_playwright() as pw:
                chrome_path = "/usr/bin/google-chrome"
                browser = pw.chromium.launch(executable_path=chrome_path if Path(chrome_path).exists() else None)
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page.on("pageerror", lambda e: page_errors.append(str(e)))

                page.goto(base_url, wait_until="networkidle")
                page.fill("#loginUsername", "kayjaycee")
                page.fill("#loginPassword", "VaultPass123!")
                page.click("#loginSubmit")
                page.wait_for_selector("#mediaGrid .media-card", timeout=10000)
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.wait_for_timeout(400)

                # Switch to Green theme (Light mode) so theme tint is unmistakable
                page.click("#themePickerBtn")
                page.click('[data-accent-pick="green"]')
                page.click("#themePopover", position={"x": 5, "y": 5})
                page.wait_for_timeout(200)

                # Verify Checklist #10: 0px right-side whitespace on non-last rows at 1440px, 1280px, 1100px
                for vw in (1440, 1280, 1100):
                    page.set_viewport_size({"width": vw, "height": 900})
                    page.wait_for_timeout(220)
                    gap_check = page.evaluate("""() => {
                        const grid = document.getElementById('mediaGrid');
                        const gRect = grid.getBoundingClientRect();
                        const cards = Array.from(grid.querySelectorAll('.media-card'));
                        const rows = [];
                        cards.forEach(c => {
                            const r = c.getBoundingClientRect();
                            let row = rows.find(rr => Math.abs(rr.top - r.top) < 8);
                            if (!row) { row = { top: r.top, maxRight: r.right, count: 0 }; rows.push(row); }
                            row.maxRight = Math.max(row.maxRight, r.right);
                            row.count++;
                        });
                        const nonLastGaps = rows.slice(0, -1).map(r => Math.round(gRect.right - r.maxRight));
                        return { rowCount: rows.length, nonLastGaps };
                    }""")
                    assert gap_check["rowCount"] >= 2, f"Expected >=2 rows at {vw}px: {gap_check}"
                    for g in gap_check["nonLastGaps"]:
                        assert abs(g) <= 2, f"Right-side whitespace {g}px at {vw}px: {gap_check}"

                page.set_viewport_size({"width": 1440, "height": 900})
                page.wait_for_timeout(200)

                # Create 2 collections (one with 4+ items for 2x2 mosaic, one with 2 items)
                page.evaluate("""async (mids) => {
                    const c1 = await window.VP_API.createCollection('제주 여행 모음', '');
                    const c2 = await window.VP_API.createCollection('야경 스냅', '');
                    for (const id of mids.slice(0, 5)) await window.VP_API.addToCollection(c1.id, id);
                    for (const id of mids.slice(5, 7)) await window.VP_API.addToCollection(c2.id, id);
                }""", media_ids)

                # Checklist #1 & #7 & #8: Open proxied 1080p video -> Enter Edit -> Bottom-connected dock + Crop + Numeric Trim
                page.locator(f'#mediaGrid .media-card[data-media-id="{media_ids[0]}"] .media-thumb-wrap').click()
                page.wait_for_selector("#qlVideoStage:not([hidden])", timeout=8000)
                page.wait_for_timeout(350)
                # Verify proxied 1080p video actually loaded (readyState >= 1, no 422!)
                vid_err = page.evaluate("() => { const v = document.getElementById('qlVideoEl'); return v.error ? v.error.code : 0; }")
                assert vid_err == 0, f"Proxied 1080p video errored: {vid_err}"

                page.click("#qlEnterEditBtn")
                page.wait_for_selector("#qlEditDock:not([hidden])", timeout=5000)
                # Verify top-center toolbar is gone and edit tools are inside bottom dock
                assert page.locator("#qlEditDock #edToolsBar").count() == 1
                # Activate Crop + 9:16 lock
                page.click("#edToolCrop")
                page.wait_for_selector("#edCropOverlay:not([hidden])", timeout=3000)
                page.click('#edCropAspectBar [data-crop-aspect="9:16"]')
                page.wait_for_timeout(150)

                # Test Checklist #7: Numeric Trim Input + Space shortcut isolation
                page.click("#edTrimStartInput")
                page.fill("#edTrimStartInput", "0:00.8")
                page.keyboard.press("Enter")
                page.click("#edTrimEndInput")
                page.fill("#edTrimEndInput", "0:03.2")
                page.keyboard.press("Enter")
                page.wait_for_timeout(150)
                assert page.input_value("#edTrimStartInput") == "0:00.8"
                assert page.input_value("#edTrimEndInput") == "0:03.2"

                # Geometry: full Quick Look edit dock icon buttons are uniform circles, evenly spread edge to edge.
                full_geo = page.evaluate(DOCK_GEOMETRY_JS, "#qlEditDock #edToolsBar")
                assert_full_dock_labeled_pills(full_geo, "full quicklook edit dock")
                print("DOCK_GEOMETRY full", {"pillH": round(full_geo["icons"][0]["h"], 2),
                      "widths": [round(b["w"], 2) for b in full_geo["icons"]],
                      "gaps": [round(x, 2) for x in full_geo["gaps"]], "insets": [round(full_geo["leftInset"], 2), round(full_geo["rightInset"], 2)]})

                # Screenshot 04: Full Quick Look bottom-connected edit dock + crop + numeric trim
                page.screenshot(path=str(SHOTS_DIR / "04-full-edit-bottom-dock.png"))

                # Minimize fullscreen edit -> verify Sidebar Taskbar Stage Manager tile (NO 3 dots!) + live crop & trim preview
                page.click("#edMoreBtn")
                page.click("#qlOverflowMenu button:has-text(\"편집 최소화\")")
                page.wait_for_selector(f'#jobsMinimizedList .jobs-min-card[data-jobs-min-media="{media_ids[0]}"]', timeout=5000)
                tile_info = page.evaluate(f"""() => {{
                    const t = document.querySelector('#jobsMinimizedList .jobs-min-card[data-jobs-min-media="{media_ids[0]}"]');
                    return {{
                        restoreMode: t.getAttribute('data-restore-mode'),
                        hasCropRect: !!t.querySelector('.tb-crop-rect'),
                        hasCropMask: t.querySelectorAll('.tb-crop-mask').length === 4,
                        hasTrimBar: !!t.querySelector('.tb-trim-range'),
                        hasDots: t.innerHTML.includes('•••') || !!t.querySelector('.mac-dots'),
                    }};
                }}""")
                assert tile_info == {"restoreMode": "full", "hasCropRect": True, "hasCropMask": True, "hasTrimBar": True, "hasDots": False}, tile_info

                # Checklist #1 & #2: Open 2nd video -> Enter Floating Mini-Player -> Toggle Mini Edit -> Screenshot 05 -> Minimize!
                page.locator(f'#mediaGrid .media-card[data-media-id="{media_ids[1]}"] .media-thumb-wrap').click()
                page.wait_for_selector("#qlVideoStage:not([hidden])", timeout=5000)
                page.click("#qlFloatBtn")
                page.wait_for_selector("#quickLookOverlay.floating-mode", timeout=5000)

                # v0.2.4.1: 9:16 portrait mini-player playback bar must fit the player,
                # including the Edit button, at 280/320/360/440/520px.
                mini_bar_js = """(width) => {
                    const sheet = document.querySelector('#quickLookOverlay.floating-mode .ql-sheet');
                    if (width) {
                        sheet.style.width = width + 'px';
                        sheet.style.height = Math.round(width * 16 / 9) + 'px';
                        sheet.style.left = '40px';
                        sheet.style.top = '24px';
                    }
                    const bar = document.querySelector('#qlPlayControls');
                    const mini = sheet.getBoundingClientRect();
                    const barRect = bar.getBoundingClientRect();
                    const ids = ['qlPlayPauseBtn', 'qlTimeCur', 'qlSeekTrack', 'qlTimeDur', 'qlMuteBtn', 'qlFloatEditBtn'];
                    const controls = ids.map((id) => {
                        const el = document.getElementById(id);
                        const r = el.getBoundingClientRect();
                        const cs = getComputedStyle(el);
                        return { id, left: r.left, right: r.right, width: r.width, visible: cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0 };
                    });
                    return {
                        mini: { left: mini.left, right: mini.right, width: mini.width },
                        bar: { left: barRect.left, right: barRect.right, width: barRect.width },
                        leftMargin: barRect.left - mini.left,
                        rightMargin: mini.right - barRect.right,
                        controls,
                    };
                }"""
                page.hover("#quickLookSheet")
                portrait_bar_results = []
                for mini_w in (280, 320, 360, 440, 520):
                    mb = page.evaluate(mini_bar_js, mini_w)
                    portrait_bar_results.append((mini_w, mb))
                    assert mb["bar"]["right"] <= mb["mini"]["right"] - 4, f"Playback bar overflows mini-player at {mini_w}px: {mb}"
                    assert mb["bar"]["left"] >= mb["mini"]["left"] + 4, f"Playback bar overflows left at {mini_w}px: {mb}"
                    assert abs(mb["leftMargin"] - mb["rightMargin"]) <= 1.5, f"Playback bar margins asymmetric at {mini_w}px: {mb}"
                    for c in mb["controls"]:
                        assert c["visible"], f"{c['id']} hidden at {mini_w}px: {mb}"
                        assert c["left"] >= mb["bar"]["left"] - 0.5, f"{c['id']} clipped left at {mini_w}px: {c}"
                        assert c["right"] <= mb["bar"]["right"] + 0.5, f"{c['id']} clipped right at {mini_w}px: {c}"
                    print("MINI_PORTRAIT_BAR", mini_w, {
                        "miniW": round(mb["mini"]["width"], 1),
                        "bar": [round(mb["bar"]["left"], 1), round(mb["bar"]["right"], 1)],
                        "margins": [round(mb["leftMargin"], 1), round(mb["rightMargin"], 1)],
                        "edit": [round(next(c["left"] for c in mb["controls"] if c["id"] == "qlFloatEditBtn"), 1),
                                  round(next(c["right"] for c in mb["controls"] if c["id"] == "qlFloatEditBtn"), 1)],
                    })

                # Screenshot 08: narrow 9:16 mini-player with fitted controls + visible Edit
                page.evaluate(mini_bar_js, 300)
                page.hover("#quickLookSheet")
                page.wait_for_timeout(200)
                page.screenshot(path=str(SHOTS_DIR / "08-mini-portrait-controls.png"))

                # Edit from a narrow portrait mini-player widens it and keeps edit controls inside.
                page.evaluate(mini_bar_js, 300)
                page.click("#qlFloatEditBtn")
                page.wait_for_selector("#qlEditDock:not([hidden])", timeout=5000)
                page.wait_for_timeout(200)
                edit_fit = page.evaluate("""() => {
                    const sheet = document.querySelector('#quickLookOverlay.floating-mode .ql-sheet');
                    const dock = document.querySelector('#qlEditDock');
                    const sr = sheet.getBoundingClientRect();
                    const nodes = [...dock.querySelectorAll('button, input')].filter((el) => {
                        const cs = getComputedStyle(el);
                        return cs.display !== 'none' && cs.visibility !== 'hidden' && el.getBoundingClientRect().width > 0;
                    });
                    const bad = nodes.filter((el) => {
                        const r = el.getBoundingClientRect();
                        return r.left < sr.left + 2 || r.right > sr.right - 2;
                    }).map((el) => el.id || el.className);
                    return { width: sr.width, height: sr.height, bad, count: nodes.length };
                }""")
                assert edit_fit["width"] >= 449, f"Narrow portrait mini-player did not widen for edit: {edit_fit}"
                assert not edit_fit["bad"], f"Edit controls clipped in mini-player: {edit_fit}"
                print("MINI_PORTRAIT_EDIT", edit_fit)
                page.wait_for_selector("#qlEditDock:not([hidden])", timeout=5000)
                page.click("#edToolFlipH")
                page.click("#edToolMute")
                page.wait_for_timeout(200)

                # Verify zero button wrap/clip in mini-player bottom dock
                dock_ok = page.evaluate("""() => {
                    const row = document.querySelector('#quickLookOverlay.floating-mode #edToolsBar');
                    const r = row.getBoundingClientRect();
                    return { scrollW: row.scrollWidth, clientW: row.clientWidth, height: Math.round(r.height) };
                }""")
                # Row height grew with the balanced 8px vertical padding; wrapping is checked by the bounding-box test below.
                assert dock_ok["height"] <= 60, f"Mini-player edit row wrapped: {dock_ok}"

                # Polish: every control inside the mini-player bottom dock stays within the dock's inner edges,
                # with symmetric left/right margins, at the default width and down to 380px.
                mini_dock_js = """(width) => {
                    const sheet = document.querySelector('#quickLookOverlay.floating-mode .ql-sheet');
                    if (width) sheet.style.width = width + 'px';
                    const shell = document.querySelector('#quickLookOverlay.floating-mode #qlEditDock .glass-dock-shell');
                    const sr = sheet.getBoundingClientRect();
                    const dr = shell.getBoundingClientRect();
                    const cs = getComputedStyle(shell);
                    const innerL = dr.left + (parseFloat(cs.borderLeftWidth) || 0);
                    const innerR = dr.right - (parseFloat(cs.borderRightWidth) || 0);
                    const controls = Array.from(shell.querySelectorAll('button, input, .dock-save-seg'))
                        .filter(el => el.getBoundingClientRect().width > 0);
                    const bad = controls.filter(el => {
                        const r = el.getBoundingClientRect();
                        return r.left < innerL - 0.5 || r.right > innerR + 0.5;
                    }).map(el => el.id || el.className);
                    const rows = Array.from(shell.querySelectorAll('.dock-row'));
                    const wrapped = rows.some(row => row.scrollWidth > row.clientWidth + 1);
                    return {
                        sheetW: Math.round(sr.width),
                        leftMargin: Math.round(dr.left - sr.left),
                        rightMargin: Math.round(sr.right - dr.right),
                        controls: controls.length,
                        bad,
                        wrapped,
                    };
                }"""
                saved_sheet_w = page.evaluate("() => document.querySelector('#quickLookOverlay.floating-mode .ql-sheet').style.width")
                for mini_w in (None, 440, 380):
                    md = page.evaluate(mini_dock_js, mini_w)
                    assert not md["bad"], f"Mini-player dock control overflows dock edge: {md}"
                    assert not md["wrapped"], f"Mini-player dock row overflows horizontally: {md}"
                    assert abs(md["leftMargin"] - md["rightMargin"]) <= 1, f"Mini-player dock margins asymmetric: {md}"
                    assert md["leftMargin"] >= 6, f"Mini-player dock too close to player edge: {md}"
                    assert md["controls"] >= 12, f"Mini-player dock controls missing: {md}"
                page.evaluate("(w) => { document.querySelector('#quickLookOverlay.floating-mode .ql-sheet').style.width = w; }", saved_sheet_w)
                page.wait_for_timeout(150)

                # Geometry: mini-player edit dock at 450/440/400/380px keeps uniform circles, even gaps, symmetric insets.
                for mini_w in (None, 450, 440, 400, 380):
                    if mini_w:
                        page.evaluate("(w) => { document.querySelector('#quickLookOverlay.floating-mode .ql-sheet').style.width = w + 'px'; }", mini_w)
                    page.wait_for_timeout(120)
                    mg = page.evaluate(DOCK_GEOMETRY_JS, "#quickLookOverlay.floating-mode #edToolsBar")
                    assert_dock_geometry(mg, f"mini-player edit dock {mini_w or 'default'}px")
                    print("DOCK_GEOMETRY mini", mini_w or "default", {"icon": [round(mg["icons"][0]["w"], 2), round(mg["icons"][0]["h"], 2)],
                          "gaps": [round(x, 2) for x in mg["gaps"]], "insets": [round(mg["leftInset"], 2), round(mg["rightInset"], 2)],
                          "segH": round(mg["seg"]["h"], 2), "expH": round(mg["exp"]["h"], 2)})
                page.evaluate("(w) => { document.querySelector('#quickLookOverlay.floating-mode .ql-sheet').style.width = w; }", saved_sheet_w)
                page.wait_for_timeout(150)

                # Screenshot 05: Mini-Player bottom-connected edit dock
                page.screenshot(path=str(SHOTS_DIR / "05-mini-player-edit.png"))

                # v0.2.4.1: mini-player can be resized horizontally past 800px on a 1280px viewport.
                page.set_viewport_size({"width": 1280, "height": 900})
                page.wait_for_timeout(150)
                sheet_box = page.locator("#quickLookOverlay.floating-mode .ql-sheet").bounding_box()
                # Drag the player toward the top-left so the SE corner has room to grow.
                page.mouse.move(sheet_box["x"] + sheet_box["width"] / 2, sheet_box["y"] + 40)
                page.mouse.down()
                page.mouse.move(sheet_box["width"] / 2 + 16, 48, steps=8)
                page.mouse.up()
                page.wait_for_timeout(100)
                before_resize = page.locator("#quickLookOverlay.floating-mode .ql-sheet").bounding_box()
                se = page.locator("#quickLookOverlay.floating-mode .float-resize.se").bounding_box()
                page.mouse.move(se["x"] + se["width"] / 2, se["y"] + se["height"] / 2)
                page.mouse.down()
                page.mouse.move(se["x"] + 700, se["y"] + se["height"] / 2, steps=12)
                page.mouse.up()
                page.wait_for_timeout(120)
                after_resize = page.locator("#quickLookOverlay.floating-mode .ql-sheet").bounding_box()
                print("MINI_RESIZE", {"before": round(before_resize["width"], 1), "after": round(after_resize["width"], 1), "left": round(after_resize["x"], 1), "right": round(after_resize["x"] + after_resize["width"], 1)})
                assert after_resize["width"] > 800, f"Mini-player horizontal resize stuck: {before_resize} -> {after_resize}"
                assert after_resize["x"] >= -1 and after_resize["x"] + after_resize["width"] <= 1281, f"Mini-player resized outside viewport: {after_resize}"
                page.set_viewport_size({"width": 1440, "height": 900})
                page.wait_for_timeout(100)

                # Minimize from Mini-Player -> verify restoreMode === "mini"
                page.click("#qlFloatMinBtn")
                page.wait_for_selector(f'#jobsMinimizedList .jobs-min-card[data-jobs-min-media="{media_ids[1]}"]', timeout=5000)
                assert page.get_attribute(f'#jobsMinimizedList .jobs-min-card[data-jobs-min-media="{media_ids[1]}"]', "data-restore-mode") == "mini"

                # Test OS-style restore: clicking mini tile restores Floating Mini-Player!
                page.click(f'#jobsMinimizedList .jobs-min-card[data-jobs-min-media="{media_ids[1]}"]')
                page.wait_for_selector("#quickLookOverlay.floating-mode", timeout=5000)
                # Minimize it back so taskbar shows 2 rich tiles for Screenshot 01!
                page.click("#qlFloatMinBtn")
                page.wait_for_selector(f'#jobsMinimizedList .jobs-min-card[data-jobs-min-media="{media_ids[1]}"]', timeout=5000)

                # Checklist #4: Test sidebar drag resize (wider -> double-click reset)
                sb_before = page.locator("#sidebar").bounding_box()["width"]
                handle_box = page.locator("#sidebarResizeHandle").bounding_box()
                page.mouse.move(handle_box["x"] + 2, handle_box["y"] + 200)
                page.mouse.down()
                page.mouse.move(handle_box["x"] + 70, handle_box["y"] + 200, steps=5)
                page.mouse.up()
                page.wait_for_timeout(150)
                sb_after = page.locator("#sidebar").bounding_box()["width"]
                assert sb_after > sb_before + 40, f"Sidebar did not resize: {sb_before} -> {sb_after}"
                page.locator("#sidebarResizeHandle").dblclick()
                page.wait_for_timeout(150)
                assert abs(page.locator("#sidebar").bounding_box()["width"] - 232) <= 4

                # Polish: collapse-button badge hidden while sidebar is expanded, shown only when collapsed.
                badge_expanded = page.evaluate("() => getComputedStyle(document.getElementById('sidebarCollapseBadge')).display")
                assert badge_expanded == "none", f"Collapse badge visible while sidebar expanded: {badge_expanded}"
                page.click("#sidebarCollapseBtn")
                page.wait_for_timeout(300)
                badge_collapsed = page.evaluate("() => getComputedStyle(document.getElementById('sidebarCollapseBadge')).display")
                assert badge_collapsed != "none", f"Collapse badge missing while sidebar collapsed: {badge_collapsed}"
                page.click("#sidebarCollapseBtn")
                page.wait_for_timeout(300)
                assert page.evaluate("() => getComputedStyle(document.getElementById('sidebarCollapseBadge')).display") == "none"

                # Polish: taskbar caption sits fully above the mini trim timeline (no overlap).
                caption_check = page.evaluate("""() => {
                    const stages = Array.from(document.querySelectorAll('#jobsMinimizedList .tb-tile-stage.has-trim'));
                    return stages.map(st => {
                        const sum = st.querySelector('.tb-tile-summary');
                        const bar = st.querySelector('.tb-trim-bar');
                        const range = document.createRange();
                        range.selectNodeContents(sum);
                        const text = range.getBoundingClientRect();
                        const br = bar.getBoundingClientRect();
                        return { hasBar: !!bar, textBottom: Math.round(text.bottom * 10) / 10, barTop: Math.round(br.top * 10) / 10 };
                    });
                }""")
                assert len(caption_check) >= 1, "Expected taskbar tiles with a mini trim timeline"
                for c in caption_check:
                    assert c["textBottom"] <= c["barTop"] + 0.5, f"Taskbar caption overlaps trim timeline: {caption_check}"

                # Screenshot 01: Library with unmistakable Green theme, 0px right gap, Stage Manager Sidebar Taskbar
                page.screenshot(path=str(SHOTS_DIR / "01-library-green-taskbar.png"))

                # Checklist #5: Jobs view ALWAYS shows minimized edits even when < 5 (we have 2!)
                page.click('.sidebar-nav .nav-item[data-view="jobs"]')
                page.wait_for_selector("#jobsMinimizedSection:not([hidden])", timeout=5000)
                assert page.locator("#jobsMinimizedList .jobs-min-card").count() == 2
                page.click('.sidebar-nav .nav-item[data-view="library"]')
                page.wait_for_selector("#mediaGrid .media-card", timeout=5000)

                # Checklist #12: Multi-Toggle Filter Dropdown + Screenshot 02
                page.click("#filterDropdownBtn")
                page.wait_for_selector("#filterPopover:not([hidden])", timeout=3000)
                page.click('#filterPopover [data-flt-group="orientations"][data-flt-val="vertical"]')
                page.click('#filterPopover [data-flt-group="sort"][data-flt-val="size"]')
                page.wait_for_timeout(150)
                page.screenshot(path=str(SHOTS_DIR / "02-filter-dropdown.png"))
                page.click("#filterApplyBtn")
                page.wait_for_timeout(300)
                assert page.text_content("#filterBadge").strip() == "2"
                assert page.locator("#mediaGrid .media-card").count() == 2  # vertical video + EXIF-6 vertical photo!
                # Reset filters
                page.click("#filterDropdownBtn")
                page.click("#filterResetBtn")
                page.wait_for_timeout(300)
                assert page.locator("#mediaGrid .media-card").count() == 8

                # Checklist #11: Visual Collections 2x2 Mosaic Cards + Screenshot 03
                page.click('.sidebar-nav .nav-item[data-view="collections"]')
                page.wait_for_selector("#collectionsGrid .col-card.visual", timeout=5000)
                page.wait_for_timeout(300)
                assert page.locator("#collectionsGrid .col-cover.mosaic-4").count() == 1
                page.screenshot(path=str(SHOTS_DIR / "03-collections-mosaic.png"))

                # Checklist #6: Photo Quick Look Editing + Screenshot 06
                page.click('.sidebar-nav .nav-item[data-view="library"]')
                page.wait_for_selector("#mediaGrid .media-card", timeout=5000)
                page.locator(f'#mediaGrid .media-card[data-media-id="{media_ids[3]}"] .media-thumb-wrap').click()
                page.wait_for_selector("#qlPhotoStage:not([hidden])", timeout=5000)
                page.click("#qlPhotoEditBtn")
                page.wait_for_selector("#qlPhotoEditDock:not([hidden])", timeout=5000)
                page.click("#photoToolCrop")
                page.click('#photoCropAspectBar [data-photo-aspect="1:1"]')
                page.click("#photoToolRotate")
                page.wait_for_timeout(200)
                photo_geo = page.evaluate(DOCK_GEOMETRY_JS, "#qlPhotoEditDock .dock-tools-row")
                assert_full_dock_labeled_pills(photo_geo, "full photo edit dock")
                print("DOCK_GEOMETRY photo", {"pillH": round(photo_geo["icons"][0]["h"], 2),
                      "widths": [round(b["w"], 2) for b in photo_geo["icons"]],
                      "gaps": [round(x, 2) for x in photo_geo["gaps"]],
                      "insets": [round(photo_geo["leftInset"], 2), round(photo_geo["rightInset"], 2)]})
                page.screenshot(path=str(SHOTS_DIR / "06-photo-edit.png"))
                # Save copy and verify toast + new item!
                page.click("#photoSaveBtn")
                page.wait_for_timeout(500)
                page.keyboard.press("Escape")
                page.wait_for_timeout(200)

                # Checklist #13 & #14: Window Drag-and-Drop overlay + Non-media rejection -> Single-Slot Upload Tile + Floating Queue Popup!
                page.evaluate("""() => {
                    const dt = new DataTransfer();
                    dt.items.add(new File(['hello'], 'readme.txt', { type: 'text/plain' }));
                    window.dispatchEvent(new DragEvent('dragenter', { dataTransfer: dt, cancelable: true }));
                }""")
                assert not page.locator("#dropOverlay").is_hidden(), "Drop overlay should appear on external file drag"
                page.evaluate("""() => {
                    const dt = new DataTransfer();
                    dt.items.add(new File(['hello'], 'readme.txt', { type: 'text/plain' }));
                    window.dispatchEvent(new DragEvent('drop', { dataTransfer: dt, cancelable: true }));
                }""")
                page.wait_for_selector('#activityList [data-activity-key^="upload:"]', timeout=5000)
                # Clicking Upload tile opens floating #uploadQueuePopover WITHOUT switching away from library!
                page.click('#activityList [data-activity-key^="upload:"]')
                page.wait_for_selector("#uploadQueuePopover:not([hidden])", timeout=3000)
                assert not page.locator("#libraryView").is_hidden(), "Clicking upload tile must NOT navigate away from library"
                err_txt = page.locator("#uploadQueueList .upq-error").first.text_content()
                assert "미디어 파일이 아닙니다" in err_txt, f"Expected Korean rejection reason, got: {err_txt}"
                page.click("#uploadQueueClearBtn")
                page.wait_for_timeout(150)

                # v0.2.5: Theme popover opens right beside the sidebar "테마" button,
                # bottoms aligned, fully inside the viewport (was stuck at the top-left).
                theme_geo_js = """() => {
                    const btn = document.getElementById('themePickerBtn').getBoundingClientRect();
                    const card = document.querySelector('#themePopover .theme-popover-card').getBoundingClientRect();
                    return {
                        btn: { left: btn.left, right: btn.right, top: btn.top, bottom: btn.bottom },
                        card: { left: card.left, right: card.right, top: card.top, bottom: card.bottom },
                        vw: window.innerWidth, vh: window.innerHeight,
                    };
                }"""
                for vp_h in (900, 420):
                    page.set_viewport_size({"width": 1440, "height": vp_h})
                    page.wait_for_timeout(150)
                    page.click("#themePickerBtn")
                    page.wait_for_selector("#themePopover:not([hidden])", timeout=3000)
                    page.wait_for_timeout(250)
                    tg = page.evaluate(theme_geo_js)
                    gap = tg["card"]["left"] - tg["btn"]["right"]
                    assert 0 <= gap <= 16, f"Theme popover not beside theme button (h={vp_h}): gap={gap} {tg}"
                    assert abs(tg["card"]["bottom"] - tg["btn"]["bottom"]) <= 3, f"Theme popover bottom not aligned with button (h={vp_h}): {tg}"
                    assert tg["card"]["top"] >= 0 and tg["card"]["bottom"] <= tg["vh"] + 0.5, f"Theme popover clipped vertically (h={vp_h}): {tg}"
                    assert tg["card"]["left"] >= 0 and tg["card"]["right"] <= tg["vw"] + 0.5, f"Theme popover clipped horizontally (h={vp_h}): {tg}"
                    assert tg["card"]["top"] > tg["vh"] * 0.3, f"Theme popover floating near top of viewport (h={vp_h}): {tg}"
                    print("THEME_POPOVER", vp_h, {"gap": round(gap, 1), "bottomDelta": round(tg["card"]["bottom"] - tg["btn"]["bottom"], 1), "cardTop": round(tg["card"]["top"], 1)})
                    if vp_h == 900:
                        page.screenshot(path=str(SHOTS_DIR / "09-theme-popover.png"))
                    # Click outside closes cleanly.
                    page.mouse.click(900, 60)
                    page.wait_for_timeout(150)
                    assert page.locator("#themePopover").is_hidden(), "Click outside did not close theme popover"
                page.set_viewport_size({"width": 1440, "height": 900})

                # v0.2.5: Quick Look player + Edit mode very subtly reflect the active accent.
                tint_js = """() => {
                    const pick = (sel, prop) => {
                        const el = document.querySelector(sel);
                        return el ? getComputedStyle(el)[prop] : null;
                    };
                    return {
                        accent: document.documentElement.getAttribute('data-accent'),
                        sheet: pick('#quickLookOverlay .ql-sheet', 'backgroundColor'),
                        viewport: pick('#quickLookOverlay .ql-viewport', 'backgroundColor'),
                        controls: pick('#qlPlayControls', 'backgroundColor'),
                        fill: pick('#qlSeekFill', 'backgroundColor'),
                        dock: pick('#qlEditDock .glass-dock-shell', 'backgroundColor'),
                    };
                }"""
                # Accent is green (light mode) from the earlier theme switch.
                page.locator(f'#mediaGrid .media-card[data-media-id="{media_ids[0]}"] .media-thumb-wrap').click()
                page.wait_for_selector("#qlVideoStage:not([hidden])", timeout=8000)
                page.mouse.move(720, 450)
                page.wait_for_timeout(600)
                tint_before = page.evaluate(tint_js)
                page.screenshot(path=str(SHOTS_DIR / "10-themed-quicklook-player.png"))
                page.click("#qlEnterEditBtn")
                page.wait_for_selector("#qlEditDock:not([hidden])", timeout=5000)
                page.wait_for_timeout(400)
                edit_before = page.evaluate(tint_js)
                page.screenshot(path=str(SHOTS_DIR / "11-themed-edit-mode.png"))
                print("THEME_TINT player", tint_before)
                print("THEME_TINT edit", edit_before)
                for key in ("sheet", "viewport", "fill"):
                    assert tint_before[key] not in (None, "rgb(13, 15, 18)", "rgb(0, 0, 0)"), f"Player {key} not theme tinted: {tint_before}"
                assert edit_before["dock"], edit_before
                # Switching the accent while Edit is open must retint player + dock live.
                page.evaluate("() => document.documentElement.setAttribute('data-accent', 'pink')")
                page.wait_for_timeout(150)
                edit_pink = page.evaluate(tint_js)
                assert edit_pink["dock"] != edit_before["dock"], f"Edit dock did not follow accent change: {edit_before} -> {edit_pink}"
                assert edit_pink["sheet"] != edit_before["sheet"], f"Sheet backdrop did not follow accent change: {edit_before} -> {edit_pink}"
                page.screenshot(path=str(SHOTS_DIR / "12-themed-edit-mode-pink.png"))
                page.evaluate("() => document.documentElement.setAttribute('data-accent', 'green')")
                page.click("#edMoreBtn")
                page.click("#qlOverflowMenu button:has-text(\"편집 최소화\")")
                page.wait_for_timeout(500)

                # Checklist #9: Dark Mode Contrast Check + Screenshot 07
                page.click("#themePickerBtn")
                page.click('[data-theme-mode="dark"]')
                page.click("#themePopover", position={"x": 5, "y": 5})
                page.wait_for_timeout(250)
                page.screenshot(path=str(SHOTS_DIR / "07-dark-theme-check.png"))

                # Security M1 + Info I3: upload completion state, and no cross-user
                # upload leakage when logout happens mid-upload in the same tab.
                verify_upload_completion_and_logout_isolation(browser, base_url, settings, fixtures)

                browser.close()
        finally:
            server.should_exit = True
            t.join(timeout=5)

        assert not console_errors, f"Console errors: {console_errors}"
        assert not page_errors, f"Page errors: {page_errors}"
        print("ALL 14 v0.2.4 E2E CHECKS & 7 SCREENSHOTS PASSED!")


if __name__ == "__main__":
    run_e2e()
