"""KeepPlay v1.3.0 Milestone 2A — Unit, Security (P0/P1), Schema Upgrade, E2E & Screenshot Tests."""

from __future__ import annotations

import base64
import json
import os
import socket
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from PIL import Image
from PIL.TiffImagePlugin import IFDRational

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import db_conn, init_db
from app.download_probe import probe_download_url, reset_probe_limits_for_tests
from app.downloader_options import save_user_cookies
from app.main import create_app


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_jpeg_with_exif(
    path: Path,
    *,
    make: str = "Sony",
    model: str = "ILCE-7M4",
    dt: str = "2026:12:25 14:30:00",
    gps: tuple[float, float] | None = (39.36512, -76.78945),
    size: tuple[int, int] = (320, 200),
    color: tuple[int, int, int] = (64, 120, 210),
) -> Path:
    im = Image.new("RGB", size, color)
    exif = im.getexif()
    exif[271] = make  # Make
    exif[272] = model  # Model
    exif[306] = dt  # DateTime
    exif[36867] = dt  # DateTimeOriginal
    exif[37386] = IFDRational(35, 1)  # FocalLength 35mm
    exif[33437] = IFDRational(18, 10)  # FNumber f/1.8
    exif[33434] = IFDRational(1, 250)  # ExposureTime 1/250s
    exif[34855] = 400  # ISO
    if gps is not None:
        lat, lon = gps
        lat_ref = "N" if lat >= 0 else "S"
        lon_ref = "E" if lon >= 0 else "W"
        alat, alon = abs(lat), abs(lon)
        lat_d = int(alat)
        lat_m = int((alat - lat_d) * 60)
        lat_s = round(((alat - lat_d) * 60 - lat_m) * 60, 4)
        lon_d = int(alon)
        lon_m = int((alon - lon_d) * 60)
        lon_s = round(((alon - lon_d) * 60 - lon_m) * 60, 4)
        exif[34853] = {
            1: lat_ref,
            2: (IFDRational(lat_d, 1), IFDRational(lat_m, 1), IFDRational(int(lat_s * 1000), 1000)),
            3: lon_ref,
            4: (IFDRational(lon_d, 1), IFDRational(lon_m, 1), IFDRational(int(lon_s * 1000), 1000)),
        }
    im.save(path, format="JPEG", exif=exif.tobytes(), quality=90)
    return path


def _login(client, username: str = "kayjaycee", password: str = "VaultPass123!") -> str:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["csrf_token"]


def test_v130_m2a_schema_upgrade_from_v122(tmp_path: Path):
    """Previous-version v1.2.2 DB (without taken_at/exif_json/camera_model/download_presets) upgrades cleanly."""
    db_path = tmp_path / "legacy_v122.db"
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE media_items (
            id TEXT PRIMARY KEY,
            owner_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            channel TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            duration_sec REAL NOT NULL DEFAULT 0,
            width INTEGER NOT NULL DEFAULT 0,
            height INTEGER NOT NULL DEFAULT 0,
            fps REAL NOT NULL DEFAULT 0,
            codec TEXT NOT NULL DEFAULT '',
            mime_type TEXT NOT NULL DEFAULT 'video/mp4',
            plain_size INTEGER NOT NULL DEFAULT 0,
            video_asset_id TEXT NOT NULL,
            thumb_asset_id TEXT NOT NULL,
            preview_asset_id TEXT NOT NULL,
            source_name TEXT NOT NULL DEFAULT '',
            source_sha256 TEXT,
            parent_media_id TEXT,
            edited_at TEXT,
            deleted_at TEXT,
            favorite INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            ingested_at TEXT NOT NULL
        );
        """
    )
    con.commit()
    con.close()

    init_db(db_path)
    init_db(db_path)

    with db_conn(db_path) as c2:
        cols = {str(r["name"]) for r in c2.execute("PRAGMA table_info(media_items)").fetchall()}
        assert {"taken_at", "exif_json", "camera_model"}.issubset(cols)
        tables = {str(r["name"]) for r in c2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "download_presets" in tables
        idxs = {str(r["name"]) for r in c2.execute("PRAGMA index_list(media_items)").fetchall()}
        assert "idx_media_owner_taken" in idxs
        assert "idx_media_owner_camera" in idxs


def test_v130_m2a_probe_ssrf_and_stdout_cap_and_timeout(vp_env):
    """P0: /api/downloads/probe blocks SSRF (private/loopback/CGNAT/file), caps stdout (413), enforces timeout (504)."""
    reset_probe_limits_for_tests()
    client = vp_env["client"]
    app = vp_env["app"]
    settings = vp_env["settings"]
    csrf = _login(client)
    headers = {"X-CSRF-Token": csrf}

    for bad_url in [
        "http://127.0.0.1:8080/secret",
        "http://100.64.0.1/tailscale",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
    ]:
        r = client.post("/api/downloads/probe", json={"url": bad_url}, headers=headers)
        assert r.status_code in (400, 422), f"Expected SSRF block for {bad_url}, got {r.status_code}"

    fake_resolver = lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", int(port or 443)))]
    app.state.download_worker.set_url_resolver(fake_resolver)

    with pytest.raises(Exception) as exc_cap:
        probe_download_url(
            settings,
            owner_id=1,
            url="https://example.com/giant-playlist",
            max_stdout_bytes=1024,
            timeout_sec=10.0,
            url_resolver=fake_resolver,
            cmd_builder=lambda _u, _m: [sys.executable, "-c", "print('A' * 50000)"],
        )
    assert getattr(exc_cap.value, "status_code", None) == 413

    with pytest.raises(Exception) as exc_to:
        probe_download_url(
            settings,
            owner_id=1,
            url="https://example.com/slow-playlist",
            timeout_sec=0.4,
            url_resolver=fake_resolver,
            cmd_builder=lambda _u, _m: [sys.executable, "-c", "import time; time.sleep(10)"],
        )
    assert getattr(exc_to.value, "status_code", None) == 504

    sample_json = json.dumps({
        "title": "<script>alert(1)</script> My Playlist",
        "uploader": "TestChannel",
        "playlist_count": 2,
        "entries": [
            {"id": "abc123", "title": "First Clip", "duration": 95, "webpage_url": "https://example.com/v/1"},
            {"id": "def456", "title": "Bad Scheme", "duration": 10, "webpage_url": "file:///etc/passwd"},
            {"id": "ghi789", "title": "Second Clip", "duration": 140, "webpage_url": "https://example.com/v/2"},
        ],
    })
    app.state.download_probe_cmd_builder = lambda _u, _m: [
        sys.executable, "-c", f"import sys; sys.stdout.write({sample_json!r})"
    ]
    try:
        r_ok = client.post(
            "/api/downloads/probe",
            json={"url": "https://example.com/playlist?list=1"},
            headers=headers,
        )
        assert r_ok.status_code == 200, r_ok.text
        data = r_ok.json()
        assert data["is_playlist"] is True
        assert len(data["items"]) == 2
        assert data["items"][0]["url"] == "https://example.com/v/1"
        assert data["items"][1]["url"] == "https://example.com/v/2"
    finally:
        app.state.download_probe_cmd_builder = None


def test_v130_m2a_batch_revalidates_tampered_urls_and_pause_deletes_cookies(vp_env, tmp_path: Path):
    """P0: Tampered batch URLs are blocked; per-job pause immediately deletes decrypted temp cookies.txt."""
    client = vp_env["client"]
    app = vp_env["app"]
    settings = vp_env["settings"]
    csrf = _login(client)
    headers = {"X-CSRF-Token": csrf}

    r_bad = client.post(
        "/api/downloads/batch",
        json={"urls": ["http://100.64.0.9/internal"], "preset": "1080p"},
        headers=headers,
    )
    assert r_bad.status_code in (400, 422), r_bad.text

    worker = app.state.download_worker
    fake_resolver = lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", int(port or 443)))]
    worker.set_url_resolver(fake_resolver)

    save_user_cookies(
        settings,
        vp_env["master_key"],
        vp_env["user_id"],
        b"# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t2147483647\tsid\tsecret123\n",
        tmp_path,
    )

    started_evt = threading.Event()
    release_evt = threading.Event()
    observed_cookie_paths: list[Path] = []

    def _blocking_runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        with worker._lock:
            cp = worker._cookie_paths.get(job_id)
        if cp is not None:
            observed_cookie_paths.append(cp)
        started_evt.set()
        for _ in range(80):
            if is_canceled() or worker._is_paused(job_id) or release_evt.is_set():
                return
            time.sleep(0.05)

    worker.set_runner(_blocking_runner)
    try:
        r_enq = client.post(
            "/api/downloads",
            json={"url": "https://www.instagram.com/reel/PauseCookie1/", "preset": "1080p", "use_cookies": True},
            headers=headers,
        )
        assert r_enq.status_code == 201, r_enq.text
        job_id = r_enq.json()["job"]["id"]
        assert started_evt.wait(timeout=5.0), "Download runner did not start in time"
        assert observed_cookie_paths, "Expected decrypted temp cookies.txt to be materialized"
        cookie_file = observed_cookie_paths[0]
        assert cookie_file.exists(), "Temp cookie file should exist while downloading"

        r_pause = client.post(f"/api/downloads/{job_id}/pause", headers=headers)
        assert r_pause.status_code == 200, r_pause.text
        assert r_pause.json()["job"]["status"] == "paused"
        assert not cookie_file.exists(), "P0 VIOLATION: temp cookies.txt was NOT deleted on pause!"

        create_user(settings.db_path, "other_dl_user", "OtherPass123!", is_admin=False)
        csrf2 = _login(client, "other_dl_user", "OtherPass123!")
        r_idor = client.post(f"/api/downloads/{job_id}/resume", headers={"X-CSRF-Token": csrf2})
        assert r_idor.status_code == 404

        csrf = _login(client)
        release_evt.set()
        r_res = client.post(f"/api/downloads/{job_id}/resume", headers={"X-CSRF-Token": csrf})
        assert r_res.status_code == 200, r_res.text
        assert r_res.json()["job"]["status"] == "queued"
    finally:
        release_evt.set()
        worker.set_runner(None)


def test_v130_m2a_presets_crud_isolation_and_whitelist(vp_env):
    """P1: Download presets enforce owner_id isolation, uniqueness, and downloader_options whitelist."""
    client = vp_env["client"]
    settings = vp_env["settings"]
    csrf = _login(client)
    h = {"X-CSRF-Token": csrf}

    r_bad_flag = client.post(
        "/api/downloads/presets",
        json={"name": "BadFlag", "preset": "1080p", "extra_flags": "--exec 'rm -rf /'"},
        headers=h,
    )
    assert r_bad_flag.status_code == 422

    r_create = client.post(
        "/api/downloads/presets",
        json={"name": "음악 고음질", "preset": "mp3", "audio_only": True, "audio_bitrate": "320k"},
        headers=h,
    )
    assert r_create.status_code == 201, r_create.text
    pid = r_create.json()["preset"]["id"]

    r_dup = client.post(
        "/api/downloads/presets",
        json={"name": "음악 고음질", "preset": "mp3"},
        headers=h,
    )
    assert r_dup.status_code == 409

    create_user(settings.db_path, "preset_user2", "OtherPass123!", is_admin=False)
    csrf2 = _login(client, "preset_user2", "OtherPass123!")
    h2 = {"X-CSRF-Token": csrf2}
    assert client.get("/api/downloads/presets", headers=h2).json()["total"] == 0
    assert client.delete(f"/api/downloads/presets/{pid}", headers=h2).status_code == 404

    csrf = _login(client)
    h = {"X-CSRF-Token": csrf}
    assert client.get("/api/downloads/presets", headers=h).json()["total"] >= 1
    assert client.delete(f"/api/downloads/presets/{pid}", headers=h).status_code == 204


def test_v130_m2a_media_info_exif_and_advanced_filters(vp_env, tmp_path: Path):
    """P1: /api/media/{id}/info returns sanitized EXIF + plain GPS text + faces slot; advanced filters enforce allowlists."""
    client = vp_env["client"]
    csrf = _login(client)
    h = {"X-CSRF-Token": csrf}

    jpg1 = _make_jpeg_with_exif(
        tmp_path / "exif_sony.jpg",
        make="Sony",
        model="A7IV",
        dt="2026:12:20 10:15:00",
        gps=(39.36512, -76.78945),
    )
    jpg2 = _make_jpeg_with_exif(
        tmp_path / "exif_apple.jpg",
        make="Apple",
        model="iPhone 17 Pro",
        dt="2026:12:26 18:00:00",
        gps=None,
        color=(210, 120, 64),
    )

    with open(jpg1, "rb") as f1:
        r1 = client.post("/api/media/upload", files={"file": ("exif_sony.jpg", f1, "image/jpeg")}, headers=h)
    assert r1.status_code == 201, r1.text
    mid1 = r1.json()["item"]["id"]

    with open(jpg2, "rb") as f2:
        r2 = client.post("/api/media/upload", files={"file": ("exif_apple.jpg", f2, "image/jpeg")}, headers=h)
    assert r2.status_code == 201, r2.text
    mid2 = r2.json()["item"]["id"]

    ri = client.get(f"/api/media/{mid1}/info", headers=h)
    assert ri.status_code == 200, ri.text
    info = ri.json()
    assert info["exif"]["camera_make"] == "Sony"
    assert info["exif"]["camera_model"] == "A7IV"
    assert info["exif"]["focal_length"] == "35mm"
    assert info["exif"]["aperture"] == "f/1.8"
    assert info["exif"]["shutter_speed"] == "1/250s"
    assert info["exif"]["iso"] == 400
    assert "39.365" in info["exif"]["gps_text"]
    assert "http" not in info["exif"]["gps_text"]
    assert info["faces"] == []
    assert isinstance(info["related"], list)

    rc = client.get("/api/media/cameras", headers=h)
    assert rc.status_code == 200
    assert any("Sony" in c for c in rc.json()["cameras"])

    # v1.6.0 F083: camera filter matches the stored camera exactly, not a substring.
    stored_cam = next(c for c in rc.json()["cameras"] if "Sony" in c)
    rf_cam = client.get("/api/media", params={"camera": stored_cam}, headers=h)
    assert rf_cam.status_code == 200
    assert [it["id"] for it in rf_cam.json()["items"]] == [mid1]

    rf_date = client.get("/api/media", params={"date_from": "2026-12-25", "date_to": "2026-12-27"}, headers=h)
    assert rf_date.status_code == 200
    assert [it["id"] for it in rf_date.json()["items"]] == [mid2]

    rf_bad = client.get("/api/media", params={"date_from": "2026-12-25; DROP TABLE users;"}, headers=h)
    assert rf_bad.status_code == 422


def test_v130_m2a_playwright_e2e_and_screenshots(tmp_path: Path):
    """End-to-end Playwright verification + capture 2A preview screenshots into KP_SCREENSHOT_DIR (default: tmp_path/screenshots)."""
    from playwright.sync_api import sync_playwright

    preview_dir = Path(os.environ["KP_SCREENSHOT_DIR"]) if os.environ.get("KP_SCREENSHOT_DIR") else (tmp_path / "screenshots")
    preview_dir.mkdir(parents=True, exist_ok=True)

    db_path = tmp_path / "m2a_e2e.db"
    vault_dir = tmp_path / "vault"
    inbox_dir = tmp_path / "inbox"
    vault_dir.mkdir()
    inbox_dir.mkdir()
    init_db(db_path)
    create_user(db_path, "admin", "AdminPass123!", is_admin=True)
    mk = generate_master_key()
    settings = Settings(
        db_path=db_path,
        inbox_dir=inbox_dir,
        vault_dir=vault_dir,
        enable_worker=False,
        cookie_secure=False,
    )
    app = create_app(settings=settings, master_key=mk)

    fake_resolver = lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", int(port or 443)))]
    app.state.download_worker.set_url_resolver(fake_resolver)

    sample_probe = json.dumps({
        "title": "KeepPlay 여행 브이로그 재생목록",
        "uploader": "Traveler",
        "playlist_count": 3,
        "entries": [
            {"id": "v1", "title": "1화: 서울 야경 타임랩스", "duration": 215, "webpage_url": "https://example.com/v/1"},
            {"id": "v2", "title": "2화: 제주 바다 드론 <img src=x onerror=alert(1)>", "duration": 342, "webpage_url": "https://example.com/v/2"},
            {"id": "v3", "title": "3화: 부산 카페 투어", "duration": 180, "webpage_url": "https://example.com/v/3"},
        ],
    })
    app.state.download_probe_cmd_builder = lambda _u, _m: [
        sys.executable, "-c", f"import sys; sys.stdout.write({sample_probe!r})"
    ]

    # Blocking runner for pause/resume UI screenshot
    release_dl = threading.Event()
    def _slow_runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        report_progress(42.0, title="제주 여행 4K 원본 영상", speed="14.2 MiB/s", eta="00:18")
        for _ in range(120):
            if is_canceled() or app.state.download_worker._is_paused(job_id) or release_dl.is_set():
                return
            time.sleep(0.05)

    app.state.download_worker.set_runner(_slow_runner)

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)

    imgs = [
        _make_jpeg_with_exif(tmp_path / "p1.jpg", make="Sony", model="ILCE-7M4", dt="2026:12:27 09:00:00", color=(52, 122, 224)),
        _make_jpeg_with_exif(tmp_path / "p2.jpg", make="Apple", model="iPhone 17 Pro", dt="2026:12:27 11:30:00", color=(234, 134, 68)),
        _make_jpeg_with_exif(tmp_path / "p3.jpg", make="Fujifilm", model="X100VI", dt="2026:12:20 15:20:00", color=(56, 178, 132)),
        _make_jpeg_with_exif(tmp_path / "p4.jpg", make="Canon", model="EOS R5", dt="2026:12:20 16:45:00", color=(148, 86, 214)),
    ]

    try:
        with sync_playwright() as pw:
            chrome = Path("/usr/bin/google-chrome")
            browser = pw.chromium.launch(headless=True, executable_path=str(chrome)) if chrome.exists() else pw.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()

            xss_triggered = []
            page.on("dialog", lambda d: (xss_triggered.append(d.message), d.dismiss()))

            page.goto(f"http://127.0.0.1:{port}", wait_until="networkidle")
            page.fill("#loginUsername", "admin")
            page.fill("#loginPassword", "AdminPass123!")
            page.click("#loginSubmit")
            page.wait_for_selector("#libraryView", state="visible", timeout=10000)

            for p in imgs:
                page.evaluate(
                    """async ([name, b64]) => {
                        const bin = atob(b64);
                        const arr = new Uint8Array(bin.length);
                        for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
                        const file = new File([arr], name, { type: 'image/jpeg' });
                        const req = window.VP_API.uploadMedia(file);
                        await (req.promise || req);
                    }""",
                    [p.name, base64.b64encode(p.read_bytes()).decode("ascii")],
                )

            page.reload(wait_until="networkidle")
            page.wait_for_selector("#mediaGrid .media-date-header", timeout=10000)

            # 1. Date-grouped grid + right timeline scrubber
            headers_count = page.locator("#mediaGrid .media-date-header").count()
            assert headers_count >= 2, f"Expected >=2 date headers, got {headers_count}"
            assert page.locator("#timelineScrubber").is_visible()
            page.locator("#timelineScrubber .timeline-scrubber-tick").first.hover()
            page.wait_for_timeout(120)
            page.screenshot(path=str(preview_dir / "40-m2a-date-grouped-grid-and-scrubber.png"))

            # 2. >= 6-column clean mode
            page.evaluate("() => window.VP_GALLERY_ZOOM.setCols(6)")
            page.wait_for_timeout(150)
            assert page.locator("#mediaGrid.compact-clean").count() == 1
            assert not page.locator("#mediaGrid .media-card .card-title").first.is_visible()
            page.screenshot(path=str(preview_dir / "41-m2a-clean-6col-mode.png"))
            page.evaluate("() => window.VP_GALLERY_ZOOM.setCols(5)")

            # 3. Advanced Search Filter Popover
            page.click("#filterDropdownBtn")
            page.wait_for_selector("#fltDateFrom", state="visible", timeout=5000)
            page.screenshot(path=str(preview_dir / "42-m2a-advanced-filter-popover.png"))
            page.keyboard.press("Escape")

            # 4. QuickLook Right Info Drawer (EXIF + plain GPS + Faces slot + Related)
            page.locator("#mediaGrid .media-card .media-thumb-wrap").first.click()
            page.wait_for_selector("#qlPhotoStage", state="visible", timeout=8000)
            page.click("#qlPhotoInfoBtn")
            page.wait_for_selector("#qlInfoDrawer", state="visible", timeout=5000)
            page.wait_for_selector("#qlInfoBody .ql-info-row", timeout=5000)
            drawer_txt = page.locator("#qlInfoBody").inner_text()
            assert "기본 정보" in drawer_txt
            assert "인물" in drawer_txt
            page.screenshot(path=str(preview_dir / "43-m2a-quicklook-info-drawer.png"))
            page.keyboard.press("Escape")
            assert not page.locator("#qlInfoDrawer").is_visible()
            page.keyboard.press("Escape")

            # 5. Quick Download Popover: Playlist Pre-Probe Picker + Saved Presets
            page.click("#quickDownloadBtn")
            page.wait_for_selector("#quickDownloadPopover", state="visible", timeout=5000)
            page.click("#quickDlSavePresetToggle")
            page.fill("#quickDlPresetNameInput", "여행 1080p")
            page.click("#quickDlPresetSaveBtn")
            page.wait_for_selector(".quick-dl-saved-chip", timeout=5000)
            page.fill("#quickDlUrl", "https://example.com/playlist?list=travel")
            page.click("#quickDlProbeBtn")
            page.wait_for_selector("#quickDlProbePanel", state="visible", timeout=8000)
            assert page.locator("#quickDlProbeList .quick-dl-probe-item").count() == 3
            page.screenshot(path=str(preview_dir / "44-m2a-playlist-probe-and-presets-popover.png"))

            # Queue 1 selected item and verify per-job pause/resume in Downloads tab
            page.click("#quickDlProbeSelectNone")
            page.locator("#quickDlProbeList input[type='checkbox']").first.check()
            page.click("#quickDlStartBtn")
            page.wait_for_timeout(400)
            page.click('.sidebar .nav-item[data-view="downloads"]')
            page.wait_for_selector("#downloadsView", state="visible", timeout=5000)
            page.wait_for_selector(".dl-pause-btn", timeout=6000)
            page.click(".dl-pause-btn")
            page.wait_for_selector(".dl-resume-btn", timeout=6000)
            page.screenshot(path=str(preview_dir / "46-m2a-downloads-pause-resume-row.png"))

            # 6. Studio dark add-clip popover polish check (in light-mode host!)
            page.click('.sidebar .nav-item[data-view="studio"]')
            page.wait_for_selector("#studioView", state="visible", timeout=8000)
            page.wait_for_timeout(500)
            new_proj = page.locator("button:has-text('새 프로젝트'), button:has-text('프로젝트 만들기')").first
            if new_proj.is_visible():
                new_proj.click()
                page.wait_for_selector(".stp-window", state="visible", timeout=8000)
                page.locator('[data-testid="studio-picker-cancel"]').click()
                page.wait_for_selector(".stp-window", state="detached", timeout=8000)
            add_clip_btn = page.locator("button:has-text('+ 미디어 추가')").first
            if add_clip_btn.is_visible():
                add_clip_btn.click()
                # v1.3.1: "+ 미디어 추가" opens the Library in picker mode instead of a popup.
                page.wait_for_selector(".stp-window", state="visible", timeout=5000)
                page.wait_for_timeout(300)
                page.screenshot(path=str(preview_dir / "45-m2a-studio-add-clip-dark-popover.png"))
                page.click(".stp-cancel")
                page.wait_for_selector("#studioView", state="visible", timeout=8000)

            assert not xss_triggered, f"XSS dialog triggered: {xss_triggered}"
            browser.close()
    finally:
        release_dl.set()
        server.should_exit = True
        th.join(timeout=5)
