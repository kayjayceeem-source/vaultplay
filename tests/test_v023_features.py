"""Unit & API tests for VaultPlay v0.2.3 features and regressions."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from app import __version__
from app.editor import NVENC_PROBE_HEIGHT, NVENC_PROBE_WIDTH, _nvenc_probe_cmd, serialize_edit_job
from app.ingest import encrypt_and_register_video
from tests.conftest import login_client, make_synthetic_video


def _register(vp_env, path: Path) -> str:
    return encrypt_and_register_video(
        settings=vp_env["settings"],
        master_key=vp_env["master_key"],
        owner_id=vp_env["user_id"],
        src_path=path,
        source_name=path.name,
        file_size=path.stat().st_size,
        sha256_hex=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def test_version_and_nvenc_probe_dimensions(vp_env):
    assert __version__ == (Path(__file__).resolve().parent.parent / "VERSION").read_text().strip()
    r = vp_env["client"].get("/healthz")
    assert r.status_code == 200
    assert r.json()["version"] == __version__

    # NVENC rejects tiny frames (<145px like 64x64); probe must be >= 256x256
    assert NVENC_PROBE_WIDTH >= 256
    assert NVENC_PROBE_HEIGHT >= 256
    cmd = _nvenc_probe_cmd()
    joined = " ".join(cmd)
    m = re.search(r"s=(\d+)x(\d+)", joined)
    assert m is not None, f"Missing size in probe command: {joined}"
    assert int(m.group(1)) >= 256 and int(m.group(2)) >= 256
    assert "h264_nvenc" in cmd


def test_portrait_9_16_filter_and_keywords_api(vp_env, tmp_path):
    client = vp_env["client"]
    login_client(client)

    v_portrait = make_synthetic_video(tmp_path / "sunset_trip #shorts #travel.mp4", duration_sec=2, width=180, height=320)
    v_land1 = make_synthetic_video(tmp_path / "mountain_hike #travel #vlog.mp4", duration_sec=2, width=320, height=180)
    v_land2 = make_synthetic_video(tmp_path / "ocean_drive #vlog.mp4", duration_sec=2, width=320, height=180, freq=660)

    mid_p = _register(vp_env, v_portrait)
    mid_l1 = _register(vp_env, v_land1)
    mid_l2 = _register(vp_env, v_land2)
    assert mid_p and mid_l1 and mid_l2

    # 9:16 portrait filter returns ONLY portrait video
    r_port = client.get("/api/media?aspect=portrait")
    assert r_port.status_code == 200
    port_ids = [it["id"] for it in r_port.json()["items"]]
    assert port_ids == [mid_p]

    # Landscape filter returns ONLY landscape videos
    r_land = client.get("/api/media?aspect=landscape")
    assert r_land.status_code == 200
    land_ids = {it["id"] for it in r_land.json()["items"]}
    assert land_ids == {mid_l1, mid_l2}

    # Keywords API extracts #hashtags cleanly
    r_kw = client.get("/api/keywords")
    assert r_kw.status_code == 200
    labels = [it["label"].lower() for it in r_kw.json()["items"]]
    assert "#travel" in labels
    assert "#vlog" in labels
    assert "#shorts" in labels


def test_edit_job_serialization_summary_and_duration():
    row = {
        "id": "job-1",
        "source_media_id": "m1",
        "result_media_id": "m2",
        "save_mode": "copy",
        "params_json": '{"trim_start": 5, "trim_end": 20, "rotate": 90, "mute": true, "quality": "high"}',
        "status": "done",
        "progress": 100,
        "error": "",
        "source_title": "원본 영상",
        "result_title": "편집 영상",
        "created_at": "2026-12-25T10:00:00+00:00",
        "updated_at": "2026-12-25T10:00:12.500000+00:00",
    }
    data = serialize_edit_job(row)
    assert "구간 0:05–0:20" in data["summary"]
    assert "90° 회전" in data["summary"]
    assert "음소거" in data["summary"]
    assert "고화질" in data["summary"]
    assert "사본 저장" in data["summary"]
    assert data["duration_ms"] == 12500


def test_v023_frontend_invariants(vp_env):
    html = vp_env["client"].get("/").text
    # No 시청 기록 or 이어보기 clutter
    assert "시청 기록" not in html
    assert "이어보기" not in html
    # No inline <script> (strict CSP) and theme-init.js loads before first paint
    assert "<script>" not in html
    assert f"/static/theme-init.js?v={__version__}-" in html
    # No floating X close button or playback minimize button on Quick Look sheet
    assert "qlVideoMinBtn" not in html
    assert "qlCloseBtn" not in html
    # Separate Notes & Frames buttons exist
    assert 'id="qlNotesBtn"' in html
    assert 'id="qlFramesBtn"' in html
    # LF 10 color theme swatches exist
    for accent in ("blue", "teal", "green", "lime", "yellow", "orange", "pink", "magenta", "purple", "black"):
        assert f'data-accent-pick="{accent}"' in html


def test_media_aspect_rejects_unknown_values(vp_env):
    """L1: aspect accepts only portrait/landscape (or empty); anything else is 422."""
    client = vp_env["client"]
    login_client(client)

    assert client.get("/api/media?aspect=invalid").status_code == 422
    assert client.get("/api/media", params={"aspect": "' OR 1=1--"}).status_code == 422
    assert client.get("/api/media?aspect=9:16").status_code == 422

    assert client.get("/api/media?aspect=portrait").status_code == 200
    assert client.get("/api/media?aspect=landscape").status_code == 200
    assert client.get("/api/media?aspect=").status_code == 200
    assert client.get("/api/media").status_code == 200


def test_stream_quality_values_and_quicklook_requests(vp_env, tmp_path):
    """v0.2.3.1 regression: Quick Look must request quality=proxy/original, never quality=720p (422)."""
    from app.proxy import generate_proxy_for_media

    settings = vp_env["settings"]
    src = make_synthetic_video(tmp_path / "hd_source.mp4", duration_sec=3, width=1920, height=1080)
    mid = _register(vp_env, src)
    assert generate_proxy_for_media(settings, vp_env["master_key"], mid) == "done"

    client = vp_env["client"]
    login_client(client)
    item = client.get(f"/api/media/{mid}")
    assert item.status_code == 200 and item.json()["has_proxy"] is True

    proxy = client.get(f"/api/media/{mid}/stream?quality=proxy")
    assert proxy.status_code in (200, 206), proxy.status_code
    assert proxy.headers.get("x-vp-stream-source") == "proxy"
    original = client.get(f"/api/media/{mid}/stream?quality=original")
    assert original.status_code in (200, 206), original.status_code
    assert original.headers.get("x-vp-stream-source") != "proxy"
    ranged = client.get(f"/api/media/{mid}/stream?quality=proxy", headers={"Range": "bytes=0-99"})
    assert ranged.status_code == 206
    assert client.get(f"/api/media/{mid}/stream?quality=720p").status_code == 422

    static_dir = Path(__file__).resolve().parents[1] / "app" / "static"
    offenders = [p.name for p in static_dir.rglob("*") if p.is_file() and "quality=720p" in p.read_text(errors="ignore")]
    assert offenders == [], offenders
    quicklook = (static_dir / "quicklook.js").read_text()
    assert '"?quality=proxy"' in quicklook
    assert '"?quality=original"' in quicklook
