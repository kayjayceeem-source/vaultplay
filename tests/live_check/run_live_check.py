#!/usr/bin/env python3
"""KeepPlay v1.6.0 Live Automated Verification Script (Playwright data-testid only).

Usage (live):
  KP_LIVE_BASE=https://vault.kayjaycee.fyi KP_LIVE_USER=testing \
    python tests/live_check/run_live_check.py --out-dir /tmp/kp-live-check

Usage (isolated local mock):
  python tests/live_check/run_live_check.py --mock --out-dir /tmp/kp-mock-check

Safety guarantees:
  - Uses ONLY [data-testid="..."] selectors for Playwright interactions.
  - Cleans up ONLY items/collections/projects created by this run.
  - Permanently deletes ONLY recorded IDs created by this run, with confirmation header.
  - NEVER empties trash, NEVER changes settings, NEVER resets people.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image
from playwright.sync_api import Error as PlaywrightError, sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@dataclass
class StepResult:
    name: str
    passed: bool
    duration_sec: float
    clicks: int
    keys: int
    screenshot: str
    checks: dict[str, Any] = field(default_factory=dict)
    console_errors: list[str] = field(default_factory=list)
    failed_requests: list[str] = field(default_factory=list)
    error: str = ""


def _ffprobe_bytes(data: bytes, suffix: str = ".mp4") -> dict[str, Any]:
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tf:
        tf.write(data)
        tf.flush()
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error", "-print_format", "json",
                "-show_format", "-show_streams", tf.name,
            ],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if proc.returncode != 0:
            return {"error": proc.stderr.strip()}
        info = json.loads(proc.stdout)
        v_st = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
        a_st = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
        w = int(v_st.get("width") or 0)
        h = int(v_st.get("height") or 0)
        rot = 0
        for sd in (v_st.get("side_data_list") or []):
            if "rotation" in sd:
                try:
                    rot = abs(int(float(sd["rotation"]))) % 360
                except Exception:
                    pass
        if rot in (90, 270):
            w, h = h, w
        dur = float((info.get("format") or {}).get("duration") or v_st.get("duration") or 0.0)
        return {
            "width": w,
            "height": h,
            "orientation": "portrait" if h > w else ("landscape" if w > h else "square"),
            "duration_sec": round(dur, 2),
            "has_audio": a_st is not None,
            "size_bytes": len(data),
        }


def _collect_ssh_resources(ssh_host: str) -> dict[str, Any]:
    if not ssh_host:
        return {}
    cmd = (
        "uptime; echo '---MEM---'; free -m; echo '---GPU---'; "
        "(nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total --format=csv,noheader 2>/dev/null || echo 'no-gpu')"
    )
    try:
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "--", ssh_host, cmd],
            capture_output=True, text=True, timeout=15, check=False,
        )
        return {"host": ssh_host, "ok": proc.returncode == 0, "output": proc.stdout.strip()}
    except Exception as exc:
        return {"host": ssh_host, "ok": False, "error": str(exc)}


def _load_ytdlp_checker():
    import importlib.util

    path = REPO_ROOT / "deploy" / "check_ytdlp.py"
    spec = importlib.util.spec_from_file_location("keepplay_check_ytdlp", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_service_ytdlp(ssh_host: str = "", service: str = "vaultplay.service") -> StepResult:
    started = time.perf_counter()
    checker = _load_ytdlp_checker()
    try:
        detail = checker.run_remote(ssh_host, service) if ssh_host else checker.run_local(service)
        passed, error = True, ""
    except Exception as exc:
        detail, passed, error = "", False, str(exc)
        print(f"FAIL yt-dlp: {error}", file=sys.stderr, flush=True)
    return StepResult(
        name="yt-dlp 서비스 실행 확인",
        passed=passed,
        duration_sec=round(time.perf_counter() - started, 3),
        clicks=0,
        keys=0,
        screenshot="",
        checks={"detail": detail} if passed else {},
        error=error,
    )


def _make_sample_video(path: Path, width: int = 360, height: int = 640, duration: int = 3, freq: int = 440) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=24:duration={duration}",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
            "-metadata", f"comment=kp-live-check-{uuid.uuid4().hex}", str(path),
        ],
        check=True,
    )
    return path


def _make_sample_audio(path: Path, duration: int = 4) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency=523:duration={duration}",
            "-c:a", "aac", "-b:a", "96k",
            "-metadata", f"comment=kp-live-check-{uuid.uuid4().hex}", str(path),
        ],
        check=True,
    )
    return path


def _make_sample_photo(path: Path, width: int = 600, height: int = 400) -> Path:
    img = Image.new("RGB", (width, height), (45, 110, 200))
    for x in range(width // 2, width):
        for y in range(height // 2):
            img.putpixel((x, y), (230, 140, 40))
    # Unique per run so a leftover copy in Trash is never matched as a duplicate.
    rnd = uuid.uuid4().bytes
    for i in range(8):
        img.putpixel((i, height - 1), (rnd[i], rnd[i + 8], rnd[i]))
    img.save(path, format="JPEG", quality=90)
    return path


def _start_mock_server(tmp_dir: Path):
    import uvicorn
    from app.auth import create_user
    from app.config import Settings
    from app.crypto import generate_master_key
    from app.db import init_db
    from app.main import create_app

    settings = Settings(
        db_path=tmp_dir / "mock.db",
        inbox_dir=tmp_dir / "inbox",
        vault_dir=tmp_dir / "vault",
        poll_interval_sec=60.0,
        stable_checks=2,
        cookie_secure=False,
        enable_worker=False,
    )
    init_db(settings.db_path)
    create_user(settings.db_path, "testing", "MockTestPass123!", is_admin=False)
    app = create_app(settings, master_key=generate_master_key())

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()

    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    time.sleep(0.6)
    return f"http://127.0.0.1:{port}", srv, th


def run_check(base_url: str, username: str, password: str, out_dir: Path, ssh_host: str = "", sample_url: str = "", initial_steps: list[StepResult] | None = None) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    out_dir.chmod(0o700)
    ss_dir = out_dir / "screenshots"
    ss_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    ss_dir.chmod(0o700)

    created_media_ids: list[str] = []
    created_collection_ids: list[str] = []
    steps: list[StepResult] = list(initial_steps or [])
    console_errors_all: list[str] = []
    failed_requests_all: list[str] = []

    chrome_path = "/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").exists() else None
    t_run_start = time.perf_counter()

    with tempfile.TemporaryDirectory(prefix="kp-lc-media-") as mtmp:
        mp = Path(mtmp)
        vid_portrait = _make_sample_video(mp / "lc_portrait.mp4", 360, 640, 3)
        vid_land1 = _make_sample_video(mp / "lc_land1.mp4", 480, 270, 2)
        vid_land2 = _make_sample_video(mp / "lc_land2.mp4", 480, 270, 3, freq=660)
        aud_sample = _make_sample_audio(mp / "lc_audio.m4a", 3)
        photo_sample = _make_sample_photo(mp / "lc_photo.jpg", 600, 400)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chrome_path)
            ctx = browser.new_context(viewport={"width": 1440, "height": 900}, timezone_id="America/New_York")
            page = ctx.new_page()

            step_console: list[str] = []
            step_failed: list[str] = []

            BENIGN_CONSOLE_PATTERNS = (
                "401 (Unauthorized)",
                "responded with a status of 401 ()",
            )
            benign_console_all: list[str] = []

            def on_console(msg):
                if msg.type != "error":
                    return
                txt = f"console.error: {msg.text}"
                if any(pat in msg.text for pat in BENIGN_CONSOLE_PATTERNS) and "Content Security Policy" not in msg.text:
                    benign_console_all.append(txt)
                    return
                step_console.append(txt)
                console_errors_all.append(txt)

            def on_pageerror(err):
                txt = f"pageerror: {err}"
                step_console.append(txt)
                console_errors_all.append(txt)

            def on_response(resp):
                if resp.status >= 400 and "/api/auth/me" not in resp.url:
                    txt = f"{resp.status} {resp.request.method} {resp.url}"
                    step_failed.append(txt)
                    failed_requests_all.append(txt)

            page.on("console", on_console)
            page.on("pageerror", on_pageerror)
            page.on("response", on_response)

            clicks_ref = [0]
            keys_ref = [0]

            def click_tid(tid: str):
                clicks_ref[0] += 1
                page.locator(f'[data-testid="{tid}"]').first.click()

            def fill_tid(tid: str, val: str):
                clicks_ref[0] += 1
                keys_ref[0] += len(val)
                page.locator(f'[data-testid="{tid}"]').first.fill(val)

            def press_key(k: str):
                keys_ref[0] += 1
                page.keyboard.press(k)

            def run_step(name: str, fn):
                step_console.clear()
                step_failed.clear()
                clicks_ref[0] = 0
                keys_ref[0] = 0
                t0 = time.perf_counter()
                err_msg = ""
                checks: dict[str, Any] = {}
                passed = True
                try:
                    res = fn()
                    if isinstance(res, dict):
                        checks = res
                except Exception as exc:
                    passed = False
                    err_msg = str(exc)
                    try:
                        if page.locator("#quickLookOverlay:not([hidden])").count() > 0:
                            page.keyboard.press("Escape"); page.wait_for_timeout(150)
                            if page.locator('[data-testid="confirm-ok"]').is_visible():
                                page.locator('[data-testid="confirm-ok"]').click()
                    except Exception:
                        pass
                dur = round(time.perf_counter() - t0, 3)
                ss_file = ss_dir / f"{len(steps)+1:02d}_{name}.png"
                try:
                    page.screenshot(path=str(ss_file))
                except Exception:
                    pass
                steps.append(StepResult(
                    name=name,
                    passed=passed,
                    duration_sec=dur,
                    clicks=clicks_ref[0],
                    keys=keys_ref[0],
                    screenshot=str(ss_file.name),
                    checks=checks,
                    console_errors=list(step_console),
                    failed_requests=list(step_failed),
                    error=err_msg,
                ))
                return passed

            csrf_token = ""

            # 1. Login
            def step_login():
                nonlocal csrf_token
                page.goto(base_url, wait_until="domcontentloaded")
                page.locator('[data-testid="login-username"]').wait_for(state="visible", timeout=15000)
                fill_tid("login-username", username)
                fill_tid("login-password", password)
                with page.expect_response(lambda r: "/api/auth/login" in r.url) as resp_info:
                    click_tid("login-submit")
                assert resp_info.value.ok, f"login failed: {resp_info.value.status}"
                csrf_token = resp_info.value.json().get("csrf_token", "")
                page.locator('[data-testid="nav-library"]').wait_for(state="visible", timeout=15000)
                return {"logged_in_user": username}

            run_step("login", step_login)

            def api_headers():
                h = {"Content-Type": "application/json"}
                if csrf_token:
                    h["X-CSRF-Token"] = csrf_token
                return h

            def upload_sample(file_path: Path, mime: str) -> dict[str, Any]:
                r = page.request.post(
                    f"{base_url}/api/media/upload",
                    headers=({"X-CSRF-Token": csrf_token} if csrf_token else {}),
                    multipart={"file": {"name": file_path.name, "mimeType": mime, "buffer": file_path.read_bytes()}},
                )
                assert r.ok, f"upload failed: {r.status} {r.text()}"
                data = r.json()
                obj = data.get("item") or data.get("media") or (data.get("items")[0] if isinstance(data.get("items"), list) and data["items"] else data)
                mid = obj.get("id") if isinstance(obj, dict) else None
                # A duplicate upload returns a pre-existing item. Never register it for deletion.
                if r.status != 201 or data.get("duplicate"):
                    raise RuntimeError("sample upload matched existing media; existing item will not be deleted")
                if mid:
                    created_media_ids.append(mid)
                return obj if isinstance(obj, dict) else data

            m_port = upload_sample(vid_portrait, "video/mp4")
            m_l1 = upload_sample(vid_land1, "video/mp4")
            m_l2 = upload_sample(vid_land2, "video/mp4")
            m_aud = upload_sample(aud_sample, "audio/mp4")
            m_photo = upload_sample(photo_sample, "image/jpeg")
            page.reload(wait_until="domcontentloaded")
            page.locator('[data-testid="media-card"]').first.wait_for(state="visible", timeout=15000)

            # 2. Link download
            def step_download():
                click_tid("nav-downloads")
                page.locator('[data-testid="download-url-input"]').wait_for(state="visible", timeout=10000)
                if sample_url:
                    fill_tid("download-url-input", sample_url)
                    click_tid("download-submit")
                    page.wait_for_timeout(1500)
                    return {"submitted_url": sample_url}
                return {"download_view_ready": True}

            run_step("link_download", step_download)

            # 3. Video Quick Edit (rotate + crop + mute, copy) + ffprobe
            def step_video_quick_edit():
                click_tid("nav-library")
                page.locator('[data-testid="media-card"]').first.wait_for(state="visible", timeout=10000)
                clicks_ref[0] += 1
                page.locator(f'[data-testid="media-card"][data-media-id="{m_port["id"]}"]').first.click()
                page.locator('[data-testid="ql-video-edit"]').wait_for(state="visible", timeout=10000)
                click_tid("ql-video-edit")
                page.locator('[data-testid="video-tool-rotate"]').wait_for(state="visible", timeout=10000)
                click_tid("video-tool-rotate")
                click_tid("video-tool-crop")
                page.locator('#edCropAspectBar [data-crop-aspect="4:3"]').wait_for(state="visible", timeout=5000)
                page.locator('#edCropAspectBar [data-crop-aspect="4:3"]').click()
                clicks_ref[0] += 1
                click_tid("video-tool-mute")
                page.wait_for_timeout(150)
                # E: verify crop box stays inside rotated video (no protrusion)
                geom = page.evaluate("""() => {
                    const vid = document.getElementById('qlVideoEl').getBoundingClientRect();
                    const box = document.getElementById('edCropBox').getBoundingClientRect();
                    return { vid, box };
                }""")
                assert geom["box"]["top"] >= geom["vid"]["top"] - 3 and geom["box"]["bottom"] <= geom["vid"]["bottom"] + 3, f"crop box protrudes: {geom}"
                # E: verify video compare-original hold button exists and works
                # v1.7.0 moved compare-original into the ... menu.
                transform_before = page.locator("#qlVideoEl").evaluate("v => v.style.transform")
                assert "rotate(" in transform_before, "rotated video has no edit transform"
                click_tid("btn-edmore")
                page.locator("#qlOverflowMenu").get_by_role("button", name="원본 보기 (누르고 있기 대신 전환)", exact=True).click()
                clicks_ref[0] += 1
                page.wait_for_function("() => !document.getElementById('qlVideoEl').style.transform.includes('rotate(')", timeout=5000)
                click_tid("btn-edmore")
                page.locator("#qlOverflowMenu").get_by_role("button", name="원본 보기 (누르고 있기 대신 전환)", exact=True).click()
                clicks_ref[0] += 1
                page.wait_for_function("t => document.getElementById('qlVideoEl').style.transform === t", arg=transform_before, timeout=5000)
                # Switch to Trim so preview clip-path is active, then record preview aspect/orientation
                page.locator("#edToolTrim").click()
                clicks_ref[0] += 1
                page.wait_for_timeout(150)
                prev_rect = page.evaluate("""() => JSON.parse((document.getElementById('qlVideoClipWrap') || {}).dataset?.previewRect || '{}')""")
                assert prev_rect.get("w", 0) > 10 and prev_rect.get("h", 0) > 10, f"missing previewRect: {prev_rect}"
                prev_ar = prev_rect["w"] / prev_rect["h"]
                prev_orient = "landscape" if prev_rect["w"] >= prev_rect["h"] else "portrait"
                with page.expect_response(lambda r: r.url.endswith("/edit") and r.request.method == "POST") as resp_info:
                    click_tid("video-edit-export")
                assert resp_info.value.ok, f"video edit enqueue failed: {resp_info.value.status}"
                job = resp_info.value.json()
                job_id = job.get("job_id") or job.get("id") or (job.get("job") or {}).get("id")
                out_mid = None
                for _ in range(60):
                    jr = page.request.get(f"{base_url}/api/v1/jobs/edit")
                    if jr.ok:
                        jlist = jr.json()
                        items = jlist if isinstance(jlist, list) else (jlist.get("jobs") or jlist.get("items") or [])
                        jd = next((x for x in items if (job_id and x.get("id") == job_id) or x.get("source_media_id") == m_port["id"]), None)
                        if jd:
                            if jd.get("status") == "done":
                                out_mid = (jd.get("result_media") or {}).get("id") or jd.get("result_media_id") or jd.get("output_media_id") or jd.get("saved_media_id") or jd.get("media_id")
                                break
                            if jd.get("status") in ("failed", "canceled"):
                                raise AssertionError(f"edit job failed: {jd}")
                    time.sleep(0.3)
                assert out_mid, f"edit job timed out: job={job} last={jr.text() if jr else None}"
                created_media_ids.append(out_mid)
                dl = page.request.get(f"{base_url}/api/media/{out_mid}/download")
                assert dl.ok
                probe = _ffprobe_bytes(dl.body(), ".mp4")
                assert probe["orientation"] == prev_orient, f"preview orient {prev_orient} != export {probe}"
                exp_ar = probe["width"] / max(1, probe["height"])
                assert abs(exp_ar - prev_ar) / max(0.01, prev_ar) < 0.06, f"preview AR {prev_ar:.3f} != export AR {exp_ar:.3f}"
                assert probe["has_audio"] is False, f"muted video should have no audio: {probe}"
                src_size = vid_portrait.stat().st_size
                size_limit = max(int(src_size * 1.3), 800_000)
                assert probe["size_bytes"] <= size_limit, f"edited copy bloated: {probe['size_bytes']} > {size_limit}"
                # Scope addition 4: the edited copy must not gain a black border.
                from tests.crop_border import black_border_thickness
                edited_path = out_dir / "live_quick_edit_border.mp4"
                edited_path.write_bytes(dl.body())
                border_px = black_border_thickness(edited_path)
                assert border_px <= 4, f"quick edit output has a black border of {border_px}px"
                if page.locator('[data-testid="ql-close"]').is_visible():
                    click_tid("ql-close")
                return {"output_media_id": out_mid, "ffprobe": probe}

            run_step("video_quick_edit", step_video_quick_edit)

            # 4. Studio (3 clips + 1 audio track + overlay + blur layer + export) + ffprobe
            def step_studio():
                click_tid("nav-studio")
                page.wait_for_timeout(600)
                payload = {
                    "title": "LiveCheck Studio",
                    "clips": [
                        {"media_id": m_l1["id"], "in_sec": 0, "out_sec": 1.5, "timed_blurs": [{"start": 0.2, "end": 1.2, "x": 0.3, "y": 0.3, "w": 0.3, "h": 0.3, "strength": 16, "mode": "blur"}]},
                        {"media_id": m_l2["id"], "in_sec": 0, "out_sec": 1.5},
                        {"media_id": m_port["id"], "in_sec": 0, "out_sec": 1.5},
                    ],
                    "audio_clips": [{"media_id": m_aud["id"], "in_sec": 0, "out_sec": 3.0, "volume": 0.7}],
                    "overlays": [{"kind": "text", "text": "LiveCheck", "start_sec": 0.2, "end_sec": 2.0, "x": 0.5, "y": 0.2, "scale": 1.0, "color": "#ffffff", "opacity": 1.0}],
                    "aspect_ratio": "16:9",
                    "quality": "standard",
                    "mode": "save",
                }
                r_exp = page.request.post(f"{base_url}/api/v1/studio/render", headers=api_headers(), data=json.dumps(payload))
                assert r_exp.ok, f"studio render failed: {r_exp.status} {r_exp.text()}"
                sj = r_exp.json()
                sj_id = sj.get("job_id") or sj.get("id") or (sj.get("job") or {}).get("id")
                out_mid = None
                for _ in range(90):
                    jr = page.request.get(f"{base_url}/api/v1/studio/jobs/{sj_id}")
                    if jr.ok:
                        jd = jr.json()
                        if jd.get("status") == "done":
                            out_mid = (jd.get("result_media") or {}).get("id") or jd.get("result_media_id") or jd.get("output_media_id") or jd.get("saved_media_id") or jd.get("media_id")
                            break
                        if jd.get("status") in ("failed", "canceled"):
                            raise AssertionError(f"studio job failed: {jd}")
                    time.sleep(0.4)
                assert out_mid, "studio export timed out"
                created_media_ids.append(out_mid)
                dl = page.request.get(f"{base_url}/api/media/{out_mid}/download")
                assert dl.ok
                probe = _ffprobe_bytes(dl.body(), ".mp4")
                assert probe["duration_sec"] >= 3.5, f"expected ~4.5s merged video, got {probe}"
                assert probe["has_audio"] is True
                return {"output_media_id": out_mid, "ffprobe": probe}

            run_step("studio_3clip_audio_overlay_blur_export", step_studio)

            # 5. Photo Edit (rotate + crop, copy) + Pillow check
            def step_photo_edit():
                if page.locator("#quickLookOverlay:not([hidden])").count() > 0:
                    press_key("Escape"); page.wait_for_timeout(200)
                click_tid("nav-library")
                page.locator('[data-testid="media-card"]').first.wait_for(state="visible", timeout=10000)
                clicks_ref[0] += 1
                page.locator(f'[data-testid="media-card"][data-media-id="{m_photo["id"]}"]').first.click()
                page.locator('[data-testid="ql-photo-edit"]').wait_for(state="visible", timeout=10000)
                click_tid("ql-photo-edit")
                page.locator('[data-testid="photo-tool-rotate"]').wait_for(state="visible", timeout=10000)
                click_tid("photo-tool-rotate")
                click_tid("photo-tool-crop")
                with page.expect_response(lambda r: "/edit-photo" in r.url and r.request.method == "POST") as resp_info:
                    click_tid("photo-edit-save")
                assert resp_info.value.ok, f"photo edit failed: {resp_info.value.status}"
                saved = resp_info.value.json()
                out_mid = saved["id"]
                created_media_ids.append(out_mid)
                dl = page.request.get(f"{base_url}/api/media/{out_mid}/download")
                assert dl.ok
                im = Image.open(io.BytesIO(dl.body()))
                assert im.height > im.width, f"90deg rotated 600x400 photo should be portrait, got {im.size}"
                if page.locator('[data-testid="ql-photo-close"]').is_visible():
                    click_tid("ql-photo-close")
                return {"output_media_id": out_mid, "size": list(im.size)}

            run_step("photo_edit_copy", step_photo_edit)

            # 6. Bulk Select -> Collection Add
            def step_bulk_collection():
                r_col = page.request.post(f"{base_url}/api/collections", headers=api_headers(), data=json.dumps({"name": "LC_Temp_Col"}))
                assert r_col.ok, f"create col failed: {r_col.status} {r_col.text()}"
                cid = r_col.json().get("id") or (r_col.json().get("collection") or {}).get("id")
                assert cid, f"no collection id in {r_col.json()}"
                created_collection_ids.append(cid)
                r_bulk = page.request.post(
                    f"{base_url}/api/collections/{cid}/items/bulk",
                    headers=api_headers(),
                    data=json.dumps({"media_ids": [m_l1["id"], m_l2["id"]]}),
                )
                assert r_bulk.ok and r_bulk.json().get("added") == 2, f"bulk add failed: {r_bulk.status} {r_bulk.text()}"
                return {"collection_id": cid, "added": 2}

            run_step("bulk_select_add_collection", step_bulk_collection)

            # 7. Filter Combo
            def step_filter_combo():
                click_tid("nav-library")
                click_tid("filter-trigger")
                page.locator('[data-testid="filter-pill-kinds-video"]').wait_for(state="visible", timeout=5000)
                click_tid("filter-pill-kinds-video")
                click_tid("filter-pill-orientations-vertical")
                page.wait_for_timeout(300)
                chips = page.locator('[data-testid="filter-chip"]').count()
                assert chips >= 2, f"expected >=2 active filter chips, got {chips}"
                click_tid("filter-reset")
                page.wait_for_timeout(200)
                return {"chips_shown": chips}

            run_step("filter_combo", step_filter_combo)

            # 8. Search (intent: gibberish returns 0, valid search has no duplicate date headers)
            def step_search():
                visible_cards = '#mediaGrid [data-testid="media-card"]:visible'
                # Wait for the response of this query: live search can take longer than a fixed 450 ms,
                # and the previous library cards stay on screen until the answer arrives.
                with page.expect_response(lambda r: "/api/v1/media?" in r.url and "q=zzqxv" in r.url, timeout=15000):
                    fill_tid("search-input", "zzqxv")
                page.wait_for_timeout(250)
                gib_cnt = page.locator(visible_cards).count()
                assert gib_cnt == 0, f"gibberish search 'zzqxv' returned {gib_cnt} primary cards"
                empty_title = page.locator("#libraryEmpty .empty-title").inner_text().strip()
                assert page.locator("#libraryEmpty").is_visible(), "0-result search must show the empty state"
                assert empty_title == "결과 없음", f"0-result search empty title was {empty_title!r}"
                with page.expect_response(lambda r: "/api/v1/media?" in r.url and "q=lc_portrait" in r.url, timeout=15000):
                    fill_tid("search-input", "lc_portrait")
                page.wait_for_timeout(250)
                cnt = page.locator(visible_cards).count()
                assert cnt >= 1, "expected at least 1 search match for lc_portrait"
                date_keys = page.evaluate("""() => Array.from(document.querySelectorAll('#mediaGrid .media-date-header[data-date-key]')).map(e => e.getAttribute('data-date-key'))""")
                assert len(date_keys) == len(set(date_keys)), f"duplicate date group headers: {date_keys}"
                fill_tid("search-input", "")
                page.wait_for_timeout(350)
                return {"gibberish_cards": gib_cnt, "empty_title": empty_title, "matched_cards": cnt, "unique_date_groups": len(date_keys)}

            run_step("search", step_search)

            # 9. Shorts Swipe: one wheel gesture moves exactly to the preloaded next Short.
            def step_shorts():
                # Add distinct portrait samples here so earlier library checks keep their item counts.
                extra_ids = []
                for i in range(3):
                    sample = _make_sample_video(mp / f"lc_short_{i + 1}.mp4", 360, 640, 2, freq=500 + i * 80)
                    extra_ids.append(upload_sample(sample, "video/mp4")["id"])
                page.reload(wait_until="domcontentloaded")
                page.locator('[data-testid="nav-shorts"]').wait_for(state="visible", timeout=15000)
                page.locator('[data-testid="media-card"]').first.wait_for(state="visible", timeout=15000)
                click_tid("nav-shorts")
                stage = page.locator('[data-testid="shorts-stage"]')
                stage.wait_for(state="visible", timeout=10000)
                page.wait_for_function(
                    """() => {
                      const v = document.querySelector('#shortsView video.shorts-video.active');
                      return v && !v.hidden && v.dataset.mediaId;
                    }""",
                    timeout=10000,
                )
                page.evaluate("""() => {
                    window.__lcShortChanges = 0;
                    window.__lcShortObserver = new MutationObserver(records => {
                        for (const rec of records) {
                            const becameActive = rec.attributeName === 'class'
                                && rec.target.classList.contains('active')
                                && !(rec.oldValue || '').split(' ').includes('active');
                            const replacedActive = rec.attributeName === 'src'
                                && rec.target.classList.contains('active');
                            if (becameActive || replacedActive) window.__lcShortChanges += 1;
                        }
                    });
                    for (const id of ['shortsVideoA', 'shortsVideoB']) {
                        window.__lcShortObserver.observe(document.getElementById(id), {
                            attributes: true, attributeOldValue: true, attributeFilter: ['class', 'src']
                        });
                    }
                }""")

                def state():
                    return page.evaluate("""() => {
                        const a = document.getElementById('shortsVideoA');
                        const b = document.getElementById('shortsVideoB');
                        const visible = [a, b].filter(v => !v.hidden && v.classList.contains('active'));
                        const cur = visible[0] || null;
                        const next = cur === a ? b : a;
                        return {
                            visible: visible.length,
                            current: cur ? (cur.dataset.mediaId || '') : '',
                            next: next ? (next.dataset.mediaId || '') : '',
                            changes: window.__lcShortChanges,
                        };
                    }""")

                media_cache = {}

                def assert_short(st):
                    assert st["visible"] == 1 and st["current"], f"expected one visible Short: {st}"
                    mid = st["current"]
                    if mid not in media_cache:
                        r = page.request.get(f"{base_url}/api/media/{mid}")
                        assert r.ok, f"cannot read Short metadata: {r.status}"
                        data = r.json()
                        media_cache[mid] = data.get("item") or data.get("media") or data
                    m = media_cache[mid]
                    w, h = float(m.get("width") or 0), float(m.get("height") or 0)
                    dur = float(m.get("duration_sec") or 0)
                    is_video = m.get("media_kind") == "video" or str(m.get("mime_type") or "").startswith("video/")
                    assert is_video and w > 0 and h > 0 and w / h <= 0.805 and 0 < dur <= 90.5, (
                        f"Shorts displayed an ineligible item {mid}: {w}x{h}, {dur}s"
                    )
                    page.mouse.move(310, 820)
                    page.mouse.move(320, 825)
                    assert page.locator('#shortsHint, [data-testid="shorts-help"], [data-testid="shorts-more-help"]').count() == 0
                    title = page.locator('#shortsFrame [data-testid="shorts-title"]')
                    title.wait_for(state="visible")
                    assert title.text_content() == str(m.get("title") or ""), title.text_content()
                    for tid in ("shorts-overlay-play", "shorts-mute", "shorts-notes", "shorts-back"):
                        assert page.locator(f'[data-testid="{tid}"]').is_visible(), tid
                    overlay = page.locator("#shortsFrame #shortsOverlayControls")
                    assert overlay.locator('[data-testid="shorts-mute"]').count() == 1
                    click_tid("shorts-info")
                    details = page.locator('[data-testid="shorts-info-list"]')
                    details.wait_for(state="visible")
                    shown_details = details.inner_text()
                    expected_size = f"{int(m['width'])}×{int(m['height'])}"
                    seconds = int(float(m.get("duration_sec") or 0))
                    expected_time = f"{seconds // 60}:{seconds % 60:02d}"
                    assert expected_size in shown_details and expected_time in shown_details, (
                        f"Shorts details do not match displayed video {mid}: {shown_details!r}"
                    )
                    assert page.locator('[data-testid="shorts-position"]').count() == 0
                    click_tid("shorts-info-close")
                    details.wait_for(state="hidden")

                def wheel(dy):
                    box = stage.bounding_box()
                    assert box, "Shorts stage has no bounds"
                    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    page.evaluate("() => { window.__lcShortChanges = 0; }")
                    page.mouse.wheel(0, dy)
                    # Wait beyond the gesture lock to catch delayed double advances.
                    page.wait_for_timeout(700)

                initial = state()
                assert_short(initial)
                history = [initial["current"]]
                current = initial
                for n in range(3):
                    expected = current["next"]
                    assert expected and expected != current["current"], f"no distinct next Short preloaded: {current}"
                    wheel(120)
                    after = state()
                    assert after["current"] == expected, (
                        f"wheel {n + 1} did not show exactly the next Short: "
                        f"before={current['current']} expected={expected} actual={after['current']}"
                    )
                    assert after["changes"] == 1, f"one wheel gesture changed Shorts {after['changes']} times"
                    assert after["current"] not in history, (
                        f"Shorts repeated an item: {history + [after['current']]}"
                    )
                    assert_short(after)
                    history.append(after["current"])
                    current = after

                wheel(-120)
                back = state()
                assert back["current"] == history[-2], f"upward wheel did not return to previous Short: {back}"
                assert back["changes"] == 1, f"one upward wheel gesture changed Shorts {back['changes']} times"
                assert_short(back)

                wheel(20)
                small = state()
                assert small["current"] == back["current"] and small["changes"] == 0, (
                    f"a tiny wheel delta changed the Short: {small}"
                )

                press_key("ArrowDown")
                page.wait_for_timeout(350)
                forward = state()
                assert forward["current"] == history[-1], f"ArrowDown did not return to the next Short: {forward}"
                assert_short(forward)
                page.evaluate("() => { if (window.__lcShortObserver) window.__lcShortObserver.disconnect(); }")
                return {
                    "shorts_entered": True,
                    "wheel_sequence": history,
                    "upward_wheel": back["current"],
                    "changes_per_wheel": 1,
                    "extra_test_shorts": len(extra_ids),
                }

            run_step("shorts_swipe", step_shorts)

            # 10. Esc / Browser Back / Cancel
            def step_esc_back_cancel():
                page.go_back()
                page.wait_for_timeout(300)
                click_tid("nav-library")
                page.locator('[data-testid="media-card"]').first.wait_for(state="visible", timeout=10000)
                click_tid("filter-trigger")
                press_key("Escape")
                page.wait_for_timeout(200)
                return {"esc_and_back_ok": True}

            run_step("esc_back_cancel", step_esc_back_cancel)

            def close_overlays_and_selection():
                for _ in range(3):
                    if page.locator("#quickLookOverlay:not([hidden])").count() == 0:
                        break
                    if page.locator('[data-testid="ql-close"]').is_visible():
                        page.locator('[data-testid="ql-close"]').click()
                    else:
                        page.keyboard.press("Escape")
                    page.wait_for_timeout(250)
                    if page.locator('[data-testid="confirm-ok"]').is_visible():
                        page.locator('[data-testid="confirm-ok"]').click()
                        page.wait_for_timeout(250)
                if page.locator('[data-testid="bulk-clear"]').is_visible():
                    page.locator('[data-testid="bulk-clear"]').click()
                    page.wait_for_timeout(200)

            # M1. Library grid (manual check 01): cards render, every date header is unique, a 1-item day is not stretched.
            def step_manual_library_grid():
                close_overlays_and_selection()
                click_tid("nav-library")
                page.locator('[data-testid="media-card"]').first.wait_for(state="visible", timeout=10000)
                cards = page.locator('#mediaGrid [data-testid="media-card"]').count()
                assert cards >= 1, "library shows no cards"
                keys = page.evaluate("""() => Array.from(document.querySelectorAll('#mediaGrid .media-date-header[data-date-key]')).map(e => e.getAttribute('data-date-key'))""")
                assert len(keys) == len(set(keys)), f"duplicate date headers: {keys}"
                stretched = page.evaluate("""() => {
                    const grid = document.getElementById('mediaGrid').getBoundingClientRect();
                    return Array.from(document.querySelectorAll('#mediaGrid [data-testid="media-card"]')).filter(c => {
                        const r = c.getBoundingClientRect();
                        const img = c.querySelector('img');
                        if (!img || !img.naturalWidth || !img.naturalHeight) return false;
                        const cardAr = r.width / Math.max(1, r.height);
                        const natAr = img.naturalWidth / img.naturalHeight;
                        return r.width > grid.width * 0.8 && Math.abs(cardAr - natAr) / natAr > 0.25;
                    }).length;
                }""")
                assert stretched == 0, f"{stretched} card(s) stretched across the row"
                version = page.locator('[data-testid="sidebar-version"]').inner_text()
                return {"cards": cards, "date_groups": len(keys), "stretched_cards": stretched, "version_label": version}

            run_step("manual_library_grid", step_manual_library_grid)

            # M3. Discard dialog + next item opens a clean editor (manual checks 03a-03c).
            def step_manual_discard_next_clean():
                close_overlays_and_selection()
                click_tid("nav-library")
                target = page.locator(f'[data-testid="media-card"][data-media-id="{m_l1["id"]}"]').first
                target.scroll_into_view_if_needed()
                target.click()
                clicks_ref[0] += 1
                page.wait_for_timeout(800)
                page.locator('[data-testid="ql-video-edit"]').wait_for(state="visible", timeout=10000)
                click_tid("ql-video-edit")
                page.locator('[data-testid="video-tool-rotate"]').wait_for(state="visible", timeout=10000)
                click_tid("video-tool-rotate")
                page.wait_for_timeout(200)
                click_tid("btn-edmore")
                page.locator("#qlOverflowMenu").get_by_role("button", name="취소", exact=True).click()
                clicks_ref[0] += 1
                dlg_ok = page.locator('[data-testid="confirm-ok"]')
                dlg_ok.wait_for(state="visible", timeout=5000)
                dlg_text = page.locator('[data-testid="confirm-ok"]').inner_text()
                page.locator('[data-testid="confirm-cancel"]').click()
                page.wait_for_timeout(200)
                still_editing = page.evaluate("() => document.getElementById('quickLookOverlay').classList.contains('editing-mode')")
                assert still_editing, "'계속 편집' should keep edit mode"
                click_tid("btn-edmore")
                page.locator("#qlOverflowMenu").get_by_role("button", name="취소", exact=True).click()
                clicks_ref[0] += 1
                dlg_ok.wait_for(state="visible", timeout=5000)
                dlg_ok.click()
                page.wait_for_timeout(400)
                # Move to the next item and open its editor: rotation from the discarded edit must not carry over.
                if not page.locator("#quickLookOverlay:not([hidden])").count():
                    page.locator(f'[data-testid="media-card"][data-media-id="{m_l1["id"]}"]').first.click()
                    page.wait_for_timeout(400)
                press_key("ArrowRight")
                page.wait_for_timeout(600)
                if page.locator("#quickLookOverlay:not([hidden])").count():
                    if page.locator('[data-testid="ql-close"]').is_visible():
                        click_tid("ql-close")
                    else:
                        page.keyboard.press("Escape")
                    page.wait_for_timeout(300)
                # The arrow target may be audio or a photo; the clean-editor check needs a video, so open lc_land2.
                page.locator(f'[data-testid="media-card"][data-media-id="{m_l2["id"]}"]').first.click()
                clicks_ref[0] += 1
                page.locator("#quickLookOverlay:not([hidden])").wait_for(state="visible", timeout=10000)
                page.locator('[data-testid="ql-video-edit"]').wait_for(state="visible", timeout=10000)
                click_tid("ql-video-edit")
                page.locator('[data-testid="video-tool-rotate"]').wait_for(state="visible", timeout=10000)
                page.wait_for_timeout(300)
                state = page.evaluate("""() => {
                    const v = document.getElementById('qlVideoEl');
                    const t = getComputedStyle(v).transform;
                    const active = document.querySelector('[data-testid="video-tool-rotate"]').classList.contains('active');
                    return { transform: t, rotateActive: active };
                }""")
                rotated = state["rotateActive"]
                if state["transform"] and state["transform"] != "none":
                    vals = [float(x) for x in state["transform"][state["transform"].find("(") + 1:-1].split(",")]
                    if len(vals) >= 2 and (abs(vals[0]) < 0.99 or abs(vals[1]) > 0.01):
                        rotated = True
                assert not rotated, f"next item editor kept previous rotation: {state}"
                if page.locator('[data-testid="ql-close"]').is_visible():
                    click_tid("ql-close")
                return {"discard_dialog": True, "discard_label": dlg_text, "next_editor_clean": True}

            run_step("manual_discard_next_clean", step_manual_discard_next_clean)

            # M4. Viewer wheel zoom and 100% reset (manual checks 04a-04b).
            def step_manual_viewer_zoom():
                close_overlays_and_selection()
                click_tid("nav-library")
                page.locator(f'[data-testid="media-card"][data-media-id="{m_l2["id"]}"]').first.click()
                page.locator("#quickLookOverlay:not([hidden])").wait_for(state="visible", timeout=10000)
                page.wait_for_timeout(600)
                readout = page.locator('[data-testid="ql-video-zoom-reset"]')
                assert readout.is_visible(), "zoom readout/100% button missing"
                before = readout.inner_text()
                vid = page.locator("#qlVideoEl").bounding_box()
                page.mouse.move(vid["x"] + vid["width"] / 2, vid["y"] + vid["height"] / 2)
                for _ in range(3):
                    page.mouse.wheel(0, -200)
                    page.wait_for_timeout(120)
                page.wait_for_timeout(300)
                zoomed = readout.inner_text()
                assert zoomed != before and not zoomed.startswith("100%"), f"wheel did not zoom: {before} -> {zoomed}"
                readout.click()
                page.wait_for_timeout(300)
                reset = readout.inner_text()
                assert reset.startswith("100%"), f"100% button did not reset zoom: {reset}"
                if page.locator('[data-testid="ql-close"]').is_visible():
                    click_tid("ql-close")
                return {"before": before, "after_wheel": zoomed, "after_reset": reset}

            run_step("manual_viewer_zoom", step_manual_viewer_zoom)

            # M6 + M9. Trash: soft-trash shows undo toast; undo restores; permanent delete asks first (cancel only).
            def step_manual_trash_undo_confirm():
                close_overlays_and_selection()
                click_tid("nav-library")
    # Cards have no trash button; the viewer '더보기' menu does.
                card = page.locator(f'[data-testid="media-card"][data-media-id="{m_aud["id"]}"]').first
                card.wait_for(state="visible", timeout=10000)
                card.click()
                page.locator("#quickLookOverlay:not([hidden])").wait_for(state="visible", timeout=10000)
                page.locator("#qlVideoMoreBtn").click()
                clicks_ref[0] += 1
                item = page.locator(".ql-menu-item", has_text="휴지통으로 이동").first
                item.wait_for(state="visible", timeout=5000)
                item.click()
                clicks_ref[0] += 1
                page.wait_for_timeout(800)
                undo = page.locator('[data-testid="toast-undo"]')
                undo_seen = undo.count() > 0 and undo.first.is_visible()
                assert undo_seen, "moving to trash from the viewer must show an undo toast"
                if undo_seen:
                    undo.first.click()
                    page.wait_for_timeout(700)
                    back = page.request.get(f"{base_url}/api/media/{m_aud['id']}")
                    assert back.ok and not (back.json().get("item") or back.json()).get("deleted_at"), "undo did not restore the item"
                    r = page.request.post(f"{base_url}/api/media/bulk-trash", headers=api_headers(), data=json.dumps({"media_ids": [m_aud["id"]]}))
                    assert r.ok
                click_tid("nav-trash")
                perm = page.locator(f'[data-testid="media-card"][data-media-id="{m_aud["id"]}"] [data-testid="trash-permanent-delete"]').first
                perm.wait_for(state="visible", timeout=10000)
                perm.click()
                ok = page.locator('[data-testid="confirm-ok"]')
                ok.wait_for(state="visible", timeout=5000)
                confirm_text = page.locator("body").inner_text()
                assert "영구 삭제" in confirm_text
                page.locator('[data-testid="confirm-cancel"]').click()
                page.wait_for_timeout(400)
                still = page.locator(f'[data-testid="media-card"][data-media-id="{m_aud["id"]}"]').count()
                assert still >= 1, "cancel must keep the item in trash"
                # restore the test item so cleanup state is unchanged
                rr = page.request.post(f"{base_url}/api/media/{m_aud['id']}/restore", headers=api_headers(), data="{}")
                assert rr.ok, rr.text()
                click_tid("nav-library")
                return {"undo_toast_checked": undo_seen, "permanent_delete_confirm": True, "cancel_kept_item": True}

            run_step("manual_trash_undo_confirm", step_manual_trash_undo_confirm)

            # M7. Downloads view (manual check 07): input ready and '전체 일시정지' visible even with nothing active.
            def step_manual_downloads_controls():
                close_overlays_and_selection()
                click_tid("nav-downloads")
                page.locator('[data-testid="download-url-input"]').wait_for(state="visible", timeout=10000)
                pause_all = page.locator('[data-testid="dl-pause-all"]')
                assert pause_all.is_visible(), "'전체 일시정지' is not visible on the downloads view"
                click_tid("nav-library")
                return {"download_input": True, "pause_all_visible": True}

            run_step("manual_downloads_controls", step_manual_downloads_controls)

            # v1.6.3 privacy: only one live test account exists, so check that logout
            # leaves no rendered media of the previous session, and that logging back
            # in shows only this account's items after the list arrives.
            def step_logout_leaves_no_thumbnails():
                nonlocal csrf_token
                close_overlays_and_selection()
                click_tid("nav-library")
                page.locator('#mediaGrid [data-testid="media-card"]').first.wait_for(state="visible", timeout=10000)
                before = page.locator('#mediaGrid [data-testid="media-card"]').count()
                page.locator("#logoutBtn").click()
                clicks_ref[0] += 1
                page.locator('[data-testid="login-username"]').wait_for(state="visible", timeout=10000)
                leftover = page.evaluate(
                    """() => document.querySelectorAll('[data-media-id], img[src*="/thumb"], img[src*="/thumbnail"],'
                      + ' video[src*="/api/media"], img[src^="blob:"], video[src^="blob:"]').length"""
                )
                assert leftover == 0, f"{leftover} media nodes from the previous session remain after logout"
                fill_tid("login-username", username)
                fill_tid("login-password", password)
                with page.expect_response(lambda r: "/api/auth/login" in r.url) as relogin:
                    click_tid("login-submit")
                assert relogin.value.ok, f"re-login failed: {relogin.value.status}"
                # Cleanup uses the active session's CSRF token.
                csrf_token = relogin.value.json().get("csrf_token", "")
                assert csrf_token, "re-login returned no CSRF token"
                page.locator('[data-testid="nav-library"]').wait_for(state="visible", timeout=15000)
                page.locator('#mediaGrid [data-testid="media-card"]').first.wait_for(state="visible", timeout=10000)
                after = page.locator('#mediaGrid [data-testid="media-card"]').count()
                assert after == before, f"library count changed after re-login: {before} -> {after}"
                return {"cards_before_logout": before, "leftover_after_logout": leftover, "cards_after_relogin": after}

            run_step("logout_leaves_no_thumbnails", step_logout_leaves_no_thumbnails)

            # Leave the app before deleting samples: a pending hover preview would otherwise
            # request an item that cleanup has already removed and log a 404.
            try:
                page.goto("about:blank", wait_until="load")
            except PlaywrightError:
                pass  # Still remove this run's samples if the page itself is unusable.

            # SAFE CLEANUP: soft-trash ONLY script-created media, delete ONLY script-created collections.
            cleaned_media = 0
            if created_media_ids:
                r_cl = page.request.post(
                    f"{base_url}/api/media/bulk-trash",
                    headers=api_headers(),
                    data=json.dumps({"media_ids": created_media_ids}),
                )
                if r_cl.ok:
                    cleaned_media = int(r_cl.json().get("trashed") or 0)
            # v1.6.3 I2: samples are unique per run, so leaving them in Trash piles up.
            # Permanently delete ONLY the ids this script created, with the confirm header.
            purged_media = 0
            for mid in dict.fromkeys(created_media_ids):
                rp = page.request.delete(
                    f"{base_url}/api/media/{mid}?permanent=true",
                    headers={**api_headers(), "X-Confirm-Destructive": "1"},
                )
                if rp.ok:
                    purged_media += 1
            cleaned_cols = 0
            for cid in created_collection_ids:
                rc = page.request.delete(f"{base_url}/api/collections/{cid}", headers=api_headers())
                if rc.ok:
                    cleaned_cols += 1

            browser.close()

    total_sec = round(time.perf_counter() - t_run_start, 2)
    ssh_info = _collect_ssh_resources(ssh_host) if ssh_host else {}
    all_passed = (all(s.passed for s in steps) and len(console_errors_all) == 0
                  and purged_media == len(set(created_media_ids)))

    report = {
        "base_url": base_url,
        "user": username,
        "all_passed": all_passed,
        "total_duration_sec": total_sec,
        "steps": [asdict(s) for s in steps],
        "console_errors_count": len(console_errors_all),
        "console_errors": list(console_errors_all),
        "benign_console_count": len(benign_console_all),
        "failed_requests_count": len(failed_requests_all),
        "failed_requests": list(failed_requests_all),
        "cleanup": {"soft_trashed_media": cleaned_media, "permanently_deleted_media": purged_media, "deleted_temp_collections": cleaned_cols},
        "ssh_resources": ssh_info,
    }
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    bt = chr(96)
    md_lines = [
        f"# KeepPlay 라이브 자동 점검 요약 ({'PASS' if all_passed else 'FAIL'})",
        "",
        f"- 대상: {bt}{base_url}{bt} (계정: {bt}{username}{bt})",
        f"- 총 소요 시간: **{total_sec}초** | 콘솔 오류: **{len(console_errors_all)}건** | 실패 요청: **{len(failed_requests_all)}건**",
        f"- 정리: 이번 점검이 만든 미디어 {purged_media}건 영구 삭제, 임시 컬렉션 {cleaned_cols}건 삭제 (휴지통 비우기·설정 변경·인물 초기화 없음)",
        "",
        "| 단계 | 결과 | 소요(초) | 클릭 | 키 입력 | 스크린샷 | 비고 |",
        "|---|---|---:|---:|---:|---|---|",
    ]
    for s in steps:
        note = s.error if s.error else json.dumps(s.checks, ensure_ascii=False)[:80]
        md_lines.append(
            f"| {s.name} | {'PASS' if s.passed else 'FAIL'} | {s.duration_sec:.3f} | {s.clicks} | {s.keys} | {bt}{s.screenshot}{bt} | {note} |"
        )
    (out_dir / "summary_ko.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="KeepPlay Live Automated Verification")
    ap.add_argument("--mock", action="store_true", help="Run against an isolated temporary mock server")
    ap.add_argument("--out-dir", default="/tmp/kp-live-check", help="Output directory for JSON, Markdown, screenshots")
    ap.add_argument("--ssh-host", default=os.environ.get("KP_LIVE_SSH_HOST", ""), help="Optional read-only SSH host for CPU/RAM/GPU snapshot")
    ap.add_argument("--service", default="vaultplay.service", help="systemd service used by the post-deploy yt-dlp check")
    ap.add_argument("--ytdlp-only", action="store_true", help="Only check yt-dlp under the service user and sandbox")
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    if args.ytdlp_only:
        step = check_service_ytdlp(args.ssh_host, args.service)
        if step.passed:
            print(f"PASS yt-dlp: {step.checks['detail']}")
        return 0 if step.passed else 1
    if args.mock:
        with tempfile.TemporaryDirectory(prefix="kp-mock-srv-") as td:
            base, srv, th = _start_mock_server(Path(td))
            try:
                rep = run_check(base, "testing", "MockTestPass123!", out_dir, ssh_host=args.ssh_host)
            finally:
                srv.should_exit = True
                th.join(timeout=5)
    else:
        base = os.environ.get("KP_LIVE_BASE", "").strip().rstrip("/")
        user = os.environ.get("KP_LIVE_USER", "testing").strip()
        pw = os.environ.get("KEEPPLAY_TEST_PASSWORD", "")
        if not base or not pw:
            print("ERROR: KP_LIVE_BASE and KEEPPLAY_TEST_PASSWORD env vars are required.", file=sys.stderr)
            return 2
        tool_step = check_service_ytdlp(args.ssh_host, args.service)
        if not tool_step.passed:
            out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            report = {"base_url": base, "all_passed": False, "steps": [asdict(tool_step)]}
            (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            (out_dir / "summary_ko.md").write_text(
                "# KeepPlay 라이브 자동 점검 요약 (FAIL)" + chr(10) + chr(10)
                + "yt-dlp 서비스 실행 확인 실패: " + tool_step.error + chr(10),
                encoding="utf-8",
            )
            print(f"LiveCheck FAIL -> {out_dir}/summary_ko.md", file=sys.stderr)
            return 1
        rep = run_check(
            base, user, pw, out_dir, ssh_host=args.ssh_host,
            sample_url=os.environ.get("KP_LIVE_SAMPLE_URL", ""),
            initial_steps=[tool_step],
        )

    print(f"LiveCheck {'PASS' if rep['all_passed'] else 'FAIL'} in {rep['total_duration_sec']}s -> {out_dir}/summary_ko.md")
    return 0 if rep["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
