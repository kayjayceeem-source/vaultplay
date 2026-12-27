"""VaultPlay v0.2.4 backend feature, EXIF photo edit, multi-toggle filter, and batched collection tests."""

from __future__ import annotations

import io
import sqlite3
import subprocess
from pathlib import Path

from PIL import Image

from app.crypto import decrypt_all
from app.db import db_conn
from app.ingest import asset_path, encrypt_and_register_video
from app.proxy import generate_proxy_for_media


def _make_exif6_jpeg(path: Path) -> None:
    """Create a 200x100 raw JPEG with EXIF Orientation=6 (90 deg CW -> visual 100x200).

    Visual top half (after 90 CW) is RED; visual bottom half is BLUE.
    In raw pre-EXIF coordinates (200x100), left half (x<100) is RED and right half (x>=100) is BLUE.
    """
    img = Image.new("RGB", (200, 100), (0, 0, 255))
    for x in range(100):
        for y in range(100):
            img.putpixel((x, y), (255, 0, 0))
    exif = img.getexif()
    exif[274] = 6  # Orientation = Rotate 90 CW
    img.save(path, format="JPEG", quality=98, exif=exif)


def _make_rgba_png(path: Path) -> None:
    """Create a 120x80 RGBA PNG with a transparent right half."""
    img = Image.new("RGBA", (120, 80), (40, 180, 90, 255))
    for x in range(60, 120):
        for y in range(80):
            img.putpixel((x, y), (40, 180, 90, 0))
    img.save(path, format="PNG")


def _make_test_mp4(path: Path, width: int, height: int, duration: float = 2.0) -> None:
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=0x2266aa:s={width}x{height}:d={duration}:r=24",
        "-f", "lavfi", "-i", f"anullsrc=r=44100:cl=stereo:d={duration}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=30)


def _login(vp_env) -> str:
    r = vp_env["client"].post(
        "/api/auth/login",
        json={"username": vp_env["username"], "password": vp_env["password"]},
    )
    assert r.status_code == 200, r.text
    return r.json()["csrf_token"]


def _upload_file(client, csrf: str, path: Path, mime: str):
    with path.open("rb") as fh:
        return client.post(
            "/api/v1/media/upload",
            files={"file": (path.name, fh, mime)},
            headers={"X-CSRF-Token": csrf},
        )


def _upload_media(client, csrf: str, path: Path, mime: str) -> dict:
    r = _upload_file(client, csrf, path, mime)
    assert r.status_code == 201, r.text
    body = r.json()
    mid = body.get("item", {}).get("id") or body.get("media", {}).get("id") or body.get("id")
    assert mid, body
    return client.get(f"/api/media/{mid}").json()


def test_photo_upload_exif6_crop_and_overwrite_cache_bust(vp_env, tmp_path: Path) -> None:
    client = vp_env["client"]
    csrf = _login(vp_env)
    settings = vp_env["settings"]
    master_key = vp_env["master_key"]
    user_id = vp_env["user_id"]

    jpg = tmp_path / "phone-exif6.jpg"
    _make_exif6_jpeg(jpg)

    media = _upload_media(client, csrf, jpg, "image/jpeg")
    assert media["media_kind"] == "photo"
    # EXIF Orientation=6 on raw 200x100 -> visual 100x200!
    assert media["width"] == 100
    assert media["height"] == 200
    assert media["preview_url"] is None
    orig_thumb_rev = media["thumb_rev"]

    # Crop the visual TOP half (y=0..0.5) -> must be RED (not BLUE!)
    ed = client.post(
        f"/api/v1/media/{media['id']}/edit-photo",
        json={"rotate": 0, "flip_h": False, "flip_v": False, "crop": {"x": 0.0, "y": 0.0, "w": 1.0, "h": 0.5}, "save_mode": "overwrite"},
        headers={"X-CSRF-Token": csrf},
    )
    assert ed.status_code == 200, ed.text
    updated = ed.json()
    assert updated["width"] == 100
    assert updated["height"] == 100
    assert updated["thumb_rev"] != orig_thumb_rev
    assert updated["is_edited"] is True

    # Decrypt stored asset and verify center pixel is RED and EXIF Orientation is gone
    with db_conn(settings.db_path) as con:
        row = con.execute("SELECT video_asset_id FROM media_items WHERE id = ?", (media["id"],)).fetchone()
    plain = decrypt_all(asset_path(settings.vault_dir, row["video_asset_id"]), master_key, user_id, row["video_asset_id"])
    with Image.open(io.BytesIO(plain)) as out_img:
        assert out_img.size == (100, 100)
        assert out_img.getexif().get(274) is None
        r, g, b = out_img.getpixel((50, 50))
        assert r > 200 and b < 50, f"Expected RED top half, got {(r, g, b)}"

    # Zero temp file leaks in tmp_dir
    leftovers = list(settings.tmp_dir.glob("vp-photo-*"))
    assert leftovers == []


def test_photo_edit_png_alpha_copy_and_validation(vp_env, tmp_path: Path) -> None:
    client = vp_env["client"]
    csrf = _login(vp_env)
    settings = vp_env["settings"]
    master_key = vp_env["master_key"]
    user_id = vp_env["user_id"]

    png = tmp_path / "alpha-logo.png"
    _make_rgba_png(png)
    mid = _upload_media(client, csrf, png, "image/png")["id"]

    # Copy edit with 90 deg rotation preserves RGBA alpha channel
    cp = client.post(
        f"/api/v1/media/{mid}/edit-photo",
        json={"rotate": 90, "flip_h": True, "flip_v": False, "save_mode": "copy"},
        headers={"X-CSRF-Token": csrf},
    )
    assert cp.status_code == 200, cp.text
    copy_item = cp.json()
    assert copy_item["id"] != mid
    assert copy_item["parent_media_id"] == mid
    assert copy_item["width"] == 80
    assert copy_item["height"] == 120

    with db_conn(settings.db_path) as con:
        row = con.execute("SELECT video_asset_id FROM media_items WHERE id = ?", (copy_item["id"],)).fetchone()
    plain = decrypt_all(asset_path(settings.vault_dir, row["video_asset_id"]), master_key, user_id, row["video_asset_id"])
    with Image.open(io.BytesIO(plain)) as out_img:
        assert out_img.mode == "RGBA"
        # Should contain both opaque (255) and transparent (0) alpha pixels
        alphas = set(out_img.getchannel("A").getdata())
        assert 0 in alphas and 255 in alphas

    # Strict validation: Inf/NaN crop & bad rotate -> 422
    bad_nan = client.post(
        f"/api/v1/media/{mid}/edit-photo",
        content='{"rotate": 0, "crop": {"x": NaN, "y": 0, "w": 0.5, "h": 0.5}}',
        headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
    )
    assert bad_nan.status_code == 422

    bad_rot = client.post(
        f"/api/v1/media/{mid}/edit-photo",
        json={"rotate": 45, "save_mode": "copy"},
        headers={"X-CSRF-Token": csrf},
    )
    assert bad_rot.status_code == 422


def test_non_media_upload_rejected(vp_env, tmp_path: Path) -> None:
    client = vp_env["client"]
    csrf = _login(vp_env)
    bad = tmp_path / "notes.txt"
    bad.write_text("not a media file")
    resp = _upload_file(client, csrf, bad, "text/plain")
    assert resp.status_code in (400, 415, 422)


def test_multi_toggle_filters_or_within_and_across_and_422(vp_env, tmp_path: Path) -> None:
    client = vp_env["client"]
    csrf = _login(vp_env)

    # Create 3 distinct items: 1080p horizontal video, vertical video, square photo
    v_horiz = tmp_path / "horiz-1080p.mp4"
    v_vert = tmp_path / "vert-clip.mp4"
    p_sq = tmp_path / "square-shot.png"
    _make_test_mp4(v_horiz, 1920, 1080, 1.5)
    _make_test_mp4(v_vert, 360, 640, 2.5)
    Image.new("RGB", (500, 500), (10, 160, 80)).save(p_sq, format="PNG")

    id_h = _upload_media(client, csrf, v_horiz, "video/mp4")["id"]
    id_v = _upload_media(client, csrf, v_vert, "video/mp4")["id"]
    id_p = _upload_media(client, csrf, p_sq, "image/png")["id"]

    # Mark vertical video as favorite
    client.patch(f"/api/media/{id_v}", json={"favorite": True}, headers={"X-CSRF-Token": csrf})

    # OR within group: orientations=vertical,square -> id_v + id_p
    r1 = client.get("/api/media?orientations=vertical,square")
    assert r1.status_code == 200
    ids1 = {it["id"] for it in r1.json()["items"]}
    assert ids1 == {id_v, id_p}

    # AND across groups: kinds=video & orientations=vertical & states=favorite -> only id_v
    r2 = client.get("/api/media?kinds=video&orientations=vertical&states=favorite")
    assert r2.status_code == 200
    assert [it["id"] for it in r2.json()["items"]] == [id_v]

    # qualities=1080p -> includes id_h
    r3 = client.get("/api/media?qualities=1080p")
    assert r3.status_code == 200
    assert id_h in {it["id"] for it in r3.json()["items"]}

    # Sort orders: duration_asc, size_asc, title
    for s in ("newest", "oldest", "size", "size_asc", "duration", "duration_asc", "title"):
        rs = client.get(f"/api/media?sort={s}")
        assert rs.status_code == 200, s

    # Strict allow-list 422 on invalid tokens or invalid sort
    assert client.get("/api/media?kinds=bogus").status_code == 422
    assert client.get("/api/media?orientations=diagonal").status_code == 422
    assert client.get("/api/media?qualities=8k").status_code == 422
    assert client.get("/api/media?states=deleted").status_code == 422
    assert client.get("/api/media?sort=DROP_TABLE").status_code == 422


def test_batched_collections_cover_media_ids_and_proxy_1080p(vp_env, tmp_path: Path) -> None:
    client = vp_env["client"]
    csrf = _login(vp_env)
    settings = vp_env["settings"]
    master_key = vp_env["master_key"]

    # Create 1080p video + 4 photos -> add to collection -> verify 4 cover_media_ids in batched query
    v1080 = tmp_path / "fullhd-proxy.mp4"
    _make_test_mp4(v1080, 1920, 1080, 1.5)
    vid_id = _upload_media(client, csrf, v1080, "video/mp4")["id"]

    # Generate real 720p proxy & verify both quality=proxy and quality=original play cleanly!
    res = generate_proxy_for_media(settings, master_key, vid_id)
    assert res == "done"
    assert client.get(f"/api/media/{vid_id}/stream?quality=proxy", headers={"Range": "bytes=0-1023"}).status_code == 206
    assert client.get(f"/api/media/{vid_id}/stream?quality=original", headers={"Range": "bytes=0-1023"}).status_code == 206

    col = client.post("/api/collections", json={"name": "여행 앨범"}, headers={"X-CSRF-Token": csrf}).json()
    mids = [vid_id]
    for i in range(4):
        p = tmp_path / f"shot-{i}.png"
        Image.new("RGB", (120, 90), (20 + i * 40, 120, 180)).save(p, format="PNG")
        mids.append(_upload_media(client, csrf, p, "image/png")["id"])
    for mid in mids:
        client.post(f"/api/collections/{col['id']}/items", json={"media_id": mid}, headers={"X-CSRF-Token": csrf})

    cols_resp = client.get("/api/collections")
    assert cols_resp.status_code == 200
    items = cols_resp.json()["items"]
    match = [c for c in items if c["id"] == col["id"]][0]
    assert match["item_count"] == 5
    assert len(match["cover_media_ids"]) == 4
    assert len(match["cover_thumb_urls"]) == 4
    assert all("?v=" in u for u in match["cover_thumb_urls"])


# ===== v0.2.4 security review fixes (L1, L2, L3 + index) =====

def _make_big_png(path: Path, width: int, height: int) -> None:
    """Solid PNG with the given dimensions (compresses to a few hundred KB)."""
    Image.new("RGB", (width, height), (90, 120, 150)).save(path, format="PNG", compress_level=1)


def _vault_files(settings) -> set[str]:
    return {p.name for p in settings.vault_dir.rglob("*.lfme2")}


def _referenced_assets(settings) -> set[str]:
    refs: set[str] = set()
    with db_conn(settings.db_path) as con:
        rows = con.execute(
            "SELECT video_asset_id, thumb_asset_id, preview_asset_id FROM media_items"
        ).fetchall()
    for row in rows:
        for col in ("video_asset_id", "thumb_asset_id", "preview_asset_id"):
            if row[col]:
                refs.add(f"{row[col]}.lfme2")
    return refs


def test_l1_over_80mp_photo_rejected_on_upload_and_edit(vp_env, tmp_path: Path) -> None:
    import uuid

    from app.crypto import encrypt_file

    client = vp_env["client"]
    csrf = _login(vp_env)
    settings = vp_env["settings"]

    # 10000x9000 = 90MP: above 80MP but below Pillow's 160MP error threshold.
    big = tmp_path / "huge-90mp.png"
    _make_big_png(big, 10000, 9000)
    r = _upload_file(client, csrf, big, "image/png")
    assert r.status_code == 400, r.text
    assert "80MP" in r.text
    assert _vault_files(settings) == set()

    # Exactly 80MP is still allowed (limit is "exceeds").
    ok = tmp_path / "exact-80mp.png"
    _make_big_png(ok, 10000, 8000)
    assert _upload_file(client, csrf, ok, "image/png").status_code == 201

    # Edit path: plant an encrypted 90MP photo directly (legacy rows may predate the cap).
    media_id = uuid.uuid4().hex
    asset_id = f"vid_{uuid.uuid4().hex}"
    encrypt_file(big, asset_path(settings.vault_dir, asset_id), vp_env["master_key"], vp_env["user_id"], asset_id)
    with db_conn(settings.db_path) as con:
        con.execute(
            "INSERT INTO media_items (id, owner_id, title, mime_type, video_asset_id, thumb_asset_id, "
            "preview_asset_id, created_at, ingested_at) "
            "VALUES (?, ?, 'big', 'image/png', ?, '', '', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            (media_id, vp_env["user_id"], asset_id),
        )
    ed = client.post(
        f"/api/v1/media/{media_id}/edit-photo",
        json={"rotate": 90, "save_mode": "copy"},
        headers={"X-CSRF-Token": csrf},
    )
    assert ed.status_code == 400, ed.text
    assert "80MP" in ed.text
    assert list(settings.tmp_dir.glob("vp-photo-*")) == []


def test_l1_photo_upload_decode_shares_two_slots(vp_env, tmp_path: Path, monkeypatch) -> None:
    """Photo decode slots scale with CPU count (2..8); upload more photos than the cap."""
    import threading
    import time

    from app import photo_edit
    from app.config import auto_worker_defaults

    limit = auto_worker_defaults()["photo_edit_slots"]
    assert 2 <= limit <= 8, limit

    client = vp_env["client"]
    csrf = _login(vp_env)
    active = 0
    peak = 0
    guard = threading.Lock()
    real_thumb = photo_edit._make_jpeg_thumb

    def slow_thumb(img, out_jpg, max_w=640):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.3)
            real_thumb(img, out_jpg, max_w)
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(photo_edit, "_make_jpeg_thumb", slow_thumb)
    paths = []
    count = limit + 2
    for i in range(count):
        p = tmp_path / f"slot-{i}.png"
        Image.new("RGB", (300 + i, 200), (10 * i, 80, 160)).save(p, format="PNG")
        paths.append(p)

    results: list[int] = []

    def upload(p: Path) -> None:
        results.append(_upload_file(client, csrf, p, "image/png").status_code)

    threads = [threading.Thread(target=upload, args=(p,)) for p in paths]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert sorted(results) == [201] * count
    assert peak >= 1, "no photo decode observed"
    assert peak <= limit, f"photo decode concurrency peaked at {peak} (limit {limit})"


def test_l2_overwrite_updates_source_sha256_so_original_reupload_succeeds(vp_env, tmp_path: Path) -> None:
    import hashlib

    client = vp_env["client"]
    csrf = _login(vp_env)
    settings = vp_env["settings"]

    jpg = tmp_path / "orig.jpg"
    _make_exif6_jpeg(jpg)
    original_bytes = jpg.read_bytes()
    media = _upload_media(client, csrf, jpg, "image/jpeg")

    ed = client.post(
        f"/api/v1/media/{media['id']}/edit-photo",
        json={"rotate": 90, "save_mode": "overwrite"},
        headers={"X-CSRF-Token": csrf},
    )
    assert ed.status_code == 200, ed.text

    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT video_asset_id, source_sha256 FROM media_items WHERE id = ?",
            (media["id"],),
        ).fetchone()
    stored = decrypt_all(
        asset_path(settings.vault_dir, row["video_asset_id"]),
        vp_env["master_key"],
        vp_env["user_id"],
        row["video_asset_id"],
    )
    assert row["source_sha256"] == hashlib.sha256(stored).hexdigest()
    assert row["source_sha256"] != hashlib.sha256(original_bytes).hexdigest()

    again = _upload_file(client, csrf, jpg, "image/jpeg")
    assert again.status_code == 201, again.text
    assert again.json()["duplicate"] is False


def test_l3_concurrent_overwrites_leave_no_orphan_vault_files(vp_env, tmp_path: Path) -> None:
    import threading

    client = vp_env["client"]
    csrf = _login(vp_env)
    settings = vp_env["settings"]

    png = tmp_path / "race.png"
    Image.new("RGB", (640, 480), (200, 90, 40)).save(png, format="PNG")
    media = _upload_media(client, csrf, png, "image/png")

    statuses: list[int] = []
    barrier = threading.Barrier(4)

    def overwrite(i: int) -> None:
        barrier.wait(timeout=10)
        resp = client.post(
            f"/api/v1/media/{media['id']}/edit-photo",
            json={"rotate": 90, "crop": {"x": 0.0, "y": 0.0, "w": 1.0, "h": 0.9 - i * 0.05}, "save_mode": "overwrite"},
            headers={"X-CSRF-Token": csrf},
        )
        statuses.append(resp.status_code)

    threads = [threading.Thread(target=overwrite, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert sorted(statuses) == [200, 200, 200, 200], statuses

    orphans = _vault_files(settings) - _referenced_assets(settings)
    assert orphans == set(), f"orphan vault files: {len(orphans)}"

    from app import photo_edit

    assert photo_edit._item_locks == {}


def test_collection_items_media_id_index_exists(vp_env) -> None:
    with db_conn(vp_env["settings"].db_path) as con:
        names = {r["name"] for r in con.execute("PRAGMA index_list(collection_items)").fetchall()}
    assert "idx_collection_items_media_id" in names

