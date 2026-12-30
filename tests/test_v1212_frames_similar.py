"""KeepPlay v1.2.1.2: captured frames become Library photos; similar videos use visual content."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from app import __version__
from app.auth import create_user
from app.db import db_conn, init_db
from app.ingest import encrypt_and_register_video
from tests.conftest import login_client, make_synthetic_video


def _register(vp_env, path: Path, owner_id: int | None = None, name: str | None = None) -> str:
    return encrypt_and_register_video(
        settings=vp_env["settings"],
        master_key=vp_env["master_key"],
        owner_id=owner_id or vp_env["user_id"],
        src_path=path,
        source_name=name or path.name,
        file_size=path.stat().st_size,
        sha256_hex=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def test_version_is_1_2_1_2(vp_env) -> None:
    assert __version__ == "1.7.0.1"
    assert vp_env["client"].get("/healthz").json()["version"] == "1.7.0.1"


def test_frame_capture_creates_library_photo(vp_env, tmp_path: Path) -> None:
    src = make_synthetic_video(tmp_path / "clip.mp4", duration_sec=4)
    mid = _register(vp_env, src)
    client = vp_env["client"]
    csrf = login_client(client)

    made = client.post(f"/api/videos/{mid}/frames/extract", json={"at_sec": 2.0}, headers={"X-CSRF-Token": csrf})
    assert made.status_code == 201, made.text
    body = made.json()
    lib_id = body["library_media_id"]
    assert lib_id and body["media_item"]["id"] == lib_id
    assert body["media_item"]["mime_type"] == "image/png"
    assert body["media_item"]["media_kind"] == "photo"
    assert body["media_item"]["title"].endswith("· 0:02")

    photos = client.get("/api/media", params={"kind": "photo"}).json()
    ids = [it["id"] for it in photos.get("items", [])]
    if lib_id not in ids:
        all_items = client.get("/api/media").json()["items"]
        ids = [it["id"] for it in all_items if it["mime_type"].startswith("image/")]
    assert lib_id in ids

    assert client.get(f"/api/media/{lib_id}/stream").status_code == 200
    assert client.get(f"/api/media/{lib_id}/thumb").status_code == 200

    frames = client.get("/api/frames").json()["items"]
    assert frames[0]["library_media_id"] == lib_id

    with db_conn(vp_env["settings"].db_path) as con:
        row = con.execute("SELECT owner_id, plain_size FROM media_items WHERE id = ?", (lib_id,)).fetchone()
    assert int(row["owner_id"]) == int(vp_env["user_id"])
    assert int(row["plain_size"]) > 0


def test_frame_library_photo_is_owner_isolated(vp_env, tmp_path: Path) -> None:
    src = make_synthetic_video(tmp_path / "clip.mp4", duration_sec=3)
    mid = _register(vp_env, src)
    client = vp_env["client"]
    csrf = login_client(client)
    lib_id = client.post(
        f"/api/videos/{mid}/frames/extract", json={"at_sec": 1.0}, headers={"X-CSRF-Token": csrf}
    ).json()["library_media_id"]

    create_user(vp_env["settings"].db_path, "bob", "BobPass123!", is_admin=False)
    bob = TestClient(vp_env["app"])
    bob_csrf = login_client(bob, "bob", "BobPass123!")
    assert bob.get(f"/api/media/{lib_id}").status_code == 404
    assert bob.get(f"/api/media/{lib_id}/stream").status_code == 404
    assert lib_id not in [it["id"] for it in bob.get("/api/media").json()["items"]]
    # Bob cannot capture frames from Alice's video.
    assert bob.post(
        f"/api/videos/{mid}/frames/extract", json={"at_sec": 1.0}, headers={"X-CSRF-Token": bob_csrf}
    ).status_code == 404


def test_frame_capture_respects_quota(vp_env, tmp_path: Path) -> None:
    src = make_synthetic_video(tmp_path / "clip.mp4", duration_sec=3)
    mid = _register(vp_env, src)
    client = vp_env["client"]
    csrf = login_client(client)
    with db_conn(vp_env["settings"].db_path) as con:
        con.execute(
            "INSERT INTO user_quotas (user_id, quota_bytes, updated_at) VALUES (?, 1, 't') "
            "ON CONFLICT(user_id) DO UPDATE SET quota_bytes = 1",
            (vp_env["user_id"],),
        )
        before = con.execute("SELECT COUNT(*) FROM media_items").fetchone()[0]
    res = client.post(f"/api/videos/{mid}/frames/extract", json={"at_sec": 1.0}, headers={"X-CSRF-Token": csrf})
    assert res.status_code == 413, res.text
    with db_conn(vp_env["settings"].db_path) as con:
        assert con.execute("SELECT COUNT(*) FROM media_items").fetchone()[0] == before
        assert con.execute("SELECT COUNT(*) FROM video_frames").fetchone()[0] == 0


def test_upgrade_adds_library_media_id_to_old_video_frames(vp_env, tmp_path: Path) -> None:
    db_path = tmp_path / "old.db"
    init_db(db_path)
    with db_conn(db_path) as con:
        con.execute("ALTER TABLE video_frames DROP COLUMN library_media_id")
        cols = {r["name"] for r in con.execute("PRAGMA table_info(video_frames)").fetchall()}
    assert "library_media_id" not in cols
    init_db(db_path)
    with db_conn(db_path) as con:
        cols = {r["name"] for r in con.execute("PRAGMA table_info(video_frames)").fetchall()}
    assert "library_media_id" in cols


def _pattern_video(
    out: Path, source: str, *, width: int = 640, height: int = 360, duration: int = 3, vf: str | None = None
) -> Path:
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"{source}{':' if '=' in source else '='}size={width}x{height}:rate=12",
        "-t", str(duration),
        *( ["-vf", vf] if vf else [] ),
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(out),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return out


def test_similar_prefers_visual_content_over_same_aspect_ratio(vp_env, tmp_path: Path) -> None:
    # Source and "twin" share the same picture; distractors share only aspect ratio,
    # kind and duration, and one distractor is portrait to vary aspect.
    source = _register(vp_env, _pattern_video(tmp_path / "src.mp4", "testsrc2"), name="alpha.mp4")
    twin = _register(vp_env, _pattern_video(tmp_path / "twin.mp4", "testsrc2", vf="eq=brightness=0.02"), name="beta.mp4")
    bars = _register(vp_env, _pattern_video(tmp_path / "bars.mp4", "smptebars"), name="gamma.mp4")
    solid = _register(vp_env, _pattern_video(tmp_path / "solid.mp4", "color=c=red"), name="delta.mp4")
    mandel = _register(vp_env, _pattern_video(tmp_path / "mandel.mp4", "mandelbrot"), name="epsilon.mp4")

    client = vp_env["client"]
    login_client(client)
    res = client.get(f"/api/media/{source}/similar", params={"limit": 10})
    assert res.status_code == 200, res.text
    order = [it["id"] for it in res.json()["items"]]
    assert order[0] == twin, order
    assert order.index(twin) < min(order.index(x) for x in (bars, solid, mandel))

    with db_conn(vp_env["settings"].db_path) as con:
        n = con.execute("SELECT COUNT(*) FROM media_visual_features").fetchone()[0]
    assert n >= 5


def test_similar_searches_beyond_recent_800(vp_env, tmp_path: Path) -> None:
    """An old visually identical item must still be found when >800 newer items exist."""
    source = _register(vp_env, _pattern_video(tmp_path / "src.mp4", "testsrc2"), name="src.mp4")
    old_twin = _register(vp_env, _pattern_video(tmp_path / "twin.mp4", "testsrc2", vf="eq=brightness=0.02"), name="twin.mp4")
    bars = _register(vp_env, _pattern_video(tmp_path / "bars.mp4", "smptebars"), name="bars.mp4")
    settings = vp_env["settings"]
    with db_conn(settings.db_path) as con:
        con.execute("UPDATE media_items SET ingested_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (old_twin,))
        base = con.execute("SELECT * FROM media_items WHERE id = ?", (bars,)).fetchone()
        cols = [k for k in base.keys() if k not in ("id", "source_sha256")]
        for i in range(820):
            values = [base[c] for c in cols]
            con.execute(
                f"INSERT INTO media_items (id, {', '.join(cols)}) VALUES (?, {', '.join('?' for _ in cols)})",
                [f"filler{i:05d}", *values],
            )
    client = vp_env["client"]
    login_client(client)
    order = [it["id"] for it in client.get(f"/api/media/{source}/similar", params={"limit": 5}).json()["items"]]
    assert old_twin in order
