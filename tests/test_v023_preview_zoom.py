"""v0.2.3: summary moving thumbnails (sm/hd), quality param, encryption at rest."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from app.auth import create_user
from app.crypto import MAGIC, decrypt_all
from app.db import db_conn
from app.ingest import asset_path, encrypt_and_register_video
from app.preview_clip import compute_preview_segments
from app.preview_hd import preview_cache_paths, wait_for_preview_jobs
from app.proxy import generate_proxy_for_media
from tests.conftest import login_client, make_synthetic_video

MEDIA_EXT = {".mp4", ".jpg", ".jpeg", ".png", ".webm", ".mkv", ".mov", ".m4v"}
MEDIA_MAGIC = (b"\x00\x00\x00", b"\xff\xd8\xff", b"\x89PNG", b"\x1aE\xdf\xa3")


def _register(env, path: Path) -> str:
    return encrypt_and_register_video(
        settings=env["settings"], master_key=env["master_key"], owner_id=env["user_id"],
        src_path=path, source_name=path.name, file_size=path.stat().st_size,
        sha256_hex=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def _probe(data: bytes, tmp: Path) -> tuple[int, int, float]:
    f = tmp / "probe.mp4"
    f.write_bytes(data)
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height:format=duration", "-of", "csv=p=0", str(f)],
        capture_output=True, text=True, timeout=60,
    ).stdout.split()
    w, h = out[0].split(",")[:2]
    return int(w), int(h), float(out[1])


def assert_no_plaintext_media(root: Path) -> None:
    """Every media-looking file under root must be an LFMEv2 encrypted blob."""
    for f in root.rglob("*"):
        if not f.is_file():
            continue
        head = f.read_bytes()[:8]
        looks_media = f.suffix.lower() in MEDIA_EXT or any(
            head.startswith(m) or (m == b"\x00\x00\x00" and head[4:8] == b"ftyp") for m in MEDIA_MAGIC
        )
        if looks_media:
            assert head.startswith(MAGIC), f"plaintext media left on disk: {f.name}"
        if f.suffix == ".lfme2":
            assert head.startswith(MAGIC + b"\x00\x02"), f"not LFMEv2: {f.name}"


def test_compute_preview_segments_rules() -> None:
    assert compute_preview_segments(6) == [(0.0, 6.0)]
    assert compute_preview_segments(9.9) == [(0.0, 9.9)]
    assert compute_preview_segments(20) == [(3.0, 2.5), (13.0, 2.5)]
    assert compute_preview_segments(60) == [(6.0, 2.5), (21.0, 2.5), (36.0, 2.5), (49.2, 2.5)]
    assert compute_preview_segments(300) == [(24.0, 2.5), (84.0, 2.5), (150.0, 2.5), (210.0, 2.5), (264.0, 2.5)]
    # Clamp: start + 2.5 never passes duration - 0.1.
    for d in (10, 12, 30, 31, 180, 181):
        for start, length in compute_preview_segments(d):
            assert start + length <= d - 0.1 + 1e-6


def test_preview_quality_auth_validation_and_hd_cache(vp_env, tmp_path: Path) -> None:
    settings = vp_env["settings"]
    src = make_synthetic_video(tmp_path / "land.mp4", duration_sec=20, width=1920, height=1080)
    mid = _register(vp_env, src)

    assert TestClient(vp_env["app"]).get(f"/api/media/{mid}/preview?quality=hd").status_code == 401
    client = vp_env["client"]
    login_client(client)

    for bad in ("4k", "HD", "", "sm;hd"):
        assert client.get(f"/api/media/{mid}/preview", params={"quality": bad}).status_code == 422

    sm = client.get(f"/api/media/{mid}/preview")
    assert sm.status_code == 200
    assert sm.headers["x-preview-quality"] == "sm"
    assert sm.content[4:8] == b"ftyp"
    w, h, dur = _probe(sm.content, tmp_path)
    assert h == 360 and w == 640  # short edge 360 for 16:9
    assert 4.6 <= dur <= 5.6  # 2 x 2.5s summary (10s..<30s)

    first = client.get(f"/api/media/{mid}/preview?quality=hd")
    assert first.status_code == 200  # served immediately (sm while hd builds)
    wait_for_preview_jobs()
    hd = client.get(f"/api/media/{mid}/preview?quality=hd")
    assert hd.status_code == 200
    assert hd.headers["x-preview-quality"] == "hd"
    w, h, dur = _probe(hd.content, tmp_path)
    assert h == 480 and w == 854
    assert 4.6 <= dur <= 5.6

    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT owner_id, preview_asset_id, preview_summary FROM media_items WHERE id = ?", (mid,)
        ).fetchone()
    assert int(row["preview_summary"]) == 1
    caches = preview_cache_paths(settings.vault_dir, str(row["preview_asset_id"]))
    hd_files = [p for p in caches if p.name.startswith("hdprv_")]
    assert len(hd_files) == 1 and hd_files[0].exists()
    blob = hd_files[0].read_bytes()
    assert blob.startswith(MAGIC + b"\x00\x02") and b"ftyp" not in blob[:64]
    plain = decrypt_all(hd_files[0], vp_env["master_key"], int(row["owner_id"]), hd_files[0].stem)
    assert plain[4:8] == b"ftyp"

    # Range request on hd works (video element seeking).
    rng = client.get(f"/api/media/{mid}/preview?quality=hd", headers={"Range": "bytes=0-99"})
    assert rng.status_code == 206 and len(rng.content) == 100

    for d in (settings.vault_dir, settings.tmp_dir, settings.inbox_dir):
        if d.exists():
            assert_no_plaintext_media(d)
    leftovers = [p.name for p in settings.tmp_dir.iterdir()] if settings.tmp_dir.exists() else []
    assert leftovers == [], leftovers


def test_portrait_short_edge_and_small_source_serves_sm(vp_env, tmp_path: Path) -> None:
    settings = vp_env["settings"]
    portrait = make_synthetic_video(tmp_path / "port.mp4", duration_sec=12, width=1080, height=1920)
    pid = _register(vp_env, portrait)
    small = make_synthetic_video(tmp_path / "small.mp4", duration_sec=5, width=640, height=360)
    sid = _register(vp_env, small)
    client = vp_env["client"]
    login_client(client)

    w, h, dur = _probe(client.get(f"/api/media/{pid}/preview").content, tmp_path)
    assert (w, h) == (360, 640)  # 9:16 keeps aspect, short edge 360
    assert 4.5 <= dur <= 5.6  # 2 x 2.5s

    client.get(f"/api/media/{pid}/preview?quality=hd")
    wait_for_preview_jobs()
    hd = client.get(f"/api/media/{pid}/preview?quality=hd")
    assert hd.headers["x-preview-quality"] == "hd"
    assert _probe(hd.content, tmp_path)[:2] == (480, 854)

    client.get(f"/api/media/{sid}/preview?quality=hd")
    wait_for_preview_jobs()
    res = client.get(f"/api/media/{sid}/preview?quality=hd")
    assert res.headers["x-preview-quality"] == "sm"  # short edge 360 < 480: never upscale
    assert _probe(res.content, tmp_path)[:2] == (640, 360)
    with db_conn(settings.db_path) as con:
        pa = con.execute("SELECT preview_asset_id FROM media_items WHERE id = ?", (sid,)).fetchone()[0]
    assert not any(p.exists() for p in preview_cache_paths(settings.vault_dir, pa))


def test_legacy_preview_upgrades_to_summary_and_owner_check(vp_env, tmp_path: Path) -> None:
    settings = vp_env["settings"]
    src = make_synthetic_video(tmp_path / "legacy.mp4", duration_sec=20, width=1280, height=720)
    mid = _register(vp_env, src)
    with db_conn(settings.db_path) as con:
        con.execute("UPDATE media_items SET preview_summary = 0 WHERE id = ?", (mid,))
    client = vp_env["client"]
    login_client(client)
    client.get(f"/api/media/{mid}/preview")
    wait_for_preview_jobs()
    with db_conn(settings.db_path) as con:
        pa = con.execute("SELECT preview_asset_id FROM media_items WHERE id = ?", (mid,)).fetchone()[0]
    sm_cache = [p for p in preview_cache_paths(settings.vault_dir, pa) if p.name.startswith("smv3_")][0]
    assert sm_cache.exists() and sm_cache.read_bytes().startswith(MAGIC)

    create_user(settings.db_path, "bob", "BobPass123!", is_admin=False)
    bob = TestClient(vp_env["app"])
    login_client(bob, "bob", "BobPass123!")
    assert bob.get(f"/api/media/{mid}/preview?quality=hd").status_code == 404

    # Permanent delete removes cached variants too.
    client.get(f"/api/media/{mid}/preview?quality=hd")
    wait_for_preview_jobs()
    csrf = login_client(client)
    client.delete(f"/api/media/{mid}", headers={"X-CSRF-Token": csrf})
    res = client.delete(f"/api/media/{mid}?permanent=true", headers={"X-CSRF-Token": csrf, "X-Confirm-Destructive": "1"})
    assert res.status_code == 200, res.text
    assert not any(p.exists() for p in preview_cache_paths(settings.vault_dir, pa))
    for d in (settings.vault_dir, settings.tmp_dir, settings.inbox_dir):
        if d.exists():
            assert_no_plaintext_media(d)


def test_all_thumbnail_kinds_encrypted_at_rest(vp_env, tmp_path: Path) -> None:
    """sm + hd moving previews, static thumbs, 720p proxies, captured frames: encrypted only."""
    settings = vp_env["settings"]
    src = make_synthetic_video(tmp_path / "enc.mp4", duration_sec=20, width=1920, height=1080)
    mid = _register(vp_env, src)
    assert generate_proxy_for_media(settings, vp_env["master_key"], mid) == "done"
    client = vp_env["client"]
    csrf = login_client(client)
    made = client.post(
        f"/api/videos/{mid}/frames/extract", json={"at_sec": 2.0}, headers={"X-CSRF-Token": csrf}
    )
    assert made.status_code == 201, made.text
    assert client.get(f"/api/media/{mid}/thumb").status_code == 200
    client.get(f"/api/media/{mid}/preview?quality=hd")
    wait_for_preview_jobs()
    assert client.get(f"/api/media/{mid}/preview?quality=hd").headers["x-preview-quality"] == "hd"

    names = sorted(p.name.split("_")[0] for p in settings.vault_dir.iterdir() if p.is_file())
    for prefix in ("vid", "thb", "prv", "prx", "frm", "hdprv"):
        assert prefix in names, (prefix, names)
    assert all(p.suffix == ".lfme2" for p in settings.vault_dir.iterdir() if p.is_file())
    for d in (settings.vault_dir, settings.tmp_dir, settings.inbox_dir):
        if d.exists():
            assert_no_plaintext_media(d)
    leftovers = [p.name for p in settings.tmp_dir.iterdir()] if settings.tmp_dir.exists() else []
    assert leftovers == [], leftovers
