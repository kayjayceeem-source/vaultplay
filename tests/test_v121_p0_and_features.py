from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import init_db, open_connection
from app.main import create_app
from app.ram_staging import make_studio_export_staging_dir
from app.studio_render import (
    _has_clip_transform,
    _is_keyframe_aligned,
    render_studio_project,
    render_text_overlay_png,
    resolve_canvas,
)
from collections import OrderedDict
from app.studio_warmup import StudioWarmupCache, WarmupEntry, compute_segment_key, media_version_token


def _make_video(path: Path, duration: float = 2.0, color: str = "blue", size: str = "320x240", gop: int = 24) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f", "lavfi", "-i", f"color=c={color}:s={size}:d={duration}:r=24",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-c:v", "libx264", "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
            str(path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _make_png(path: Path, size: tuple[int, int] = (96, 96), color: tuple[int, int, int, int] = (220, 40, 80, 255)) -> None:
    from PIL import Image
    img = Image.new("RGBA", size, color)
    img.save(path, format="PNG")


@pytest.fixture()
def v121_env(vp_env, tmp_path: Path):
    from tests.conftest import login_client
    client = TestClient(vp_env["app"])
    csrf = login_client(client)
    headers = {"X-CSRF-Token": csrf}
    return vp_env["app"], client, vp_env["settings"], headers, tmp_path


def test_resolution_presets_and_aspect_ratios():
    assert resolve_canvas("16:9", "standard", 1920, 1080, resolution="original") == (1920, 1080)
    assert resolve_canvas("auto", "standard", 1280, 720, resolution="original") == (1280, 720)
    assert resolve_canvas("16:9", "standard", 1920, 1080, resolution="720p") == (1280, 720)
    assert resolve_canvas("16:9", "standard", 1280, 720, resolution="1080p") == (1920, 1080)
    assert resolve_canvas("16:9", "standard", 1280, 720, resolution="4k") == (3840, 2160)
    assert resolve_canvas("9:16", "standard", 1920, 1080, resolution="720p") == (720, 1280)
    assert resolve_canvas("1:1", "standard", 1920, 1080, resolution="720p") == (720, 720)
    assert resolve_canvas("4:3", "standard", 1920, 1080, resolution="720p") == (960, 720)


def test_keyframe_alignment_gate(tmp_path: Path):
    vid = tmp_path / "kf.mp4"
    _make_video(vid, duration=2.5, gop=24)  # keyframes at 0.0, 1.0, 2.0
    assert _is_keyframe_aligned(vid, 0.0) is True
    assert _is_keyframe_aligned(vid, 1.0) is True
    assert _is_keyframe_aligned(vid, 0.5) is False  # mid-GOP must NOT stream-copy!


def test_single_clip_prerender_cache_hit_uses_shutil_copy2(tmp_path: Path):
    src = tmp_path / "src.mp4"
    seg = tmp_path / "seg.mp4"
    out = tmp_path / "out.mp4"
    _make_video(src, duration=1.5)
    shutil.copy2(src, seg)
    # Single clip with prerendered_path must succeed via shutil.copy2 (previously NameError!)
    wd = tmp_path / "w1"
    wd.mkdir()
    render_studio_project(
        clips=[{
            "media_id": "m1",
            "kind": "video",
            "path": src,
            "prerendered_path": seg,
            "in_sec": 0.0,
            "out_sec": 1.5,
            "duration_sec": 1.5,
            "volume": 1.0,
            "speed": 1.0,
            "transition": "cut",
            "transition_duration": 0.0,
        }],
        audio_clips=[],
        aspect_ratio="auto",
        fill_mode="blur",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.5,
        quality="standard",
        resolution="original",
        work_dir=wd,
        out_path=out,
    )
    assert out.exists() and out.stat().st_size > 1000


def test_studio_render_with_transforms_and_overlays(tmp_path: Path):
    src = tmp_path / "base.mp4"
    img = tmp_path / "sticker.png"
    out = tmp_path / "composed.mp4"
    _make_video(src, duration=1.5, size="320x240")
    _make_png(img, size=(64, 64))

    assert _has_clip_transform({"rotate": 90}) is True
    assert _has_clip_transform({"flip_h": True}) is True
    assert _has_clip_transform({"crop": {"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8}}) is True
    assert _has_clip_transform({}) is False

    txt_png = tmp_path / "txt.png"
    render_text_overlay_png(text="KeepPlay v1.2.1", canvas_w=640, canvas_h=360, x=0.5, y=0.5, scale=1.2, out_path=txt_png)
    assert txt_png.exists() and txt_png.stat().st_size > 100

    wd2 = tmp_path / "w2"
    wd2.mkdir()
    render_studio_project(
        clips=[{
            "media_id": "m1",
            "kind": "video",
            "path": src,
            "in_sec": 0.0,
            "out_sec": 1.2,
            "duration_sec": 1.2,
            "volume": 1.0,
            "speed": 1.0,
            "rotate": 90,
            "flip_h": True,
            "crop": {"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8},
            "transition": "cut",
            "transition_duration": 0.0,
        }],
        audio_clips=[],
        overlays=[
            {"kind": "text", "text": "Hello KeepPlay", "x": 0.3, "y": 0.25, "scale": 1.1, "start_sec": 0.0, "end_sec": 1.2},
            {"kind": "image", "path": img, "x": 0.75, "y": 0.7, "scale": 0.9, "start_sec": 0.0, "end_sec": 1.0},
        ],
        aspect_ratio="16:9",
        fill_mode="blur",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.5,
        quality="standard",
        resolution="720p",
        work_dir=wd2,
        out_path=out,
    )
    assert out.exists() and out.stat().st_size > 2000


def test_global_cross_user_ram_budget_and_invalidation(tmp_path: Path):
    vault_dir = tmp_path / "v"
    vault_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(vault_dir=vault_dir, inbox_dir=tmp_path / "in", db_path=vault_dir / "v.db")
    init_db(settings.db_path)
    cache = StudioWarmupCache(
        settings=settings,
        master_key=b"k" * 32,
        max_bytes_per_user=1500,
    )
    try:
        cache._root_dir.mkdir(parents=True, exist_ok=True)
        f1 = cache._root_dir / "u1_m1.mp4"
        f2 = cache._root_dir / "u2_m2.mp4"
        f1.write_bytes(b"A" * 1000)
        f2.write_bytes(b"B" * 1000)
        with cache._lock:
            cache._entries[1] = OrderedDict(m1=WarmupEntry(1, "m1", f1, None, 1000, time.monotonic() - 10, media_version="a1:"))
            cache._entries[2] = OrderedDict(m2=WarmupEntry(2, "m2", f2, None, 1000, time.monotonic(), media_version="a2:"))
            cache._evict_user_locked(2)
        # User 1's entry must have been evicted globally to stay under 1500 bytes
        assert "m1" not in cache._entries.get(1, {})
        assert cache.total_cached_bytes() <= 1500

        # Version check + invalidate_media
        assert cache.get(2, "m2", expected_version="a2:").path == f2
        assert cache.get(2, "m2", expected_version="a2:2026-12-26") is None
        f2.write_bytes(b"B" * 1000)
        with cache._lock:
            cache._entries[2] = OrderedDict(m2=WarmupEntry(2, "m2", f2, None, 1000, time.monotonic(), media_version="a2:"))
        removed = cache.invalidate_media("m2")
        assert removed >= 1
        assert "m2" not in cache._entries.get(2, {})

        # Segment key includes transforms & resolution
        base = {"media_id": "m1", "media_version": "a1:", "in_sec": 0.0, "out_sec": 2.0, "speed": 1.0, "volume": 1.0, "subtitle_text": "", "aspect_ratio": "16:9", "quality": "standard"}
        k1 = compute_segment_key(1, "m1", {**base, "rotate": 0, "resolution": "original"})
        k2 = compute_segment_key(1, "m1", {**base, "rotate": 90, "resolution": "original"})
        k3 = compute_segment_key(1, "m1", {**base, "rotate": 0, "resolution": "720p"})
        assert k1 != k2 and k1 != k3
        assert media_version_token({"video_asset_id": "v1", "edited_at": "2026"}) == "v1:2026"
    finally:
        cache.stop()


def test_studio_export_staging_dir_ram_first_and_fallback(tmp_path: Path):
    settings = Settings(vault_dir=tmp_path / "vault", inbox_dir=tmp_path / "in2", db_path=tmp_path / "vault" / "vault.db")
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    # Fallback when shm unavailable
    with patch("app.ram_staging.shm_is_usable", return_value=False):
        d = make_studio_export_staging_dir(settings, prefix="test-fb-")
        assert str(d).startswith(str(settings.tmp_dir))
        assert d.exists()
        shutil.rmtree(d, ignore_errors=True)
    # RAM-first when shm usable + headroom ok
    fake_shm = tmp_path / "fake_shm"
    fake_shm.mkdir()
    with patch("app.ram_staging.shm_is_usable", return_value=True),          patch("app.ram_staging.ram_headroom_ok", return_value=True),          patch("app.ram_staging.ram_root", return_value=fake_shm):
        d2 = make_studio_export_staging_dir(settings, prefix="test-ram-")
        assert str(d2).startswith(str(fake_shm))
        assert d2.exists()
        shutil.rmtree(d2, ignore_errors=True)


def test_projects_rename_filters_and_similar_user_isolation(v121_env):
    app, client, settings, headers, tmp_path = v121_env

    # Upload 3 media items for alice with tags
    v1 = tmp_path / "cat_vlog.mp4"
    v2 = tmp_path / "cat_park.mp4"
    p1 = tmp_path / "sunset_photo.png"
    _make_video(v1, duration=1.5, color="red")
    _make_video(v2, duration=1.6, color="green")
    _make_png(p1, size=(160, 120))

    with open(v1, "rb") as f:
        r1 = client.post("/api/media/upload", files={"file": ("cat_vlog.mp4", f, "video/mp4")}, headers=headers)
    assert r1.status_code in (200, 201), r1.text
    m1 = r1.json()["item"]["id"]

    with open(v2, "rb") as f:
        r2 = client.post("/api/media/upload", files={"file": ("cat_park.mp4", f, "video/mp4")}, headers=headers)
    assert r2.status_code in (200, 201), r2.text
    m2 = r2.json()["item"]["id"]

    with open(p1, "rb") as f:
        r3 = client.post("/api/media/upload", files={"file": ("sunset_photo.png", f, "image/png")}, headers=headers)
    assert r3.status_code in (200, 201), r3.text
    m3 = r3.json()["item"]["id"]

    # Add shared tag "cat" to m1 & m2, "sunset" to m3
    assert client.patch(f"/api/media/{m1}", json={"tags": ["cat"]}, headers=headers).status_code == 200
    assert client.patch(f"/api/media/{m2}", json={"tags": ["cat"]}, headers=headers).status_code == 200
    assert client.patch(f"/api/media/{m3}", json={"tags": ["sunset"]}, headers=headers).status_code == 200

    # Item #26: Library filters — #hashtag search, multi-token search, kind filter, combined!
    res_hash = client.get("/api/media", params={"q": "#cat"}).json()["items"]
    assert {x["id"] for x in res_hash} == {m1, m2}

    res_multi = client.get("/api/media", params={"q": "#cat park"}).json()["items"]
    assert [x["id"] for x in res_multi] == [m2]

    res_photo = client.get("/api/media", params={"kinds": "photo"}).json()["items"]
    assert [x["id"] for x in res_photo] == [m3]

    # Item #27: Find Similar endpoint
    sim_res = client.get(f"/api/media/{m1}/similar", params={"limit": 12})
    assert sim_res.status_code == 200, sim_res.text
    sim_items = sim_res.json()["items"]
    assert len(sim_items) >= 1
    assert all(x["id"] != m1 for x in sim_items)
    # m2 shares tag "cat" + title token "cat" + kind "video" -> must rank #1!
    assert sim_items[0]["id"] == m2

    # User isolation: create bob, upload bob's video with same tag "cat"
    from app.auth import create_user
    create_user(settings.db_path, "bob", "Password123!", is_admin=False)
    bob_client = TestClient(app)
    assert bob_client.post("/api/auth/login", json={"username": "bob", "password": "Password123!"}).status_code == 200
    bob_csrf = bob_client.get("/api/auth/me").json().get("csrf_token", "")
    bob_headers = {"X-CSRF-Token": bob_csrf}
    with open(v1, "rb") as f:
        rb = bob_client.post("/api/media/upload", files={"file": ("cat_bob.mp4", f, "video/mp4")}, headers=bob_headers)
    assert rb.status_code in (200, 201)
    bob_mid = rb.json()["item"]["id"]
    bob_client.patch(f"/api/media/{bob_mid}", json={"tags": ["cat"]}, headers=bob_headers)

    # Alice's similar results must NEVER include bob_mid, and bob cannot query alice's m1
    sim_alice = client.get(f"/api/media/{m1}/similar").json()["items"]
    assert bob_mid not in {x["id"] for x in sim_alice}
    assert bob_client.get(f"/api/media/{m1}/similar").status_code == 404

    # Item #8: Studio project create, rename (PATCH), list with metadata
    pr = client.post("/api/v1/studio/projects/from-state", json={
        "title": "초안 프로젝트",
        "state": {"title": "초안 프로젝트", "clips": [{"media_id": m1, "kind": "video", "in_sec": 0, "out_sec": 1.5, "duration_sec": 1.5}], "audioClips": [], "overlays": []},
    }, headers=headers)
    assert pr.status_code in (200, 201), pr.text
    pid = pr.json()["id"]

    ren = client.patch(f"/api/v1/studio/projects/{pid}", json={"title": "완성 프로젝트"}, headers=headers)
    assert ren.status_code == 200, ren.text
    assert ren.json()["title"] == "완성 프로젝트"

    plist = client.get("/api/v1/studio/projects").json()["items"]
    match = [p for p in plist if p["id"] == pid]
    assert len(match) == 1
    assert match[0]["title"] == "완성 프로젝트"
    assert match[0]["clip_count"] == 1
    assert match[0]["duration_sec"] == 1.5
    assert match[0]["thumb_url"].startswith(f"/api/media/{m1}/thumb/account/")


def test_db_open_connection_and_3115_media_query_speed(tmp_path: Path):
    """Item #25: Verify open_connection caching and composite index speed on 3,115 mock media rows."""
    db_path = tmp_path / "bench.db"
    init_db(db_path)
    from app.auth import create_user
    uid = create_user(db_path, "bench", "Password123!", is_admin=True)
    with open_connection(db_path) as conn:
        rows = [
            (
                f"m{i:04d}", uid,
                f"Mock Clip {i}", f"clip_{i}.mp4", f"hash{i:04d}", "video/mp4" if i % 4 else "image/png", 1024 * 100,
                10.0, 1920, 1080, f"vid{i:04d}", f"thb{i:04d}", f"prv{i:04d}", f"2026-12-{(i % 28) + 1:02d}T12:00:00Z", f"2026-12-{(i % 28) + 1:02d}T12:00:00Z", None,
            )
            for i in range(3115)
        ]
        conn.executemany(
            "INSERT INTO media_items (id, owner_id, title, source_name, source_sha256, mime_type, plain_size, duration_sec, width, height, video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at, deleted_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()

    # Measure 100 open_connection + indexed list queries
    t0 = time.perf_counter()
    for _ in range(100):
        with open_connection(db_path) as conn:
            plan = conn.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM media_items WHERE owner_id = ? AND deleted_at IS NULL ORDER BY ingested_at DESC LIMIT 60",
                (uid,),
            ).fetchall()
            _ = conn.execute(
                "SELECT id, title, mime_type, ingested_at FROM media_items WHERE owner_id = ? AND deleted_at IS NULL ORDER BY ingested_at DESC LIMIT 60",
                (uid,),
            ).fetchall()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    plan_txt = " ".join(str(r[3]) for r in plan)
    assert "idx_media_owner_del_ingested" in plan_txt or "USING INDEX" in plan_txt
    print(f"[BENCH 3115 rows] 100x open_connection + indexed list_media: {elapsed_ms:.2f}ms ({elapsed_ms/100:.2f}ms/req), plan={plan_txt}")
    assert elapsed_ms < 1500.0, f"100 indexed queries took {elapsed_ms:.1f}ms"
