"""v1.8 security & reliability backlog tests: N1 lockout, N2 silence queue bound, N3 encrypted Studio PNG overlays."""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image

from app import auth as auth_mod
from app import routes_studio as rs_mod
from app.crypto import MAGIC
from app.studio_overlay_assets import read_user_overlay_png_bytes, save_user_overlay_png
from tests.conftest import login_client


def test_n1_lockout_is_per_user_ip_with_progressive_delay(vp_env, monkeypatch):
    client = vp_env["client"]
    delays: list[float] = []
    monkeypatch.setattr(auth_mod, "_LOCKOUT_SLEEP", lambda sec: delays.append(sec))

    for _ in range(5):
        r = client.post("/api/auth/login", json={"username": "admin", "password": "wrong-password"})
        assert r.status_code == 401
    assert delays == [0.25, 0.5, 1.0], f"expected progressive delays, got {delays}"

    r6 = client.post("/api/auth/login", json={"username": "admin", "password": "wrong-password"})
    assert r6.status_code == 429

    # Different IP is NOT locked out for the same username (prevents cross-IP account DoS)
    assert not auth_mod.is_locked_out(vp_env["settings"].db_path, "198.51.100.77", "admin")


def test_n2_silence_queue_is_bounded(vp_env, monkeypatch):
    client = vp_env["client"]
    csrf = login_client(client)

    monkeypatch.setattr(rs_mod, "_SILENCE_PENDING", rs_mod._SILENCE_MAX_PENDING)
    res = client.post(
        "/api/studio/detect-silence",
        json={"media_id": "nonexistent-media", "noise_db": -35.0, "min_duration": 0.5},
        headers={"X-CSRF-Token": csrf},
    )
    assert res.status_code == 429


def test_n3_studio_png_overlay_is_encrypted_at_rest(tmp_path: Path):
    buf = io.BytesIO()
    Image.new("RGBA", (16, 16), (255, 0, 0, 128)).save(buf, format="PNG")
    raw_png = buf.getvalue()
    master_key = b"K" * 32

    info = save_user_overlay_png(tmp_path, 1, raw_png, filename="sticker.png", master_key=master_key)
    aid = info["asset_id"]
    enc_path = tmp_path / "studio_overlays" / "u1" / f"{aid}.lfme2"
    plain_path = tmp_path / "studio_overlays" / "u1" / f"{aid}.png"
    assert enc_path.is_file()
    assert not plain_path.exists()
    assert enc_path.read_bytes().startswith(MAGIC)

    decrypted = read_user_overlay_png_bytes(tmp_path, 1, aid, master_key=master_key)
    assert decrypted.startswith(b"\x89PNG\r\n\x1a\n")
