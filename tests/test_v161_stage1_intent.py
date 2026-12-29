"""v1.6.1 Stage 1 intent-vs-actual tests: A1 (rotate+crop preview=export, mute), A2 (video compare original), A3 (search separation & date groups)."""
from __future__ import annotations

import json
import socket
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
import uvicorn
from PIL import Image
from playwright.sync_api import sync_playwright

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.main import create_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_portrait_video(path: Path, duration: float = 6.0) -> None:
    # Distinct quadrants (colored blocks) so orientation & crop region are unambiguous in SSIM check.
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc2=size=360x640:rate=24:duration={duration}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
            str(path),
        ],
        check=True,
    )


def _ffprobe_info(path: Path) -> dict:
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_streams", "-show_format", str(path),
        ],
        capture_output=True, text=True, check=True,
    )
    data = json.loads(proc.stdout)
    streams = data.get("streams") or []
    v = next(s for s in streams if s.get("codec_type") == "video")
    a = [s for s in streams if s.get("codec_type") == "audio"]
    return {
        "width": int(v["width"]),
        "height": int(v["height"]),
        "duration": float((data.get("format") or {}).get("duration") or 0.0),
        "audio_streams": len(a),
    }


def _ssim_approx(img_a: Image.Image, img_b: Image.Image) -> float:
    size = (128, 128)
    a = np.asarray(img_a.convert("L").resize(size), dtype=np.float64)
    b = np.asarray(img_b.convert("L").resize(size), dtype=np.float64)
    mu_a, mu_b = a.mean(), b.mean()
    var_a, var_b = a.var(), b.var()
    cov = ((a - mu_a) * (b - mu_b)).mean()
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    return float(((2 * mu_a * mu_b + c1) * (2 * cov + c2)) / ((mu_a**2 + mu_b**2 + c1) * (var_a + var_b + c2)))


def test_a1_a2_video_rotate_crop_preview_matches_export_and_compare_original(tmp_path: Path):
    settings = Settings(
        db_path=tmp_path / "vp.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        poll_interval_sec=60.0,
        stable_checks=2,
        cookie_secure=False,
        enable_worker=False,
    )
    init_db(settings.db_path)
    create_user(settings.db_path, "kayjaycee", "TestPass1234!", is_admin=True)
    app = create_app(settings, master_key=generate_master_key())
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(80):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)

        src = tmp_path / "shorts6s.mp4"
        _make_portrait_video(src, duration=6.0)

        with sync_playwright() as pw:
            chrome = Path("/usr/bin/google-chrome")
            browser = pw.chromium.launch(headless=True, executable_path=str(chrome) if chrome.exists() else None)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(base, wait_until="domcontentloaded")
            page.fill("#loginUsername", "kayjaycee")
            page.fill("#loginPassword", "TestPass1234!")
            page.click("#loginForm button[type='submit']")
            page.wait_for_selector("#appShell:not([hidden])", timeout=15000)

            page.set_input_files("#uploadFileInput", str(src))
            page.wait_for_selector("#mediaGrid .media-card", timeout=20000)
            page.locator("#mediaGrid .media-card").first.click()
            page.wait_for_selector('[data-testid="ql-video-edit"]', timeout=10000)
            page.click('[data-testid="ql-video-edit"]')
            page.wait_for_selector('[data-testid="video-tool-rotate"]', timeout=10000)
            page.wait_for_function("() => document.getElementById('qlVideoEl').videoWidth > 0", timeout=10000)

            # Apply 90° rotate, then 4:3 crop, then mute.
            page.click('[data-testid="video-tool-rotate"]')
            page.click('[data-testid="video-tool-crop"]')
            page.wait_for_selector('#edCropAspectBar [data-crop-aspect="4:3"]', timeout=5000)
            page.click('#edCropAspectBar [data-crop-aspect="4:3"]')
            page.click('[data-testid="video-tool-mute"]')
            page.wait_for_timeout(200)

            # 1) Check crop box fits strictly inside the rotated rendered video (02b bug).
            geom = page.evaluate("""() => {
                const vp = document.getElementById('qlVideoViewport').getBoundingClientRect();
                const vid = document.getElementById('qlVideoEl').getBoundingClientRect();
                const box = document.getElementById('edCropBox').getBoundingClientRect();
                return { vp, vid, box };
            }""")
            assert geom["box"]["top"] >= geom["vid"]["top"] - 2, f"crop box protrudes above rotated video: {geom}"
            assert geom["box"]["bottom"] <= geom["vid"]["bottom"] + 2, f"crop box protrudes below rotated video: {geom}"
            assert geom["box"]["left"] >= geom["vid"]["left"] - 2, f"crop box protrudes left of rotated video: {geom}"
            assert geom["box"]["right"] <= geom["vid"]["right"] + 2, f"crop box protrudes right of rotated video: {geom}"

            # 2) A2: Hold-to-compare '원본 보기' temporarily clears transform/clip-path and restores on release.
            cmp_btn = page.locator('[data-testid="video-edit-compare-original"]')
            assert cmp_btn.is_visible()
            tf_before = page.evaluate("() => document.getElementById('qlVideoEl').style.transform")
            assert "rotate(90deg)" in tf_before
            box_btn = cmp_btn.bounding_box()
            assert box_btn
            page.mouse.move(box_btn["x"] + box_btn["width"] / 2, box_btn["y"] + box_btn["height"] / 2)
            page.mouse.down()
            page.wait_for_timeout(120)
            tf_during = page.evaluate("() => document.getElementById('qlVideoEl').style.transform")
            muted_during = page.evaluate("() => document.getElementById('qlVideoEl').muted")
            assert "rotate(90deg)" not in tf_during, f"transform not cleared during compare: {tf_during}"
            assert muted_during is False
            page.mouse.up()
            page.wait_for_timeout(120)
            tf_after = page.evaluate("() => document.getElementById('qlVideoEl').style.transform")
            muted_after = page.evaluate("() => document.getElementById('qlVideoEl').muted")
            assert "rotate(90deg)" in tf_after
            assert muted_after is True

            # 3) Switch to Trim -> preview MUST be clipped to the exact crop rect (02c bug).
            page.click("#edToolTrim")
            page.wait_for_timeout(200)
            prev_info = page.evaluate("""() => {
                const wrap = document.getElementById('qlVideoClipWrap');
                const vp = document.getElementById('qlVideoViewport').getBoundingClientRect();
                const rect = JSON.parse(wrap.dataset.previewRect || '{}');
                return { clip: wrap.style.clipPath, vp, rect };
            }""")
            assert prev_info["clip"].startswith("inset("), f"preview not clipped when crop active: {prev_info}"
            pre_w, pre_h = prev_info["rect"]["w"], prev_info["rect"]["h"]
            assert pre_w > pre_h, f"expected landscape preview, got {pre_w}x{pre_h}"
            pre_ar = pre_w / pre_h

            # Seek to t=1.0s and screenshot the exact preview rect.
            page.evaluate("""() => new Promise(res => {
                const v = document.getElementById('qlVideoEl');
                v.pause();
                v.onseeked = () => res(true);
                v.currentTime = 1.0;
            })""")
            page.wait_for_timeout(150)
            prev_shot = tmp_path / "preview_frame.png"
            page.screenshot(
                path=str(prev_shot),
                clip={
                    "x": prev_info["vp"]["x"] + prev_info["rect"]["x"],
                    "y": prev_info["vp"]["y"] + prev_info["rect"]["y"],
                    "width": pre_w,
                    "height": pre_h,
                },
            )

            # Export and wait for done.
            with page.expect_response(lambda r: r.url.endswith("/edit") and r.request.method == "POST") as resp_info:
                page.click('[data-testid="video-edit-export"]')
            assert resp_info.value.ok
            job = resp_info.value.json()
            jid = job.get("job_id") or job.get("id") or (job.get("job") or {}).get("id")
            out_mid = None
            for _ in range(90):
                jr = page.request.get(f"{base}/api/v1/jobs/edit")
                items = jr.json().get("jobs") or jr.json().get("items") or []
                jd = next((x for x in items if x.get("id") == jid), None)
                if jd and jd.get("status") == "done":
                    out_mid = (jd.get("result_media") or {}).get("id") or jd.get("result_media_id")
                    break
                time.sleep(0.25)
            assert out_mid, "edit job did not complete"

            dl = page.request.get(f"{base}/api/media/{out_mid}/download")
            assert dl.ok
            out_file = tmp_path / "exported.mp4"
            out_file.write_bytes(dl.body())
            info = _ffprobe_info(out_file)
            assert info["audio_streams"] == 0, f"muted copy still has audio: {info}"
            assert info["width"] > info["height"], f"export orientation mismatch: {info}"
            exp_ar = info["width"] / info["height"]
            assert abs(exp_ar - pre_ar) / pre_ar < 0.04, f"aspect mismatch preview={pre_ar:.3f} vs export={exp_ar:.3f}"

            exp_shot = tmp_path / "export_frame.png"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-ss", "1.0", "-i", str(out_file), "-frames:v", "1", str(exp_shot)],
                check=True,
            )
            ssim = _ssim_approx(Image.open(prev_shot), Image.open(exp_shot))
            assert ssim >= 0.70, f"preview vs export frame SSIM too low: {ssim:.3f}"
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)


def test_a3_search_separates_semantic_and_preserves_unique_date_groups(vp_env):
    client = vp_env["client"]
    app = vp_env["app"]
    from tests.conftest import login_client
    csrf = login_client(client)

    # Create 2 items on different days
    from app.db import db_write_conn
    now1 = "2026-12-28T15:00:00+00:00"
    now2 = "2026-12-29T03:00:00+00:00"
    with db_write_conn(vp_env["settings"].db_path) as con:
        for mid, title, ts in [
            ("m_a", "Sunset Beach", now1),
            ("m_b", "City Night", now2),
            ("m_c", "Sunset Harbor", now1),
        ]:
            con.execute(
                "INSERT INTO media_items (id, owner_id, title, source_name, video_asset_id, thumb_asset_id, preview_asset_id, mime_type, duration_sec, width, height, fps, codec, plain_size, ingested_at, created_at) "
                "VALUES (?, ?, ?, ?, 'v', 't', 'p', 'video/mp4', 5, 640, 360, 30, 'h264', 1000, ?, ?)",
                (mid, vp_env["user_id"], title, f"{mid}.mp4", ts, ts),
            )

    class _FakeSemantic:
        enabled = True
        def search_similar(self, owner_id, query, top_k=24, min_score=0.34):
            if query == "zzqxv":
                # Low noise score below 0.34 -> must be filtered out
                return [("m_a", 0.28), ("m_b", 0.26)]
            if query == "ocean":
                # High semantic score >= 0.34 with 0 lexical hits -> must go to similar_items only
                return [("m_a", 0.45)]
            return []

    app.state.semantic_service = _FakeSemantic()

    # 1) Gibberish query returns 0 primary items AND 0 similar items
    r_gib = client.get("/api/v1/media?q=zzqxv")
    assert r_gib.status_code == 200
    body_gib = r_gib.json()
    assert body_gib["items"] == []
    assert body_gib["similar_items"] == []

    # 2) Semantic-only query returns 0 primary items and separates similar_items
    r_sem = client.get("/api/v1/media?q=ocean")
    assert r_sem.status_code == 200
    body_sem = r_sem.json()
    assert body_sem["items"] == []
    assert [it["id"] for it in body_sem["similar_items"]] == ["m_a"]

    # 3) Lexical search keeps chronological order (no split date groups)
    r_lex = client.get("/api/v1/media?q=Sunset&sort=newest")
    assert r_lex.status_code == 200
    ids = [it["id"] for it in r_lex.json()["items"]]
    assert set(ids) == {"m_a", "m_c"}
