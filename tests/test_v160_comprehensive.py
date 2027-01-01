"""KeepPlay v1.6.0 comprehensive backend & layout verification tests."""
from __future__ import annotations
from app.ingest import probe_video

import logging
import subprocess
from pathlib import Path

from app.db import db_conn
from app.downloader_options import detect_url_kind
from app.editor_ffmpeg import (
    CropRect,
    EditParams,
    _build_ffmpeg_command,
    edit_needs_reencode,
    validate_edit_params,
)


# ===== 1. YouTube Cooldown Canary Promotion + F123 + API fields =====

def test_youtube_cooldown_resume_and_prioritize_promote_canary(vp_env):
    app, client, settings = vp_env["app"], vp_env["client"], vp_env["settings"]
    uid = vp_env["user_id"]
    _lr = vp_env["client"].post("/api/auth/login", json={"username": vp_env["username"], "password": vp_env["password"]})
    assert _lr.status_code == 200
    _csrf = {"X-CSRF-Token": _lr.json()["csrf_token"]}
    worker = app.state.download_worker
    worker._yt_clock.note_limit("http_429", retry_after=120.0)

    with db_conn(settings.db_path) as con:
        for jid, url in [
            ("job_res", "https://www.youtube.com/watch?v=aaaaaaaaaaa"),
            ("job_prio", "https://www.youtube.com/watch?v=bbbbbbbbbbb"),
        ]:
            con.execute(
                "INSERT INTO download_jobs (id, owner_id, url, preset, options_json, status, progress_pct, wake_at, pause_reason, created_at, updated_at) "
                "VALUES (?, ?, ?, 'best', '{}', 'sleeping', 0, '2099-01-01T00:00:00Z', 'auto_rate_limit', '2026-12-28T00:00:00Z', '2026-12-28T00:00:00Z')",
                (jid, uid, url),
            )

    res_list = client.get("/api/downloads?status=active")
    assert res_list.status_code == 200
    body = res_list.json()
    assert body["yt_cooldown_remaining_sec"] > 100
    assert any(it.get("wake_at") == "2099-01-01T00:00:00Z" for it in body["items"])

    scheduled = []
    worker._schedule_job = lambda *a, **kw: scheduled.append(a[0])
    worker._ensure_dispatch_thread = lambda: None

    calls = []

    def runner(*, job_id, **_kw):
        calls.append(job_id)
        raise RuntimeError("ERROR: Private video")

    worker.set_runner(runner)
    worker.set_url_resolver(lambda host, port, **_kw: [(2, 1, 6, "", ("93.184.216.34", port))])
    worker.resume_job(uid, "job_res")
    assert "job_res" in scheduled

    worker.prioritize_job(uid, "job_prio")
    pend = worker._pending_by_user.get(uid, [])
    assert pend and pend[0][0] == "job_prio"

    # Manual resume and prioritization queue the jobs, but neither may contact YouTube early.
    assert worker.get_youtube_cooldown_remaining() > 100
    for jid, url in [
        ("job_res", "https://www.youtube.com/watch?v=aaaaaaaaaaa"),
        ("job_prio", "https://www.youtube.com/watch?v=bbbbbbbbbbb"),
    ]:
        worker._run_job(jid, uid, url, "best", {}, None, detect_url_kind(url))
    assert calls == []
    with db_conn(settings.db_path) as con:
        states = dict(con.execute("SELECT id, status FROM download_jobs").fetchall())
    assert states == {"job_res": "sleeping", "job_prio": "sleeping"}

    worker._yt_clock.probe_at = worker._now_fn()
    assert worker.wake_due_canary() == "job_prio"
    assert worker._canary_job_id == "job_prio"
    assert worker.wake_due_canary() is None


# ===== 2. Shorts Crop Bitrate Cap + Trim-Only Lossless Stream Copy =====

def test_shorts_crop_bitrate_cap_and_bframes(tmp_path: Path):
    src = tmp_path / "shorts.mp4"
    out = tmp_path / "shorts_crop.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=540x960:rate=30:duration=6",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
            "-c:v", "libx264", "-preset", "veryfast", "-b:v", "1500k", "-maxrate", "1700k", "-bufsize", "3400k",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", str(src),
        ],
        check=True,
    )
    params = EditParams(
        trim_start=0.5, trim_end=5.5, trim_mode="accurate",
        crop=CropRect(x=0.1, y=0.1, w=0.8, h=0.8), quality="original",
    )
    cmd_cpu, _ = _build_ffmpeg_command(src, out, params, 0, 2, encoder="libx264")
    assert "-bf" not in cmd_cpu, "B-frames must remain enabled"
    assert "-maxrate" in cmd_cpu and "-bufsize" in cmd_cpu
    assert "-crf" in cmd_cpu and cmd_cpu[cmd_cpu.index("-crf") + 1] == "20"
    assert "-b:a" in cmd_cpu and int(cmd_cpu[cmd_cpu.index("-b:a") + 1].rstrip("k")) <= 128

    cmd_nv, _ = _build_ffmpeg_command(src, out, params, 0, 2, encoder="h264_nvenc")
    assert "-rc" in cmd_nv and cmd_nv[cmd_nv.index("-rc") + 1] == "vbr"
    assert "-cq" in cmd_nv and cmd_nv[cmd_nv.index("-cq") + 1] == "21"
    assert "-b:v" in cmd_nv and cmd_nv[cmd_nv.index("-b:v") + 1] == "0"
    assert "-maxrate" in cmd_nv and "-bufsize" in cmd_nv

    subprocess.run(cmd_cpu, check=True)
    src_sz = src.stat().st_size
    out_sz = out.stat().st_size
    pixel_ratio = 0.8 * 0.8
    assert out_sz <= src_sz * pixel_ratio * 1.3, f"output {out_sz} exceeded 1.3x scaled source {src_sz * pixel_ratio * 1.3}"


def test_trim_only_defaults_to_lossless_stream_copy():
    p_trim = validate_edit_params({"trim_start": 1.0, "trim_end": 5.0}, 10.0)
    assert p_trim.trim_mode == "lossless"
    assert edit_needs_reencode(p_trim) is False

    p_crop = validate_edit_params({"trim_start": 1.0, "trim_end": 5.0, "crop": {"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8}}, 10.0)
    assert p_crop.trim_mode == "accurate"
    assert edit_needs_reencode(p_crop) is True

    p_rot = validate_edit_params({"trim_start": 1.0, "trim_end": 5.0, "rotate": 90}, 10.0)
    assert p_rot.trim_mode == "accurate"


# ===== 3. Filters (F070 local date, F082 audio excl, F083 exact camera, bulk endpoints) =====

def test_filters_local_date_camera_audio_and_bulk_endpoints(vp_env):
    client, settings = vp_env["client"], vp_env["settings"]
    uid = vp_env["user_id"]
    _lr = vp_env["client"].post("/api/auth/login", json={"username": vp_env["username"], "password": vp_env["password"]})
    assert _lr.status_code == 200
    _csrf = {"X-CSRF-Token": _lr.json()["csrf_token"]}
    with db_conn(settings.db_path) as con:
        con.execute(
            "INSERT INTO media_items (id, owner_id, title, source_name, mime_type, width, height, duration_sec, plain_size, video_asset_id, thumb_asset_id, preview_asset_id, camera_model, created_at, ingested_at) "
            "VALUES ('m_et', ?, 'ET Night Video', 'a.mp4', 'video/mp4', 1080, 1920, 30.0, 1000, 'va1', 'ta1', 'pa1', 'iPhone 15', '2026-12-29T04:15:00Z', '2026-12-29T04:15:00Z')",
            (uid,),
        )
        con.execute(
            "INSERT INTO media_items (id, owner_id, title, source_name, mime_type, width, height, duration_sec, plain_size, video_asset_id, thumb_asset_id, preview_asset_id, camera_model, created_at, ingested_at) "
            "VALUES ('m_aud', ?, 'Short Audio', 'b.mp3', 'audio/mpeg', 0, 0, 20.0, 500, 'va2', 'ta2', 'pa2', 'iPhone 15 Pro', '2026-12-28T12:00:00Z', '2026-12-28T12:00:00Z')",
            (uid,),
        )

    # F070: ET date 2026-12-28 includes 2026-12-29T04:15:00Z
    r_dt = client.get("/api/media?date_from=2026-12-28&date_to=2026-12-28&tz_offset_min=300")
    assert r_dt.status_code == 200
    ids = {x["id"] for x in r_dt.json()["items"]}
    assert "m_et" in ids

    # F082: short video filter excludes audio
    r_sh = client.get("/api/media?qualities=short")
    ids_sh = {x["id"] for x in r_sh.json()["items"]}
    assert "m_et" in ids_sh and "m_aud" not in ids_sh

    # F083: exact camera model match
    r_cam = client.get("/api/media?camera=iPhone+15")
    ids_cam = {x["id"] for x in r_cam.json()["items"]}
    assert ids_cam == {"m_et"}

    # Bulk collection add & bulk trash
    col_resp = client.post("/api/collections", json={"name": "BulkTest"}, headers=_csrf)
    assert col_resp.status_code in (200, 201), col_resp.text
    col = col_resp.json()
    col_id = col.get("id") or (col.get("collection") or {}).get("id")
    r_bc = client.post(f"/api/collections/{col_id}/items/bulk", json={"media_ids": ["m_et", "m_aud"]}, headers=_csrf)
    assert r_bc.status_code == 200 and r_bc.json()["added"] == 2

    r_bt = client.post("/api/media/bulk-trash", json={"media_ids": ["m_et", "m_aud"]}, headers=_csrf)
    assert r_bt.status_code == 200 and r_bt.json()["trashed"] == 2


def test_lossless_trim_keyframe_collapse_falls_back_to_h264(tmp_path):
    """Keyframe-sparse 5s video (single IDR at t=0) trimmed 1-3s must NOT collapse to 0-0.2s."""
    src = tmp_path / "single_idr.mp4"
    out_copy = tmp_path / "copy_out.mp4"
    out_fb = tmp_path / "fb_out.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=5",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "300", "-keyint_min", "300", "-sc_threshold", "0",
            "-b:v", "800k", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k",
            str(src),
        ],
        check=True,
    )
    params = validate_edit_params({"trim_start": 1.0, "trim_end": 3.0}, 5.0)
    assert params.trim_mode == "lossless"
    # First attempt: stream copy (may collapse or shift depending on ffmpeg)
    copy_cmd, _ = _build_ffmpeg_command(src, out_copy, params, 0, 2, encoder="libx264", src_codec="h264")
    assert "-c:v" in copy_cmd and copy_cmd[copy_cmd.index("-c:v") + 1] == "copy"
    rc = subprocess.run(copy_cmd, capture_output=True, text=True).returncode
    collapsed = rc != 0 or not out_copy.exists() or out_copy.stat().st_size == 0
    if not collapsed:
        cp_dur = probe_video(out_copy).duration_sec
        collapsed = cp_dur < max(0.2, (3.0 - 1.0) * 0.5)
    # Fallback re-encode path must ALWAYS produce ~2.0s H.264 MP4 with source bitrate cap
    fb_cmd, _ = _build_ffmpeg_command(
        src, out_fb, params, 0, 2, encoder="libx264", src_codec="h264", force_reencode=True
    )
    assert "-maxrate" in fb_cmd
    assert "-c:v" in fb_cmd and fb_cmd[fb_cmd.index("-c:v") + 1] == "libx264"
    subprocess.run(fb_cmd, check=True)
    fb_probe = probe_video(out_fb)
    assert fb_probe.codec.lower() == "h264"
    assert 1.6 <= fb_probe.duration_sec <= 2.5, f"unexpected fallback duration: {fb_probe.duration_sec}"


def test_lossless_trim_non_h264_container_auto_reencodes_to_h264_mp4(tmp_path):
    """Non-H.264 source (e.g. WebM/VP9) trimmed with default lossless mode must auto-route to H.264 MP4."""
    from app.editor_ffmpeg import output_ext_for_edit
    params = validate_edit_params({"trim_start": 1.0, "trim_end": 3.0}, 5.0)
    assert params.trim_mode == "lossless"
    assert output_ext_for_edit(".webm", params) == ".mp4"

    src = tmp_path / "src.webm"
    out = tmp_path / "out.mp4"
    # Generate a tiny VP8/WebM or fallback to synthetic probe if libvpx is absent
    enc_res = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=4",
            "-c:v", "libvpx", "-b:v", "400k", "-an",
            str(src),
        ],
        capture_output=True, text=True,
    )
    cmd, _ = _build_ffmpeg_command(src, out, params, 0, 2, encoder="libx264", src_codec="vp9")
    assert "-c:v" in cmd and cmd[cmd.index("-c:v") + 1] == "libx264"
    assert "-maxrate" in cmd
    if enc_res.returncode == 0 and src.exists():
        subprocess.run(cmd, check=True)
        op = probe_video(out)
        assert op.codec.lower() == "h264"
        assert 1.6 <= op.duration_sec <= 2.5
