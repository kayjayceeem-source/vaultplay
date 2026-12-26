"""KeepPlay v1.1.0 tests: I1-I4 fixes, Editing Studio API/FFmpeg/Pillow render, SSRF guard, lazy load."""

from __future__ import annotations

import json
import socket
import subprocess
import time
from pathlib import Path

import pytest
from PIL import Image

from app import audio_extract
from app.auth import create_user
from app.db import db_conn
from app.studio_render import render_studio_project, render_subtitle_png
from app.studio_youtube import StudioYouTubeError, validate_youtube_url
from tests.conftest import login_client, make_synthetic_video


def _make_video(out_path: Path, *, width: int = 320, height: int = 180, duration: float = 2.0, freq: int = 440, color: str = "blue") -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c={color}:s={width}x{height}:r=24:d={duration}",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", "-shortest",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return out_path


def _make_audio(out_path: Path, duration: float = 3.0, freq: int = 660) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={duration}",
            "-c:a", "aac", "-b:a", "128k",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return out_path


def _make_photo(out_path: Path, size: tuple[int, int] = (480, 320), color: tuple[int, int, int] = (30, 140, 210)) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    img.save(out_path, format="PNG")
    return out_path


def _upload(client, csrf: str, path: Path) -> str:
    with path.open("rb") as fh:
        resp = client.post(
            "/api/media/upload",
            files={"file": (path.name, fh, "application/octet-stream")},
            headers={"X-CSRF-Token": csrf},
        )
    assert resp.status_code in (200, 201), resp.text
    d = resp.json()
    return d.get("id") or d.get("media_id") or d["item"]["id"]


@pytest.fixture()
def client(vp_env):
    return vp_env["client"]


def _poll_studio_job(client, job_id: str, timeout_sec: float = 45.0) -> dict:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        r = client.get(f"/api/v1/studio/jobs/{job_id}")
        assert r.status_code == 200, r.text
        data = r.json()
        if data["status"] in ("done", "failed"):
            return data
        time.sleep(0.15)
    raise AssertionError(f"Studio job {job_id} timed out")


# ===== I1-I4 Regression Tests =====

def test_i1_thumb_cache_evicted_on_poster_and_photo_overwrite(client, tmp_path):
    csrf = login_client(client)
    vid = _make_video(tmp_path / "i1.mp4", duration=2.0)
    mid = _upload(client, csrf, vid)

    # Warm LRU cache
    r1 = client.get(f"/api/media/{mid}/thumb", headers={"Accept": "image/webp"})
    assert r1.status_code == 200
    with db_conn(client.app.state.settings.db_path) as con:
        row = con.execute("SELECT owner_id, thumb_asset_id FROM media_items WHERE id = ?", (mid,)).fetchone()
    owner_id, old_thumb = int(row["owner_id"]), str(row["thumb_asset_id"])
    tcache = client.app.state.thumb_cache
    assert tcache.get(owner_id, old_thumb, "webp") is not None

    # Replace poster -> old thumb_asset_id must be evicted from LRU
    rp = client.post(f"/api/v1/media/{mid}/poster", json={"at_sec": 0.5}, headers={"X-CSRF-Token": csrf})
    assert rp.status_code == 200, rp.text
    assert tcache.get(owner_id, old_thumb, "webp") is None
    assert tcache.get(owner_id, old_thumb, "orig") is None

    # Photo overwrite also evicts stale thumb
    ph = _make_photo(tmp_path / "i1.png")
    pid = _upload(client, csrf, ph)
    assert client.get(f"/api/media/{pid}/thumb").status_code == 200
    with db_conn(client.app.state.settings.db_path) as con:
        prow = con.execute("SELECT thumb_asset_id FROM media_items WHERE id = ?", (pid,)).fetchone()
    old_pthumb = str(prow["thumb_asset_id"])
    assert tcache.get(owner_id, old_pthumb, "orig") is not None

    rpe = client.post(
        f"/api/v1/media/{pid}/edit-photo",
        json={"rotate": 90, "save_mode": "overwrite"},
        headers={"X-CSRF-Token": csrf},
    )
    assert rpe.status_code == 200, rpe.text
    assert tcache.get(owner_id, old_pthumb, "orig") is None


def test_i2_weak_etag_and_wildcard_if_none_match(client, tmp_path):
    csrf = login_client(client)
    ph = _make_photo(tmp_path / "i2.png")
    pid = _upload(client, csrf, ph)

    r1 = client.get(f"/api/media/{pid}/thumb", headers={"Accept": "image/webp"})
    assert r1.status_code == 200
    etag = r1.headers["etag"]

    # Weak ETag W/"..." returns 304
    r_weak = client.get(
        f"/api/media/{pid}/thumb",
        headers={"Accept": "image/webp", "If-None-Match": f"W/{etag}"},
    )
    assert r_weak.status_code == 304

    # Wildcard * returns 304
    r_star = client.get(
        f"/api/media/{pid}/thumb",
        headers={"Accept": "image/webp", "If-None-Match": "*"},
    )
    assert r_star.status_code == 304


def test_i3_global_extract_slot_timeout_returns_429(client, tmp_path, monkeypatch):
    csrf = login_client(client)
    vid = _make_video(tmp_path / "i3.mp4", duration=2.0)
    mid = _upload(client, csrf, vid)

    # Exhaust both global extract slots and shrink wait timeout
    monkeypatch.setattr(audio_extract, "AUDIO_EXTRACT_SLOT_TIMEOUT_SEC", 0.05)
    assert audio_extract.AUDIO_EXTRACT_SLOTS.acquire(blocking=False)
    assert audio_extract.AUDIO_EXTRACT_SLOTS.acquire(blocking=False)
    try:
        r = client.post(
            f"/api/v1/media/{mid}/extract-audio",
            json={"format": "m4a", "mode": "save"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r.status_code == 429, r.text
    finally:
        audio_extract.AUDIO_EXTRACT_SLOTS.release()
        audio_extract.AUDIO_EXTRACT_SLOTS.release()


def test_i4_session_gen_guard_present_in_static_js():
    static_dir = Path(__file__).resolve().parents[1] / "app" / "static"
    api_js = (static_dir / "api.js").read_text(encoding="utf-8")
    ev_js = (static_dir / "editor-video.js").read_text(encoding="utf-8")
    ea_js = (static_dir / "editor-audio.js").read_text(encoding="utf-8")
    app_js = (static_dir / "app.js").read_text(encoding="utf-8")
    assert "getSessionGen" in api_js and "bumpSessionGen" in api_js
    assert "sessionGen !== startGen" in api_js
    assert "getSessionGen() !== startGen" in ev_js
    assert "getSessionGen() !== startGen" in ea_js
    assert "bumpSessionGen()" in app_js


# ===== Version & Lazy-Load Manifest =====

def test_v110_version_and_zero_initial_studio_assets(client):
    h = client.get("/healthz")
    assert h.status_code == 200
    assert h.json()["version"] == "1.1.0.1"

    html = client.get("/").text
    assert "studio.js" not in html
    assert "studio.css" not in html
    assert "wavesurfer" not in html


# ===== Studio API Validation, Ownership & Draft Isolation =====

def test_studio_validation_422_and_ownership_404(client, tmp_path):
    csrf = login_client(client)
    vid = _make_video(tmp_path / "val.mp4", duration=2.0)
    mid = _upload(client, csrf, vid)

    # NaN / Inf rejected with 422
    r_nan = client.post(
        "/api/v1/studio/render",
        content='{"title":"t","clips":[{"media_id":"' + mid + '","speed":NaN}]}',
        headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
    )
    assert r_nan.status_code == 422

    # Invalid enum rejected with 422
    r_enum = client.post(
        "/api/v1/studio/render",
        json={"title": "t", "clips": [{"media_id": mid, "transition": "wipe_star"}]},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_enum.status_code == 422

    # > 50 clips rejected with 422
    r_many = client.post(
        "/api/v1/studio/render",
        json={"title": "t", "clips": [{"media_id": mid} for _ in range(51)]},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_many.status_code == 422

    # Trashed media rejected with 404
    client.delete(f"/api/media/{mid}", headers={"X-CSRF-Token": csrf})
    r_trash = client.post(
        "/api/v1/studio/render",
        json={"title": "t", "clips": [{"media_id": mid}]},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_trash.status_code == 404

    # Cross-user ownership rejected with 404
    vid2 = _make_video(tmp_path / "val2.mp4", duration=2.0)
    mid2 = _upload(client, csrf, vid2)
    create_user(client.app.state.settings.db_path, "bob_studio", "BobPass1234!", is_admin=False)
    csrf_bob = login_client(client, username="bob_studio", password="BobPass1234!")
    r_other = client.post(
        "/api/v1/studio/render",
        json={"title": "steal", "clips": [{"media_id": mid2}]},
        headers={"X-CSRF-Token": csrf_bob},
    )
    assert r_other.status_code == 404


def test_studio_draft_user_isolation(client):
    csrf_a = login_client(client)
    r_put = client.put(
        "/api/v1/studio/draft",
        json={"draft": {"title": "Alice Draft", "clips": []}},
        headers={"X-CSRF-Token": csrf_a},
    )
    assert r_put.status_code == 200
    assert client.get("/api/v1/studio/draft").json()["draft"]["title"] == "Alice Draft"

    create_user(client.app.state.settings.db_path, "bob_draft", "BobPass1234!", is_admin=False)
    login_client(client, username="bob_draft", password="BobPass1234!")
    assert client.get("/api/v1/studio/draft").json()["draft"] is None


# ===== YouTube URL Validator & SSRF Tests =====

@pytest.mark.parametrize(
    "bad_url",
    [
        "http://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://evil.example.com/watch?v=dQw4w9WgXcQ",
        "https://vimeo.com/123456",
        "https://user:pass@www.youtube.com/watch?v=123",
        "https://www.youtube.com:8443/watch?v=123",
        "file:///etc/passwd",
    ],
)
def test_youtube_url_validator_blocks_bad_schemes_and_hosts(bad_url):
    with pytest.raises(StudioYouTubeError):
        validate_youtube_url(bad_url)


@pytest.mark.parametrize(
    "forbidden_ip",
    [
        "127.0.0.1",
        "::1",
        "192.168.1.50",
        "10.0.0.5",
        "100.64.0.1",
        "100.97.16.43",
        "::ffff:127.0.0.1",
        "::ffff:100.64.0.1",
    ],
)
def test_youtube_url_validator_blocks_ssrf_non_global_ips(forbidden_ip):
    def fake_resolver(_host, _port, type=0):
        return [(socket.AF_INET6 if ":" in forbidden_ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (forbidden_ip, 443))]

    with pytest.raises(StudioYouTubeError):
        validate_youtube_url("https://youtu.be/dQw4w9WgXcQ", resolver=fake_resolver)


def test_youtube_url_validator_accepts_public_youtube():
    def pub_resolver(_host, _port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("142.250.190.78", 443))]

    out = validate_youtube_url("https://youtu.be/dQw4w9WgXcQ", resolver=pub_resolver)
    assert out == "https://youtu.be/dQw4w9WgXcQ"


# ===== Real FFmpeg + Pillow End-to-End Render Tests =====

def test_studio_render_korean_subtitle_photo_transitions_ducking_blur_and_letterbox(tmp_path):
    v_land = _make_video(tmp_path / "land.mp4", width=640, height=360, duration=2.0, freq=440, color="navy")
    v_port = _make_video(tmp_path / "port.mp4", width=360, height=640, duration=2.0, freq=520, color="darkgreen")
    photo = _make_photo(tmp_path / "slide.png", size=(480, 320), color=(210, 90, 40))
    bgm = _make_audio(tmp_path / "bgm.m4a", duration=6.0, freq=260)

    # Verify Pillow Korean subtitle PNG generates non-empty transparent RGBA image
    sub_png = tmp_path / "sub_check.png"
    render_subtitle_png(
        text="2026년 가족 여행",
        canvas_w=1280,
        canvas_h=720,
        position="bottom",
        size="large",
        out_path=sub_png,
    )
    im = Image.open(sub_png)
    assert im.mode == "RGBA" and im.size == (1280, 720)
    assert im.getbbox() is not None  # subtitle pill & text actually drawn

    # 1) Full pipeline with blur-pad, crossfade + fade_black, photo (gentle zoom), Korean subtitle, audio fade + BGM ducking
    work_blur = tmp_path / "work_blur"
    work_blur.mkdir()
    out_blur = tmp_path / "out_blur.mp4"
    ver_blur = render_studio_project(
        clips=[
            {
                "path": str(v_land),
                "is_image": False,
                "in_sec": 0.0,
                "out_sec": 2.0,
                "speed": 1.0,
                "volume": 1.0,
                "muted": False,
                "transition": "crossfade",
                "transition_duration": 0.5,
                "subtitle": {"text": "2026년 가족 여행", "position": "bottom", "size": "large"},
            },
            {
                "path": str(photo),
                "is_image": True,
                "photo_duration": 2.0,
                "gentle_zoom": True,
                "transition": "fade_black",
                "transition_duration": 0.5,
                "subtitle": {"text": "사진 슬라이드", "position": "top", "size": "medium"},
            },
            {
                "path": str(v_port),
                "is_image": False,
                "in_sec": 0.0,
                "out_sec": 2.0,
                "speed": 1.0,
                "volume": 1.0,
                "muted": False,
                "transition": "cut",
                "transition_duration": 0.0,
                "subtitle": None,
            },
        ],
        audio_clips=[
            {
                "path": str(bgm),
                "in_sec": 0.0,
                "out_sec": 5.5,
                "volume": 0.7,
                "muted": False,
                "fade_in": 0.5,
                "fade_out": 0.8,
                "transition": "cut",
                "transition_duration": 0.0,
            }
        ],
        aspect_ratio="16:9",
        fill_mode="blur",
        bgm_ducking=True,
        original_volume=1.0,
        bgm_volume=0.8,
        quality="standard",
        work_dir=work_blur,
        out_path=out_blur,
    )
    assert ver_blur.width == 1280 and ver_blur.height == 720
    assert abs(ver_blur.duration_sec - 5.0) <= 0.35  # 2 + 2 + 2 - 0.5 - 0.5 = 5.0s
    assert ver_blur.audio_codec == "aac"

    # 2) Portrait + landscape with letterbox fill_mode
    work_lb = tmp_path / "work_lb"
    work_lb.mkdir()
    out_lb = tmp_path / "out_lb.mp4"
    ver_lb = render_studio_project(
        clips=[
            {"path": str(v_port), "is_image": False, "in_sec": 0.0, "out_sec": 1.5, "speed": 1.0, "volume": 1.0, "muted": False, "transition": "cut", "transition_duration": 0.0},
            {"path": str(v_land), "is_image": False, "in_sec": 0.0, "out_sec": 1.5, "speed": 1.0, "volume": 1.0, "muted": False, "transition": "cut", "transition_duration": 0.0},
        ],
        audio_clips=[],
        aspect_ratio="16:9",
        fill_mode="letterbox",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.8,
        quality="standard",
        work_dir=work_lb,
        out_path=out_lb,
    )
    assert ver_lb.width == 1280 and ver_lb.height == 720
    assert abs(ver_lb.duration_sec - 3.0) <= 0.35


def test_studio_api_end_to_end_save_encrypted_and_zero_temp_leaks(client, tmp_path):
    csrf = login_client(client)
    v1 = _make_video(tmp_path / "e2e_v1.mp4", width=320, height=180, duration=2.0, color="navy")
    p1 = _make_photo(tmp_path / "e2e_p1.png", size=(320, 180))
    a1 = _make_audio(tmp_path / "e2e_a1.m4a", duration=4.0)

    mid_v = _upload(client, csrf, v1)
    mid_p = _upload(client, csrf, p1)
    mid_a = _upload(client, csrf, a1)

    t0 = time.monotonic()
    r = client.post(
        "/api/v1/studio/render",
        json={
            "title": "가족 여행 완성본",
            "clips": [
                {
                    "media_id": mid_v,
                    "in_sec": 0.0,
                    "out_sec": 2.0,
                    "speed": 1.0,
                    "transition": "crossfade",
                    "transition_duration": 0.5,
                    "subtitle": {"text": "2026년 가족 여행", "position": "bottom", "size": "medium"},
                },
                {
                    "media_id": mid_p,
                    "photo_duration": 2.0,
                    "gentle_zoom": False,
                    "transition": "cut",
                },
            ],
            "audio_clips": [
                {
                    "media_id": mid_a,
                    "in_sec": 0.0,
                    "out_sec": 3.5,
                    "fade_in": 0.5,
                    "fade_out": 0.5,
                }
            ],
            "aspect_ratio": "16:9",
            "fill_mode": "blur",
            "bgm_ducking": True,
            "mode": "save",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    done = _poll_studio_job(client, job_id)
    elapsed = time.monotonic() - t0
    assert done["status"] == "done", done
    assert done["result_media"] is not None
    assert done["result_media"]["title"] == "가족 여행 완성본"
    assert done["result_media"]["width"] == 1280
    assert done["result_media"]["height"] == 720
    assert elapsed < 30.0

    # Verify encrypted media item streams cleanly via Library
    new_id = done["result_media"]["id"]
    rs = client.get(f"/api/media/{new_id}/stream", headers={"Range": "bytes=0-1023"})
    assert rs.status_code in (200, 206)
    assert len(rs.content) > 0

    # Verify zero leftover vp-studio-* temp directories
    tmp_dir = client.app.state.settings.tmp_dir
    leftovers = list(tmp_dir.glob("vp-studio-*")) if tmp_dir.exists() else []
    assert leftovers == [], f"Leftover temp dirs: {leftovers}"


def test_studio_concurrency_cap_returns_429(client, tmp_path):
    from app.studio import StudioJob

    csrf = login_client(client)
    v1 = _make_video(tmp_path / "cap.mp4", duration=1.5)
    mid = _upload(client, csrf, v1)
    with db_conn(client.app.state.settings.db_path) as con:
        uid = int(con.execute("SELECT owner_id FROM media_items WHERE id = ?", (mid,)).fetchone()["owner_id"])

    worker = client.app.state.studio_worker
    with worker._lock:
        worker._jobs["fake1"] = StudioJob(job_id="fake1", owner_id=uid, title="a", mode="save", status="running")
        worker._jobs["fake2"] = StudioJob(job_id="fake2", owner_id=uid, title="b", mode="save", status="queued")
    try:
        r = client.post(
            "/api/v1/studio/render",
            json={"title": "overcap", "clips": [{"media_id": mid}]},
            headers={"X-CSRF-Token": csrf},
        )
        assert r.status_code == 429, r.text
    finally:
        with worker._lock:
            worker._jobs.pop("fake1", None)
            worker._jobs.pop("fake2", None)
