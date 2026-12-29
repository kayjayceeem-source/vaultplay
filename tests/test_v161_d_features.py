"""v1.6.1 D1, D2, D3, D4 behavior tests & mock benchmarks:
- D1: Same-resolution compression (single & batch, estimate, <15% skip '이미 충분히 압축됨', SSIM >= 0.85)
- D2: Bloated edit copy auto-detection ('편집본 N개, 약 ... 절약') & parity-verified batch replacement preserving title/favorite/collections and never touching original
- D3 & D4: Quick Edit timeline zoom/pan (wheel cursor-centered, Shift+wheel pan, +/-/Fit, scrollbar, zoomed thumbnail resampling) + shared timeline ruler (single coordinate function, adaptive ticks 10s/5s/1s/0.5s/frame)
"""
from __future__ import annotations

import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth import create_user
from app.config import Settings
from app.crypto import decrypt_all, generate_master_key
from app.ingest import asset_path
from app.db import db_conn, db_write_conn, init_db
from app.main import create_app


def _make_high_bitrate_video(path: Path, *, dur: float = 3.0) -> None:
    """Create a bloated high-bitrate 640x360 video (CRF 4, ultrafast) so compression saves >50%."""
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=24:duration={dur}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "4", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "256k", "-shortest", str(path),
        ],
        check=True,
    )


def _make_tiny_compressed_video(path: Path, *, dur: float = 3.0) -> None:
    """Create an already-tightly-compressed 640x360 video so estimate/run skips (<15% savings)."""
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=navy:size=640x360:rate=15:duration={dur}",
            "-c:v", "libx264", "-preset", "medium", "-crf", "36", "-pix_fmt", "yuv420p",
            str(path),
        ],
        check=True,
    )


def _compute_ssim(a: Path, b: Path) -> float:
    res = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-i", str(a), "-i", str(b),
            "-lavfi", "ssim", "-f", "null", "-",
        ],
        capture_output=True, text=True, timeout=30, check=False,
    )
    import re
    m = re.search(r"All:([0-9.]+)", res.stderr or "")
    return float(m.group(1)) if m else 0.0


def _make_app(tmp_path: Path):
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


def _upload(client: TestClient, path: Path) -> dict:
    with path.open("rb") as f:
        r = client.post("/api/media/upload", files={"file": (path.name, f, "video/mp4")})
    assert r.status_code in (200, 201), r.text
    return r.json()["item"]


def test_d1_compress_single_batch_skip_and_ssim(tmp_path: Path):
    app = _make_app(tmp_path)
    bloated = tmp_path / "bloated.mp4"
    tiny = tmp_path / "tiny.mp4"
    _make_high_bitrate_video(bloated, dur=3.0)
    _make_tiny_compressed_video(tiny, dur=3.0)

    with TestClient(app) as client:
        lr = client.post("/api/auth/login", json={"username": "tester", "password": "Password123!"})
        assert lr.status_code == 200
        client.headers["X-CSRF-Token"] = lr.json()["csrf_token"]

        item_big = _upload(client, bloated)
        item_tiny = _upload(client, tiny)

        # Estimate both
        est = client.post(
            "/api/media/compress/estimate",
            json={"media_ids": [item_big["id"], item_tiny["id"]], "codec": "h264"},
        )
        assert est.status_code == 200, est.text
        est_map = {x["media_id"]: x for x in est.json()["items"]}
        assert est_map[item_big["id"]]["skip"] is False
        assert est_map[item_big["id"]]["savings_pct"] >= 15.0
        assert est_map[item_tiny["id"]]["skip"] is True
        assert est_map[item_tiny["id"]]["reason"] == "이미 충분히 압축됨"

        # Single compress (default copy) on bloated video
        r_comp = client.post(
            f"/api/media/{item_big['id']}/compress",
            json={"codec": "h264", "save_mode": "copy"},
        )
        assert r_comp.status_code == 200, r_comp.text
        body = r_comp.json()
        assert body["ok"] is True and body["skipped"] is False
        assert body["width"] == item_big["width"] and body["height"] == item_big["height"]
        assert body["savings_pct"] >= 15.0
        assert body["result_media_id"] != item_big["id"]

        # Verify SSIM >= 0.85 against original
        with db_conn(app.state.settings.db_path) as conn:
            res_row = conn.execute("SELECT video_asset_id, owner_id FROM media_items WHERE id = ?", (body["result_media_id"],)).fetchone()
        out_dec = tmp_path / "compressed_out.mp4"
        out_dec.write_bytes(
            decrypt_all(
                asset_path(app.state.settings.vault_dir, res_row["video_asset_id"]),
                app.state.master_key,
                res_row["owner_id"],
                res_row["video_asset_id"],
            )
        )
        ssim = _compute_ssim(bloated, out_dec)
        assert ssim >= 0.85, f"SSIM too low: {ssim}"
        print(f"BENCH_D1 savings_pct={body['savings_pct']}% before={body['before_bytes']} after={body['after_bytes']} ssim={ssim:.4f}")

        # Batch compress with tiny -> tiny skipped with '이미 충분히 압축됨'
        r_batch = client.post(
            "/api/media/compress/batch",
            json={"media_ids": [item_tiny["id"]], "codec": "h264", "save_mode": "copy"},
        )
        assert r_batch.status_code == 200
        assert r_batch.json()["skipped"] == 1
        assert r_batch.json()["results"][0]["reason"] == "이미 충분히 압축됨"


def test_d2_bloated_edits_detect_and_safe_replace(tmp_path: Path):
    app = _make_app(tmp_path)
    orig_vid = tmp_path / "orig.mp4"
    bloated_copy = tmp_path / "bloated_edit.mp4"
    _make_tiny_compressed_video(orig_vid, dur=3.0)
    _make_high_bitrate_video(bloated_copy, dur=3.0)

    with TestClient(app) as client:
        lr = client.post("/api/auth/login", json={"username": "tester", "password": "Password123!"})
        client.headers["X-CSRF-Token"] = lr.json()["csrf_token"]

        parent = _upload(client, orig_vid)
        with db_conn(app.state.settings.db_path) as conn:
            p_before_aid = conn.execute("SELECT video_asset_id FROM media_items WHERE id = ?", (parent["id"],)).fetchone()["video_asset_id"]
        edit_copy = _upload(client, bloated_copy)

        # Link edit_copy as a quick-edit child of parent, mark favorite, add to a collection
        col = client.post("/api/collections", json={"name": "KeepFavs"}).json()
        col_id = col.get("id") or col.get("collection", {}).get("id")
        with db_write_conn(app.state.settings.db_path) as conn:
            conn.execute(
                "UPDATE media_items SET parent_media_id = ?, title = '소중한 편집본', favorite = 1 WHERE id = ?",
                (parent["id"], edit_copy["id"]),
            )
            if col_id:
                conn.execute(
                    "INSERT OR IGNORE INTO collection_items (collection_id, media_id, added_at) VALUES (?, ?, '2026-12-29T00:00:00+00:00')",
                    (col_id, edit_copy["id"]),
                )

        # Detect bloated edits
        scan = client.get("/api/media/bloated-edits")
        assert scan.status_code == 200, scan.text
        sdata = scan.json()
        assert sdata["count"] == 1
        assert "편집본 1개" in sdata["summary"] and "절약" in sdata["summary"]

        # Batch compress bloated edits
        run = client.post("/api/media/bloated-edits/compress", headers={"X-Confirm-Destructive": "1"})
        assert run.status_code == 200, run.text
        rdata = run.json()
        assert rdata["replaced"] == 1
        assert rdata["total_savings_bytes"] > 0

        # Verify edit copy preserved title, favorite, collection, resolution, and parent original untouched
        with db_conn(app.state.settings.db_path) as conn:
            c_after = conn.execute("SELECT * FROM media_items WHERE id = ?", (edit_copy["id"],)).fetchone()
            p_after = conn.execute("SELECT * FROM media_items WHERE id = ?", (parent["id"],)).fetchone()
            assert c_after["title"] == "소중한 편집본"
            assert c_after["favorite"] == 1
            assert c_after["width"] == edit_copy["width"] and c_after["height"] == edit_copy["height"]
            assert c_after["plain_size"] < edit_copy["plain_size"]
            assert p_after["video_asset_id"] == p_before_aid
            assert p_after["plain_size"] == parent["plain_size"]
            if col_id:
                ci = conn.execute(
                    "SELECT 1 FROM collection_items WHERE collection_id = ? AND media_id = ?",
                    (col_id, edit_copy["id"]),
                ).fetchone()
                assert ci is not None


def test_d3_d4_timeline_zoom_pan_and_shared_ruler_playwright(tmp_path: Path):
    from playwright.sync_api import sync_playwright
    import urllib.request
    import uvicorn

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    app = _make_app(tmp_path)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{port}"
    for _ in range(80):
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=0.5) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.1)

    vid = tmp_path / "tl_clip.mp4"
    _make_high_bitrate_video(vid, dur=6.0)

    try:
        with sync_playwright() as p:
            exe = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
            browser = p.chromium.launch(headless=True, executable_path=exe)
            ctx = browser.new_context(viewport={"width": 1280, "height": 820})
            page = ctx.new_page()
            page.on("pageerror", lambda e: print("PAGEERROR:", e))

            lr = page.request.post(f"{base_url}/api/auth/login", data={"username": "tester", "password": "Password123!"})
            csrf = lr.json()["csrf_token"]
            ur = page.request.post(
                f"{base_url}/api/media/upload",
                headers={"X-CSRF-Token": csrf},
                multipart={"file": {"name": vid.name, "mimeType": "video/mp4", "buffer": vid.read_bytes()}},
            )
            assert ur.status in (200, 201)

            page.goto(base_url, wait_until="networkidle")
            page.wait_for_selector(".media-card", state="visible", timeout=15000)
            page.locator(".media-card").first.click()
            page.wait_for_selector("#quickLookOverlay:not([hidden])", timeout=5000)

            # Enter Quick Edit mode
            page.locator('[data-testid="ql-video-edit"]').first.click()
            page.wait_for_selector('[data-testid="ed-timeline-ruler"]', state="visible", timeout=5000)

            # D4: Single coordinate function round-trip + adaptive tick steps
            coord_ok = page.evaluate("""() => {
                const R = window.VaultPlayTimelineRuler;
                if (!R) return false;
                const x = R.timeToX(2.5, 1.0, 4.0, 400);
                const t = R.xToTime(x, 1.0, 4.0, 400);
                const s1 = R.pickTickStep(10, 30);   // 10s
                const s2 = R.pickTickStep(25, 30);   // 5s
                const s3 = R.pickTickStep(70, 30);   // 1s
                const s4 = R.pickTickStep(150, 30);  // 0.5s
                const s5 = R.pickTickStep(360, 30);  // frame
                return Math.abs(t - 2.5) < 1e-6 &&
                       s1.majorSec === 10 && s2.majorSec === 5 && s3.majorSec === 1 &&
                       s4.majorSec === 0.5 && s5.isFrame === true;
            }""")
            assert coord_ok is True

            # Verify ruler has major ticks rendered
            ticks_1x = page.locator("#edTimelineRuler .st-ruler-tick.major").count()
            assert ticks_1x >= 2

            # D3: Zoom in via '+' button and benchmark zoom frame time
            t0 = time.perf_counter()
            for _ in range(5):
                page.locator('[data-testid="ed-zoom-in"]').click()
            zoom_ms = ((time.perf_counter() - t0) / 5.0) * 1000.0
            print(f"BENCH_D3 zoom_step_ms={zoom_ms:.2f}")

            zoom_lbl = page.locator("#edZoomLabel").inner_text()
            assert zoom_lbl != "1.0×"
            # Scrollbar should now be visible
            assert page.locator('[data-testid="ed-timeline-scroll"]').is_visible()

            # Pan with Shift+wheel on viewport
            vp = page.locator('[data-testid="ed-timeline-viewport"]').bounding_box()
            page.mouse.move(vp["x"] + vp["width"] / 2, vp["y"] + vp["height"] / 2)
            scroll_before = float(page.locator('[data-testid="ed-timeline-scroll"]').input_value())
            page.keyboard.down("Shift")
            page.mouse.wheel(0, 120)
            page.keyboard.up("Shift")
            page.wait_for_timeout(100)
            scroll_after = float(page.locator('[data-testid="ed-timeline-scroll"]').input_value())
            assert scroll_after != scroll_before

            # Fit-all resets zoom back to 1.0x and hides scrollbar
            page.locator('[data-testid="ed-zoom-fit"]').click()
            assert page.locator("#edZoomLabel").inner_text() == "1.0×"
            assert not page.locator('[data-testid="ed-timeline-scroll"]').is_visible()

            browser.close()
    finally:
        server.should_exit = True
        th.join(timeout=5)
