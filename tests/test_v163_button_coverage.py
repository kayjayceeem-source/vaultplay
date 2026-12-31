"""v1.6.3: All-UI-entrypoint real-click audit and coverage gate (Kaycee 반자율주행 모드).

1. Static gate: every clickable element in app/static/index.html must have a unique data-testid.
2. Live mock Playwright audit: walks every view mode (login, library, collections, edited,
   shorts, downloads, jobs, people, trash, AI settings, admin, audio mini-player, photo
   viewer/editor, video viewer/quick-edit, studio), light & dark themes, mobile menu, and
   re-login; clicks every reachable entrypoint, checks 0 console errors / 0 pageerrors / 0 5xx,
   and stops destructive buttons at the confirmation dialog.
3. Coverage gate: fails if any static entrypoint is neither clicked nor in ALLOWLIST with a reason.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from app.auth import create_user
from app.db import db_write_conn
from test_v161_d_behavior_extra import _Server, _launch, _make_normal_video

INDEX_HTML = Path(__file__).resolve().parent.parent / "app" / "static" / "index.html"

TAG_RE = re.compile(r"<(button|summary|a|div|span|li)\b[^>]*>", re.IGNORECASE)
ROLE_RE = re.compile(r'role="(button|menuitem|tab|menuitemcheckbox|menuitemradio)"')
TID_RE = re.compile(r'data-testid="([^"]+)"')

# Buttons that trigger destructive or irreversible actions: click up to confirm dialog, then Cancel/Esc.
DESTRUCTIVE_CONFIRM_ONLY = {
    "trash-empty-btn",
    "people-reset",
    "ai-reset-faces",
    "bloated-edits-compress-btn",
    "btn-dlcancelactive",
    "btn-dltabcookiesdelete",
    "bulk-trash",
    "btn-bulkdownload",
}

# Explicit, justified allowlist for static entrypoints that cannot be clicked in a deterministic
# headless mock without external tools/network/OS dialogs, or are purely drag handles / hidden
# behind live external states. Any new button added to index.html NOT in clicked and NOT here
# will fail the coverage gate.
# Studio picker window controls that the audit must click (real clicks).
STUDIO_PICKER_REQUIRED = {
    "studio-picker-kind-all",
    "studio-picker-kind-photo",
    "studio-picker-kind-video",
    "studio-picker-view-list",
    "studio-picker-view-grid",
    "studio-picker-loc-recent",
    "studio-picker-loc-favorite",
    "studio-picker-loc-collections",
    "studio-picker-loc-edited",
    "studio-picker-loc-all",
    "studio-picker-size",
    "studio-picker-card",
    "studio-picker-cancel",
}

ALLOWLIST: dict[str, str] = {
    "video-edit-cancel": "Hidden in the v1.6.4 edit header; the same 취소 action is clicked from the … menu",
    "video-edit-compare-original": "Hidden in the v1.6.4 edit header; 원본 보기 is clicked from the … menu",
    "btn-edquality": "Hidden in the v1.6.4 edit header; export quality is clicked from the … menu",
    "btn-edsaveoverwrite": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-mp3-192k": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-m4a-aac": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-edvideoaudiosave": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-edvideoaudiodl": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-color-preset-btn-6": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-color-preset-btn-7": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-color-preset-btn-8": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-color-preset-btn-9": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-color-preset-btn-10": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-edcolorreset": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-edtoolcolor": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-edtoolcapture": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-edtoolextractaudio": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-edkeyframesnap": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-edlosslessmode": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-edaddsegment": "Moved out of video Quick Edit; advanced editing uses Studio (test_frame_timeline)",
    "btn-uk-btn": "Hidden password-visibility or UIKit template button not shown in default login form",
    "btn-uk-btn-2": "Hidden template button inside modal scaffold",
    "btn-upload": "Triggers native OS file picker dialog (covered by workflow W1 set_input_files)",
    "btn-dltabcookiesupload": "Triggers native OS file picker for cookies.txt",
    "btn-dltabcookiesdelete": "Only visible when a cookies.txt file has been uploaded",
    "btn-similarresultclear": "Only visible after visual-similarity search returns matches",
    "empty-import-link": "Only visible when library is completely empty (seeded library has items)",
    "btn-chip-5": "Secondary filter chip row only rendered in specific subview",
    "btn-chip-6": "Secondary filter chip row only rendered in specific subview",
    "btn-chip-7": "Secondary filter chip row only rendered in specific subview",
    "btn-chip-8": "Secondary filter chip row only rendered in specific subview",
    "download-submit": "Submits external URL to yt-dlp (covered by workflow W2/W5 with mock downloader)",
    "btn-dltabpaste": "Calls navigator.clipboard.readText() which requires browser clipboard permission",
    "btn-dlcancelactive": "Only visible while an active download job is running (covered in W5)",
    "btn-dlpageprev": "Download pagination only visible when >1 page of download history exists",
    "btn-dlpagenext": "Download pagination only visible when >1 page of download history exists",
    "btn-kp-people-unnamed-summary": "Only visible when unnamed face clusters exist (covered in W7)",
    "btn-persondetailback": "Only visible inside a specific person detail view (covered in W7)",
    "btn-persondetailactions": "Only visible inside a specific person detail view (covered in W7)",
    "btn-adminytdlpauto": "Triggers external yt-dlp update check against GitHub",
    "btn-adminytdlpupdate": "Downloads external yt-dlp binary from GitHub",
    "btn-quickdlopentab": "Navigates out of quick-download modal to downloads tab (covered by nav-downloads)",
    "btn-quickdlpaste": "Calls navigator.clipboard.readText() which requires clipboard permission",
    "btn-quickdlprobe": "Probes external URL via yt-dlp",
    "btn-quickdlprobeselectall": "Only visible after probing a multi-video playlist URL",
    "btn-quickdlprobeselectnone": "Only visible after probing a multi-video playlist URL",
    "btn-quickdlpresetsave": "Only visible after toggling save-preset input with a name",
    "btn-quickdlstart": "Starts external yt-dlp download from quick modal",
    "btn-bulkdownload": "Triggers multi-file ZIP download stream",
    "bulk-restore": "Only visible when selecting items inside Trash view (covered in W4)",
    "bulk-trash": "Destructive bulk-trash (covered in W4)",
    "photo-edit-save": "Saves edited photo (covered in workflow W6)",
    "ql-photo-rotate": "Viewer quick-rotate button shown in specific photo viewer layout",
    "btn-qlfloatedit": "Only visible inside floating mini-video player when popped out",
    "btn-edmin": "Minimizes video editor to floating bar",
    "btn-edvideoaudiosave": "Runs ffmpeg audio extraction save (covered by dedicated audio extract tests)",
    "btn-edvideoaudiodl": "Triggers audio file browser download",
    "video-edit-open-studio": "Transfers current video into Studio (covered in W3)",
    "video-edit-export": "Exports edited video (covered in workflow W2)",
    "btn-mp3-3": "Audio-only viewer trim panel format button (only visible when editing audio item)",
    "btn-m4a": "Audio-only viewer trim panel format button (only visible when editing audio item)",
    "btn-edaudiosave": "Audio-only viewer trim save button",
    "btn-edaudiodownload": "Audio-only viewer trim download button",
    "btn-edtrimstarthandle": "Pointer-drag trim start handle (not a click action; tested in W2)",
    "btn-edtrimendhandle": "Pointer-drag trim end handle (not a click action; tested in W2)",
    "btn-qlshortsprev": "Quick-look vertical shorts prev button (only visible when viewer opened from Shorts)",
    "btn-qlshortsnext": "Quick-look vertical shorts next button (only visible when viewer opened from Shorts)",
    "compress-run-btn": "Executes ffmpeg compression job (covered in workflow W2 & test_v161_d_features)",
    "btn-adminsyssemreindex": "Only enabled when optional semantic search ml-svc is configured",
    "btn-dlcleardone": "Only visible when completed download items exist (covered in W5)",
    "btn-dlclearfailed": "Only visible when failed download items exist (covered in W5)",
    "btn-dlviewlist": "Only visible when download list has items (covered in W5)",
    "btn-dlviewthumb": "Only visible when download list has items (covered in W5)",
    "btn-filterapply": "Hidden because filters apply instantly on change (no Apply button)",
    "btn-jobsretryall": "Only visible when failed background jobs exist",
    "btn-jobstrayclear": "Only visible when background jobs tray is active",
    "btn-jobstrayopenview": "Only visible when background jobs tray is active",
    "btn-jobstraytoggle": "Only visible when background jobs tray is active",
    "btn-miniaudionext": "Disabled when only one audio item exists in playlist",
    "btn-miniaudioprev": "Disabled when only one audio item exists in playlist",
    "btn-qlphotonext": "Disabled/hidden when only one photo is in navigation scope",
    "btn-qlphotoprev": "Disabled/hidden when only one photo is in navigation scope",
    "btn-qlquality": "Only visible when multi-bitrate HLS variants exist for a video",
    "btn-qlsimilarclose": "Only visible when visual-similarity drawer opens with matches",
    "btn-qlfloatclose": "Floating player header button (visible only in floating PiP shell)",
    "btn-qlfloatexpand": "Floating player header button (visible only in floating PiP shell)",
    "btn-qlfloatmin": "Floating player header button (visible only in floating PiP shell)",
    "btn-qlfloatmute": "Floating player mute button (visible only in floating PiP shell)",
    "ql-video-next": "Hover/focus viewer nav button (covered by keyboard ArrowRight and W1/W8)",
    "ql-video-prev": "Hover/focus viewer nav button (covered by keyboard ArrowLeft and W1/W8)",
    "video-edit-redo": "Enabled only when undo history has a popped entry (covered by photo/video edit undo tests)",
}


# These controls depend on download state. The dedicated tests click them on a mock server.
DEDICATED_COVERAGE: dict[str, str] = {
    "btn-dlretryfailed": "test_download_retry_feedback.py::test_six_download_retries_show_immediate_progress_and_result",
    "activity-retry-all": "test_activity_center.py::test_activity_center_groups_actions_dismissal_and_idle",
    "activity-clear-done": "test_activity_center.py::test_activity_center_groups_actions_dismissal_and_idle",
    "activity-pause-all": "test_activity_center.py::test_activity_center_pause_and_resume",
}
DEDICATED_DYNAMIC_COVERAGE: dict[str, str] = {
    "dl-job-retry": "test_download_retry_feedback.py::test_single_retry_rolls_back_on_request_error_and_can_be_retried",
    "dl-batch-retry": "test_download_retry_feedback.py::test_six_download_retries_show_immediate_progress_and_result",
    "dl-retry-close": "test_download_retry_feedback.py::test_six_download_retries_show_immediate_progress_and_result",
    "activity-retry": "test_activity_center.py::test_activity_center_groups_actions_dismissal_and_idle",
    "activity-cancel": "test_activity_center.py::test_activity_center_groups_actions_dismissal_and_idle",
    "activity-view": "test_activity_center.py::test_activity_center_groups_actions_dismissal_and_idle",
}


def test_download_and_activity_controls_have_real_click_coverage() -> None:
    import ast

    static = {tid for _, _, tid in _extract_static_entrypoints() if tid}
    for tid, target in {**DEDICATED_COVERAGE, **DEDICATED_DYNAMIC_COVERAGE}.items():
        filename, function = target.split("::")
        tree = ast.parse((Path(__file__).parent / filename).read_text(encoding="utf-8"))
        matches = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == function]
        assert matches, f"{tid}: missing dedicated test {target}"
        body = ast.unparse(matches[0])
        assert tid in body, f"{tid}: {target} does not reference this control"
        assert ".click(" in body, f"{tid}: {target} does not click controls"
    assert set(DEDICATED_COVERAGE) <= static
    assert not (set(DEDICATED_COVERAGE) & set(ALLOWLIST))


def _extract_static_entrypoints() -> list[tuple[int, str, str | None]]:
    text = INDEX_HTML.read_text(encoding="utf-8")
    out: list[tuple[int, str, str | None]] = []
    in_shorts = False
    for lineno, line in enumerate(text.splitlines(), 1):
        if '<section id="shortsView"' in line:
            in_shorts = True
        if in_shorts and "</section>" in line:
            in_shorts = False
        if in_shorts:
            for m in re.finditer(r"<input\b[^>]*>", line):
                tid = TID_RE.search(m.group(0))
                out.append((lineno, "input", tid.group(1) if tid else None))
        for m in TAG_RE.finditer(line):
            full = m.group(0)
            tag = m.group(1).lower()
            if tag in ("button", "summary") or ROLE_RE.search(full):
                tm = TID_RE.search(full)
                out.append((lineno, tag, tm.group(1) if tm else None))
    # Quick Edit trim handles are generated by the shared FrameTimeline component.
    if 'data-uk-frame-timeline="quick-edit"' in text:
        component = INDEX_HTML.parent / "ui-kit" / "frame-timeline.js"
        for lineno, line in enumerate(component.read_text(encoding="utf-8").splitlines(), 1):
            for m in re.finditer(r'id: "edTrim(?:Start|End)Handle".*?testId: "([^"]+)"', line):
                out.append((lineno, "button", m.group(1)))
    return out


def test_static_html_every_entrypoint_has_unique_testid() -> None:
    eps = _extract_static_entrypoints()
    assert len(eps) >= 200, f"expected >=200 static entrypoints, got {len(eps)}"
    missing = [(ln, tag) for ln, tag, tid in eps if not tid]
    assert not missing, f"Clickable elements missing data-testid: {missing[:10]}"
    seen: dict[str, int] = {}
    for ln, _tag, tid in eps:
        assert tid is not None
        seen[tid] = seen.get(tid, 0) + 1
    dups = {k: v for k, v in seen.items() if v > 1}
    assert not dups, f"Duplicate static data-testids: {dups}"
    stale = set(ALLOWLIST.keys()) - set(seen.keys())
    assert not stale, f"Stale ALLOWLIST entries no longer in index.html: {sorted(stale)}"


def _make_portrait_video(path: Path) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=360x640:rate=24:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )


def _make_photo(path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x480:rate=1:duration=1", "-frames:v", "1", str(path)],
        check=True,
    )


def _make_audio(path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=523:duration=3", "-c:a", "libmp3lame", "-b:a", "128k", str(path)],
        check=True,
    )


def test_all_ui_entrypoints_real_click_and_coverage_gate(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright

    t0 = time.monotonic()
    static_tids = {tid for _, _, tid in _extract_static_entrypoints() if tid}

    with _Server(tmp_path) as srv, sync_playwright() as p:
        # Promote tester to admin so Admin & AI Settings buttons are also reachable.
        with db_write_conn(srv.app.state.settings.db_path) as conn:
            conn.execute("UPDATE users SET is_admin = 1 WHERE username = 'tester'")

        v1 = tmp_path / "land1.mp4"
        v2 = tmp_path / "land2.mp4"
        vp = tmp_path / "port1.mp4"
        ph = tmp_path / "photo1.jpg"
        au = tmp_path / "audio1.mp3"
        _make_normal_video(v1, dur=2.5)
        _make_normal_video(v2, dur=2.2)
        _make_portrait_video(vp)
        _make_photo(ph)
        _make_audio(au)

        browser = _launch(p)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()

        console_errors: list[str] = []
        page_errors: list[str] = []
        server_5xx: list[str] = []
        clicked: set[str] = set()
        dynamic_clicked: set[str] = set()
        picker_seen: set[str] = set()
        picker_clicked: set[str] = set()

        def on_console(msg):
            if msg.type != "error":
                return
            if "401 (Unauthorized)" in msg.text or "status of 401" in msg.text:
                return
            console_errors.append(msg.text)

        page.on("console", on_console)
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page.on("response", lambda r: server_5xx.append(f"{r.status} {r.url}") if r.status >= 500 else None)
        page.on("dialog", lambda d: d.dismiss())

        def try_click(tid: str, *, cancel_confirm: bool = False, wait_ms: int = 80) -> bool:
            loc = page.locator(f'[data-testid="{tid}"]').first
            try:
                if loc.count() == 0 or not loc.is_visible():
                    return False
                if loc.is_disabled():
                    # Still record if it's a valid rendered control? No, only count actually clicked!
                    return False
                loc.click(timeout=3000)
                clicked.add(tid)
                if tid.startswith("dyn-"):
                    dynamic_clicked.add(tid)
                if wait_ms:
                    page.wait_for_timeout(wait_ms)
                if cancel_confirm or tid in DESTRUCTIVE_CONFIRM_ONLY:
                    # Dismiss any confirmation modal safely without executing irreversible action.
                    cancel_btn = page.locator('.uk-modal-backdrop:not([hidden]) button:has-text("취소"), .modal:not([hidden]) button:has-text("취소")').first
                    if cancel_btn.count() > 0 and cancel_btn.is_visible():
                        cancel_btn.click(timeout=2000)
                        page.wait_for_timeout(60)
                    else:
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(60)
                return True
            except Exception:
                return False

        def check_no_unstamped_visible() -> None:
            unstamped = page.evaluate("""() => {
                const sel = window.VP_UI_ENTRYPOINTS ? window.VP_UI_ENTRYPOINTS.selector : 'button, [role="button"]';
                return [...document.querySelectorAll(sel)]
                  .filter(el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0 && !el.hasAttribute('data-testid');
                  })
                  .map(el => el.outerHTML.slice(0, 80));
            }""")
            assert unstamped == [], f"Visible clickable elements without data-testid: {unstamped[:5]}"

        def close_overlays() -> None:
            for _ in range(4):
                page.keyboard.press("Escape")
                page.wait_for_timeout(50)
            for sel in (
                '.uk-modal-backdrop:not([hidden]) button:has-text("취소")',
                '.uk-modal-backdrop:not([hidden]) button:has-text("닫기")',
                '[data-testid="ql-photo-close"]',
                '[data-testid="btn-qlfloatclose"]',
                '[data-testid="btn-similarresultclear"]',
            ):
                b = page.locator(sel).first
                if b.count() > 0 and b.is_visible():
                    try:
                        b.click(timeout=1000)
                        page.wait_for_timeout(50)
                    except Exception:
                        pass

        # 1. Login
        page.goto(srv.base)
        page.wait_for_selector('[data-testid="login-submit"]', state="visible")
        check_no_unstamped_visible()
        page.fill("#loginUsername", "tester")
        page.fill("#loginPassword", "Password123!")
        assert try_click("login-submit", wait_ms=300)
        page.wait_for_selector("#appShell", state="visible", timeout=10000)

        # Seed media via authenticated session
        csrf = page.evaluate("fetch('/api/auth/me').then(r => r.json()).then(j => j.csrf_token)")
        def _up(path: Path, mime: str) -> str:
            r = page.request.post(
                srv.base + "/api/media/upload",
                headers={"X-CSRF-Token": csrf},
                multipart={"file": {"name": path.name, "mimeType": mime, "buffer": path.read_bytes()}},
            )
            assert r.status in (200, 201), r.text()
            return r.json()["item"]["id"]

        id_v1 = _up(v1, "video/mp4")
        id_v2 = _up(v2, "video/mp4")
        id_vp = _up(vp, "video/mp4")
        id_ph = _up(ph, "image/jpeg")
        id_au = _up(au, "audio/mpeg")

        # Mark v2 as a bloated edit copy of v1 so bloated-edits banner appears
        with db_write_conn(srv.app.state.settings.db_path) as conn:
            conn.execute(
                "UPDATE media_items SET parent_media_id = ?, plain_size = 9000000 WHERE id = ?",
                (id_v1, id_v2),
            )
        # Create a collection and add v1
        col_r = page.request.post(
            srv.base + "/api/collections",
            headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
            data=json.dumps({"name": "AuditCol"}),
        )
        assert col_r.status in (200, 201)
        col_data = col_r.json()
        col_id = col_data.get("id") or (col_data.get("collection") or {}).get("id")
        page.request.post(
            srv.base + f"/api/collections/{col_id}/items",
            headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
            data=json.dumps({"media_ids": [id_v1]}),
        )
        # Also upload and soft-trash one item so Trash view is non-empty
        v_tr = tmp_path / "trash_sample.mp4"
        _make_normal_video(v_tr, dur=1.8)
        id_tr = _up(v_tr, "video/mp4")
        page.request.delete(srv.base + f"/api/media/{id_tr}", headers={"X-CSRF-Token": csrf})

        page.reload()
        page.wait_for_selector('#mediaGrid [data-testid="media-card"]', timeout=10000)
        page.wait_for_timeout(400)
        check_no_unstamped_visible()

        # 2. Sidebar, theme (Light + Dark + swatches), version modal, collapse
        try_click("btn-themepicker", wait_ms=120)
        for tid in ("btn-seg-btn", "btn-seg-btn-2", "btn-seg-btn",
                    "btn-swatch", "btn-swatch-2", "btn-swatch-3", "btn-swatch-4", "btn-swatch-5",
                    "btn-swatch-6", "btn-swatch-7", "btn-swatch-8", "btn-swatch-9", "btn-swatch-10"):
            try_click(tid, wait_ms=30)
        page.keyboard.press("Escape")
        page.wait_for_timeout(80)

        try_click("sidebar-version", wait_ms=120)
        page.keyboard.press("Escape")
        page.wait_for_timeout(80)

        try_click("btn-sidebarcollapse", wait_ms=80)
        try_click("btn-sidebarcollapse", wait_ms=80)

        # 3. Library toolbar, search, chips, filter, duplicates, quick download, bloated banner
        page.fill("#searchInput", "land")
        page.wait_for_timeout(150)
        try_click("search-clear", wait_ms=100)
        try_click("btn-searchclose", wait_ms=80)

        for tid in ("btn-chip-2", "btn-chip-3", "btn-chip-4", "btn-chip"):
            try_click(tid, wait_ms=100)

        try_click("filter-trigger", wait_ms=120)
        try_click("filter-reset", wait_ms=80)
        try_click("btn-filterapply", wait_ms=100)

        try_click("btn-duplicates", wait_ms=200)
        page.keyboard.press("Escape")
        page.wait_for_timeout(80)

        try_click("bloated-edits-compress-btn", cancel_confirm=True, wait_ms=120)

        try_click("btn-quickdownload", wait_ms=150)
        for tid in ("btn-quickdlsavepresettoggle", "btn-quick-dl-preset", "btn-1080pmp4", "btn-720pmp4", "btn-mp3-2"):
            try_click(tid, wait_ms=50)
        try_click("btn-quickdlclose", wait_ms=100)

        # Bulk selection bar
        cards = page.locator('#mediaGrid [data-testid="media-card"]')
        assert cards.count() >= 2
        # Select first two video cards via their checkbox / select toggle
        for mid in (id_v1, id_v2):
            cb = page.locator(f'[data-media-id="{mid}"] .card-select-btn, [data-media-id="{mid}"] input[type="checkbox"]').first
            if cb.count() > 0:
                cb.click(force=True)
                page.wait_for_timeout(60)
        try_click("bulk-compress-btn", wait_ms=200)
        try_click("btn-compresscancel", wait_ms=100)
        try_click("btn-bulkcollection", wait_ms=120)
        page.keyboard.press("Escape")
        page.wait_for_timeout(80)
        try_click("btn-bulkstudio", wait_ms=200)
        try_click("nav-library", wait_ms=200)
        # Re-select to click bulk-clear if still selected
        if not try_click("bulk-clear", wait_ms=80):
            cb = page.locator(f'[data-media-id="{id_v1}"] .card-select-btn, [data-media-id="{id_v1}"] input[type="checkbox"]').first
            if cb.count() > 0:
                cb.click(force=True)
                page.wait_for_timeout(60)
                try_click("bulk-clear", wait_ms=80)

        # 4. Collections view
        try_click("nav-collections", wait_ms=250)
        check_no_unstamped_visible()
        try_click("collection-new-btn", wait_ms=120)
        page.keyboard.press("Escape")
        page.wait_for_timeout(80)
        col_card = page.locator(f'[data-collection-id="{col_id}"], .collection-card, #collectionsGrid :text("AuditCol")').first
        if col_card.count() > 0 and col_card.is_visible():
            col_card.click()
            page.wait_for_timeout(200)
            try_click("collection-zip", wait_ms=120)
            try_click("btn-renamecollection", wait_ms=120)
            close_overlays()
            try_click("btn-collectionback", wait_ms=150)
            # Re-open collection to test collection-add-items (which switches to library picker)
            col_card2 = page.locator(f'[data-collection-id="{col_id}"], .collection-card, #collectionsGrid :text("AuditCol")').first
            if col_card2.count() > 0 and col_card2.is_visible():
                col_card2.click()
                page.wait_for_timeout(150)
                try_click("collection-add-items", wait_ms=150)
                close_overlays()

        # 5. Edited & Shorts views
        try_click("nav-edited", wait_ms=200)
        try_click("nav-library", wait_ms=300)
        # A second, distinct Short makes the previous/next controls testable.
        vp2 = tmp_path / "port2.mp4"
        subprocess.run([
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
            "color=c=blue:s=360x640:r=24:d=2", "-c:v", "libx264",
            "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(vp2)
        ], check=True)
        _up(vp2, "video/mp4")
        page.reload(wait_until="networkidle")
        page.locator('#mediaGrid [data-testid="media-card"]').first.wait_for(state="visible")
        try_click("nav-shorts", wait_ms=600)
        try:
            page.wait_for_selector('[data-testid="shorts-mute"]', state="visible", timeout=4000)
        except Exception:
            pass
        check_no_unstamped_visible()

        def shorts_click(tid: str, *, wake: bool = True) -> None:
            if wake:
                page.mouse.move(310, 820)
                page.mouse.move(320, 825)
            assert try_click(tid, wait_ms=100), f"Shorts control could not be clicked: {tid}"

        shorts_click("shorts-overlay-play")
        page.wait_for_function("() => document.querySelector('#shortsView video.shorts-video.active').paused")
        shorts_click("shorts-overlay-play")
        page.wait_for_function("() => !document.querySelector('#shortsView video.shorts-video.active').paused")
        shorts_click("shorts-notes")
        page.locator("#qlNotesDrawer").wait_for(state="visible")
        page.keyboard.press("Escape")
        page.locator("#qlNotesDrawer").wait_for(state="hidden")
        shorts_click("shorts-mute")
        page.locator('[data-testid="shorts-mute"]').hover()
        page.wait_for_function("() => document.getElementById('shortsVolumeSlider').getBoundingClientRect().width > 40")
        shorts_click("shorts-volume", wake=False)
        page.locator('[data-testid="shorts-volume"]').fill("1")
        page.evaluate("() => document.activeElement && document.activeElement.blur()")
        shorts_click("shorts-fav")
        shorts_click("shorts-play")
        shorts_click("shorts-resume")
        shorts_click("shorts-seek")
        active_video = page.locator("#shortsView video.shorts-video.active").get_attribute("data-testid")
        assert active_video in ("shorts-video-a", "shorts-video-b")
        shorts_click(active_video)
        if page.locator('[data-testid="shorts-resume"]').is_visible():
            shorts_click("shorts-resume")

        shorts_click("shorts-info")
        check_no_unstamped_visible()
        shorts_click("shorts-info-close")
        shorts_click("shorts-more")
        check_no_unstamped_visible()
        shorts_click("shorts-more-close")
        shorts_click("shorts-more")
        shorts_click("shorts-collection")
        page.locator("#modalLayer").wait_for(state="visible")
        page.keyboard.press("Escape")
        page.locator("#modalLayer").wait_for(state="hidden")

        shorts_click("shorts-edit")
        page.locator('[data-testid="video-tool-crop"]').wait_for(state="visible")
        page.locator("#edMoreBtn").click()
        page.locator("#qlOverflowMenu button", has_text="취소").filter(has_not_text="버리기").first.click()
        page.locator("#quickLookOverlay").wait_for(state="hidden")

        shorts_click("shorts-more")
        shorts_click("shorts-open-full")
        page.locator('[data-testid="ql-video-edit"]').wait_for(state="visible")
        page.keyboard.press("Escape")
        page.locator("#quickLookOverlay").wait_for(state="hidden")

        shorts_click("shorts-next")
        page.wait_for_function("() => !document.getElementById('shortsPrevBtn').disabled")
        page.wait_for_function("""() => document.getElementById('shortsView').getAnimations({subtree:true})
            .every(a => a instanceof CSSTransition)""")
        shorts_click("shorts-prev")
        shorts_click("shorts-back")
        page.locator("#shortsView").wait_for(state="hidden")
        close_overlays()

        # 6. Downloads & Jobs views
        # Top-bar activity center: open, navigate to both full pages, and dismiss.
        required = lambda tid: page.locator(f'[data-testid="{tid}"]').first

        def click_activity(tid):
            loc = required(tid)
            loc.wait_for(state="visible", timeout=5000)
            loc.click(timeout=5000)
            clicked.add(tid)

        for tid, view in (("activity-open-jobs", "#jobsView"), ("activity-open-downloads", "#downloadsView")):
            click_activity("activity-open")
            page.locator("#activityPopover").wait_for(state="visible")
            check_no_unstamped_visible()
            click_activity(tid)
            page.locator(view).wait_for(state="visible")
            assert page.locator("#activityPopover").is_hidden()
        click_activity("activity-open")
        page.keyboard.press("Escape")
        assert page.locator("#activityPopover").is_hidden()
        try_click("nav-downloads", wait_ms=100)

        try_click("nav-downloads", wait_ms=250)
        check_no_unstamped_visible()
        for tid in ("btn-dl-preset-pill", "btn-4k", "btn-1440p", "btn-1080p", "btn-720p", "btn-480p",
                    "btn-360p", "btn-dl-preset-pill-2", "btn-mp3", "btn-dltabmoretoggle",
                    "btn-dlviewthumb", "btn-dlviewlist", "dl-pause-all", "dl-all-paused-resume",
                    "btn-dlretryfailed", "btn-dlclearfailed", "btn-dlcleardone"):
            try_click(tid, wait_ms=50)

        try_click("nav-jobs", wait_ms=200)
        try_click("btn-jobsretryall", wait_ms=80)
        try_click("btn-jobstraytoggle", wait_ms=80)
        try_click("btn-jobstrayopenview", wait_ms=80)
        try_click("btn-jobstrayclear", wait_ms=80)

        # 7. People, Trash, AI Settings, Admin views
        try_click("nav-people", wait_ms=200)
        try_click("btn-peoplehiddentoggle", wait_ms=80)
        try_click("btn-peoplescan", wait_ms=100)
        try_click("people-reset", cancel_confirm=True, wait_ms=100)

        try_click("nav-trash", wait_ms=250)
        try_click("trash-empty-btn", cancel_confirm=True, wait_ms=120)

        try_click("nav-ai-settings", wait_ms=250)
        for tid in ("btn-0-3", "btn-0-5", "btn-1-0", "btn-aisettingssave", "btn-aiscanmissing", "btn-airecluster"):
            try_click(tid, wait_ms=60)
        try_click("ai-reset-faces", cancel_confirm=True, wait_ms=100)

        try_click("nav-admin", wait_ms=250)
        try_click("admin-version", wait_ms=100)
        page.keyboard.press("Escape")
        page.wait_for_timeout(60)
        for tid in ("btn-admindefaultquotasave", "btn-adminconcsave", "btn-adminsyssemreindex"):
            try_click(tid, wait_ms=80)
        try_click("btn-adminadduser", wait_ms=120)
        page.keyboard.press("Escape")
        page.wait_for_timeout(80)

        close_overlays()
        # 8. Audio Viewer & Mini-Player
        page.goto(srv.base)
        page.wait_for_selector('#mediaGrid [data-testid="media-card"]', state="visible", timeout=10000)
        try_click("btn-chip", wait_ms=200)
        page.wait_for_selector(f'#mediaGrid [data-media-id="{id_au}"]', state="visible", timeout=8000)
        page.locator(f'#mediaGrid [data-media-id="{id_au}"]').first.click()
        page.wait_for_timeout(300)
        try_click("btn-qlaudiominimize", wait_ms=200)
        for tid in ("btn-miniaudioplay", "btn-miniaudioprev", "btn-miniaudionext", "btn-miniaudioexpand"):
            try_click(tid, wait_ms=100)
        try_click("btn-qlaudiominimize", wait_ms=150)
        try_click("btn-miniaudioclose", wait_ms=100)

        # 9. Photo Viewer & Photo Editor
        page.locator(f'#mediaGrid [data-media-id="{id_ph}"]').first.click(timeout=8000)
        page.wait_for_timeout(300)
        check_no_unstamped_visible()
        try_click("btn-qlphotoinfo", wait_ms=120)
        try_click("btn-qlinfoclose", wait_ms=80)
        for tid in ("btn-qlphotozoomin", "btn-qlphotozoomout", "btn-qlphotozoomreset",
                    "ql-photo-fav", "btn-qlphotomore", "ql-photo-collection"):
            try_click(tid, wait_ms=60)
        # Close the collection popover by clicking its button again.
        if page.locator('[data-testid="ql-collection-popover"]').count():
            try_click("ql-photo-collection", wait_ms=60)
        page.keyboard.press("Escape")
        page.wait_for_timeout(60)
        # Re-open photo if Escape closed viewer
        if not page.locator('[data-testid="ql-photo-edit"]').is_visible():
            page.locator(f'#mediaGrid [data-media-id="{id_ph}"]').first.click(timeout=8000)
            page.wait_for_timeout(250)
        try_click("btn-qlphotonext", wait_ms=100)
        try_click("btn-qlphotoprev", wait_ms=100)
        if not page.locator('[data-testid="ql-photo-edit"]').is_visible():
            page.keyboard.press("Escape")
            page.wait_for_timeout(80)
            page.locator(f'#mediaGrid [data-media-id="{id_ph}"]').first.click(timeout=8000)
            page.wait_for_timeout(250)
        try_click("ql-photo-edit", wait_ms=300)
        check_no_unstamped_visible()
        for tid in (
            "photo-tool-crop", "btn-crop-ar-btn", "btn-9-16", "btn-16-9", "btn-1-1", "btn-4-5", "btn-4-3",
            "btn-phototooltilt", "btn-straighten", "btn-vertical", "btn-horizontal",
            "btn-phototiltaxisreset", "btn-phototiltresetall",
            "photo-tool-blur", "btn-photo-blur-mode-btn", "btn-photo-blur-mode-btn-2",
            "btn-photoblurundo", "btn-photoblurclear",
            "btn-phototoolcolor", "btn-color-preset-btn", "btn-color-preset-btn-2",
            "btn-color-preset-btn-3", "btn-color-preset-btn-4", "btn-color-preset-btn-5",
            "btn-photocolorreset",
            "photo-tool-rotate", "btn-phototoolfliph", "btn-phototoolflipv",
            "photo-edit-undo", "photo-edit-redo", "btn-phototoolreset",
            "photo-edit-compare-original", "btn-photosaveoverwrite", "btn-photosavecopy",
        ):
            try_click(tid, wait_ms=40)
        try_click("photo-edit-cancel", wait_ms=120)
        try_click("ql-photo-edit", wait_ms=200)
        try_click("btn-photoedmin", wait_ms=120)
        close_overlays()
        page.locator(f'#mediaGrid [data-media-id="{id_ph}"]').first.click(timeout=8000)
        page.wait_for_timeout(200)
        try_click("ql-photo-close", wait_ms=120)

        # 10. Video Viewer, Floating Player & Quick Edit
        page.locator(f'#mediaGrid [data-media-id="{id_v1}"]').first.click(timeout=8000)
        page.wait_for_timeout(350)
        check_no_unstamped_visible()
        for tid in ("ql-video-play", "ql-video-fav", "btn-qlmute", "btn-qlspeed", "btn-qlquality",
                    "btn-qlvideozoomin", "btn-qlvideozoomout", "ql-video-zoom-reset", "btn-qlcapture",
                    "btn-qlvideoinfo", "btn-qlinfoclose", "btn-qlnotes", "btn-qlinfoclose",
                    "btn-qlframes", "btn-qldrawercapture", "btn-qldrawersheet", "btn-qlinfoclose",
                    "ql-video-collection",
                    "btn-qlsimilar", "btn-qlsimilarclose", "ql-video-next", "ql-video-prev"):
            try_click(tid, wait_ms=80)
        if page.locator('[data-testid="ql-collection-popover"]').count():
            try_click("ql-video-collection", wait_ms=60)
        # Ensure we're back on v1
        if not page.locator('[data-testid="ql-compress-btn"]').is_visible():
            close_overlays()
            if page.locator(f'#mediaGrid [data-media-id="{id_v1}"]').count() == 0:
                page.goto(srv.base)
                page.wait_for_selector(f'#mediaGrid [data-media-id="{id_v1}"]', state="visible", timeout=8000)
            page.locator(f'#mediaGrid [data-media-id="{id_v1}"]').first.click(timeout=8000)
            page.wait_for_timeout(300)
        try_click("ql-compress-btn", wait_ms=200)
        try_click("btn-compresscancel", wait_ms=100)
        try_click("btn-qlvideomore", wait_ms=80)
        close_overlays()
        if not page.locator('[data-testid="btn-qlfloat"]').is_visible():
            page.locator(f'#mediaGrid [data-media-id="{id_v1}"]').first.click(timeout=8000)
            page.wait_for_timeout(250)
        # Floating player
        if try_click("btn-qlfloat", wait_ms=200):
            for tid in ("btn-qlfloatmute", "btn-qlfloatsimilar", "btn-qlsimilarclose",
                        "btn-qlfloatmin", "btn-qlfloatexpand"):
                try_click(tid, wait_ms=80)
            if try_click("btn-qlfloat", wait_ms=150):
                try_click("btn-qlfloatclose", wait_ms=100)
        # Video Quick Edit
        if not page.locator('[data-testid="ql-video-edit"]').is_visible():
            close_overlays()
            page.locator(f'#mediaGrid [data-media-id="{id_v1}"]').first.click(timeout=8000)
            page.wait_for_timeout(300)
        try_click("ql-video-edit", wait_ms=350)
        check_no_unstamped_visible()
        for tid in (
            "video-tool-trim",
            "ed-zoom-in", "ed-zoom-out", "ed-zoom-fit", "ql-video-play",
            "video-tool-crop", "btn-crop-ar-btn-2", "btn-9-16-2", "btn-16-9-2", "btn-1-1-2", "btn-4-5-2", "btn-4-3-2",
            "video-tool-auto-crop",
            "video-tool-rotate", "video-edit-undo", "video-edit-redo",
            "btn-edtoolfliph", "btn-edtoolflipv",
            "video-tool-mute",
            "btn-edtoolreset",
            "btn-edsavecopy",
            "btn-edmore",
        ):
            try_click(tid, wait_ms=50)
        # Rare header actions live in the … menu in v1.6.4.
        for label in ("원본 보기", "내보내기 화질"):
            if page.locator("#qlOverflowMenu").is_hidden():
                page.locator("#edMoreBtn").click()
            item = page.locator("#qlOverflowMenu button", has_text=label).first
            item.wait_for(state="visible", timeout=3000)
            item.click()
            page.wait_for_timeout(50)
        try_click("btn-edbacktoplayer", wait_ms=120)
        try_click("ql-video-edit", wait_ms=250)
        try_click("btn-edmore", wait_ms=120)
        page.locator("#qlOverflowMenu button", has_text="취소").filter(has_not_text="버리기").first.click()
        page.keyboard.press("Escape")
        page.wait_for_timeout(100)

        # 11. Studio view (also verify dynamic entrypoints are stamped & clickable)
        try_click("nav-studio", wait_ms=350)
        check_no_unstamped_visible()
        dyn_tids = page.evaluate("""() => [...document.querySelectorAll('[data-testid^="dyn-"]')]
            .filter(el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && !el.disabled; })
            .map(el => el.getAttribute('data-testid'))""")
        for dtid in list(dict.fromkeys(dyn_tids))[:12]:
            try_click(dtid, wait_ms=60)

        # 11b. Studio media picker window: every control in it is stamped and clickable.
        close_overlays()
        page.keyboard.press("Escape")
        if page.locator("#stProjectsListView").count() == 0:
            back = page.locator("#stBackToProjectsBtn")
            if back.count() and back.is_visible():
                back.click()
                page.wait_for_timeout(300)
        new_btn = page.locator("#stProjListNewBtn")
        if new_btn.count() and new_btn.is_visible():
            new_btn.click()
            page.wait_for_selector(".stp-window", state="visible", timeout=8000)
            page.locator('[data-testid="studio-picker-cancel"]').click()
            page.wait_for_selector(".stp-window", state="detached", timeout=8000)
        add_entry = page.locator(".st-stage-empty .st-primary-btn, #stVideoTrackEmpty").first
        if add_entry.count() and add_entry.is_visible():
            add_entry.click()
            page.wait_for_selector(".stp-window", state="visible", timeout=8000)
            page.wait_for_timeout(600)
            check_no_unstamped_visible()
            picker_tids = page.evaluate("""() => [...document.querySelectorAll('.stp-window [data-testid]')]
                .filter(el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
                .map(el => el.getAttribute('data-testid'))""")
            picker_seen.update(picker_tids)
            for tid in ("studio-picker-kind-all", "studio-picker-kind-photo", "studio-picker-kind-video",
                        "studio-picker-view-list", "studio-picker-view-grid"):
                if try_click(tid, wait_ms=250):
                    picker_clicked.add(tid)
            for loc in ("recent", "favorite", "collections", "edited", "all"):
                btn = page.locator(f'.stp-loc[data-stp-loc="{loc}"]')
                if btn.count() and btn.is_visible():
                    btn.click()
                    page.wait_for_timeout(250)
                    picker_clicked.add("studio-picker-loc-" + loc)
            from test_studio_picker_window import drag_size_slider

            size_slider = page.locator('[data-testid="studio-picker-size"]')
            size_original = size_slider.input_value()
            size_slider.evaluate("""(e) => {
                window.__pickerSizeEvents = [];
                e.addEventListener('input', ev => window.__pickerSizeEvents.push(ev.isTrusted));
            }""")
            drag_size_slider(page, "small")
            page.wait_for_selector(".stp-window .media-card")
            size_small = page.locator(".stp-window .media-card").first.bounding_box()["width"]
            drag_size_slider(page, "large")
            size_large = page.locator(".stp-window .media-card").first.bounding_box()["width"]
            assert size_large > size_small, (size_small, size_large)
            size_events = page.evaluate("() => window.__pickerSizeEvents")
            assert size_events and all(size_events), size_events
            # Restore the previous preference with real keyboard input.
            size_slider.focus()
            for _ in range(int(size_slider.input_value()) - int(size_original)):
                page.keyboard.press("ArrowLeft")
            assert size_slider.input_value() == size_original
            picker_clicked.add("studio-picker-size")
            card = page.locator(".stp-window .media-card").first
            if card.count() and card.is_visible():
                card.click()
                picker_clicked.add("studio-picker-card")
            if try_click("studio-picker-cancel", wait_ms=200):
                picker_clicked.add("studio-picker-cancel")
            page.keyboard.press("Escape")
        missing_picker = sorted(STUDIO_PICKER_REQUIRED - picker_clicked)
        assert not missing_picker, f"Studio picker controls not clicked: {missing_picker}"

        # Mobile menu button at narrow viewport (in library view where topbar is visible)
        close_overlays()
        try_click("nav-library", wait_ms=200)
        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_timeout(120)
        try_click("btn-mobilemenu", wait_ms=100)
        for m_tid in ("mobile-nav-downloads", "mobile-nav-people", "mobile-nav-shorts", "mobile-nav-more", "mobile-nav-library"):
            try_click(m_tid, wait_ms=100)
        page.set_viewport_size({"width": 1440, "height": 900})
        page.wait_for_timeout(120)

        # 12. Logout & Re-login state check
        page.goto(srv.base)
        page.wait_for_selector('[data-testid="btn-logout"]', state="visible", timeout=8000)
        assert try_click("btn-logout", wait_ms=300)
        page.wait_for_selector('[data-testid="login-submit"]', state="visible", timeout=8000)
        page.fill("#loginUsername", "tester")
        page.fill("#loginPassword", "Password123!")
        try_click("login-submit", wait_ms=300)
        page.wait_for_selector("#appShell", state="visible", timeout=10000)
        page.wait_for_selector('#mediaGrid [data-testid="media-card"]', timeout=10000)
        check_no_unstamped_visible()

        browser.close()

    elapsed = round(time.monotonic() - t0, 2)
    static_clicked = clicked & static_tids
    untested = sorted(static_tids - static_clicked - set(ALLOWLIST.keys()) - set(DEDICATED_COVERAGE))
    print(
        f"\n[BUTTON AUDIT] static_total={len(static_tids)} static_clicked={len(static_clicked)} "
        f"dynamic_clicked={len(dynamic_clicked)} allowlist={len(ALLOWLIST)} "
        f"untested={len(untested)} elapsed={elapsed}s"
    )
    if untested:
        print("UNTESTED:", untested)

    assert console_errors == [], f"Console errors during button audit: {console_errors[:10]}"
    assert page_errors == [], f"Page errors during button audit: {page_errors[:10]}"
    assert server_5xx == [], f"5xx responses during button audit: {server_5xx[:10]}"
    assert untested == [], f"Uncovered static UI entrypoints (add click test or allowlist reason): {untested}"
    from test_shorts_ui import shorts_entrypoints
    video_controls = {"shorts-video-a", "shorts-video-b"}  # Detailed test clicks both video slots.
    shorts_missing = shorts_entrypoints() - clicked - video_controls
    assert not shorts_missing, f"Shorts controls require real clicks, not allowlist exceptions: {sorted(shorts_missing)}"
