"""v1.7.3 Studio transparent PNG overlays: validation, owner isolation, cap, and 3-layer z-order ffmpeg render."""
from __future__ import annotations

import base64
import io
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.main import create_app
from app.studio import MAX_STUDIO_IMAGE_OVERLAYS, StudioOverlay, StudioRenderRequest, StudioVideoClip
from app.studio_overlay_assets import OverlayAssetError, save_user_overlay_png
from app.studio_render import render_studio_project


def _make_rgba_png(w: int, h: int, color: tuple[int, int, int, int], border: int = 0) -> bytes:
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    for y in range(border, h - border):
        for x in range(border, w - border):
            img.putpixel((x, y), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("VAULTPLAY_YTDLP_VENV", str(tmp_path / "ytdlp-venv"))
    monkeypatch.setenv("KEEPPLAY_YTDLP_VENV", str(tmp_path / "ytdlp-venv"))
    db_path = tmp_path / "db.sqlite"
    vault_dir = tmp_path / "vault"
    inbox_dir = tmp_path / "inbox"
    tmp_dir = tmp_path / "tmp"
    for d in (vault_dir, inbox_dir, tmp_dir):
        d.mkdir(parents=True, exist_ok=True)
    key = generate_master_key()
    init_db(db_path)
    uid_a = create_user(db_path, "user_a", "PassA12345!", is_admin=False)
    uid_b = create_user(db_path, "user_b", "PassB12345!", is_admin=False)
    settings = Settings(
        db_path=db_path,
        vault_dir=vault_dir,
        inbox_dir=inbox_dir,
        tmp_dir=tmp_dir,
        key_b64=base64.b64encode(key).decode(),
        cookie_secure=False,
    )
    app = create_app(settings)
    return app, settings, uid_a, uid_b


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    csrf = r.json().get("csrf_token") or ""
    return {"X-CSRF-Token": csrf} if csrf else {}


def test_png_upload_validation_and_owner_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, settings, _, _ = _make_app(tmp_path, monkeypatch)
    with TestClient(app) as client_a, TestClient(app) as client_b:
        hdr_a = _login(client_a, "user_a", "PassA12345!")
        hdr_b = _login(client_b, "user_b", "PassB12345!")

        # Reject non-PNG
        r_bad = client_a.post(
            "/api/v1/studio/overlays/png",
            files={"file": ("bad.jpg", b"\xff\xd8\xff\xe0notapng", "image/jpeg")}, headers=hdr_a,
        )
        assert r_bad.status_code == 400

        # Upload valid transparent PNG
        png_bytes = _make_rgba_png(120, 80, (255, 0, 0, 255), border=20)
        r_ok = client_a.post(
            "/api/v1/studio/overlays/png",
            files={"file": ("sticker.png", png_bytes, "image/png")}, headers=hdr_a,
        )
        assert r_ok.status_code == 201, r_ok.text
        data = r_ok.json()
        aid = data["asset_id"]
        assert data["width"] == 120
        assert data["height"] == 80
        assert data["has_alpha"] is True

        # Owner can read it back
        r_get_a = client_a.get(f"/api/v1/studio/overlays/png/{aid}")
        assert r_get_a.status_code == 200
        assert r_get_a.headers["content-type"] == "image/png"

        # Another user CANNOT read or delete it
        assert client_b.get(f"/api/v1/studio/overlays/png/{aid}").status_code == 404
        assert client_b.delete(f"/api/v1/studio/overlays/png/{aid}", headers=hdr_b).status_code == 404

        # Path traversal IDs rejected
        assert client_a.get("/api/v1/studio/overlays/png/..%2F..%2Fetc%2Fpasswd").status_code in (400, 404)

        # Owner can delete it
        assert client_a.delete(f"/api/v1/studio/overlays/png/{aid}", headers=hdr_a).status_code == 200
        assert client_a.get(f"/api/v1/studio/overlays/png/{aid}").status_code == 404


def test_image_overlay_cap_and_separate_text_type():
    # Image overlay cap = 20, while text overlays stay separate
    base_clip = StudioVideoClip(media_id="m1", in_sec=0.0, out_sec=4.0)
    ok_overlays = [
        StudioOverlay(kind="image", overlay_asset_id="a" * 32, start_sec=0, end_sec=3, z_index=i)
        for i in range(MAX_STUDIO_IMAGE_OVERLAYS)
    ] + [
        StudioOverlay(kind="text", text="Hello", start_sec=0, end_sec=3, z_index=50)
    ]
    req = StudioRenderRequest(clips=[base_clip], overlays=ok_overlays)
    assert len(req.overlays) == MAX_STUDIO_IMAGE_OVERLAYS + 1

    # 21 image overlays must be rejected
    too_many = [
        StudioOverlay(kind="image", overlay_asset_id="a" * 32, start_sec=0, end_sec=3, z_index=i)
        for i in range(MAX_STUDIO_IMAGE_OVERLAYS + 1)
    ]
    with pytest.raises(ValueError, match="최대 20개"):
        StudioRenderRequest(clips=[base_clip], overlays=too_many)


def test_three_overlapping_transparent_pngs_ffmpeg_z_order_render(tmp_path: Path):
    """Render 3 overlapping transparent PNGs (Red z=1, Green z=2, Blue z=3) and verify output frame pixels."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    src_mp4 = tmp_path / "base.mp4"
    out_mp4 = tmp_path / "out.mp4"

    # Synthetic solid dark-gray 640x360 video (2 seconds)
    subprocess.run([
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "color=c=#202020:s=640x360:d=2:r=24",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
        "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        str(src_mp4),
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # 3 transparent-bordered PNGs (200x200 with 30px fully transparent border, solid colored center)
    p_red = tmp_path / "red.png"
    p_green = tmp_path / "green.png"
    p_blue = tmp_path / "blue.png"
    p_red.write_bytes(_make_rgba_png(200, 200, (235, 30, 30, 255), border=30))
    p_green.write_bytes(_make_rgba_png(200, 200, (30, 220, 40, 255), border=30))
    p_blue.write_bytes(_make_rgba_png(200, 200, (30, 70, 240, 255), border=30))

    # Intentionally pass them out of z_index order to verify z_index sorting in ffmpeg!
    overlays = [
        {"kind": "image", "path": str(p_blue),  "start_sec": 0.0, "end_sec": 2.0, "x": 0.56, "y": 0.50, "w": 0.30, "h": 0.50, "z_index": 30, "opacity": 1.0},
        {"kind": "image", "path": str(p_red),   "start_sec": 0.0, "end_sec": 2.0, "x": 0.44, "y": 0.50, "w": 0.30, "h": 0.50, "z_index": 10, "opacity": 1.0},
        {"kind": "image", "path": str(p_green), "start_sec": 0.0, "end_sec": 2.0, "x": 0.50, "y": 0.50, "w": 0.30, "h": 0.50, "z_index": 20, "opacity": 1.0},
    ]

    ver = render_studio_project(
        clips=[{"path": str(src_mp4), "in_sec": 0.0, "out_sec": 2.0, "speed": 1.0, "volume": 1.0}],
        audio_clips=[],
        overlays=overlays,
        aspect_ratio="16:9",
        fill_mode="letterbox",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.8,
        quality="standard",
        resolution="original",
        fps=24,
        codec="h264",
        work_dir=work_dir,
        out_path=out_mp4,
    )
    assert ver.width == 640 and ver.height == 360

    # Extract frame at t=1.0s
    frame_png = tmp_path / "frame.png"
    subprocess.run([
        "ffmpeg", "-y", "-ss", "1.0", "-i", str(out_mp4), "-vframes", "1", str(frame_png)
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    im = Image.open(frame_png).convert("RGB")
    # 1. Background corner (20, 20) -> dark gray (~32,32,32)
    bg = im.getpixel((20, 20))
    assert max(bg) < 60, f"Background altered: {bg}"

    # 2. Transparent border of red overlay (top-left of red box: x~0.29*640=186, y~0.25*360=90) -> still dark gray (alpha preserved!)
    border_px = im.getpixel((190, 95))
    assert max(border_px) < 65, f"Transparent PNG border was not preserved: {border_px}"

    # 3. Red-only visible left strip (x=220, y=180) -> dominant Red
    red_px = im.getpixel((220, 180))
    assert red_px[0] > 160 and red_px[0] > red_px[1] + 80 and red_px[0] > red_px[2] + 80, f"Expected red: {red_px}"

    # 4. Green visible strip (x=265, y=180) -> dominant Green (z=20 over Red z=10)
    green_px = im.getpixel((265, 180))
    assert green_px[1] > 150 and green_px[1] > green_px[0] + 60 and green_px[1] > green_px[2] + 60, f"Expected green: {green_px}"

    # 5. Center overlap where Red(z=10), Green(z=20), Blue(z=30) all overlap (x=330, y=180) -> dominant Blue (z=30 on top!)
    blue_px = im.getpixel((330, 180))
    assert blue_px[2] > 160 and blue_px[2] > blue_px[0] + 80 and blue_px[2] > blue_px[1] + 60, f"Expected blue on top: {blue_px}"
