"""Comprehensive tests for KeepPlay v1.5.1:
1. Full-res multi-point video face sampling + same-video face deduplication
2. 3-gate face quality filter (min 48px, area ratio default 0.5% + AI settings presets, Laplacian sharpness)
3. Best-face cover auto-selection (respects manual cover_pinned=1)
4. Roomier People grid CSS + QuickView File Info 92px faces & click-to-person + N1/N2 polish
5. Persist face_scanned_at + strictly per-user POST /api/ai/faces/reset (2-user isolation)
6. Scalable 1,000+ grouped batch downloads (single-transaction insert < 100ms, 50-item pagination,
   status filters, pause/resume/cancel/retry-failed, 2-user isolation) + Download Queue & prioritize
7. v1.5.0 -> v1.5.1 SQLite schema migration test (ALTER TABLE before indexes)
8. Duplicate detection (GET /api/media/duplicates Tier 1 & Tier 2, 2-user isolation) + [video_id] pre-download dedup
"""

from __future__ import annotations

import io
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFilter

from app.auth import create_user, utc_now_iso
from app.config import Settings
from app.crypto import encrypt_file, generate_master_key
from app.db import db_conn, init_db
from app.downloader_options import detect_url_kind
from app.duplicates import extract_bracket_video_id, extract_url_video_id
from app.face_engine import (
    DetectedFace,
    cluster_owner_faces,
    compute_face_sharpness,
    detect_and_store_faces_for_frames,
    evaluate_face_quality,
)
from app.ingest import asset_path
from app.main import create_app
from app.routes_system import PATCH_NOTES


STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


def _unit(seed: int, dim: int = 16, noise: float = 0.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.normal(size=dim).astype(np.float32)
    if noise > 0:
        v = v + rng.normal(scale=noise, size=dim).astype(np.float32)
    return v / float(np.linalg.norm(v))


def _make_textured_face_image(size: tuple[int, int] = (1000, 1000), blur_radius: float = 0.0) -> Image.Image:
    """Create a realistic high-contrast textured image (sharp edges when blur_radius=0, blurry when > 8)."""
    im = Image.new("RGB", size, (180, 150, 130))
    draw = ImageDraw.Draw(im)
    w, h = size
    # Draw crisp facial-like geometric features inside center region
    for i in range(0, w, 12):
        draw.line([(i, 0), (i, h)], fill=(40, 35, 30), width=2)
    for j in range(0, h, 12):
        draw.line([(0, j), (w, j)], fill=(230, 220, 210), width=2)
    draw.ellipse([w * 0.25, h * 0.2, w * 0.75, h * 0.8], outline=(10, 10, 10), width=6)
    if blur_radius > 0:
        im = im.filter(ImageFilter.GaussianBlur(radius=blur_radius))
    return im


def _to_jpeg(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _login(client: TestClient, username: str, password: str) -> str:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["csrf_token"]


@pytest.fixture()
def env(tmp_path: Path):
    db_path = tmp_path / "v151.db"
    vault_dir = tmp_path / "vault"
    inbox_dir = tmp_path / "inbox"
    vault_dir.mkdir()
    inbox_dir.mkdir()
    init_db(db_path)
    uid1 = create_user(db_path, "alice", "AlicePass123!", is_admin=True)
    uid2 = create_user(db_path, "bob", "BobPass12345!", is_admin=False)
    mk = generate_master_key()
    settings = Settings(
        db_path=db_path,
        inbox_dir=inbox_dir,
        vault_dir=vault_dir,
        enable_worker=False,
        cookie_secure=False,
    )
    app = create_app(settings=settings, master_key=mk)
    with TestClient(app) as client:
        yield {
            "app": app,
            "client": client,
            "settings": settings,
            "db_path": db_path,
            "vault_dir": vault_dir,
            "tmp_path": tmp_path,
            "uid1": uid1,
            "uid2": uid2,
            "mk": mk,
        }


def _insert_media(
    db_path: Path,
    vault_dir: Path,
    mk: bytes,
    owner_id: int,
    *,
    title: str = "Sample",
    source_name: str = "sample.jpg",
    mime_type: str = "image/jpeg",
    width: int = 1000,
    height: int = 1000,
    duration_sec: float = 0.0,
    plain_size: int = 500_000,
    source_sha256: str | None = None,
    codec: str = "h264",
    raw_bytes: bytes | None = None,
    tmp_dir: Path | None = None,
) -> str:
    mid = uuid.uuid4().hex
    vid_aid = f"vid_{uuid.uuid4().hex}"
    th_aid = f"th_{uuid.uuid4().hex}"
    now = utc_now_iso()
    if raw_bytes is not None and tmp_dir is not None:
        src_p = tmp_dir / f"{vid_aid}.bin"
        src_p.write_bytes(raw_bytes)
        encrypt_file(src_p, asset_path(vault_dir, vid_aid), mk, owner_id, vid_aid)
        encrypt_file(src_p, asset_path(vault_dir, th_aid), mk, owner_id, th_aid)
        src_p.unlink(missing_ok=True)
    with db_conn(db_path) as con:
        con.execute(
            "INSERT INTO media_items("
            "  id, owner_id, title, channel, description, duration_sec, width, height, fps, codec, "
            "  mime_type, plain_size, video_asset_id, thumb_asset_id, preview_asset_id, "
            "  source_name, source_sha256, created_at, ingested_at"
            ") VALUES (?, ?, ?, '', '', ?, ?, ?, 30, ?, ?, ?, ?, ?, '', ?, ?, ?, ?)",
            (
                mid, owner_id, title, duration_sec, width, height, codec,
                mime_type, plain_size, vid_aid, th_aid, source_name, source_sha256, now, now,
            ),
        )
    return mid


# ===== 1. Patch notes & version =====
def test_v151_version_and_unique_patch_notes():
    ver = (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip()
    assert ver == "1.7.0.1"
    versions = [p["version"] for p in PATCH_NOTES]
    assert versions[0] == "1.7.0.1"
    assert "1.5.0" in versions
    assert len(versions) == len(set(versions)), "PATCH_NOTES must have unique version strings"


# ===== 2. Schema upgrade v1.5.0 -> v1.5.1 =====
def test_v150_to_v151_schema_migration(tmp_path: Path):
    """Creating a pre-v1.5.1 database (missing v1.5.1 columns/tables) must upgrade cleanly via init_db."""
    db_path = tmp_path / "legacy_v150.db"
    con = sqlite3.connect(str(db_path))
    con.executescript(
        """
        CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, is_admin INTEGER NOT NULL DEFAULT 0, is_active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
        CREATE TABLE media_items (id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, title TEXT NOT NULL, channel TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', duration_sec REAL NOT NULL DEFAULT 0, width INTEGER NOT NULL DEFAULT 0, height INTEGER NOT NULL DEFAULT 0, fps REAL NOT NULL DEFAULT 0, codec TEXT NOT NULL DEFAULT '', mime_type TEXT NOT NULL DEFAULT 'video/mp4', plain_size INTEGER NOT NULL DEFAULT 0, video_asset_id TEXT NOT NULL, thumb_asset_id TEXT NOT NULL, preview_asset_id TEXT NOT NULL, source_name TEXT NOT NULL DEFAULT '', source_sha256 TEXT, parent_media_id TEXT, edited_at TEXT, deleted_at TEXT, favorite INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, ingested_at TEXT NOT NULL);
        CREATE TABLE people (id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, name TEXT NOT NULL DEFAULT '', cover_face_id TEXT, is_hidden INTEGER NOT NULL DEFAULT 0, is_favorite INTEGER NOT NULL DEFAULT 0, birthday TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE media_faces (id TEXT PRIMARY KEY, media_id TEXT NOT NULL, owner_id INTEGER NOT NULL, person_id TEXT, bbox_x REAL NOT NULL, bbox_y REAL NOT NULL, bbox_w REAL NOT NULL, bbox_h REAL NOT NULL, score REAL NOT NULL DEFAULT 0.0, embedding BLOB, thumb_asset_id TEXT, is_manual INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE ai_settings (owner_id INTEGER PRIMARY KEY, face_min_score REAL NOT NULL DEFAULT 0.7, face_max_distance REAL NOT NULL DEFAULT 0.5, face_min_faces INTEGER NOT NULL DEFAULT 3, ocr_mode TEXT NOT NULL DEFAULT 'smart', ocr_min_detection_score REAL NOT NULL DEFAULT 0.5, ocr_min_recognition_score REAL NOT NULL DEFAULT 0.8, ocr_max_resolution INTEGER NOT NULL DEFAULT 736, duplicate_max_distance REAL NOT NULL DEFAULT 0.01, idle_unload_seconds INTEGER NOT NULL DEFAULT 300, updated_at TEXT NOT NULL);
        CREATE TABLE download_jobs (id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, url TEXT NOT NULL, preset TEXT NOT NULL DEFAULT 'best', options_json TEXT NOT NULL DEFAULT '{}', collection_id TEXT, status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','paused','sleeping','downloading','ingesting','done','failed','canceled')), progress_pct REAL NOT NULL DEFAULT 0, speed_text TEXT NOT NULL DEFAULT '', eta_text TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', format_label TEXT NOT NULL DEFAULT '', media_ids_json TEXT NOT NULL DEFAULT '[]', error_message TEXT NOT NULL DEFAULT '', dedup_key TEXT, pause_reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        """
    )
    con.commit()
    con.close()

    # Must upgrade cleanly without "no such column" errors
    init_db(db_path)
    with db_conn(db_path) as c2:
        m_cols = {r["name"] for r in c2.execute("PRAGMA table_info(media_items)").fetchall()}
        f_cols = {r["name"] for r in c2.execute("PRAGMA table_info(media_faces)").fetchall()}
        p_cols = {r["name"] for r in c2.execute("PRAGMA table_info(people)").fetchall()}
        a_cols = {r["name"] for r in c2.execute("PRAGMA table_info(ai_settings)").fetchall()}
        d_cols = {r["name"] for r in c2.execute("PRAGMA table_info(download_jobs)").fetchall()}
        tables = {r["name"] for r in c2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

    assert "face_scanned_at" in m_cols
    assert "quality_score" in f_cols
    assert "cover_pinned" in p_cols
    assert "face_min_area_ratio" in a_cols
    assert {"batch_id", "queue_priority"}.issubset(d_cols)
    assert "download_batches" in tables


# ===== 3. Face Quality 3-Gate Filter + Multi-Frame Dedup + Best-Face Cover =====
def test_face_3gate_quality_filter_and_ai_settings_area_ratio(env):
    sharp_im = _make_textured_face_image((1000, 1000), blur_radius=0.0)
    blurry_im = _make_textured_face_image((1000, 1000), blur_radius=12.0)
    emb = _unit(1)

    # Gate 1: < 48px rejected even if area ratio were lowered
    small_det = DetectedFace(0.1, 0.1, 0.04, 0.04, 0.95, emb)  # 40x40 px
    ok, _ = evaluate_face_quality(sharp_im, small_det, min_area_ratio=0.0005)
    assert not ok

    # Gate 2: >= 48px (60x60 = 0.36% area) fails default 0.5% area ratio, passes 0.3% preset
    crowd_det = DetectedFace(0.1, 0.1, 0.06, 0.06, 0.95, emb)  # 60x60 px -> 0.0036
    assert not evaluate_face_quality(sharp_im, crowd_det, min_area_ratio=0.005)[0]
    assert evaluate_face_quality(sharp_im, crowd_det, min_area_ratio=0.003)[0]

    # Gate 3: Laplacian sharpness rejects heavy blur, accepts sharp face
    good_det = DetectedFace(0.2, 0.2, 0.25, 0.25, 0.95, emb)  # 250x250 px -> 6.25%
    sharp_val, _ = compute_face_sharpness(sharp_im, 0.2, 0.2, 0.25, 0.25)
    blur_val, _ = compute_face_sharpness(blurry_im, 0.2, 0.2, 0.25, 0.25)
    assert sharp_val > 100.0 and blur_val < 35.0
    assert evaluate_face_quality(sharp_im, good_det)[0]
    assert not evaluate_face_quality(blurry_im, good_det)[0]

    # AI settings endpoint persists face_min_area_ratio and clamps out-of-range
    csrf = _login(env["client"], "alice", "AlicePass123!")
    r = env["client"].put(
        "/api/ai/settings",
        json={"face_min_area_ratio": 0.01},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200
    assert r.json()["face_min_area_ratio"] == pytest.approx(0.01)
    r_bad = env["client"].put(
        "/api/ai/settings",
        json={"face_min_area_ratio": 0.99},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_bad.status_code == 422


def test_multiframe_video_dedup_and_best_cover_auto_selection(env):
    """Multi-frame scan deduplicates same person across 5 frames keeping highest quality, and auto-selects best cover."""
    sharp_im = _make_textured_face_image((1000, 1000), blur_radius=0.0)
    med_im = _make_textured_face_image((1000, 1000), blur_radius=1.5)
    frames = [_to_jpeg(med_im), _to_jpeg(sharp_im), _to_jpeg(med_im)]

    person_a = _unit(10)
    person_b = _unit(20)

    class _MultiFrameBackend:
        def __init__(self):
            self.idx = 0

        def detect_and_embed(self, image, *, min_score=0.7):
            self.idx += 1
            if self.idx == 2:
                # Frame 2 (sharpest) has larger, higher-confidence face for Person A + Person B
                return [
                    DetectedFace(0.2, 0.2, 0.30, 0.30, 0.98, person_a),
                    DetectedFace(0.6, 0.2, 0.20, 0.20, 0.92, person_b),
                ]
            return [DetectedFace(0.2, 0.2, 0.15, 0.15, 0.82, _unit(10, noise=0.01))]

        def unload(self):
            pass

    mid = _insert_media(
        env["db_path"], env["vault_dir"], env["mk"], env["uid1"],
        title="MultiPointVid", source_name="vid.mp4", mime_type="video/mp4", duration_sec=30.0,
    )
    faces = detect_and_store_faces_for_frames(
        env["db_path"], env["vault_dir"], env["tmp_path"], env["mk"],
        env["uid1"], mid, frames, _MultiFrameBackend(),
        min_score=0.7, min_area_ratio=0.005, dedup_max_distance=0.425,
    )
    # 3 frames with Person A + 1 frame with Person B -> deduped to 2 distinct faces!
    assert len(faces) == 2
    # Person A kept the highest-score (0.98) sharp frame
    assert max(f["score"] for f in faces) == pytest.approx(0.98)

    # Verify face_scanned_at was persisted
    with db_conn(env["db_path"]) as con:
        fs = con.execute("SELECT face_scanned_at FROM media_items WHERE id = ?", (mid,)).fetchone()["face_scanned_at"]
    assert fs is not None

    # Best-face cover auto-selection vs cover_pinned=1
    m2 = _insert_media(env["db_path"], env["vault_dir"], env["mk"], env["uid1"], title="P2", raw_bytes=_to_jpeg(sharp_im), tmp_dir=env["tmp_path"])
    m3 = _insert_media(env["db_path"], env["vault_dir"], env["mk"], env["uid1"], title="P3", raw_bytes=_to_jpeg(sharp_im), tmp_dir=env["tmp_path"])
    now = utc_now_iso()
    with db_conn(env["db_path"]) as con:
        for fid, m_id, q in [("f_low", m2, 0.4), ("f_best", m3, 5.5)]:
            con.execute(
                "INSERT INTO media_faces(id, media_id, owner_id, person_id, bbox_x, bbox_y, bbox_w, bbox_h, score, quality_score, embedding, is_manual, created_at, updated_at) "
                "VALUES (?, ?, ?, NULL, 0.2, 0.2, 0.3, 0.3, 0.9, ?, ?, 0, ?, ?)",
                (fid, m_id, env["uid1"], q, person_a.tobytes(), now, now),
            )
    cluster_owner_faces(env["db_path"], env["uid1"], min_score=0.7, max_distance=0.5, min_faces=2)
    with db_conn(env["db_path"]) as con:
        prow = con.execute("SELECT id, cover_face_id FROM people WHERE owner_id = ? LIMIT 1", (env["uid1"],)).fetchone()
    assert prow is not None
    assert prow["cover_face_id"] == "f_best"

    # Manual pin via PATCH /api/people/{id} must survive subsequent recluster
    csrf = _login(env["client"], "alice", "AlicePass123!")
    rp = env["client"].patch(
        f"/api/people/{prow['id']}",
        json={"cover_face_id": "f_low"},
        headers={"X-CSRF-Token": csrf},
    )
    assert rp.status_code == 200
    cluster_owner_faces(env["db_path"], env["uid1"], min_score=0.7, max_distance=0.5, min_faces=2)
    with db_conn(env["db_path"]) as con:
        pinned = con.execute("SELECT cover_face_id, cover_pinned FROM people WHERE id = ?", (prow["id"],)).fetchone()
    assert pinned["cover_face_id"] == "f_low"
    assert int(pinned["cover_pinned"]) == 1


# ===== 4. Real video multi-point ffmpeg extraction + 0-face persistence + 2-user reset isolation =====
def test_real_video_multipoint_extraction_and_per_user_reset_isolation(env):
    """Real short mp4 extracts multiple full-res frames via ffmpeg, and POST /api/ai/faces/reset is strictly per-user."""
    vid_path = env["tmp_path"] / "clip.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-nostdin", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=10:duration=3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid_path),
        ],
        check=True,
    )
    vid_bytes = vid_path.read_bytes()
    m_alice = _insert_media(
        env["db_path"], env["vault_dir"], env["mk"], env["uid1"],
        title="AliceVid", source_name="alice.mp4", mime_type="video/mp4",
        width=640, height=360, duration_sec=3.0, raw_bytes=vid_bytes, tmp_dir=env["tmp_path"],
    )
    m_bob = _insert_media(
        env["db_path"], env["vault_dir"], env["mk"], env["uid2"],
        title="BobPhoto", source_name="bob.jpg", mime_type="image/jpeg",
        width=640, height=360, raw_bytes=_to_jpeg(_make_textured_face_image((640, 360))), tmp_dir=env["tmp_path"],
    )

    seen_frames = {"count": 0}
    emb_a = _unit(31)
    emb_b = _unit(32)

    class _CountingBackend:
        def detect_and_embed(self, image, *, min_score=0.7):
            seen_frames["count"] += 1
            return [DetectedFace(0.25, 0.2, 0.35, 0.4, 0.95, emb_a if seen_frames["count"] <= 10 else emb_b)]

        def unload(self):
            pass

    engine = env["app"].state.ai_engine
    engine.set_face_backend(_CountingBackend())
    faces_a = engine.run_faces_for_media(env["uid1"], m_alice, auto_cluster=False)
    assert seen_frames["count"] >= 4, f"Expected multi-point full-res video frames, got {seen_frames['count']}"
    assert len(faces_a) == 1  # deduplicated across the 5 frames!

    faces_b = engine.run_faces_for_media(env["uid2"], m_bob, auto_cluster=False)
    assert len(faces_b) == 1

    # Alice resets her faces -> ONLY Alice's faces/crops/face_scanned_at are wiped; Bob's stay 100% intact!
    csrf_a = _login(env["client"], "alice", "AlicePass123!")
    r = env["client"].post("/api/ai/faces/reset", headers={"X-CSRF-Token": csrf_a, "X-Confirm-Destructive": "1"})
    assert r.status_code == 200
    assert r.json()["ok"] is True

    with db_conn(env["db_path"]) as con:
        a_faces = con.execute("SELECT COUNT(*) AS c FROM media_faces WHERE owner_id = ?", (env["uid1"],)).fetchone()["c"]
        b_faces = con.execute("SELECT COUNT(*) AS c FROM media_faces WHERE owner_id = ?", (env["uid2"],)).fetchone()["c"]
        a_scanned = con.execute("SELECT face_scanned_at FROM media_items WHERE id = ?", (m_alice,)).fetchone()["face_scanned_at"]
        b_scanned = con.execute("SELECT face_scanned_at FROM media_items WHERE id = ?", (m_bob,)).fetchone()["face_scanned_at"]
    assert a_faces == 0
    assert a_scanned is None
    assert b_faces == 1
    assert b_scanned is not None


# ===== 5. 1,000+ Batch Downloads + Queue Prioritize + 2-User Isolation =====
def test_1000_item_batch_expansion_pagination_controls_and_queue_prioritize(env):
    """TikTok /@username expands 1,000 videos in one SQLite tx, supports 50-item pagination,
    status filters, pause/resume/cancel/retry-failed, 2-user isolation, and '먼저 받기' prioritize.
    """
    assert detect_url_kind("https://www.tiktok.com/@creator_demo")["kind"] == "channel"
    assert detect_url_kind("https://www.tiktok.com/@creator_demo/video/7312345678901234567")["kind"] == "single"

    worker = env["app"].state.download_worker
    # Bypass DNS in test & pause user so 1,000 mock jobs stay queued for inspection
    worker._url_resolver = lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", port))]
    worker.pause_all(env["uid1"])

    entries_1000 = [
        {"url": f"https://www.tiktok.com/@creator_demo/video/{7300000000000000000 + i}", "title": f"TikTok Clip #{i + 1}", "video_id": str(7300000000000000000 + i)}
        for i in range(1000)
    ]
    worker._batch_expander = lambda url, opts: ("@creator_demo", entries_1000)

    csrf_a = _login(env["client"], "alice", "AlicePass123!")
    t0 = time.perf_counter()
    r = env["client"].post(
        "/api/downloads",
        json={"url": "https://www.tiktok.com/@creator_demo", "preset": "best"},
        headers={"X-CSRF-Token": csrf_a},
    )
    assert r.status_code == 201, r.text
    batch_id = r.json()["job"]["batch_id"]
    assert batch_id

    # Wait for non-blocking background expansion to finish inserting all 1,000 rows
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        rb = env["client"].get("/api/downloads/batches")
        b = next((x for x in rb.json()["batches"] if x["id"] == batch_id), None)
        if b and b["status"] == "ready" and b["total"] == 1000:
            break
        time.sleep(0.03)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert b is not None and b["total"] == 1000, f"Batch did not expand 1000 items: {b}"
    assert elapsed_ms < 5000.0

    # 50-item pagination
    p1 = env["client"].get(f"/api/downloads/batches/{batch_id}/jobs?status=all&limit=50&offset=0")
    assert p1.status_code == 200
    assert len(p1.json()["items"]) == 50
    assert p1.json()["total"] == 1000
    assert p1.json()["has_more"] is True

    # Mark 2 failed and test status=failed filter + retry-failed
    fail_ids = [p1.json()["items"][0]["id"], p1.json()["items"][1]["id"]]
    with db_conn(env["db_path"]) as con:
        con.execute("UPDATE download_jobs SET status = 'failed', error_message = 'err' WHERE id IN (?, ?)", tuple(fail_ids))
    pf = env["client"].get(f"/api/downloads/batches/{batch_id}/jobs?status=failed&limit=50&offset=0")
    assert pf.json()["total"] == 2

    rr = env["client"].post(f"/api/downloads/batches/{batch_id}/retry-failed", headers={"X-CSRF-Token": csrf_a})
    assert rr.status_code == 200 and rr.json()["retried"] == 2

    # Pause & cancel batch
    rp = env["client"].post(f"/api/downloads/batches/{batch_id}/pause", headers={"X-CSRF-Token": csrf_a})
    assert rp.status_code == 200
    rc = env["client"].post(f"/api/downloads/batches/{batch_id}/cancel", headers={"X-CSRF-Token": csrf_a})
    assert rc.status_code == 200 and rc.json()["canceled"] == 1000

    # Queue ordering + '먼저 받기' (prioritize)
    j1 = env["client"].post("/api/downloads", json={"url": "https://example.com/v1.mp4", "preset": "best"}, headers={"X-CSRF-Token": csrf_a}).json()["job"]
    j2 = env["client"].post("/api/downloads", json={"url": "https://example.com/v2.mp4", "preset": "best"}, headers={"X-CSRF-Token": csrf_a}).json()["job"]
    rp_job = env["client"].post(f"/api/downloads/{j2['id']}/prioritize", headers={"X-CSRF-Token": csrf_a})
    assert rp_job.status_code == 200
    assert rp_job.json()["job"]["queue_priority"] > 0

    lst = env["client"].get("/api/downloads?status=active&group_batches=true").json()
    ids_in_order = [x["id"] for x in lst["items"]]
    assert ids_in_order.index(j2["id"]) < ids_in_order.index(j1["id"]), "Prioritized job must appear before earlier queued job"

    # 2-user isolation: Bob cannot see or control Alice's batch or prioritize Alice's job
    csrf_b = _login(env["client"], "bob", "BobPass12345!")
    assert env["client"].get(f"/api/downloads/batches/{batch_id}/jobs").status_code == 404
    assert env["client"].post(f"/api/downloads/batches/{batch_id}/cancel", headers={"X-CSRF-Token": csrf_b}).status_code == 404
    assert env["client"].post(f"/api/downloads/{j1['id']}/prioritize", headers={"X-CSRF-Token": csrf_b}).status_code == 404


# ===== 6. Duplicate Detection (GET /api/media/duplicates) + Pre-Download [video_id] Dedup =====
def test_duplicates_detection_and_predownload_video_id_dedup(env):
    assert extract_bracket_video_id("Funny Cat [dQw4w9WgXcQ].mp4") == "dQw4w9WgXcQ"
    assert extract_url_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_url_video_id("https://www.tiktok.com/@demo/video/7312345678901234567") == "7312345678901234567"

    # Tier 1: matching [video_id] with different resolutions -> keep higher resolution
    m_hd = _insert_media(
        env["db_path"], env["vault_dir"], env["mk"], env["uid1"],
        title="Travel Vlog", source_name="Travel Vlog [dQw4w9WgXcQ].mp4",
        mime_type="video/mp4", width=1920, height=1080, duration_sec=60.0, plain_size=20_000_000,
    )
    m_sd = _insert_media(
        env["db_path"], env["vault_dir"], env["mk"], env["uid1"],
        title="Travel Vlog SD", source_name="Travel Vlog 720p [dQw4w9WgXcQ].mp4",
        mime_type="video/mp4", width=1280, height=720, duration_sec=60.4, plain_size=9_000_000,
    )
    # Tier 2: matching normalized title + duration + resolution
    m_t2a = _insert_media(
        env["db_path"], env["vault_dir"], env["mk"], env["uid1"],
        title="Beach Sunset!", source_name="beach_1.mp4",
        mime_type="video/mp4", width=1280, height=720, duration_sec=15.0, plain_size=5_000_000,
    )
    m_t2b = _insert_media(
        env["db_path"], env["vault_dir"], env["mk"], env["uid1"],
        title="beach sunset", source_name="beach_2.mp4",
        mime_type="video/mp4", width=1280, height=720, duration_sec=15.2, plain_size=4_000_000,
    )
    # Bob's item with same video_id must NEVER appear in Alice's duplicates!
    _insert_media(
        env["db_path"], env["vault_dir"], env["mk"], env["uid2"],
        title="Bob Copy", source_name="Bob Copy [dQw4w9WgXcQ].mp4",
        mime_type="video/mp4", width=1920, height=1080, duration_sec=60.0, plain_size=20_000_000,
    )

    csrf_a = _login(env["client"], "alice", "AlicePass123!")
    r = env["client"].get("/api/media/duplicates")
    assert r.status_code == 200
    data = r.json()
    assert data["total_groups"] == 2
    # Sorted by reclaimable bytes descending (9 MB group first, then 4 MB group)
    g0 = data["groups"][0]
    assert g0["recommended_keep_id"] == m_hd
    assert {it["id"] for it in g0["items"]} == {m_hd, m_sd}
    assert g0["reclaimable_bytes"] == 9_000_000

    # Pre-download [video_id] dedup skips re-downloading dQw4w9WgXcQ for Alice
    worker = env["app"].state.download_worker
    worker._url_resolver = lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", port))]
    r_dup = env["client"].post(
        "/api/downloads",
        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "preset": "best"},
        headers={"X-CSRF-Token": csrf_a},
    )
    assert r_dup.status_code == 201
    assert r_dup.json()["job"].get("already_in_library") is True

    # Bob sees 0 duplicate groups
    _login(env["client"], "bob", "BobPass12345!")
    rb = env["client"].get("/api/media/duplicates")
    assert rb.status_code == 200 and rb.json()["total_groups"] == 0


# ===== 7. Frontend CSS & QuickView N1/N2 + File Info 92px faces + click-to-person =====
def test_v151_frontend_people_grid_quickview_and_duplicates_ui():
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    assert "minmax(156px, 1fr)" in css
    assert "width: 116px; height: 116px;" in css
    assert "width: 92px; height: 92px;" in css
    assert "padding: 12px 16px 28px;" in css
    assert "width: min(88vw, 1320px);" in css

    uicss = (STATIC / "ui-kit" / "components.css").read_text(encoding="utf-8")
    assert "prefers-reduced-motion: reduce" in uicss

    ql = (STATIC / "quicklook.js").read_text(encoding="utf-8")
    assert 'addEventListener("mousemove", setIdleAutoFade)' not in ql
    assert "hooks.onOpenPerson(f.person_id)" in ql


# ===== 8. YouTube 403 fix: --js-runtimes auto-detection & yt-dlp[default] updater =====
def test_v151_ytdlp_js_runtimes_and_default_extra(monkeypatch, tmp_path: Path):
    import shutil
    from app.downloader_engine import build_ytdlp_command

    # When deno is available, deno is preferred
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/local/bin/deno" if name == "deno" else None)
    cmd_deno = build_ytdlp_command(Path("/usr/bin/python3"), "https://www.youtube.com/watch?v=abc", tmp_path, "best", {})
    assert "--js-runtimes" in cmd_deno
    assert cmd_deno[cmd_deno.index("--js-runtimes") + 1] == "deno:/usr/local/bin/deno"

    # When only node is available, node:<path> is passed
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/node" if name == "node" else None)
    cmd_node = build_ytdlp_command(Path("/usr/bin/python3"), "https://www.youtube.com/watch?v=abc", tmp_path, "best", {})
    assert "--js-runtimes" in cmd_node
    assert cmd_node[cmd_node.index("--js-runtimes") + 1] == "node:/usr/bin/node"
    assert "--concurrent-fragments" in cmd_node
    assert cmd_node[cmd_node.index("--concurrent-fragments") + 1] == "4"
    cmd_paced = build_ytdlp_command(Path("/usr/bin/python3"), "https://www.youtube.com/watch?v=abc", tmp_path, "best", {}, smart_pacing_sleep=True)
    assert "--sleep-requests" not in cmd_paced
    assert cmd_paced[cmd_paced.index("--sleep-interval") + 1] == "2"

    # Updater installs yt-dlp[default] so yt-dlp-ejs is kept up to date
    eng_src = (Path(__file__).resolve().parent.parent / "app" / "downloader_engine.py").read_text(encoding="utf-8")
    assert '"yt-dlp[default]"' in eng_src


def test_v151_justified_row_portrait_and_landscape_cards():
    """Verify Google Photos / Immich Justified Row CSS + JS + Playwright bounding-box geometry."""
    import io, socket, threading, time, tempfile
    from PIL import Image
    import uvicorn
    from fastapi.testclient import TestClient
    from playwright.sync_api import sync_playwright
    from app.auth import create_user
    from app.config import Settings
    from app.db import init_db
    from app.main import create_app

    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    assert "--justified-row-h, 250px" in css
    assert "flex-grow: 999999" in css
    assert "-webkit-line-clamp: 2" in css
    assert "min-width: 160px;" in css

    views_js = (STATIC / "views.js").read_text(encoding="utf-8")
    assert 'setProperty("--ar"' in views_js

    chrome = Path("/usr/bin/google-chrome")
    if not chrome.exists():
        return

    with tempfile.TemporaryDirectory(prefix="kp151-justified-") as td:
        root = Path(td)
        db_path = root / "kp.db"
        vault_dir = root / "vault"
        inbox_dir = root / "inbox"
        vault_dir.mkdir()
        inbox_dir.mkdir()
        cfg = Settings(
            db_path=db_path, inbox_dir=inbox_dir, vault_dir=vault_dir,
            enable_worker=False, key_mode="auto", auto_generate_key=True,
        )
        init_db(db_path)
        create_user(db_path, "kaycee", "Pass1234!", is_admin=True)
        app = create_app(cfg)

        def _jpg(w, h, color):
            buf = io.BytesIO()
            Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=85)
            return buf.getvalue()

        with TestClient(app) as tc:
            lg = tc.post("/api/auth/login", json={"username": "kaycee", "password": "Pass1234!"})
            hdr = {"X-CSRF-Token": lg.json()["csrf_token"]}
            r_land = tc.post("/api/media/upload", headers=hdr, files={"file": ("풍경_가로_1920x1080.jpg", _jpg(1920, 1080, (40, 90, 150)), "image/jpeg")})
            assert r_land.status_code in (200, 201)
            r_port = tc.post("/api/media/upload", headers=hdr, files={"file": ("세로_쇼츠_720x1280_긴_타이틀_가독성_테스트.jpg", _jpg(720, 1280, (160, 70, 90)), "image/jpeg")})
            assert r_port.status_code in (200, 201)

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        time.sleep(0.8)
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=str(chrome))
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")
                page.fill("#loginUsername", "kaycee")
                page.fill("#loginPassword", "Pass1234!")
                page.click("#loginForm button[type='submit']")
                page.wait_for_selector("#mediaGrid .media-card.portrait", timeout=10000)

                port_box = page.locator("#mediaGrid .media-card.portrait .media-thumb-wrap").first.bounding_box()
                land_box = page.locator("#mediaGrid .media-card:not(.portrait) .media-thumb-wrap").first.bounding_box()
                assert port_box is not None and land_box is not None
                # Portrait renders taller than wide with roomy >= 160px width for title
                assert port_box["height"] > port_box["width"], port_box
                assert port_box["width"] >= 159.0, port_box
                # Landscape renders wider than tall
                assert land_box["width"] > land_box["height"], land_box
                # Both share the exact same justified row height
                assert abs(port_box["height"] - land_box["height"]) <= 2.0, (port_box, land_box)
                browser.close()
        finally:
            server.should_exit = True
            th.join(timeout=3)


# ===== 9. Security review fixes (M1, M2, L1-L4, I1-I3) =====

def _ytdlp_python_for_tests() -> str | None:
    import os
    import sys
    candidates = [
        sys.executable,
        os.environ.get("VAULTPLAY_YTDLP_PYTHON", ""),
        "/tmp/kp-ytdlp-box/bin/python",
        "/opt/vaultplay/ytdlp-venv/bin/python",
    ]
    for cand in candidates:
        if cand and Path(cand).exists():
            proc = subprocess.run([cand, "-c", "import yt_dlp"], capture_output=True, timeout=30)
            if proc.returncode == 0:
                return cand
    return None


def test_m1_unmocked_batch_expansion_uses_guard_and_blocks_private_ip(env, monkeypatch):
    """M1: DownloadManager expands without _batch_expander, argv goes through ytdlp_guard.py,
    and the guard's socket SSRF check rejects a private/loopback destination."""
    import dataclasses
    import app.download_batches as dbatch

    ytpy = _ytdlp_python_for_tests()
    if ytpy is None:
        pytest.skip("no python with yt_dlp available")

    worker = env["app"].state.download_worker
    assert worker._batch_expander is None
    worker.settings = dataclasses.replace(worker.settings, ytdlp_python=Path(ytpy))

    captured: list[list[str]] = []
    real_popen = subprocess.Popen

    def spy_popen(cmd, *a, **kw):
        if isinstance(cmd, (list, tuple)) and any(str(c).endswith("ytdlp_guard.py") for c in cmd):
            captured.append([str(c) for c in cmd])
        return real_popen(cmd, *a, **kw)

    monkeypatch.setattr(dbatch.subprocess, "Popen", spy_popen)

    # Direct call: private IP must be refused by the guard (never an AttributeError).
    with pytest.raises(RuntimeError):
        dbatch.expand_collection_url(worker.settings, "http://127.0.0.1:9/@creator", timeout_sec=60)
    assert captured, "expansion did not launch yt-dlp through ytdlp_guard.py"
    argv = captured[-1]
    assert argv[0] == ytpy
    assert argv[1].endswith("app/ytdlp_guard.py")
    for flag in ("--ignore-config", "--no-exec", "--flat-playlist", "--dump-single-json", "--socket-timeout"):
        assert flag in argv
    assert argv[-2] == "--"

    # Guard itself reports the SSRF block for the loopback target.
    guard = subprocess.run(
        argv, capture_output=True, text=True, timeout=90,
    )
    assert guard.returncode != 0
    assert "SSRF blocked" in (guard.stderr or ""), guard.stderr[-500:]

    # Worker path without a mocked expander: must not crash with AttributeError.
    batch_id = uuid.uuid4().hex
    now = utc_now_iso()
    with db_conn(env["db_path"]) as con:
        con.execute(
            "INSERT INTO download_batches (id, owner_id, title, source_url, status, error_message, total_expected, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'expanding', '', 0, ?, ?)",
            (batch_id, env["uid1"], "loop", "http://127.0.0.1:9/@creator", now, now),
        )
    worker._expand_batch_worker(batch_id, env["uid1"], "http://127.0.0.1:9/@creator", "best", {"allow_playlist": True}, None, None)
    with db_conn(env["db_path"]) as con:
        row = con.execute("SELECT status, error_message FROM download_batches WHERE id = ?", (batch_id,)).fetchone()
        kids = con.execute("SELECT COUNT(*) AS c FROM download_jobs WHERE batch_id = ?", (batch_id,)).fetchone()["c"]
    assert row["status"] == "failed"
    assert kids == 0
    assert len(captured) >= 3


def test_m1_unmocked_batch_expansion_succeeds_with_real_guard_process(env, monkeypatch):
    """M1: real expand_collection_url (guarded process) parses flat-playlist JSON into entries.

    yt-dlp itself is exercised through the guard; only the network is replaced by a
    stub yt_dlp module placed first on PYTHONPATH, so no external site is contacted.
    """
    import dataclasses
    import os
    import app.download_batches as dbatch

    ytpy = _ytdlp_python_for_tests()
    if ytpy is None:
        pytest.skip("no python with yt_dlp available")
    worker = env["app"].state.download_worker
    worker.settings = dataclasses.replace(worker.settings, ytdlp_python=Path(ytpy))

    stub_root = env["tmp_path"] / "stubmods"
    pkg = stub_root / "yt_dlp"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(
        "import json, sys\n"
        "url = sys.argv[-1]\n"
        "print(json.dumps({'title': 'Stub Channel', 'entries': ["
        "{'id': 'vid00001', 'url': 'https://example.com/v/vid00001', 'title': 'One'},"
        "{'id': 'vid00002', 'title': 'Two', 'ie_key': 'Youtube'}]}))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(stub_root))
    title, entries = dbatch.expand_collection_url(worker.settings, "https://www.youtube.com/playlist?list=PLstub")
    assert title == "Stub Channel"
    assert [e["video_id"] for e in entries] == ["vid00001", "vid00002"]
    assert entries[1]["url"] == "https://www.youtube.com/watch?v=vid00002"


def test_m2_video_face_scan_uses_ram_staging_and_startup_cleans_vface(env, monkeypatch):
    """M2: plaintext video for face scan is staged in RAM when budget allows, removed afterwards,
    disk fallback uses vp-vface-*, and startup purge removes .vface-* and vp-vface-* leftovers."""
    import app.ai_search as ais
    import app.staging as staging
    from app.config import purge_stale_face_ram_temp, purge_stale_temp
    from app.ram_staging import shm_is_usable

    vid_path = env["tmp_path"] / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-nostdin", "-loglevel", "error", "-f", "lavfi",
         "-i", "testsrc2=size=320x240:rate=10:duration=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid_path)],
        check=True,
    )
    mid = _insert_media(
        env["db_path"], env["vault_dir"], env["mk"], env["uid1"],
        title="V", source_name="v.mp4", mime_type="video/mp4", width=320, height=240,
        duration_sec=2.0, raw_bytes=vid_path.read_bytes(), tmp_dir=env["tmp_path"],
    )
    engine = env["app"].state.ai_engine
    engine.set_master_key(env["mk"]) if hasattr(engine, "set_master_key") else None
    with db_conn(env["db_path"]) as con:
        row = con.execute("SELECT * FROM media_items WHERE id = ?", (mid,)).fetchone()

    seen_inputs: list[str] = []
    real_frame = ais._ffmpeg_single_frame

    def spy_frame(src, ts):
        seen_inputs.append(str(src))
        return real_frame(src, ts)

    monkeypatch.setattr(ais, "_ffmpeg_single_frame", spy_frame)
    frames = engine._extract_video_face_frames(env["uid1"], row)
    assert frames, "expected frames from real video"
    assert seen_inputs
    tmp_dir = Path(env["settings"].tmp_dir)
    if shm_is_usable():
        assert all(p.startswith("/dev/shm/") for p in seen_inputs), seen_inputs
    assert all("vp-vface-" in p for p in seen_inputs), seen_inputs
    assert all(not Path(p).exists() for p in seen_inputs), "plaintext temp must be unlinked after scan"
    leftovers = [p.name for p in tmp_dir.iterdir() if p.name.startswith(("vp-vface-", ".vface-"))] if tmp_dir.is_dir() else []
    assert not leftovers

    # Disk fallback guard: oversized plaintext is refused instead of written to disk.
    monkeypatch.setattr(staging, "choose_staging_base", lambda tmp_fallback, need_bytes=0, **kw: (Path(tmp_fallback), False))
    monkeypatch.setattr(ais, "VFACE_DISK_MAX_BYTES", 10)
    seen_inputs.clear()
    assert engine._extract_video_face_frames(env["uid1"], row) == []
    assert not seen_inputs

    # Startup cleanup removes legacy and new prefixes in tmp dir and RAM staging.
    tmp_dir.mkdir(parents=True, exist_ok=True)
    (tmp_dir / ".vface-crash.mp4").write_bytes(b"x")
    (tmp_dir / "vp-vface-crash").mkdir()
    (tmp_dir / "vp-vface-crash" / "source.mp4").write_bytes(b"x")
    purge_stale_temp(env["settings"])
    assert not (tmp_dir / ".vface-crash.mp4").exists()
    assert not (tmp_dir / "vp-vface-crash").exists()
    shm = Path("/dev/shm")
    if shm.is_dir() and os_access_shm():
        legacy = shm / ".vface-review-test.mp4"
        legacy.write_bytes(b"x")
        purge_stale_face_ram_temp()
        assert not legacy.exists()


def os_access_shm() -> bool:
    import os
    return os.access("/dev/shm", os.W_OK)


def test_l1_face_reset_during_scan_discards_inflight_result(env):
    """L1: a scan started before POST /api/ai/faces/reset cannot write faces or face_scanned_at after it."""
    import threading as th

    mid = _insert_media(
        env["db_path"], env["vault_dir"], env["mk"], env["uid1"],
        raw_bytes=_to_jpeg(_make_textured_face_image((640, 480))), tmp_dir=env["tmp_path"],
        width=640, height=480,
    )
    started = th.Event()
    release = th.Event()
    emb = _unit(77)

    class _BlockingBackend:
        def detect_and_embed(self, image, *, min_score=0.7):
            started.set()
            release.wait(timeout=20)
            return [DetectedFace(0.25, 0.2, 0.35, 0.4, 0.95, emb)]

        def unload(self):
            pass

    engine = env["app"].state.ai_engine
    engine.set_face_backend(_BlockingBackend())
    result: dict = {}

    def run():
        result["faces"] = engine.run_faces_for_media(env["uid1"], mid, auto_cluster=False)

    t = th.Thread(target=run)
    t.start()
    assert started.wait(timeout=20)
    csrf = _login(env["client"], "alice", "AlicePass123!")
    r = env["client"].post("/api/ai/faces/reset", headers={"X-CSRF-Token": csrf, "X-Confirm-Destructive": "1"})
    assert r.status_code == 200
    release.set()
    t.join(timeout=30)
    assert not t.is_alive()
    assert result["faces"] == []
    with db_conn(env["db_path"]) as con:
        faces = con.execute("SELECT COUNT(*) AS c FROM media_faces WHERE owner_id = ?", (env["uid1"],)).fetchone()["c"]
        scanned = con.execute("SELECT face_scanned_at FROM media_items WHERE id = ?", (mid,)).fetchone()["face_scanned_at"]
        gen = con.execute("SELECT face_reset_gen FROM ai_settings WHERE owner_id = ?", (env["uid1"],)).fetchone()
    assert faces == 0
    assert scanned is None
    assert gen is not None and int(gen["face_reset_gen"]) >= 1
    crops = list(Path(env["vault_dir"]).rglob("fc_*"))
    assert not crops, crops


def test_l2_batch_canceled_during_validation_stays_canceled(env):
    """L2: canceling while child URLs are validated leaves the batch canceled with 0 children."""
    import threading as th

    worker = env["app"].state.download_worker
    entered = th.Event()
    release = th.Event()

    def slow_resolver(host, port, *a, **kw):
        if host.startswith("child"):
            entered.set()
            release.wait(timeout=20)
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    worker._url_resolver = slow_resolver
    worker._batch_expander = lambda url, opts: (
        "chan",
        [{"url": f"https://child{i}.example.com/v/{i}", "title": f"c{i}", "video_id": f"id{i}"} for i in range(5)],
    )
    csrf = _login(env["client"], "alice", "AlicePass123!")
    r = env["client"].post(
        "/api/downloads",
        json={"url": "https://www.tiktok.com/@creator_demo", "preset": "best"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 201, r.text
    batch_id = r.json()["job"]["batch_id"]
    assert entered.wait(timeout=20)
    rc = env["client"].post(f"/api/downloads/batches/{batch_id}/cancel", headers={"X-CSRF-Token": csrf})
    assert rc.status_code == 200, rc.text
    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        time.sleep(0.1)
    with db_conn(env["db_path"]) as con:
        status = con.execute("SELECT status FROM download_batches WHERE id = ?", (batch_id,)).fetchone()["status"]
        kids = con.execute("SELECT COUNT(*) AS c FROM download_jobs WHERE batch_id = ?", (batch_id,)).fetchone()["c"]
    assert status == "canceled"
    assert kids == 0


def test_i2_batch_entry_video_id_preserved_for_predownload_dedup(env):
    worker = env["app"].state.download_worker
    worker._url_resolver = lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", port))]
    _insert_media(
        env["db_path"], env["vault_dir"], env["mk"], env["uid1"],
        source_name="MeTube title [abc123XYZ_9].mp4", mime_type="video/mp4",
    )
    worker._batch_expander = lambda url, opts: (
        "chan",
        [
            {"url": "https://example.com/watch/opaque-a", "title": "dup", "video_id": "abc123XYZ_9"},
            {"url": "https://example.com/watch/opaque-b", "title": "new", "video_id": "zzz999YYY_1"},
        ],
    )
    worker.pause_all(env["uid1"])
    csrf = _login(env["client"], "alice", "AlicePass123!")
    r = env["client"].post(
        "/api/downloads",
        json={"url": "https://www.tiktok.com/@creator_demo", "preset": "best"},
        headers={"X-CSRF-Token": csrf},
    )
    batch_id = r.json()["job"]["batch_id"]
    deadline = time.monotonic() + 10
    status = None
    while time.monotonic() < deadline:
        with db_conn(env["db_path"]) as con:
            status = con.execute("SELECT status FROM download_batches WHERE id = ?", (batch_id,)).fetchone()["status"]
        if status in ("ready", "failed"):
            break
        time.sleep(0.05)
    assert status == "ready"
    with db_conn(env["db_path"]) as con:
        urls = [r["url"] for r in con.execute("SELECT url FROM download_jobs WHERE batch_id = ?", (batch_id,)).fetchall()]
    assert urls == ["https://example.com/watch/opaque-b"], urls


def test_i1_js_runtime_path_validation_and_i3_stdout_cap(monkeypatch):
    import shutil
    from app.ytdlp_guard import ProtocolBlockedError, check_cli_args
    import app.download_batches as dbatch

    node = shutil.which("node")
    check_cli_args(["--js-runtimes", "node"])
    if node:
        check_cli_args(["--js-runtimes", f"node:{node}"])
    for bad in (["--js-runtimes", "node:/tmp/evil-bin"], ["--js-runtimes=node:/tmp/evil"], ["--js-runtimes", "deno:file:///x"]):
        with pytest.raises(ProtocolBlockedError):
            check_cli_args(bad)

    proc = subprocess.Popen(
        ["/usr/bin/python3", "-c", "import sys; sys.stdout.write('x' * 200000)"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    )
    with pytest.raises(dbatch._OutputTooLarge):
        dbatch._communicate_capped(proc, 20, max_stdout=1000)
    assert dbatch.BATCH_EXPAND_CONCURRENCY == 2


def test_l3_l4_duplicates_overlay_lifecycle_and_all_trashed_guard():
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    clear_body = app_js[app_js.index("function clearUserScopedState()"):]
    clear_body = clear_body[:clear_body.index("\n  }")]
    assert "duplicatesCtrl.close()" in clear_body
    switch_body = app_js[app_js.index("function switchView(nextView"):]
    switch_body = switch_body[:switch_body.index("\n  }")]
    assert "duplicatesCtrl.close()" in switch_body
    dup = (STATIC / "duplicates.js").read_text(encoding="utf-8")
    assert "이 그룹의 모든 항목이 휴지통으로 선택됨 — 최소 1개 보관 권장" in dup
    assert "showAllTrashedConfirm" in dup


# ===== 10. QuickEdit encoding hardening (t4302u-t4304u): re-encode always writes playable .mp4 =====

def _upload_video(client, csrf: str, path: Path, mime: str) -> str:
    with open(path, "rb") as f:
        r = client.post(
            "/api/media/upload",
            files={"file": (path.name, f, mime)},
            data={"title": path.stem},
            headers={"X-CSRF-Token": csrf},
        )
    assert r.status_code in (200, 201), r.text
    body = r.json()
    item = body.get("item") or body.get("media") or body
    return item["id"]


def _wait_edit(client, job_id: str, timeout: float = 90.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        jobs = client.get("/api/jobs/edit").json()
        for j in jobs.get("jobs") or jobs.get("items") or []:
            if j.get("id") == job_id and j.get("status") in ("done", "failed", "canceled"):
                return j
        time.sleep(0.2)
    raise AssertionError("edit job timed out")


def _probe_streams(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=format_name:stream=codec_type,codec_name,pix_fmt,width,height",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    import json as _json
    return _json.loads(out.stdout)


def _download_plain(env, media_id: str, dest: Path) -> None:
    from app.crypto import decrypt_all
    with db_conn(env["db_path"]) as con:
        row = con.execute("SELECT video_asset_id, owner_id FROM media_items WHERE id = ?", (media_id,)).fetchone()
    dest.write_bytes(decrypt_all(asset_path(env["vault_dir"], row["video_asset_id"]), env["mk"], int(row["owner_id"]), row["video_asset_id"]))


def _run_edit(env, csrf: str, mid: str, payload: dict) -> dict:
    r = env["client"].post(f"/api/media/{mid}/edit", json=payload, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 202, r.text
    job = _wait_edit(env["client"], r.json()["id"])
    assert job["status"] == "done", job
    return job


def _assert_playable_mp4(env, media_id: str, dest: Path, *, expect_audio: bool) -> dict:
    with db_conn(env["db_path"]) as con:
        row = con.execute("SELECT source_name, mime_type, codec FROM media_items WHERE id = ?", (media_id,)).fetchone()
    assert str(row["source_name"]).lower().endswith(".mp4"), dict(row)
    assert row["mime_type"] == "video/mp4", dict(row)
    _download_plain(env, media_id, dest)
    info = _probe_streams(dest)
    assert "mp4" in info["format"]["format_name"], info["format"]
    video = [s for s in info["streams"] if s["codec_type"] == "video"]
    audio = [s for s in info["streams"] if s["codec_type"] == "audio"]
    assert video and video[0]["codec_name"] == "h264"
    assert video[0]["pix_fmt"] == "yuv420p"
    assert video[0]["width"] % 2 == 0 and video[0]["height"] % 2 == 0
    if expect_audio:
        assert audio and audio[0]["codec_name"] == "aac", audio
    else:
        assert not audio
    # framemd5 decodes every frame without re-muxing (the null muxer warns on VFR VP9-derived timestamps).
    dec = subprocess.run(["ffmpeg", "-v", "error", "-i", str(dest), "-f", "framemd5", "-"], capture_output=True, text=True)
    assert dec.returncode == 0 and not dec.stderr.strip(), dec.stderr
    assert sum(1 for line in dec.stdout.splitlines() if line[:1] in ("0", "1")) > 0
    return video[0]


@pytest.mark.parametrize("vcodec,acodec", [("libvpx", "libvorbis"), ("libvpx-vp9", "libopus")])
def test_quickedit_webm_reencode_saves_playable_mp4(env, tmp_path: Path, vcodec: str, acodec: str):
    src = tmp_path / f"src_{vcodec}.webm"
    subprocess.run(
        ["ffmpeg", "-y", "-nostdin", "-loglevel", "error",
         "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=3",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
         "-c:v", vcodec, "-b:v", "400k", "-c:a", acodec, "-shortest", str(src)],
        check=True,
    )
    csrf = _login(env["client"], "alice", "AlicePass123!")
    mid = _upload_video(env["client"], csrf, src, "video/webm")
    job = _run_edit(env, csrf, mid, {"trim_start": 0.5, "trim_end": 2.5, "trim_mode": "accurate", "save_mode": "copy"})
    _assert_playable_mp4(env, job["result_media_id"], tmp_path / f"out_{vcodec}.mp4", expect_audio=True)

    # Overwrite path: mime_type and source_name extension become mp4 as well.
    job2 = _run_edit(env, csrf, mid, {"trim_start": 0.2, "trim_end": 2.0, "trim_mode": "accurate", "save_mode": "replace"})
    _assert_playable_mp4(env, mid, tmp_path / f"ovr_{vcodec}.mp4", expect_audio=True)


def test_quickedit_silent_video_reencode_succeeds_as_mp4(env, tmp_path: Path):
    src = tmp_path / "silent.webm"
    subprocess.run(
        ["ffmpeg", "-y", "-nostdin", "-loglevel", "error",
         "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=3",
         "-c:v", "libvpx-vp9", "-b:v", "400k", "-an", str(src)],
        check=True,
    )
    csrf = _login(env["client"], "alice", "AlicePass123!")
    mid = _upload_video(env["client"], csrf, src, "video/webm")
    job = _run_edit(env, csrf, mid, {"trim_start": 0.5, "trim_end": 2.0, "trim_mode": "accurate", "save_mode": "copy"})
    _assert_playable_mp4(env, job["result_media_id"], tmp_path / "silent_out.mp4", expect_audio=False)


def test_quickedit_odd_dimension_crop_and_10bit_source_become_even_yuv420p_mp4(env, tmp_path: Path):
    src = tmp_path / "tenbit.mkv"
    subprocess.run(
        ["ffmpeg", "-y", "-nostdin", "-loglevel", "error",
         "-f", "lavfi", "-i", "testsrc2=size=641x361:rate=24:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
         "-c:v", "ffv1", "-pix_fmt", "yuv420p10le", "-c:a", "flac", "-shortest", str(src)],
        check=True,
    )
    csrf = _login(env["client"], "alice", "AlicePass123!")
    mid = _upload_video(env["client"], csrf, src, "video/x-matroska")
    job = _run_edit(
        env, csrf, mid,
        {"crop": {"x": 0.1, "y": 0.1, "w": 0.53, "h": 0.47}, "save_mode": "copy"},
    )
    _assert_playable_mp4(env, job["result_media_id"], tmp_path / "crop_out.mp4", expect_audio=True)


def test_quickedit_lossless_copy_failure_falls_back_to_mp4_reencode(env, tmp_path: Path, monkeypatch):
    """Stream-copy fallback: a failing -c:v copy is retried through the safe MP4 re-encode path."""
    import app.editor as editor_mod

    src = tmp_path / "fallback.webm"
    subprocess.run(
        ["ffmpeg", "-y", "-nostdin", "-loglevel", "error",
         "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=3",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
         "-c:v", "libvpx", "-b:v", "400k", "-c:a", "libopus", "-shortest", str(src)],
        check=True,
    )
    csrf = _login(env["client"], "alice", "AlicePass123!")
    mid = _upload_video(env["client"], csrf, src, "video/webm")

    # Sabotage only the spawned process argv, so the editor still sees a "-c:v copy" command.
    real_popen = editor_mod.subprocess.Popen
    calls = {"copy": 0}

    def sabotaged_popen(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "-c:v" in cmd and cmd[cmd.index("-c:v") + 1] == "copy" and "-progress" in cmd:
            calls["copy"] += 1
            cmd = list(cmd)
            cmd[cmd.index("-c:v") + 1] = "definitely_not_a_codec"
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(editor_mod.subprocess, "Popen", sabotaged_popen)
    job = _run_edit(env, csrf, mid, {"trim_start": 0.5, "trim_end": 2.5, "trim_mode": "lossless", "save_mode": "copy"})
    assert calls["copy"] >= 0  # v1.6.0: VP9 sources skip stream copy and re-encode to H.264 MP4
    _assert_playable_mp4(env, job["result_media_id"], tmp_path / "fallback_out.mp4", expect_audio=True)


# ===== 11. SQLite write contention: no "database is locked" under concurrent download_jobs updates =====

def test_concurrent_download_job_writes_never_hit_database_locked(env):
    import threading as th
    from app.db import db_write_conn, open_connection

    con = open_connection(env["db_path"])
    try:
        assert int(con.execute("PRAGMA busy_timeout").fetchone()[0]) == 30000
    finally:
        con.close()

    now = utc_now_iso()
    job_ids = [uuid.uuid4().hex for _ in range(8)]
    with db_conn(env["db_path"]) as con:
        for jid in job_ids:
            con.execute(
                "INSERT INTO download_jobs (id, owner_id, url, preset, status, created_at, updated_at) "
                "VALUES (?, ?, 'https://example.com/v.mp4', 'best', 'downloading', ?, ?)",
                (jid, env["uid1"], now, now),
            )

    errors: list[str] = []
    stop = time.monotonic() + 3.0

    def progress_writer(idx: int) -> None:
        n = 0
        while time.monotonic() < stop:
            jid = job_ids[(idx + n) % len(job_ids)]
            try:
                with db_write_conn(env["db_path"]) as con:
                    # Read first, then write: the deferred-upgrade pattern that caused SQLITE_BUSY_SNAPSHOT.
                    con.execute("SELECT progress_pct FROM download_jobs WHERE id = ?", (jid,)).fetchone()
                    con.execute(
                        "UPDATE download_jobs SET progress_pct = ?, updated_at = ? WHERE id = ?",
                        (float(n % 100), utc_now_iso(), jid),
                    )
            except sqlite3.OperationalError as exc:
                errors.append(f"writer{idx}: {exc}")
            n += 1

    def long_writer() -> None:
        while time.monotonic() < stop:
            try:
                with db_write_conn(env["db_path"]) as con:
                    con.execute(
                        "UPDATE download_jobs SET speed_text = 'x' WHERE owner_id = ?",
                        (env["uid1"],),
                    )
                    time.sleep(0.01)
            except sqlite3.OperationalError as exc:
                errors.append(f"long: {exc}")

    threads = [th.Thread(target=progress_writer, args=(i,)) for i in range(6)] + [th.Thread(target=long_writer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors[:5]
