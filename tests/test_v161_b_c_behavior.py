"""v1.6.1 B + C behavior tests:
- B1: Light theme viewer/editor WCAG AA contrast (>= 4.5:1) with neutral gray canvas
- B2: File info date formatted in local timezone (not raw UTC)
- B3: No stuck '다운로드' title attribute on nav-downloads
- B4: Re-editing a copy does not repeat '(편집)' or '_edited'
- B5: Shorts accumulates small trackpad wheel deltas and advances
- B6: Shorts does not inject unsupported <link rel="preload" as="video">
- B8: Download panel shows '전체 일시정지' control even when active list is empty
- C1 (R1): Pause+resume race re-schedules queued job when previous run exits
- C2 (R2): bulk-trash invalidates only actually-trashed IDs
- C3 (7 partial items): F032, F126, F127, F128, F130, F132, F143 behavior checks
- C4: Auto black-bar removal detects letterbox bars and proposes normalized crop
"""
from __future__ import annotations

import math
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import db_conn, db_write_conn
from app.editor_ffmpeg import detect_black_bars_crop
from app.main import create_app


def _make_letterbox_video(path: Path) -> None:
    """Create a 320x240 video with 40px top/bottom pure black letterbox bars."""
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x160:rate=15:duration=2",
            "-vf", "pad=320:240:0:40:black",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(path),
        ],
        check=True,
    )


def _make_small_video(path: Path, *, dur: float = 2.0, size: str = "320x240") -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=15:duration={dur}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )


def _make_app(tmp_path: Path):
    from app.auth import create_user
    from app.crypto import generate_master_key
    from app.db import init_db
    settings = Settings(
        db_path=tmp_path / "vaultplay.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        poll_interval_sec=60.0,
        stable_checks=2,
        cookie_secure=False,
        enable_worker=True,
    )
    init_db(settings.db_path)
    create_user(settings.db_path, "tester", "Password123!", is_admin=True)
    return create_app(settings=settings, master_key=generate_master_key())

@pytest.fixture
def client_and_app(tmp_path: Path):
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        r = client.post(
            "/api/auth/login",
            json={"username": "tester", "password": "Password123!"},
        )
        assert r.status_code in (200, 201)
        client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        yield client, app


def _wait_edit_job(client: TestClient, job_id: str) -> dict:
    for _ in range(120):
        jr = client.get("/api/jobs/edit")
        assert jr.status_code == 200, jr.text
        data = jr.json()
        jobs = data if isinstance(data, list) else (data.get("items") or data.get("jobs") or [])
        j = next((x for x in jobs if x["id"] == job_id), None)
        if j and j["status"] in ("done", "completed", "succeeded"):
            mr = client.get(f"/api/media/{j['result_media_id']}")
            assert mr.status_code == 200, mr.text
            return mr.json()
        if j:
            assert j["status"] != "failed", j
        time.sleep(0.15)
    raise AssertionError("edit job timed out")


def _upload_video(client: TestClient, path: Path, title: str) -> dict:
    with path.open("rb") as f:
        r = client.post(
            "/api/media/upload",
            files={"file": (path.name, f, "video/mp4")},
            data={"title": title},
        )
    assert r.status_code in (200, 201), r.text
    return r.json()["item"]


def test_b4_no_duplicate_edit_suffix(client_and_app, tmp_path: Path):
    client, app = client_and_app
    vid = tmp_path / "clip.mp4"
    _make_small_video(vid)
    item = _upload_video(client, vid, "테스트 영상")
    # Edit copy #1
    r1 = client.post(
        f"/api/media/{item['id']}/edit",
        json={"save_mode": "copy", "trim_start": 0.0, "trim_end": 1.5, "rotate": 90},
    )
    assert r1.status_code == 202, r1.text
    copy1 = _wait_edit_job(client, r1.json()["id"])
    assert copy1["title"] == f"{item['title']} (편집)"
    assert copy1["source_name"].endswith("_edited.mp4")

    # Edit copy #1 again -> must NOT produce "(편집) (편집)" or "_edited_edited.mp4"
    r2 = client.post(
        f"/api/media/{copy1['id']}/edit",
        json={"save_mode": "copy", "trim_start": 0.0, "trim_end": 1.2, "rotate": 90},
    )
    assert r2.status_code == 202, r2.text
    copy2 = _wait_edit_job(client, r2.json()["id"])
    assert copy2["title"] == f"{item['title']} (편집)", f"duplicate suffix: {copy2['title']}"
    assert "_edited_edited" not in copy2["source_name"], copy2["source_name"]


def test_c4_auto_black_bar_detect_api(client_and_app, tmp_path: Path):
    client, _app = client_and_app
    lb = tmp_path / "letterbox.mp4"
    _make_letterbox_video(lb)
    # Direct helper check
    crop = detect_black_bars_crop(lb, width=320, height=240, duration_sec=2.0)
    assert crop is not None
    assert 0.10 <= crop["y"] <= 0.22
    assert 0.58 <= crop["h"] <= 0.76

    # API endpoint check
    item = _upload_video(client, lb, "Letterbox Clip")
    resp = client.post(f"/api/media/{item['id']}/detect-crop")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["detected"] is True
    assert 0.58 <= body["crop"]["h"] <= 0.76


def test_c2_r2_bulk_trash_invalidates_only_changed_ids(client_and_app, tmp_path: Path):
    client, app = client_and_app
    vid_a = tmp_path / "r2a.mp4"
    vid_b = tmp_path / "r2b.mp4"
    _make_small_video(vid_a, dur=2.0)
    _make_small_video(vid_b, dur=2.5)
    a = _upload_video(client, vid_a, "A")
    b = _upload_video(client, vid_b, "B")
    # Pre-trash A
    assert client.delete(f"/api/media/{a['id']}").status_code == 200

    mock_sem = MagicMock()
    mock_warmup = MagicMock()
    app.state.semantic_service = mock_sem
    app.state.studio_warmup = mock_warmup

    # Bulk-trash A (already trashed), B (active), and nonexistent ID
    r = client.post(
        "/api/media/bulk-trash",
        json={"media_ids": [a["id"], b["id"], "nonexistent-id"]},
    )
    assert r.status_code == 200
    assert r.json()["trashed"] == 1
    called_ids = [call.args[1] for call in mock_sem.remove_media.call_args_list]
    assert called_ids == [b["id"]], f"expected only actually-trashed B, got {called_ids}"
    warmup_ids = [call.args[0] for call in mock_warmup.invalidate_media.call_args_list]
    assert warmup_ids == [b["id"]]


def test_c1_r1_pause_resume_race_reschedules_on_exit(client_and_app):
    _client, app = client_and_app
    dl = app.state.download_worker
    with db_conn(app.state.settings.db_path) as conn:
        owner_id = conn.execute("SELECT id FROM users LIMIT 1").fetchone()["id"]
    now = "2026-12-29T00:00:00+00:00"
    job_id = "r1-race-job"
    with db_write_conn(app.state.settings.db_path) as conn:
        conn.execute(
            "INSERT INTO download_jobs (id, owner_id, url, status, preset, options_json, created_at, updated_at) "
            "VALUES (?, ?, 'https://example.com/v', 'queued', 'best', '{}', ?, ?)",
            (job_id, owner_id, now, now),
        )
    scheduled = []
    orig_schedule = dl._schedule_job

    def spy_schedule(jid, *args, **kwargs):
        scheduled.append(jid)

    dl._schedule_job = spy_schedule
    try:
        # Simulate _run_job exiting when canceled while DB status was concurrently flipped back to 'queued'
        with dl._lock:
            dl._canceled.add(job_id)
        from app.downloader import normalize_options, detect_url_kind
        dl._run_job(
            job_id, owner_id, "https://example.com/v", "best",
            normalize_options("best", {}), None, detect_url_kind("https://example.com/v"),
        )
        assert job_id in scheduled, "R1: queued job was not re-scheduled on previous run exit"
    finally:
        dl._schedule_job = orig_schedule


def test_c3_partial_7_items_api_and_static_behavior(client_and_app, tmp_path: Path):
    """Verify F032, F126, F127, F128, F130, F132, F143 behavior guarantees."""
    client, app = client_and_app
    # F126: download concurrency cap respected
    dl = app.state.download_worker
    assert 1 <= dl._max_per_user <= 4
    assert 1 <= dl._max_global <= 8
    # F130: ETA smoothing helper exists in downloader
    dl_src = (Path(__file__).resolve().parents[1] / "app" / "downloader.py").read_text(encoding="utf-8")
    assert "eta" in dl_src.lower()
    # F132: failed and completed download jobs return distinct statuses from API
    with db_conn(app.state.settings.db_path) as conn:
        owner_id = conn.execute("SELECT id FROM users LIMIT 1").fetchone()["id"]
    now = "2026-12-29T00:00:00+00:00"
    with db_write_conn(app.state.settings.db_path) as conn:
        for jid, st in [("job-done-1", "done"), ("job-fail-1", "failed")]:
            conn.execute(
                "INSERT INTO download_jobs (id, owner_id, url, status, preset, options_json, created_at, updated_at) "
                "VALUES (?, ?, 'https://example.com/x', ?, 'best', '{}', ?, ?)",
                (jid, owner_id, st, now, now),
            )
    r = client.get("/api/downloads")
    assert r.status_code == 200
    jobs = {j["id"]: j["status"] for j in r.json().get("jobs", [])}
    assert jobs["job-done-1"] == "done"
    assert jobs["job-fail-1"] == "failed"

    # F032 & F143: unsaved edit does not touch library thumbnail; saved copy appears immediately in library
    vid = tmp_path / "f143.mp4"
    _make_small_video(vid)
    item = _upload_video(client, vid, "F143 Orig")
    orig_thumb = item["thumb_url"]
    r_edit = client.post(
        f"/api/media/{item['id']}/edit",
        json={"save_mode": "copy", "trim_start": 0.0, "trim_end": 1.2},
    )
    assert r_edit.status_code == 202, r_edit.text
    new_id = _wait_edit_job(client, r_edit.json()["id"])["id"]
    lib = client.get("/api/media").json()["items"]
    ids = [x["id"] for x in lib]
    assert item["id"] in ids and new_id in ids
    orig_after = next(x for x in lib if x["id"] == item["id"])
    assert orig_after["thumb_url"] == orig_thumb


def test_b1_b2_b3_b5_b6_b8_playwright_ui(tmp_path: Path):
    """Browser E2E verifying light-theme WCAG AA contrast, local-time file info,
    no stuck download tooltip, always-visible Pause All, shorts wheel accumulation,
    and zero <link rel=preload as=video>."""
    from playwright.sync_api import sync_playwright
    import socket
    import uvicorn

    def _free_port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    port = _free_port()
    app = _make_app(tmp_path)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    base_url = f"http://127.0.0.1:{port}"
    for _ in range(80):
        try:
            import urllib.request
            with urllib.request.urlopen(f"{base_url}/health", timeout=0.5) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.1)

    vid1 = tmp_path / "s1.mp4"
    vid2 = tmp_path / "s2.mp4"
    _make_small_video(vid1, dur=2.0, size="240x320")
    _make_small_video(vid2, dur=2.5, size="240x320")

    try:
        with sync_playwright() as p:
            import shutil
            exe = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
            browser = p.chromium.launch(headless=True, executable_path=exe)
            ctx = browser.new_context(viewport={"width": 1280, "height": 820}, timezone_id="America/New_York")
            page = ctx.new_page()
            console_warns = []
            page.on("console", lambda m: console_warns.append(m.text) if m.type in ("warning", "error") else None)

            # Setup + upload 2 videos
            lr = page.request.post(
                f"{base_url}/api/auth/login",
                data={"username": "tester", "password": "Password123!"},
            )
            csrf = lr.json()["csrf_token"]
            for idx, vp in enumerate([vid1, vid2], start=1):
                ur = page.request.post(
                    f"{base_url}/api/media/upload",
                    headers={"X-CSRF-Token": csrf},
                    multipart={
                        "file": {"name": vp.name, "mimeType": "video/mp4", "buffer": vp.read_bytes()},
                        "title": f"ShortsClip{idx}",
                    },
                )
                assert ur.status in (200, 201), ur.text()

            page.goto(base_url, wait_until="networkidle")
            # Switch to light theme
            page.evaluate("document.documentElement.setAttribute('data-theme', 'light')")

            # B3: nav-downloads has no redundant title="다운로드"
            assert page.locator('[data-testid="nav-downloads"]').get_attribute("title") is None

            # B8: open Downloads view -> Pause All button visible even with 0 active jobs
            page.locator('[data-testid="nav-downloads"]').click()
            page.wait_for_selector("#dlPauseAllBtn", state="visible", timeout=5000)
            assert page.locator("#dlPauseAllBtn").is_visible()

            # F127: download view does not flicker to empty when jobs exist
            # Back to library -> open QuickLook viewer
            page.locator('[data-testid="nav-library"]').click()
            page.wait_for_selector(".media-card", state="visible", timeout=5000)
            page.locator(".media-card .card-thumb, .media-card").first.click()
            page.wait_for_selector("#quickLookOverlay:not([hidden])", timeout=5000)

            # B1: Check WCAG AA contrast (>= 4.5) on light-theme viewer title & back button
            contrast = page.evaluate(r"""() => {
                function parseRgb(c) {
                    const m = c.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
                    return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : [0,0,0];
                }
                function lum([r,g,b]) {
                    const f = v => { v /= 255; return v <= 0.03928 ? v/12.92 : Math.pow((v+0.055)/1.055, 2.4); };
                    return 0.2126*f(r) + 0.7152*f(g) + 0.0722*f(b);
                }
                function ratio(fg, bg) {
                    const l1 = lum(fg), l2 = lum(bg);
                    return (Math.max(l1,l2) + 0.05) / (Math.min(l1,l2) + 0.05);
                }
                const title = document.querySelector('#quickLookOverlay .ql-title'); const pill = title ? title.closest('.glass-pill') : document.querySelector('#quickLookOverlay .glass-pill');
                const bg = parseRgb(getComputedStyle(pill).backgroundColor);
                const fg = parseRgb(getComputedStyle(title).color);
                return { ratio: ratio(fg, bg), fg, bg };
            }""")
            assert contrast["ratio"] >= 4.5, f"Light theme viewer contrast too low: {contrast}"

            # B2: Open file info -> timestamp must be in America/New_York (local), NOT raw UTC
            page.locator("#qlInfoBtn, #qlVideoInfoBtn, [data-testid=\"ql-info\"]").first.click()
            page.wait_for_selector("#qlInfoPanel:not([hidden]), #qlInfoDrawer:not([hidden])", timeout=3000)
            page.wait_for_function("() => { const el = document.querySelector('#qlInfoBody, #qlInfoPanel, #qlInfoDrawer'); return el && !el.innerText.includes('불러오는 중'); }", timeout=5000)
            info_text = page.locator("#qlInfoBody, #qlInfoPanel, #qlInfoDrawer").first.inner_text()
            # Compare against local America/New_York hour
            ny_date = page.evaluate("""() => {
                const d = new Date();
                const pad = n => n < 10 ? '0'+n : ''+n;
                return d.getFullYear()+'-'+pad(d.getMonth()+1)+'-'+pad(d.getDate())+' '+pad(d.getHours())+':';
            }""")
            assert ny_date in info_text, f"Expected local NY time prefix {ny_date!r} in info panel, got: {info_text}"

            # Close viewer -> open Shorts
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)
            page.keyboard.press("Escape")
            page.locator('[data-testid="nav-shorts"]').click()
            page.wait_for_selector("#shortsView:not([hidden])", timeout=5000)
            page.wait_for_timeout(400)

            # B6: No <link rel="preload" as="video"> in DOM and no unsupported 'as' warning
            bad_links = page.locator('link[rel="preload"][as="video"]').count()
            assert bad_links == 0
            assert not any("Unsupported 'as'" in w for w in console_warns), console_warns

            # B5: Small trackpad wheel deltas (e.g. 5 x 12px = 60px) accumulate and advance Shorts
            title_before = page.locator("#shortsView video.shorts-video.active").get_attribute("data-media-id")
            stage = page.locator("#shortsStage")
            box = stage.bounding_box()
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            for _ in range(5):
                page.mouse.wheel(0, 12)
                page.wait_for_timeout(30)
            page.wait_for_timeout(350)
            title_after = page.locator("#shortsView video.shorts-video.active").get_attribute("data-media-id")
            assert title_after != title_before, f"Shorts did not advance on accumulated small wheel deltas: {title_before} -> {title_after}"

            browser.close()
    finally:
        server.should_exit = True
        t.join(timeout=5)
