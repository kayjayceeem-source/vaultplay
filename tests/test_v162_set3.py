"""v1.6.2 set 3: behavior tests.

- Search: a 0-result query shows the empty state titled '결과 없음', even when the
  response is slow (live latency) — the previous results must not be mistaken for results.
- Trash re-upload: uploading a file that sits in Trash restores it and says so.
- N1: poster change and edit overwrite keep thumbnails/previews shared with another row.
- N2: switching views closes the compress modal.
- Manual-check follow-ups: light-theme contrast, first crop drag, single-item Shorts, unused preloads.
"""
from __future__ import annotations

import hashlib
import time
from pathlib import Path

from test_v161_d_behavior_extra import _Server, _launch, _login_upload, _make_normal_video
from test_v161_review_fixes import CONFIRM, _asset_exists, _login, _make_app, _row
from test_v161_d_features import _make_high_bitrate_video, _upload


def _wait_job(client, job_id: str, timeout: float = 60.0) -> str:
    deadline = time.monotonic() + timeout
    status = ""
    while time.monotonic() < deadline:
        jobs = client.get("/api/v1/jobs/edit").json()
        items = jobs["items"] if isinstance(jobs, dict) else jobs
        match = [j for j in items if j["id"] == job_id]
        status = match[0]["status"] if match else ""
        if status in ("done", "failed", "canceled"):
            return status
        time.sleep(0.2)
    return status


def _share_assets(app, src_id: str, dst_id: str) -> dict:
    """Simulate legacy compressed copies that share thumbnail and preview with the original."""
    from app.db import db_write_conn

    ra = _row(app, src_id)
    with db_write_conn(app.state.settings.db_path) as conn:
        conn.execute(
            "UPDATE media_items SET thumb_asset_id = ?, preview_asset_id = ? WHERE id = ?",
            (ra["thumb_asset_id"], ra["preview_asset_id"], dst_id),
        )
    return ra


# ---------------------------------------------------------------- search
def test_zero_result_search_shows_no_results_empty_state_even_when_slow(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    a = tmp_path / "s_a.mp4"
    b = tmp_path / "s_b.mp4"
    _make_normal_video(a, dur=2.0)
    _make_normal_video(b, dur=2.5)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _login_upload(page, srv.base, [(a, "video/mp4"), (b, "video/mp4")])

        def slow_gibberish(route):
            if "q=zzqxv" in route.request.url:
                time.sleep(0.9)  # live search took ~0.25-0.45 s end to end
            route.continue_()

        page.route("**/api/v1/media?**", slow_gibberish)
        page.goto(srv.base, wait_until="networkidle")
        page.locator('#mediaGrid [data-testid="media-card"]').first.wait_for(state="visible", timeout=8000)
        page.locator('[data-testid="search-input"]').fill("zzqxv")
        page.wait_for_timeout(450)
        # While the answer is pending the old cards may still be on screen; that is not a result.
        with page.expect_response(lambda r: "q=zzqxv" in r.url, timeout=10000):
            pass
        page.wait_for_function(
            "() => document.querySelectorAll('#mediaGrid [data-testid=\"media-card\"]').length === 0",
            timeout=5000,
        )
        empty = page.locator("#libraryEmpty")
        assert empty.is_visible(), "0-result search must show the empty state"
        assert empty.locator(".empty-title").inner_text().strip() == "결과 없음"
        assert page.locator("#viewCount").inner_text().strip() == "0개"
        browser.close()


# ---------------------------------------------------------------- trash re-upload
def test_reupload_of_trashed_file_restores_it_and_reports(tmp_path: Path):
    app = _make_app(tmp_path)
    src = tmp_path / "again.mp4"
    _make_normal_video(src, dur=2.0)
    client = _login(app)
    try:
        item = _upload(client, src)
        mid = item["id"]
        assert client.delete(f"/api/media/{mid}").status_code == 200
        with src.open("rb") as fh:
            r = client.post("/api/media/upload", files={"file": ("again.mp4", fh, "video/mp4")})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["media_id"] == mid
        assert body.get("restored") is True, body
        assert body["in_trash"] is False, body
        assert "복원" in body["detail"], body
        assert _row(app, mid)["deleted_at"] is None, "trashed duplicate was not restored"
        listed = client.get("/api/v1/media", params={"sort": "newest", "filter": "all"}).json()["items"]
        assert mid in [m["id"] for m in listed]
    finally:
        client.__exit__(None, None, None)


def test_reupload_of_trashed_file_shows_restore_toast(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    a = tmp_path / "toast.mp4"
    _make_normal_video(a, dur=2.0)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        csrf, (mid,) = _login_upload(page, srv.base, [(a, "video/mp4")])
        assert page.request.delete(srv.base + f"/api/media/{mid}", headers={"X-CSRF-Token": csrf}).ok
        page.goto(srv.base, wait_until="networkidle")
        page.locator("#uploadFileInput").set_input_files(str(a))
        toast = page.locator("#toastStack").filter(has_text="복원")
        toast.first.wait_for(state="visible", timeout=10000)
        page.locator(f'#mediaGrid [data-testid="media-card"][data-media-id="{mid}"]').wait_for(state="visible", timeout=8000)
        browser.close()


# ---------------------------------------------------------------- N1
def test_n1_poster_change_keeps_thumbnail_shared_with_another_row(tmp_path: Path):
    app = _make_app(tmp_path)
    a_src = tmp_path / "p_a.mp4"
    b_src = tmp_path / "p_b.mp4"
    _make_normal_video(a_src, dur=3.0)
    _make_normal_video(b_src, dur=3.5)
    client = _login(app)
    try:
        a = _upload(client, a_src)
        b = _upload(client, b_src)
        shared = _share_assets(app, a["id"], b["id"])
        r = client.post(f"/api/media/{a['id']}/poster", json={"at_sec": 1.5})
        assert r.status_code == 200, r.text
        assert _row(app, a["id"])["thumb_asset_id"] != shared["thumb_asset_id"]
        assert _asset_exists(app, shared["thumb_asset_id"]), "shared thumbnail deleted by poster change"
        assert client.get(f"/api/media/{b['id']}/thumb").status_code == 200
    finally:
        client.__exit__(None, None, None)


def test_n1_edit_overwrite_keeps_assets_shared_with_another_row(tmp_path: Path):
    app = _make_app(tmp_path)
    a_src = tmp_path / "e_a.mp4"
    b_src = tmp_path / "e_b.mp4"
    _make_normal_video(a_src, dur=3.0)
    _make_normal_video(b_src, dur=3.5)
    client = _login(app)
    try:
        a = _upload(client, a_src)
        b = _upload(client, b_src)
        shared = _share_assets(app, a["id"], b["id"])
        r = client.post(f"/api/media/{a['id']}/edit", json={"rotate": 90, "save_mode": "replace"})
        assert r.status_code == 202, r.text
        assert _wait_job(client, r.json()["id"]) == "done"
        assert _asset_exists(app, shared["thumb_asset_id"]), "shared thumbnail deleted by edit overwrite"
        assert _asset_exists(app, shared["preview_asset_id"]), "shared preview deleted by edit overwrite"
        assert client.get(f"/api/media/{b['id']}/thumb").status_code == 200
    finally:
        client.__exit__(None, None, None)


def test_n1_edit_overwrite_still_removes_unshared_old_assets(tmp_path: Path):
    app = _make_app(tmp_path)
    a_src = tmp_path / "u_a.mp4"
    _make_normal_video(a_src, dur=3.0)
    client = _login(app)
    try:
        a = _upload(client, a_src)
        before = _row(app, a["id"])
        r = client.post(f"/api/media/{a['id']}/edit", json={"rotate": 90, "save_mode": "replace"})
        assert r.status_code == 202, r.text
        assert _wait_job(client, r.json()["id"]) == "done"
        after = _row(app, a["id"])
        assert after["video_asset_id"] != before["video_asset_id"]
        assert not _asset_exists(app, before["video_asset_id"]), "old video asset leaked"
    finally:
        client.__exit__(None, None, None)


# ---------------------------------------------------------------- N2
def test_n2_switching_view_closes_compress_modal(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    a = tmp_path / "m_a.mp4"
    _make_high_bitrate_video(a, dur=3.0)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _, (aid,) = _login_upload(page, srv.base, [(a, "video/mp4")])
        page.goto(srv.base, wait_until="networkidle")
        page.locator('#mediaGrid [data-testid="media-card"]').first.wait_for(state="visible", timeout=8000)
        page.evaluate("(id) => window.VaultPlayCompressUI.openModal([id])", aid)
        page.locator("#compressModal").wait_for(state="visible", timeout=5000)
        # Sidebar clicks are blocked by the backdrop; browser back / programmatic navigation still calls switchView.
        page.evaluate("() => document.querySelector('.sidebar .nav-item[data-view=trash]').click()")
        page.wait_for_timeout(400)
        hidden = page.evaluate("() => document.getElementById('compressModal').hidden")
        assert hidden, "compress modal stayed open after switching views"
        browser.close()


# ---------------------------------------------------------------- manual-check follow-ups
def _contrast(fg: str, bg: str) -> float:
    def parse(c: str) -> list[float]:
        import re

        nums = [float(x) for x in re.findall(r"[\d.]+", c)]
        if c.startswith("color(srgb"):
            return [n * 255 for n in nums[:3]]
        return nums[:3]

    def lum(c: str) -> float:
        vals = [x / 255 for x in parse(c)]
        vals = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in vals]
        return 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]

    la, lb = sorted([lum(fg), lum(bg)], reverse=True)
    return (la + 0.05) / (lb + 0.05)


def test_light_theme_search_placeholder_and_count_meet_aa_contrast(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    a = tmp_path / "c_a.mp4"
    _make_normal_video(a, dur=2.0)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, color_scheme="light")
        _login_upload(page, srv.base, [(a, "video/mp4")])
        page.goto(srv.base, wait_until="networkidle")
        page.locator('#mediaGrid [data-testid="media-card"]').first.wait_for(state="visible", timeout=8000)
        colors = page.evaluate(
            """() => {
              const s = document.getElementById('searchInput');
              const pill = s.closest('.search-pill');
              const vc = document.getElementById('viewCount');
              return {
                ph: getComputedStyle(s, '::placeholder').color,
                pill: getComputedStyle(pill).backgroundColor,
                vc: getComputedStyle(vc).color,
                bg: getComputedStyle(document.body).backgroundColor,
              };
            }"""
        )
        ph = _contrast(colors["ph"], colors["pill"])
        vc = _contrast(colors["vc"], colors["bg"])
        assert ph >= 4.5, f"placeholder contrast {ph:.2f} {colors}"
        assert vc >= 4.5, f"count contrast {vc:.2f} {colors}"
        browser.close()


def test_first_crop_drag_on_corner_changes_crop(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    a = tmp_path / "crop.mp4"
    _make_normal_video(a, dur=3.0)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _login_upload(page, srv.base, [(a, "video/mp4")])
        page.goto(srv.base, wait_until="networkidle")
        page.locator('#mediaGrid [data-testid="media-card"]').first.click()
        page.locator('[data-testid="ql-video-edit"]').click()
        page.locator('[data-testid="video-tool-crop"]').wait_for(state="visible", timeout=10000)
        page.locator('[data-testid="video-tool-crop"]').click()
        page.wait_for_timeout(300)
        box = page.locator("#edCropBox").bounding_box()
        before = (round(box["width"]), round(box["height"]))
        # Grab the bottom-right corner from just inside the crop box, as a user does on a full-frame crop.
        handle = page.locator("#edCropBox .crop-h.se").bounding_box()
        x, y = handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2
        hit = page.evaluate("([x, y]) => { const e = document.elementFromPoint(x, y); return e ? (e.dataset.handle || e.id || e.className) : null; }", [x, y])
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x - 120, y - 80, steps=10)
        page.mouse.up()
        page.wait_for_timeout(300)
        after_box = page.locator("#edCropBox").bounding_box()
        after = (round(after_box["width"]), round(after_box["height"]))
        assert after != before, f"first corner drag did not change crop: {before} -> {after}, hit={hit}"
        browser.close()


def test_single_short_does_not_restart_on_wheel(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    a = tmp_path / "short_one.mp4"
    _make_portrait(a)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _login_upload(page, srv.base, [(a, "video/mp4")])
        page.goto(srv.base, wait_until="networkidle")
        page.locator('[data-testid="nav-shorts"]').click()
        page.locator('[data-testid="shorts-stage"]').wait_for(state="visible", timeout=10000)
        page.wait_for_timeout(1500)
        page.evaluate(
            """() => { const v = document.querySelector('.shorts-video.active'); window.__loads = 0; v.addEventListener('loadstart', () => window.__loads++); }"""
        )
        page.wait_for_timeout(1200)
        t_before = page.evaluate("() => document.querySelector('.shorts-video.active').currentTime")
        stage = page.locator('[data-testid="shorts-stage"]').bounding_box()
        page.mouse.move(stage["x"] + stage["width"] / 2, stage["y"] + stage["height"] / 2)
        page.mouse.wheel(0, 400)
        page.wait_for_timeout(800)
        t_after = page.evaluate("() => document.querySelector('.shorts-video.active').currentTime")
        loads = page.evaluate("() => window.__loads")
        assert loads == 0, "single Short was reloaded by wheel"
        assert t_after >= t_before, f"single Short restarted: {t_before:.2f} -> {t_after:.2f}"
        hint = page.locator('[data-testid="shorts-end-hint"]')
        assert hint.is_visible(), "single Short wheel must show the end-of-list hint"
        assert hint.inner_text().strip() == "마지막 쇼츠입니다"
        browser.close()


def _make_portrait(path: Path) -> None:
    import subprocess

    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=360x640:rate=24:duration=4",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )


def test_no_unused_preload_links_after_hovering_edit_and_studio(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    a = tmp_path / "pl.mp4"
    _make_normal_video(a, dur=2.0)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _login_upload(page, srv.base, [(a, "video/mp4")])
        page.goto(srv.base, wait_until="networkidle")
        page.locator('#mediaGrid [data-testid="media-card"]').first.click()
        page.locator('[data-testid="ql-video-edit"]').hover()
        page.wait_for_timeout(500)
        n = page.evaluate("() => document.querySelectorAll('link[rel=\"preload\"]').length")
        assert n == 0, f"{n} preload links inserted"
        browser.close()


def test_live_check_samples_differ_between_runs(tmp_path: Path):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent / "live_check"))
    import run_live_check as lc

    hashes = []
    for i in range(2):
        d = tmp_path / f"run{i}"
        d.mkdir()
        v = lc._make_sample_video(d / "lc_portrait.mp4", 360, 640, 3)
        p = lc._make_sample_photo(d / "lc_photo.jpg", 600, 400)
        au = lc._make_sample_audio(d / "lc_audio.m4a", 3)
        hashes.append(tuple(hashlib.sha256(f.read_bytes()).hexdigest() for f in (v, p, au)))
    assert len(set(hashes[0])) == 3
    for x, y in zip(hashes[0], hashes[1]):
        assert x != y, "live_check sample bytes repeat across runs"


def test_first_mini_edit_click_opens_editor_before_module_loads(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    a = tmp_path / "mini.mp4"
    _make_normal_video(a, dur=3.0)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _login_upload(page, srv.base, [(a, "video/mp4")])

        def slow_editor(route):
            time.sleep(2.0)  # first open on a cold cache waits for the editor module
            route.continue_()

        page.route("**/editor-video.js*", slow_editor)
        page.route("**/editor.css*", slow_editor)
        page.goto(srv.base, wait_until="networkidle")
        page.locator('#mediaGrid [data-testid="media-card"]').first.click()
        page.locator("#qlFloatBtn").click()
        btn = page.locator("#qlFloatEditBtn")
        btn.wait_for(state="visible", timeout=8000)
        box = btn.bounding_box()
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        opened = page.evaluate("() => document.querySelector('.ql-overlay').classList.contains('editing-mode')")
        dock_hidden = page.evaluate("() => document.getElementById('qlEditDock').hidden")
        assert opened and not dock_hidden, "first mini-edit click did not open the editor while the module was still loading"
        browser.close()
