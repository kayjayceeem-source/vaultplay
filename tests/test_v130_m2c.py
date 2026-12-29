"""KeepPlay v1.3.0 Milestone 2C (Video Editor High Ceiling) + 2B Security Fixes (M1/L1) Tests & Playwright E2E."""

from __future__ import annotations

import io
import json
import os
import socket
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import uvicorn
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app.auth import create_user
from app.color_blur import (
    ColorGradePayload,
    TimedBlurRegion,
    build_ffmpeg_color_filters,
    build_ffmpeg_timed_blur_chain,
)
from app.config import Settings
from app.crypto import decrypt_all, generate_master_key
from app.db import db_conn, init_db
from app.face_engine import DetectedFace
from app.ingest import asset_path
from app.main import create_app
from app.media_timeline_cache import timeline_cache_root
from app.smart_ocr import OcrDetectionBox, OcrRecognitionLine
from app.studio_render import render_studio_project


def _make_sample_video(path: Path, *, duration: float = 4.0, fps: int = 30, size: str = "320x180", gop: int = 30) -> Path:
    cmd = [
        "ffmpeg", "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={fps}:duration={duration}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={duration}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
        "-c:a", "aac", "-b:a", "96k",
        "-movflags", "+faststart",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0, proc.stderr
    return path


def _make_sample_audio(path: Path, *, duration: float = 3.0) -> Path:
    cmd = [
        "ffmpeg", "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"sine=frequency=523:sample_rate=44100:duration={duration}",
        "-c:a", "libmp3lame", "-b:a", "128k",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 0, proc.stderr
    return path


def _make_color_photo(path: Path, size: tuple[int, int] = (480, 320)) -> Path:
    im = Image.new("RGB", size, (40, 120, 210))
    draw = ImageDraw.Draw(im)
    draw.rectangle((40, 40, 220, 260), fill=(230, 80, 60))
    draw.ellipse((250, 60, 430, 240), fill=(70, 210, 110))
    im.save(path, format="JPEG", quality=92)
    return path


def _login(client: TestClient, username: str = "admin", password: str = "AdminPass123!") -> str:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["csrf_token"]


def _upload_file(client: TestClient, csrf: str, path: Path, mime: str, title: str | None = None) -> dict[str, Any]:
    with open(path, "rb") as f:
        files = {"file": (path.name, f, mime)}
        data = {"title": title} if title else {}
        r = client.post("/api/media/upload", files=files, data=data, headers={"X-CSRF-Token": csrf})
    assert r.status_code in (200, 201), r.text
    body = r.json()
    return body.get("item") or body.get("media") or body


def _wait_edit_job(client: TestClient, job_id: str, timeout: float = 45.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = client.get("/api/jobs/edit")
        assert r.status_code == 200
        jobs = r.json().get("jobs") or r.json().get("items") or []
        for j in jobs:
            if j.get("id") == job_id:
                if j.get("status") in ("done", "failed", "canceled"):
                    return j
        time.sleep(0.2)
    raise AssertionError(f"Edit job {job_id} timed out")


@pytest.fixture()
def vp_env(tmp_path: Path):
    db_path = tmp_path / "m2c.db"
    vault_dir = tmp_path / "vault"
    inbox_dir = tmp_path / "inbox"
    tmp_dir = tmp_path / "tmp"
    for d in (vault_dir, inbox_dir, tmp_dir):
        d.mkdir(parents=True, exist_ok=True)
    init_db(db_path)
    create_user(db_path, "admin", "AdminPass123!", is_admin=True)
    create_user(db_path, "bob", "BobPass123!", is_admin=False)
    key = generate_master_key()
    cfg = Settings(
        db_path=db_path,
        inbox_dir=inbox_dir,
        vault_dir=vault_dir,
        tmp_dir=tmp_dir,
        ffmpeg_threads=2,
    )
    app = create_app(cfg, key)
    with TestClient(app) as client:
        yield app, client, cfg, tmp_path


def test_strict_validation_rejects_injection_nan_inf_bool(vp_env):
    _app, client, _cfg, tmp_path = vp_env
    csrf = _login(client)
    vid = _make_sample_video(tmp_path / "v_val.mp4", duration=2.0, fps=30)
    media = _upload_file(client, csrf, vid, "video/mp4", title="val-vid")
    mid = media["id"]

    bad_est_payloads = [
        {"duration_sec": -1, "width": 1920, "height": 1080, "fps": 30},
        {"duration_sec": 0, "width": 1920, "height": 1080, "fps": 30},
        {"duration_sec": 99999, "width": 1920, "height": 1080, "fps": 30},
        {"duration_sec": True, "width": 1920, "height": 1080, "fps": 30},
        {"duration_sec": 10, "width": 3840, "height": 3840, "fps": 30},
        {"duration_sec": 10, "width": 1920, "height": 1080, "fps": True},
        {"duration_sec": 10, "width": 1920, "height": 1080, "fps": 240},
        {"duration_sec": 10, "width": 1920, "height": 1080, "fps": 30, "codec": "vp9;id"},
    ]
    for bp in bad_est_payloads:
        r = client.post("/api/studio/estimate-size", json=bp, headers={"X-CSRF-Token": csrf})
        assert r.status_code == 422, f"Expected 422 for {bp}, got {r.status_code}: {r.text}"

    r_nan = client.post(
        "/api/studio/estimate-size",
        content='{"duration_sec": NaN, "width": 1920, "height": 1080, "fps": 30}',
        headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
    )
    assert r_nan.status_code == 422

    r_h264 = client.post(
        "/api/studio/estimate-size",
        json={"duration_sec": 60, "width": 1920, "height": 1080, "fps": 60, "codec": "h264", "quality": "standard"},
        headers={"X-CSRF-Token": csrf},
    )
    r_hevc = client.post(
        "/api/studio/estimate-size",
        json={"duration_sec": 60, "width": 1920, "height": 1080, "fps": 60, "codec": "hevc", "quality": "standard"},
        headers={"X-CSRF-Token": csrf},
    )
    r_comp = client.post(
        "/api/studio/estimate-size",
        json={"duration_sec": 60, "width": 1920, "height": 1080, "fps": 60, "codec": "h264", "quality": "compact"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_h264.status_code == 200 and r_hevc.status_code == 200 and r_comp.status_code == 200
    assert r_hevc.json()["estimated_bytes"] < r_h264.json()["estimated_bytes"]
    assert r_comp.json()["estimated_bytes"] < r_h264.json()["estimated_bytes"]

    bad_edit_payloads = [
        {"color": {"brightness": True, "contrast": 0, "saturation": 1, "temperature": 0}},
        {"color": {"brightness": 5.0, "contrast": 0, "saturation": 1, "temperature": 0}},
        {"color": {"brightness": 0, "contrast": 0, "saturation": 1, "temperature": 0, "preset": "vivid;rm -rf /"}},
        {"timed_blurs": [{"start": 1.0, "end": 0.5, "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "strength": 16, "mode": "blur"}]},
        {"timed_blurs": [{"start": 0.0, "end": 1.0, "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "strength": 16, "mode": "blur;exec"}]},
        {"timed_blurs": [{"start": True, "end": 1.0, "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2, "strength": 16, "mode": "blur"}]},
        {"segments": [{"start": 1.0, "end": 0.5}]},
        {"segments": [{"start": True, "end": 1.5}]},
    ]
    for be in bad_edit_payloads:
        r = client.post(f"/api/media/{mid}/edit", json=be, headers={"X-CSRF-Token": csrf})
        assert r.status_code == 422, f"Expected 422 for {be}, got {r.status_code}: {r.text}"

    for bad_fps in (True, 0, 121, "999", "60;id"):
        r = client.post(
            "/api/v1/studio/render",
            json={"title": "bad", "clips": [{"media_id": mid, "in_sec": 0, "out_sec": 1}], "fps": bad_fps},
            headers={"X-CSRF-Token": csrf},
        )
        assert r.status_code == 422, f"Expected 422 for fps={bad_fps}, got {r.status_code}"

    c_filters = build_ffmpeg_color_filters(ColorGradePayload(brightness=0.2, contrast=0.3, saturation=1.2, temperature=0.4))
    assert all(";" not in f and "'" not in f for f in c_filters)
    tb_lines, _lbl = build_ffmpeg_timed_blur_chain(
        "[v0]", "t0",
        [TimedBlurRegion(start=0.2, end=1.2, x=0.1, y=0.2, w=0.3, h=0.3, strength=14, mode="mosaic")],
        640, 360,
    )
    assert len(tb_lines) == 3 and "between(t,0.200,1.200)" in tb_lines[-1]


def test_multisegment_lossless_cut_end_to_end(vp_env):
    _app, client, cfg, tmp_path = vp_env
    csrf = _login(client)
    vid = _make_sample_video(tmp_path / "lossless_src.mp4", duration=4.0, fps=30, gop=30)
    media = _upload_file(client, csrf, vid, "video/mp4", title="lossless-src")
    mid = media["id"]

    r_kf = client.get(f"/api/media/{mid}/keyframes")
    assert r_kf.status_code == 200, r_kf.text
    kfs = r_kf.json()["keyframes"]
    assert len(kfs) >= 2 and kfs[0] == 0.0

    before_tmp = set(cfg.tmp_dir.iterdir()) if cfg.tmp_dir.is_dir() else set()
    r_job = client.post(
        f"/api/media/{mid}/edit",
        json={
            "trim_mode": "lossless",
            "keyframe_snap": True,
            "save_mode": "copy",
            "segments": [
                {"start": 0.0, "end": 1.0},
                {"start": 2.0, "end": 3.0},
            ],
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r_job.status_code == 202, r_job.text
    job = _wait_edit_job(client, r_job.json()["id"])
    assert job["status"] == "done", job
    result_mid = job["result_media_id"]
    assert result_mid and result_mid != mid

    r_info = client.get(f"/api/media/{result_mid}")
    assert r_info.status_code == 200
    dur = float(r_info.json()["duration_sec"])
    assert 1.5 <= dur <= 2.6, f"Expected ~2.0s duration, got {dur}"

    after_tmp = set(cfg.tmp_dir.iterdir()) if cfg.tmp_dir.is_dir() else set()
    leaked = [p for p in (after_tmp - before_tmp) if p.name.startswith("vp-edit-")]
    assert not leaked, f"Leaked edit temp dirs: {leaked}"


def test_studio_60fps_and_hevc_with_color_and_timed_blur(tmp_path: Path):
    src_60 = _make_sample_video(tmp_path / "src60.mp4", duration=2.0, fps=60, size="320x180", gop=60)
    work1 = tmp_path / "w60"
    work1.mkdir()
    out60 = tmp_path / "out60.mp4"

    ver60 = render_studio_project(
        clips=[{
            "path": str(src_60),
            "is_image": False,
            "in_sec": 0.0,
            "out_sec": 1.5,
            "speed": 1.0,
            "volume": 1.0,
            "muted": False,
            "color": {"brightness": 0.1, "contrast": 0.15, "saturation": 1.2, "temperature": 0.1, "preset": "vivid"},
            "timed_blurs": [
                {"start": 0.2, "end": 1.0, "x": 0.2, "y": 0.2, "w": 0.3, "h": 0.3, "strength": 12, "mode": "blur"},
            ],
        }],
        audio_clips=[],
        aspect_ratio="16:9",
        fill_mode="letterbox",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.8,
        quality="standard",
        resolution="720p",
        fps="original",
        codec="h264",
        work_dir=work1,
        out_path=out60,
        threads=2,
    )
    assert out60.is_file() and ver60.size_bytes > 0
    assert ver60.fps >= 55.0, f"Expected ~60fps, got {ver60.fps}"

    work2 = tmp_path / "whevc"
    work2.mkdir()
    out_hevc = tmp_path / "out_hevc.mp4"
    ver_hevc = render_studio_project(
        clips=[{
            "path": str(src_60),
            "is_image": False,
            "in_sec": 0.0,
            "out_sec": 1.2,
            "speed": 1.0,
            "volume": 1.0,
            "muted": False,
            "timed_blurs": [
                {"start": 0.1, "end": 0.9, "x": 0.15, "y": 0.15, "w": 0.35, "h": 0.35, "strength": 14, "mode": "mosaic"},
            ],
        }],
        audio_clips=[],
        aspect_ratio="16:9",
        fill_mode="letterbox",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.8,
        quality="compact",
        resolution="720p",
        fps=30,
        codec="hevc",
        work_dir=work2,
        out_path=out_hevc,
        threads=2,
    )
    assert out_hevc.is_file() and ver_hevc.size_bytes > 0
    assert ver_hevc.video_codec == "hevc", f"Expected hevc codec, got {ver_hevc.video_codec}"


def test_photo_color_grading_real_save(vp_env):
    app, client, cfg, tmp_path = vp_env
    csrf = _login(client)
    src_img = _make_color_photo(tmp_path / "colorful.jpg")
    media = _upload_file(client, csrf, src_img, "image/jpeg", title="colorful")
    mid = media["id"]

    r = client.post(
        f"/api/media/{mid}/edit-photo",
        json={
            "rotate": 0,
            "flip_h": False,
            "flip_v": False,
            "color": {"brightness": 0.0, "contrast": 0.15, "saturation": 0.0, "temperature": 0.0, "preset": "bw"},
            "save_mode": "copy",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200, r.text
    edited = r.json()
    assert edited["id"] != mid

    with db_conn(cfg.db_path) as con:
        row = con.execute("SELECT owner_id, video_asset_id FROM media_items WHERE id = ?", (edited["id"],)).fetchone()
    raw_bytes = decrypt_all(
        asset_path(cfg.vault_dir, row["video_asset_id"]),
        app.state.master_key,
        int(row["owner_id"]),
        str(row["video_asset_id"]),
    )
    im = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    arr = np.asarray(im, dtype=np.int16)
    max_chroma_diff = int(np.max(np.abs(arr[:, :, 0] - arr[:, :, 2])))
    assert max_chroma_diff <= 8, f"Expected grayscale output, got max R-B diff={max_chroma_diff}"


def test_filmstrip_waveform_keyframes_security_and_invalidation(vp_env):
    app, client, cfg, tmp_path = vp_env
    csrf_admin = _login(client, "admin", "AdminPass123!")
    vid = _make_sample_video(tmp_path / "sec_vid.mp4", duration=2.0, fps=30)
    media = _upload_file(client, csrf_admin, vid, "video/mp4", title="sec-vid")
    mid = media["id"]

    for bad_id in ("bad_id", "..%2F..%2Fetc", "not-a-hex-id!"):
        r = client.get(f"/api/media/{bad_id}/filmstrip")
        assert r.status_code in (400, 404), f"Expected 400/404 for {bad_id}, got {r.status_code}"

    r_fs = client.get(f"/api/media/{mid}/filmstrip")
    assert r_fs.status_code == 200 and r_fs.headers["content-type"] == "image/jpeg"
    assert int(r_fs.headers.get("x-filmstrip-frames", "0")) >= 1

    r_wf = client.get(f"/api/media/{mid}/waveform?buckets=64")
    assert r_wf.status_code == 200
    wf_data = r_wf.json()
    assert wf_data["has_audio"] is True and len(wf_data["peaks"]) == 64

    r_kf = client.get(f"/api/media/{mid}/keyframes")
    assert r_kf.status_code == 200 and len(r_kf.json()["keyframes"]) >= 1

    with db_conn(cfg.db_path) as con:
        owner_id = int(con.execute("SELECT owner_id FROM media_items WHERE id = ?", (mid,)).fetchone()["owner_id"])
    cdir = timeline_cache_root(cfg.vault_dir) / str(owner_id) / mid.lower()
    assert (cdir / "filmstrip.jpg.enc").is_file()
    assert not (cdir / "filmstrip.jpg").exists()
    assert (cdir / "waveform.json").is_file()
    assert stat.S_IMODE((cdir / "filmstrip.jpg.enc").stat().st_mode) == 0o600
    assert stat.S_IMODE((cdir / "waveform.json").stat().st_mode) == 0o600

    saved_key = app.state.master_key
    app.state.master_key = None
    try:
        assert client.get(f"/api/media/{mid}/filmstrip").status_code == 503
        assert client.get(f"/api/media/{mid}/waveform").status_code == 503
        assert client.get(f"/api/media/{mid}/keyframes").status_code == 503
    finally:
        app.state.master_key = saved_key

    _login(client, "bob", "BobPass123!")
    assert client.get(f"/api/media/{mid}/filmstrip").status_code == 404
    assert client.get(f"/api/media/{mid}/waveform").status_code == 404
    assert client.get(f"/api/media/{mid}/keyframes").status_code == 404

    csrf_admin = _login(client, "admin", "AdminPass123!")
    r_del = client.delete(f"/api/v1/media/{mid}?permanent=1", headers={"X-CSRF-Token": csrf_admin, "X-Confirm-Destructive": "1"})
    assert r_del.status_code == 200
    assert not cdir.exists(), "Timeline cache dir must be deleted on permanent delete"


def test_2b_m1_photo_overwrite_purges_stale_ocr_faces_and_crops(vp_env):
    app, client, cfg, tmp_path = vp_env
    csrf = _login(client)
    img_path = _make_color_photo(tmp_path / "sensitive_doc.jpg")
    media = _upload_file(client, csrf, img_path, "image/jpeg", title="sensitive-doc")
    mid = media["id"]

    class _StubOcr:
        def detect_boxes(self, _im):
            return [OcrDetectionBox(box=(0, 0, 100, 30), score=0.95)]
        def recognize_boxes(self, _im, _boxes):
            return [OcrRecognitionLine(text="비밀번호1234", score=0.96)]
        def unload(self):
            pass

    class _StubFace:
        def detect_and_embed(self, _im, *, min_score=0.7):
            v = np.ones(16, dtype=np.float32)
            v = v / float(np.linalg.norm(v))
            return [DetectedFace(bbox_x=0.2, bbox_y=0.2, bbox_w=0.4, bbox_h=0.4, score=0.98, embedding=v)]
        def unload(self):
            pass

    app.state.ai_engine.set_ocr_backend(_StubOcr())
    app.state.ai_engine.set_face_backend(_StubFace())
    with db_conn(cfg.db_path) as con:
        owner_id = int(con.execute("SELECT owner_id FROM media_items WHERE id = ?", (mid,)).fetchone()["owner_id"])

    app.state.ai_engine.run_ocr_for_media(owner_id, mid, force=True)
    app.state.ai_engine.run_faces_for_media(owner_id, mid)

    r_info_pre = client.get(f"/api/media/{mid}/info")
    assert r_info_pre.status_code == 200
    assert "비밀번호1234" in ((r_info_pre.json().get("ocr") or {}).get("text") or "")
    assert len(r_info_pre.json().get("faces") or []) == 1
    r_search_pre = client.get("/api/search/hybrid?q=비밀번호1234")
    assert any(it["id"] == mid for it in r_search_pre.json().get("items", []))

    with db_conn(cfg.db_path) as con:
        crop_rows = con.execute("SELECT thumb_asset_id FROM media_faces WHERE media_id = ?", (mid,)).fetchall()
    crop_files = [asset_path(cfg.vault_dir, r["thumb_asset_id"]) for r in crop_rows if r["thumb_asset_id"]]
    assert crop_files and all(p.is_file() for p in crop_files)

    # Overwrite wakes the background AI drain. Where an OCR engine is installed
    # (accel-agi), the stub can rewrite the same text onto the new image before
    # the assertion. Stop the drain so this checks the purge itself. A later
    # rescan of the overwritten image is allowed and is not stale data.
    app.state.ai_engine.stop()

    r_ow = client.post(
        f"/api/media/{mid}/edit-photo",
        json={"rotate": 90, "flip_h": False, "flip_v": False, "save_mode": "overwrite"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_ow.status_code == 200, r_ow.text

    r_info_post = client.get(f"/api/media/{mid}/info")
    assert r_info_post.status_code == 200
    assert not ((r_info_post.json().get("ocr") or {}).get("text") or "").strip()
    assert len(r_info_post.json().get("faces") or []) == 0

    r_search_post = client.get("/api/search/hybrid?q=비밀번호1234")
    assert not any(it["id"] == mid for it in r_search_post.json().get("items", []))
    assert all(not p.exists() for p in crop_files)


def test_2b_l1_ocr_off_mode_blocks_manual_ocr_with_409(vp_env):
    _app, client, cfg, tmp_path = vp_env
    csrf = _login(client)
    img_path = _make_color_photo(tmp_path / "no_ocr.jpg")
    media = _upload_file(client, csrf, img_path, "image/jpeg", title="no-ocr")
    mid = media["id"]

    r_cfg = client.put("/api/ai/settings", json={"ocr_mode": "off"}, headers={"X-CSRF-Token": csrf})
    assert r_cfg.status_code == 200 and r_cfg.json()["ocr_mode"] == "off"

    r_ocr = client.post(f"/api/media/{mid}/ocr", headers={"X-CSRF-Token": csrf})
    assert r_ocr.status_code == 409, f"Expected 409 when ocr_mode=off, got {r_ocr.status_code}: {r_ocr.text}"

    with db_conn(cfg.db_path) as con:
        row = con.execute("SELECT text, status FROM media_ocr WHERE media_id = ?", (mid,)).fetchone()
    assert row is None or not (row["text"] or "").strip()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_m2c_playwright_e2e_and_screenshots(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    db_path = tmp_path / "e2e_m2c.db"
    vault_dir = tmp_path / "vault"
    inbox_dir = tmp_path / "inbox"
    tmp_dir = tmp_path / "tmp"
    for d in (vault_dir, inbox_dir, tmp_dir):
        d.mkdir(parents=True, exist_ok=True)
    init_db(db_path)
    create_user(db_path, "admin", "AdminPass123!", is_admin=True)
    key = generate_master_key()
    cfg = Settings(db_path=db_path, inbox_dir=inbox_dir, vault_dir=vault_dir, tmp_dir=tmp_dir, ffmpeg_threads=2)
    app = create_app(cfg, key)

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 15.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.1)
    assert server.started

    shot_dir = Path(os.environ["KP_SCREENSHOT_DIR"]) if os.environ.get("KP_SCREENSHOT_DIR") else (tmp_path / "screenshots")
    shot_dir.mkdir(parents=True, exist_ok=True)

    vid_file = _make_sample_video(tmp_path / "clip_e2e.mp4", duration=4.0, fps=30, size="640x360", gop=30)
    aud_file = _make_sample_audio(tmp_path / "bgm_e2e.mp3", duration=3.0)
    img_file = _make_color_photo(tmp_path / "photo_e2e.jpg", size=(640, 420))

    try:
        with sync_playwright() as pw:
            chrome = Path("/usr/bin/google-chrome")
            browser = pw.chromium.launch(headless=True, executable_path=str(chrome)) if chrome.exists() else pw.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            page_errs = []
            page.on("pageerror", lambda e: page_errs.append(str(e)))
            page.goto(base, wait_until="networkidle")
            assert not page_errs, f"Initial JS errors: {page_errs}"

            csrf = page.evaluate("""async () => {
                const r = await fetch("/api/auth/login", {
                    method: "POST",
                    headers: {"Content-Type": "application/json"},
                    body: JSON.stringify({username: "admin", password: "AdminPass123!"})
                });
                const d = await r.json();
                return d.csrf_token;
            }""")
            assert csrf

            for fpath, mime, title in [
                (vid_file, "video/mp4", "샘플 4초 영상"),
                (aud_file, "audio/mpeg", "배경 음악 트랙"),
                (img_file, "image/jpeg", "컬러 테스트 사진"),
            ]:
                resp = ctx.request.post(
                    f"{base}/api/media/upload",
                    headers={"X-CSRF-Token": csrf},
                    multipart={
                        "file": {"name": fpath.name, "mimeType": mime, "buffer": fpath.read_bytes()},
                        "title": title,
                    },
                )
                assert resp.status in (200, 201), resp.text()

            page.reload(wait_until="networkidle")
            page.wait_for_selector(".media-card", timeout=10000)

            items = ctx.request.get(f"{base}/api/media?limit=20").json()["items"]
            vid_item = next(x for x in items if x["mime_type"].startswith("video/"))
            aud_item = next(x for x in items if x["mime_type"].startswith("audio/"))
            img_item = next(x for x in items if x["mime_type"].startswith("image/"))

            studio_state = {
                "title": "KeepPlay 2C 하이라이트",
                "aspectRatio": "16:9",
                "fillMode": "blur",
                "resolution": "1080p",
                "fps": "60",
                "codec": "hevc",
                "quality": "standard",
                "magneticSnap": True,
                "bgmDucking": False,
                "originalVolume": 1.0,
                "bgmVolume": 0.8,
                "clips": [{
                    "uid": "c1",
                    "media_id": vid_item["id"],
                    "title": vid_item["title"],
                    "thumb_url": vid_item["thumb_url"],
                    "is_photo": False,
                    "duration_sec": vid_item["duration_sec"] or 4.0,
                    "in_sec": 0.0,
                    "out_sec": vid_item["duration_sec"] or 4.0,
                    "speed": 1.0,
                    "volume": 1.0,
                    "muted": False,
                    "transition": "cut",
                    "transition_duration": 0.6,
                    "cut_ranges": [],
                    "color": {"brightness": 0.05, "contrast": 0.18, "saturation": 1.35, "temperature": 0.05, "preset": "vivid"},
                    "timed_blurs": [{"start": 0.0, "end": 3.0, "x": 0.25, "y": 0.25, "w": 0.38, "h": 0.32, "strength": 16, "mode": "blur"}],
                }],
                "audioClips": [{
                    "uid": "a1",
                    "media_id": aud_item["id"],
                    "title": aud_item["title"],
                    "duration_sec": aud_item["duration_sec"] or 3.0,
                    "in_sec": 0.0,
                    "out_sec": aud_item["duration_sec"] or 3.0,
                    "volume": 0.8,
                    "muted": False,
                    "fade_in": 0.0,
                    "fade_out": 0.0,
                    "transition": "cut",
                    "transition_duration": 0.0,
                }],
                "overlays": [],
            }
            r_proj = ctx.request.post(
                f"{base}/api/v1/studio/projects/from-state",
                headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
                data=json.dumps({"state": studio_state}),
            )
            assert r_proj.status == 201, r_proj.text()
            proj_body = r_proj.json()
            proj_id = proj_body["id"] if "id" in proj_body else proj_body["project"]["id"]

            page.reload(wait_until="networkidle")
            page.click('.nav-item[data-view="studio"]')
            page.wait_for_selector(".st-proj-card", timeout=10000)
            page.locator(".st-proj-act-btn.primary").first.click()
            page.wait_for_selector(".st-nle-clip", timeout=10000)
            page.wait_for_timeout(800)

            assert page.locator(".st-nle-filmstrip.continuous").count() >= 1
            assert page.locator(".st-wave-canvas.audio-wave").count() >= 1
            assert page.locator("#stSnapToggleBtn").get_attribute("aria-pressed") == "true"
            page.screenshot(path=str(shot_dir / "60-m2c-studio-filmstrip-waveform-snap.png"))

            page.click("#stColorBtn")
            page.wait_for_selector("#stColorPopover", timeout=5000)
            page.wait_for_timeout(200)
            page.screenshot(path=str(shot_dir / "61-m2c-studio-color-and-blur-popover.png"))

            page.click("#stTimedBlurBtn")
            page.wait_for_selector("#stTimedBlurPopover", timeout=5000)
            assert page.locator("#stTimedBlurPopover .st-tb-item").count() >= 1

            page.click("#stExportOptsBtn")
            page.wait_for_selector("#stExportPopover", timeout=5000)
            page.wait_for_timeout(500)
            est_txt = page.locator("#stEstSizeVal").text_content() or ""
            assert "MB" in est_txt and "HEVC" in est_txt, f"Unexpected estimate text: {est_txt}"
            page.screenshot(path=str(shot_dir / "62-m2c-studio-export-60fps-hevc-popover.png"))

            page.click("#stShortcutsBtn")
            page.wait_for_selector("#stShortcutsPopover", timeout=5000)
            assert "J / K / L" in (page.locator("#stShortcutsPopover").text_content() or "")
            page.screenshot(path=str(shot_dir / "63-m2c-studio-shortcuts-popover.png"))

            page.click('.nav-item[data-view="library"]')
            page.wait_for_selector(".media-card", timeout=8000)
            page.locator(".media-card", has_text="photo_e2e").first.click()
            page.wait_for_selector("#qlPhotoEditBtn", timeout=8000)
            page.click("#qlPhotoEditBtn")
            page.wait_for_selector("#photoToolColor", timeout=8000)
            page.click("#photoToolColor")
            page.wait_for_selector("#photoColorPopup:not([hidden])", timeout=5000)
            page.click("[data-photo-color-preset=\"warm\"]")
            page.wait_for_timeout(150)
            assert not page.locator("#photoToolUndo").is_disabled()
            page.click("#photoToolUndo")
            page.wait_for_timeout(150)
            assert not page.locator("#photoToolRedo").is_disabled()
            page.click("#photoToolRedo")
            page.wait_for_timeout(150)
            page.screenshot(path=str(shot_dir / "64-m2c-quickedit-photo-color-redo.png"))

            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
            # v1.6.0 F021: leaving a changed photo edit asks before discarding.
            discard = page.locator('[data-testid="confirm-ok"]')
            if discard.count() and discard.first.is_visible():
                discard.first.click()
                page.wait_for_timeout(300)
            # Discard returns to the photo viewer; close it before opening the next card.
            if page.locator("#qlPhotoImg").is_visible():
                page.keyboard.press("Escape")
                page.wait_for_timeout(300)
            page.locator(".media-card", has_text="clip_e2e").first.click()
            page.wait_for_selector("#qlEnterEditBtn", timeout=8000)
            page.click("#qlEnterEditBtn")
            # v1.6.4 quick edit keeps trim/crop/rotate/mute/speed; segments moved to Studio.
            page.wait_for_selector("#edExportBtn", state="visible", timeout=8000)
            assert page.locator("#edSegmentsBar").is_hidden()
            assert page.locator("#edOpenStudioBtn").is_visible()
            page.screenshot(path=str(shot_dir / "65-m2c-quickedit-video-lossless-segments.png"))

            assert not page_errs, f"Runtime JS errors: {page_errs}"
            browser.close()
    finally:
        server.should_exit = True
        th.join(timeout=5)
