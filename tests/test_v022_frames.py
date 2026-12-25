"""v0.2.2: GET /api/frames lists the caller's extracted frames with source metadata."""

from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

from app.auth import create_user
from app.db import db_conn
from app.ingest import encrypt_and_register_video
from tests.conftest import login_client, make_synthetic_video


def test_list_all_frames_auth_idor_and_metadata(vp_env, tmp_path: Path) -> None:
    settings = vp_env["settings"]
    src = make_synthetic_video(tmp_path / "f.mp4", duration_sec=3)
    mid = encrypt_and_register_video(
        settings=settings, master_key=vp_env["master_key"], owner_id=vp_env["user_id"],
        src_path=src, source_name=src.name, file_size=src.stat().st_size,
        sha256_hex=hashlib.sha256(src.read_bytes()).hexdigest(),
    )
    assert TestClient(vp_env["app"]).get("/api/frames").status_code == 401

    client = vp_env["client"]
    csrf = login_client(client)
    made = client.post(
        f"/api/videos/{mid}/frames/extract", json={"at_sec": 1.0}, headers={"X-CSRF-Token": csrf}
    )
    assert made.status_code == 201, made.text

    res = client.get("/api/frames")
    assert res.status_code == 200
    items = res.json()["items"]
    assert len(items) == 1
    assert items[0]["media_id"] == mid
    assert items[0]["media_title"]
    assert abs(items[0]["at_sec"] - 1.0) < 0.05
    assert items[0]["kind"] == "frame"
    assert items[0]["image_url"].endswith("/image")

    create_user(settings.db_path, "bob", "BobPass123!", is_admin=False)
    bob = TestClient(vp_env["app"])
    login_client(bob, "bob", "BobPass123!")
    assert bob.get("/api/frames").json()["items"] == []

    with db_conn(settings.db_path) as con:
        con.execute("UPDATE media_items SET deleted_at = 't' WHERE id = ?", (mid,))
    assert client.get("/api/frames").json()["items"] == []
