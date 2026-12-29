"""KeepPlay v1.3.0 Milestone 2B + 2A Security Review Regression Tests & Playwright E2E."""

from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import sqlite3
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import uvicorn
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app.ai_search import verify_model_artifact
from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import db_conn, init_db
from app.download_probe import probe_download_url
from app.face_engine import DetectedFace, cluster_owner_faces, merge_people
from app.ingest import asset_path
from app.main import create_app
from app.media_metadata import extract_photo_exif
from app.smart_ocr import OcrDetectionBox, OcrRecognitionLine, korean_bigrams
from app.vector_index import OwnerVectorIndex


def _make_portrait_jpeg(path: Path, bg=(48, 86, 140), skin=(232, 186, 152), size=(480, 360)) -> Path:
    im = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(im)
    # Draw a stylized face centered around (0.35..0.65, 0.2..0.75) so face crops look crisp in screenshots
    cx, cy = size[0] // 2, int(size[1] * 0.44)
    r = min(size) // 5
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=skin, outline=(80, 50, 35), width=3)
    draw.ellipse((cx - r // 2, cy - r // 4, cx - r // 4, cy), fill=(35, 35, 45))
    draw.ellipse((cx + r // 4, cy - r // 4, cx + r // 2, cy), fill=(35, 35, 45))
    draw.arc((cx - r // 3, cy + r // 6, cx + r // 3, cy + r // 2), start=15, end=165, fill=(140, 60, 55), width=3)
    im.save(path, format="JPEG", quality=90)
    return path


def _login(client: TestClient, username: str = "admin", password: str = "AdminPass123!") -> str:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["csrf_token"]


class _FakeOcrBackend:
    """Deterministic 2-stage OCR backend tracking whether Stage 2 recognition was skipped."""

    def __init__(self, mapping: dict[int, tuple[list[OcrDetectionBox], list[OcrRecognitionLine]]]) -> None:
        self.mapping = mapping
        self.recognize_calls = 0

    def _pick(self, image: Image.Image):
        # Identify test image by top-left pixel red channel
        r = int(image.getpixel((0, 0))[0])
        # Find nearest key
        best_k = min(self.mapping.keys(), key=lambda k: abs(k - r))
        return self.mapping[best_k]

    def detect_boxes(self, image: Image.Image) -> list[OcrDetectionBox]:
        return list(self._pick(image)[0])

    def recognize_boxes(self, image: Image.Image, boxes: list[OcrDetectionBox]) -> list[OcrRecognitionLine]:
        self.recognize_calls += 1
        return list(self._pick(image)[1])

    def unload(self) -> None:
        pass


class _FakeFaceBackend:
    """Deterministic face detector/embedder keyed by top-left pixel red channel."""

    def __init__(self, mapping: dict[int, list[DetectedFace]]) -> None:
        self.mapping = mapping

    def detect_and_embed(self, image: Image.Image, *, min_score: float = 0.7) -> list[DetectedFace]:
        r = int(image.getpixel((0, 0))[0])
        best_k = min(self.mapping.keys(), key=lambda k: abs(k - r))
        return [f for f in self.mapping[best_k] if f.score >= min_score]

    def unload(self) -> None:
        pass


def _unit(seed: int, dim: int = 16, noise: float = 0.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.normal(size=dim).astype(np.float32)
    if noise > 0:
        v = v + rng.normal(scale=noise, size=dim).astype(np.float32)
    return v / float(np.linalg.norm(v))


@pytest.fixture()
def vp_env(tmp_path: Path):
    db_path = tmp_path / "m2b.db"
    vault_dir = tmp_path / "vault"
    inbox_dir = tmp_path / "inbox"
    vault_dir.mkdir()
    inbox_dir.mkdir()
    init_db(db_path)
    uid1 = create_user(db_path, "admin", "AdminPass123!", is_admin=True)
    uid2 = create_user(db_path, "user2", "User2Pass123!", is_admin=False)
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
        yield {"app": app, "client": client, "settings": settings, "uid1": uid1, "uid2": uid2, "mk": mk}


def test_m2b_vault_locked_returns_503_and_unloads(vp_env):
    """P0: Every AI/People/OCR endpoint returns 503 when vault is locked, and lock() unloads handles."""
    app = vp_env["app"]
    client = vp_env["client"]
    csrf = _login(client)
    h = {"X-CSRF-Token": csrf}

    # Verify vector index loads & unloads on lock()
    vidx = app.state.ai_engine.vector_manager.get(vp_env["uid1"], namespace="visual", dim=8)
    vidx.upsert("m1", _unit(1, dim=8))
    assert vidx.count() == 1

    app.state.vault_locked = True
    app.state.ai_engine.lock()
    assert app.state.ai_engine.master_key is None
    assert not vidx._loaded

    for method, path, body in [
        ("GET", "/api/search/hybrid?q=test", None),
        ("GET", "/api/people", None),
        ("GET", "/api/ai/settings", None),
        ("GET", "/api/ai/status", None),
        ("POST", "/api/media/fakeid/ocr", {}),
        ("POST", "/api/people/merge", {"target_id": "a", "source_ids": ["b"]}),
        ("GET", "/api/faces/fakeface/thumbnail", None),
    ]:
        resp = client.request(method, path, json=body, headers=h)
        assert resp.status_code == 503, f"{method} {path} returned {resp.status_code}: {resp.text}"


def test_m2b_smart_ocr_two_stage_skip_korean_bigrams_and_video_policy(vp_env, tmp_path: Path):
    """Kaycee Smart OCR: 2-stage 0-box skip, Korean 2-char bigram FTS5, video skipped in 'smart' but works on-demand."""
    app = vp_env["app"]
    client = vp_env["client"]
    csrf = _login(client)
    h = {"X-CSRF-Token": csrf}

    assert "제주" in korean_bigrams("제주도 카페")
    assert "주도" in korean_bigrams("제주도 카페")
    assert "카페" in korean_bigrams("제주도 카페")

    ocr_backend = _FakeOcrBackend({
        30: ([], []),  # 0 boxes -> must skip Stage 2 recognition!
        200: (
            [OcrDetectionBox((10, 10, 200, 50), score=0.92)],
            [
                OcrRecognitionLine("제주도 한라산 카페 영수증", score=0.95),
                OcrRecognitionLine("흐린잡음", score=0.40),  # below min_recognition_score 0.8 -> dropped
            ],
        ),
    })
    app.state.ai_engine.set_ocr_backend(ocr_backend)

    blank_jpg = _make_portrait_jpeg(tmp_path / "blank.jpg", bg=(30, 30, 30))
    text_jpg = _make_portrait_jpeg(tmp_path / "receipt.jpg", bg=(200, 200, 200))

    with open(blank_jpg, "rb") as f:
        mid_blank = client.post("/api/media/upload", files={"file": ("blank.jpg", f, "image/jpeg")}, headers=h).json()["item"]["id"]
    with open(text_jpg, "rb") as f:
        mid_text = client.post("/api/media/upload", files={"file": ("receipt.jpg", f, "image/jpeg")}, headers=h).json()["item"]["id"]

    # Insert a video row (with encrypted thumbnail) to test Kaycee's Smart OCR video skip rule
    with db_conn(vp_env["settings"].db_path) as con:
        src_row = con.execute("SELECT thumb_asset_id, video_asset_id, preview_asset_id FROM media_items WHERE id = ?", (mid_text,)).fetchone()
        con.execute(
            "INSERT INTO media_items(id, owner_id, source_name, title, mime_type, plain_size, "
            "  width, height, duration_sec, video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at) "
            "VALUES ('vid_smart_1', ?, 'clip.mp4', '여행 클립', 'video/mp4', 1024, 1280, 720, 10.0, ?, ?, ?, '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')",
            (vp_env["uid1"], src_row["video_asset_id"], src_row["thumb_asset_id"], src_row["preview_asset_id"]),
        )

    # Scan missing under default ocr_mode='smart'
    r_scan = client.post("/api/ai/scan-missing", headers=h)
    assert r_scan.status_code == 200, r_scan.text
    scan_data = r_scan.json()
    assert scan_data["ocr_skipped"] == 1  # video skipped automatically!
    # Only the text photo reached Stage 2 recognition; blank photo skipped Stage 2!
    assert ocr_backend.recognize_calls == 1

    # 2-char Korean bigram query matches "제주" and "카페", does NOT match dropped low-score "흐린잡음"
    r_jeju = client.get("/api/search/hybrid", params={"q": "제주"}, headers=h)
    assert r_jeju.status_code == 200
    assert [it["id"] for it in r_jeju.json()["items"]] == [mid_text]
    assert "ocr" in r_jeju.json()["items"][0]["match_sources"]

    r_cafe = client.get("/api/search/hybrid", params={"q": "카페"}, headers=h)
    assert [it["id"] for it in r_cafe.json()["items"]] == [mid_text]

    r_noise = client.get("/api/search/hybrid", params={"q": "흐린잡음"}, headers=h)
    assert r_noise.json()["items"] == []

    # Video on-demand OCR bypasses 'smart' skip
    r_vid_ocr = client.post("/api/media/vid_smart_1/ocr", headers=h)
    assert r_vid_ocr.status_code == 200, r_vid_ocr.text
    assert "제주도" in r_vid_ocr.json()["text"]


def test_m2b_faces_encrypted_crops_clustering_idor_merge_and_delete_sync(vp_env, tmp_path: Path):
    """P0/P1: Encrypted face crops (0600, not raw JPEG), DBSCAN clustering, anti-IDOR 404, self-merge 400, trash/purge sync."""
    app = vp_env["app"]
    client = vp_env["client"]
    csrf1 = _login(client, "admin", "AdminPass123!")
    h1 = {"X-CSRF-Token": csrf1}

    vec_alice = _unit(101, dim=16)
    vec_bob = _unit(202, dim=16)
    face_backend = _FakeFaceBackend({
        40: [DetectedFace(0.25, 0.2, 0.4, 0.5, 0.96, vec_alice)],
        90: [DetectedFace(0.25, 0.2, 0.4, 0.5, 0.94, _unit(101, dim=16, noise=0.02))],
        140: [DetectedFace(0.25, 0.2, 0.4, 0.5, 0.95, _unit(101, dim=16, noise=0.02))],
        190: [DetectedFace(0.25, 0.2, 0.4, 0.5, 0.93, vec_bob)],
    })
    app.state.ai_engine.set_face_backend(face_backend)

    # Lower min_faces to 1 so both Alice (3) and Bob (1) form people for merge/IDOR tests
    r_set = client.put("/api/ai/settings", json={"face_min_faces": 1}, headers=h1)
    assert r_set.status_code == 200

    mids: list[str] = []
    for idx, red in enumerate([40, 90, 140, 190]):
        p = _make_portrait_jpeg(tmp_path / f"face_{idx}.jpg", bg=(red, 90, 120))
        with open(p, "rb") as fh:
            up = client.post("/api/media/upload", files={"file": (p.name, fh, "image/jpeg")}, headers=h1)
        assert up.status_code == 201
        mid = up.json()["item"]["id"]
        mids.append(mid)
        rd = client.post(f"/api/media/{mid}/faces/detect", headers=h1)
        assert rd.status_code == 200
        assert len(rd.json()["faces"]) == 1

    # Verify encrypted face crop on disk: NOT raw JPEG magic bytes (FF D8 FF) and mode 0600!
    with db_conn(vp_env["settings"].db_path) as con:
        frow = con.execute("SELECT id, thumb_asset_id, person_id FROM media_faces WHERE media_id = ?", (mids[0],)).fetchone()
    assert frow is not None and frow["thumb_asset_id"]
    crop_file = asset_path(vp_env["settings"].vault_dir, str(frow["thumb_asset_id"]))
    assert crop_file.exists()
    raw_head = crop_file.read_bytes()[:16]
    assert not raw_head.startswith(b"\xff\xd8\xff"), "Face crop MUST be encrypted, NOT raw JPEG!"
    assert (crop_file.stat().st_mode & 0o777) == 0o600

    # Decrypted thumbnail serves valid JPEG
    rt = client.get(f"/api/faces/{frow['id']}/thumbnail", headers=h1)
    assert rt.status_code == 200
    assert rt.content.startswith(b"\xff\xd8\xff")

    # People list should have 2 clusters (Alice=3 photos, Bob=1 photo)
    rp = client.get("/api/people", headers=h1)
    assert rp.status_code == 200
    all_p = rp.json()["named"] + rp.json()["unnamed"]
    assert len(all_p) == 2
    alice = max(all_p, key=lambda x: x["media_count"])
    bob = min(all_p, key=lambda x: x["media_count"])
    assert alice["media_count"] == 3
    assert bob["media_count"] == 1

    # Rename Alice
    rn = client.patch(f"/api/people/{alice['id']}", json={"name": "민지"}, headers=h1)
    assert rn.status_code == 200 and rn.json()["name"] == "민지"

    # Self-merge rejected with 400
    r_self = client.post("/api/people/merge", json={"target_id": alice["id"], "source_ids": [alice["id"]]}, headers={**h1, "X-Confirm-Destructive": "1"})
    assert r_self.status_code == 400

    # Multi-user isolation: User 2 gets 404 on User 1's person, rename, merge, and face thumbnail!
    csrf2 = _login(client, "user2", "User2Pass123!")
    h2 = {"X-CSRF-Token": csrf2}
    assert client.get(f"/api/people/{alice['id']}", headers=h2).status_code == 404
    assert client.patch(f"/api/people/{alice['id']}", json={"name": "hacked"}, headers=h2).status_code == 404
    assert client.post("/api/people/merge", json={"target_id": alice["id"], "source_ids": [bob["id"]]}, headers={**h2, "X-Confirm-Destructive": "1"}).status_code == 404
    assert client.get(f"/api/faces/{frow['id']}/thumbnail", headers=h2).status_code == 404
    assert client.get(f"/api/people/{alice['id']}/thumbnail", headers=h2).status_code == 404
    assert client.get("/api/search/hybrid", params={"person_ids": alice["id"]}, headers=h2).json()["items"] == []

    # Back to User 1: Trash hides item immediately from person timeline & hybrid search
    csrf1 = _login(client, "admin", "AdminPass123!")
    h1 = {"X-CSRF-Token": csrf1}
    assert client.delete(f"/api/media/{mids[0]}", headers=h1).status_code == 200
    assert client.get(f"/api/people/{alice['id']}", headers=h1).json()["total"] == 2
    assert mids[0] not in [it["id"] for it in client.get("/api/search/hybrid", params={"person_ids": alice["id"]}, headers=h1).json()["items"]]

    # Permanent delete purges Bob's face crop file on disk AND removes orphan person Bob!
    with db_conn(vp_env["settings"].db_path) as con:
        bob_face = con.execute("SELECT thumb_asset_id FROM media_faces WHERE media_id = ?", (mids[3],)).fetchone()
    bob_crop = asset_path(vp_env["settings"].vault_dir, str(bob_face["thumb_asset_id"]))
    assert bob_crop.exists()
    assert client.delete(f"/api/media/{mids[3]}?permanent=true", headers={**h1, "X-Confirm-Destructive": "1"}).status_code == 200
    assert not bob_crop.exists(), "Permanent delete MUST unlink encrypted face crop on disk"
    assert client.get(f"/api/people/{bob['id']}", headers=h1).status_code == 404, "Orphan person MUST be cleaned up"


def test_m2b_settings_validation_and_supply_chain_and_upgrade(vp_env, tmp_path: Path):
    """Immich knob validation (422 on NaN/out-of-range/bool), ONNX/SHA-256 supply chain, and v1.2.2 -> v1.3.0 upgrade."""
    client = vp_env["client"]
    csrf = _login(client)
    h = {"X-CSRF-Token": csrf}

    # Valid update persists
    r_ok = client.put("/api/ai/settings", json={
        "face_min_score": 0.65,
        "face_max_distance": 0.45,
        "face_min_faces": 4,
        "ocr_mode": "off",
        "idle_unload_seconds": 600,
    }, headers=h)
    assert r_ok.status_code == 200
    got = client.get("/api/ai/settings", headers=h).json()
    assert got["face_min_score"] == 0.65
    assert got["ocr_mode"] == "off"
    assert got["idle_unload_seconds"] == 600

    # Invalid inputs -> 422
    for bad in [
        {"face_min_score": 1.5},
        {"face_min_score": True},
        {"face_max_distance": -0.1},
        {"face_min_faces": 0},
        {"ocr_mode": "dangerous"},
        {"ocr_max_resolution": 100},
        {"idle_unload_seconds": 5},
    ]:
        rb = client.put("/api/ai/settings", json=bad, headers=h)
        assert rb.status_code == 422, f"Expected 422 for {bad}, got {rb.status_code}"

    # Model supply-chain: reject pickle, enforce SHA-256 on ONNX
    pkl = tmp_path / "evil.pkl"
    pkl.write_bytes(b"pickle")
    with pytest.raises(ValueError):
        verify_model_artifact(pkl)
    onnx = tmp_path / "yunet.onnx"
    onnx.write_bytes(b"fake-onnx-model-bytes")
    good_sha = hashlib.sha256(b"fake-onnx-model-bytes").hexdigest()
    assert verify_model_artifact(onnx, expected_sha256=good_sha) is True
    with pytest.raises(ValueError):
        verify_model_artifact(onnx, expected_sha256="0" * 64)

    # Vector index 0700/0600 permissions
    vidx = OwnerVectorIndex(tmp_path / "ai_index", owner_id=7, namespace="test", dim=8)
    vidx.upsert("item_a", _unit(1, dim=8))
    assert (vidx.owner_dir.stat().st_mode & 0o777) == 0o700
    assert (vidx.vec_path.stat().st_mode & 0o777) == 0o600

    # Schema upgrade from v1.0/v1.2.2 fixture -> v1.3.0 M2B
    old_db = tmp_path / "legacy_upgrade.db"
    fixture_sql = Path("tests/fixtures/schema_v1.0.0.1.sql")
    if fixture_sql.exists():
        con = sqlite3.connect(str(old_db))
        con.executescript(fixture_sql.read_text(encoding="utf-8"))
        con.commit()
        con.close()
        init_db(old_db)
        with db_conn(old_db) as c:
            tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            for req in ("media_ocr", "media_ocr_fts", "people", "media_faces", "media_keyframes", "ai_settings"):
                assert req in tables, f"Upgraded DB missing {req}"


def test_m2a_security_review_regressions_m1_l1_l2_i1_i2_i3(vp_env, tmp_path: Path):
    """Regression suite for 해커-도로 2A review: M1, L1, L2, I1, I2, I3."""
    app = vp_env["app"]
    client = vp_env["client"]
    csrf = _login(client)
    h = {"X-CSRF-Token": csrf}

    fake_resolver = lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", int(port or 443)))]
    app.state.download_worker.set_url_resolver(fake_resolver)

    # M1: pause right before worker transitions job to downloading -> status MUST stay 'paused' & resume returns 200
    worker = app.state.download_worker
    # N1: keep the job queued until the test pauses it. Otherwise the worker can
    # start yt-dlp, fail, and make pause return 409.
    scheduled = []
    original_schedule = worker._schedule_job
    worker._schedule_job = lambda *a, **kw: scheduled.append(a[0] if a else kw.get("job_id"))
    job = worker.enqueue(owner_id=vp_env["uid1"], url="https://example.com/m1-race", preset="best", options={})
    jid = job["id"]
    with db_conn(vp_env["settings"].db_path) as con:
        queued = str(con.execute("SELECT status FROM download_jobs WHERE id = ?", (jid,)).fetchone()["status"])
    assert queued == "queued", f"job left queued before pause, got {queued}"
    rp = client.post(f"/api/downloads/{jid}/pause", headers=h)
    assert rp.status_code == 200 and (rp.json().get("status") == "paused" or rp.json().get("job", {}).get("status") == "paused")
    # Simulate worker running _process_job after pause was committed
    worker._run_job(jid, vp_env["uid1"], "https://example.com/m1-race", "best", {}, None, {})
    with db_conn(vp_env["settings"].db_path) as con:
        st = str(con.execute("SELECT status FROM download_jobs WHERE id = ?", (jid,)).fetchone()["status"])
    assert st == "paused", f"M1 regression: status overwritten to {st}"
    rr = client.post(f"/api/downloads/{jid}/resume", headers=h)
    assert rr.status_code == 200, rr.text
    worker._schedule_job = original_schedule

    # L1 + I1: 300KB stderr does NOT deadlock (no 504), AND private IP item URL is filtered out (I1)
    script = (
        "import sys, json; "
        "sys.stderr.write('W' * 300000); sys.stderr.flush(); "
        "print(json.dumps({'title': 'PL', 'entries': ["
        "  {'id': '1', 'title': 'Safe', 'url': 'https://example.com/safe1'},"
        "  {'id': '2', 'title': 'SSRF', 'url': 'http://127.0.0.1/secret'}"
        "]}))"
    )
    def _mixed_resolver(host, port, *a, **kw):
        if host == "127.0.0.1":
            return [(2, 1, 6, "", ("127.0.0.1", int(port or 80)))]
        return [(2, 1, 6, "", ("93.184.216.34", int(port or 443)))]
    probed = probe_download_url(
        vp_env["settings"],
        vp_env["uid1"],
        "https://example.com/playlist",
        timeout_sec=5.0,
        url_resolver=_mixed_resolver,
        cmd_builder=lambda _u, _m: [sys.executable, "-c", script],
    )
    assert len(probed["items"]) == 1
    assert probed["items"][0]["url"] == "https://example.com/safe1"

    # L2: Batch download pre-validates ALL URLs before enqueueing ANY (0 partial registrations on 400)
    with db_conn(vp_env["settings"].db_path) as con:
        before_cnt = int(con.execute("SELECT COUNT(*) AS c FROM download_jobs WHERE owner_id = ?", (vp_env["uid1"],)).fetchone()["c"])
    r_batch = client.post(
        "/api/downloads/batch",
        json={"urls": ["https://example.com/should-not-enqueue", "file:///etc/passwd"], "preset": "best"},
        headers=h,
    )
    assert r_batch.status_code == 400
    with db_conn(vp_env["settings"].db_path) as con:
        after_cnt = int(con.execute("SELECT COUNT(*) AS c FROM download_jobs WHERE owner_id = ?", (vp_env["uid1"],)).fetchone()["c"])
    assert after_cnt == before_cnt, "L2 regression: batch enqueued partial jobs before failing URL!"

    # I2: Camera filter LIKE escapes '%' wildcard
    p_cam = _make_portrait_jpeg(tmp_path / "cam_test.jpg")
    with open(p_cam, "rb") as fh:
        mid_cam = client.post("/api/media/upload", files={"file": ("cam_test.jpg", fh, "image/jpeg")}, headers=h).json()["item"]["id"]
    with db_conn(vp_env["settings"].db_path) as con:
        con.execute("UPDATE media_items SET camera_model = 'Sony A7IV' WHERE id = ?", (mid_cam,))
    r_pct = client.get("/api/media", params={"camera": "%"}, headers=h)
    assert r_pct.status_code == 200
    assert mid_cam not in [it["id"] for it in r_pct.json()["items"]], "I2 regression: '%' acted as LIKE wildcard!"

    # I3: EXIF DateTimeOriginal in IFD0 (without tag 306 DateTime) extracts taken_at cleanly
    ifd0_jpg = tmp_path / "ifd0_only.jpg"
    im = Image.new("RGB", (64, 64), (10, 20, 30))
    exif = im.getexif()
    exif[36867] = "2026:12:25 14:30:00"  # DateTimeOriginal in IFD0 only
    im.save(ifd0_jpg, format="JPEG", exif=exif.tobytes())
    meta = extract_photo_exif(ifd0_jpg)
    assert meta.get("taken_at") == "2026-12-25T14:30:00Z"


def test_m2b_playwright_e2e_xss_and_screenshots(tmp_path: Path):
    """Full Playwright E2E verifying People view, Search chips, QuickLook face popover, AI settings, XSS safety + 4 screenshots."""
    from playwright.sync_api import sync_playwright

    preview_dir = Path(os.environ["KP_SCREENSHOT_DIR"]) if os.environ.get("KP_SCREENSHOT_DIR") else (tmp_path / "screenshots")
    preview_dir.mkdir(parents=True, exist_ok=True)

    db_path = tmp_path / "m2b_e2e.db"
    vault_dir = tmp_path / "vault"
    inbox_dir = tmp_path / "inbox"
    vault_dir.mkdir()
    inbox_dir.mkdir()
    init_db(db_path)
    create_user(db_path, "admin", "AdminPass123!", is_admin=True)
    mk = generate_master_key()
    settings = Settings(
        db_path=db_path,
        inbox_dir=inbox_dir,
        vault_dir=vault_dir,
        enable_worker=False,
        cookie_secure=False,
    )
    app = create_app(settings=settings, master_key=mk)

    # Seed realistic portraits + faces + merge suggestion + XSS payload person name & OCR text
    v_minji = _unit(301, dim=16)
    v_minji_near = (v_minji * 0.85 + _unit(302, dim=16) * 0.52).astype(np.float32)
    v_minji_near /= float(np.linalg.norm(v_minji_near))
    v_junho = _unit(401, dim=16)
    v_xss = _unit(501, dim=16)

    app.state.ai_engine.set_face_backend(_FakeFaceBackend({
        45: [DetectedFace(0.30, 0.20, 0.40, 0.48, 0.97, v_minji)],
        85: [DetectedFace(0.30, 0.20, 0.40, 0.48, 0.95, v_minji_near)],
        135: [DetectedFace(0.30, 0.20, 0.40, 0.48, 0.96, v_junho)],
        185: [DetectedFace(0.30, 0.20, 0.40, 0.48, 0.94, v_xss)],
    }))
    app.state.ai_engine.set_ocr_backend(_FakeOcrBackend({
        45: (
            [OcrDetectionBox((10, 10, 200, 40), score=0.95)],
            [OcrRecognitionLine("제주 카페 영수증 <script>window.__xss_hit=2</script>", score=0.96)],
        ),
    }))

    with TestClient(app) as tc:
        csrf = _login(tc)
        h = {"X-CSRF-Token": csrf}
        tc.put("/api/ai/settings", json={"face_min_faces": 1, "face_max_distance": 0.35}, headers=h)
        mids = []
        palettes = [
            ("jeju_minji.jpg", (45, 92, 148), (235, 192, 160)),
            ("seoul_minji2.jpg", (85, 118, 92), (230, 185, 152)),
            ("busan_junho.jpg", (135, 86, 132), (222, 175, 142)),
            ("xss_test.jpg", (185, 108, 72), (238, 198, 168)),
        ]
        for fname, bg, skin in palettes:
            jp = _make_portrait_jpeg(tmp_path / fname, bg=bg, skin=skin)
            with open(jp, "rb") as fh:
                mid = tc.post("/api/media/upload", files={"file": (fname, fh, "image/jpeg")}, headers=h).json()["item"]["id"]
            mids.append(mid)
            tc.post(f"/api/media/{mid}/faces/detect", headers=h)
        tc.post(f"/api/media/{mids[0]}/ocr", headers=h)
        # Raise max_distance slightly to 0.50 so minji & minji_near trigger the merge suggestion banner!
        tc.put("/api/ai/settings", json={"face_max_distance": 0.50}, headers=h)

        # Assign names (including an XSS payload to prove textContent safety!)
        with db_conn(db_path) as con:
            f0 = con.execute("SELECT person_id FROM media_faces WHERE media_id = ?", (mids[0],)).fetchone()["person_id"]
            f2 = con.execute("SELECT person_id FROM media_faces WHERE media_id = ?", (mids[2],)).fetchone()["person_id"]
            f3 = con.execute("SELECT person_id FROM media_faces WHERE media_id = ?", (mids[3],)).fetchone()["person_id"]
        tc.patch(f"/api/people/{f0}", json={"name": "민지"}, headers=h)
        tc.patch(f"/api/people/{f2}", json={"name": "준호"}, headers=h)
        tc.patch(f"/api/people/{f3}", json={"name": "<img src=x onerror='window.__xss_hit=1'>"}, headers=h)

    # Start live uvicorn server on free loopback port
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)

    try:
        with sync_playwright() as pw:
            chrome = Path("/usr/bin/google-chrome")
            browser = pw.chromium.launch(headless=True, executable_path=str(chrome)) if chrome.exists() else pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1366, "height": 840})
            page = context.new_page()
            page_errs = []
            page.on("pageerror", lambda e: page_errs.append(str(e)))
            page.goto(base_url, wait_until="networkidle")
            if page_errs:
                raise AssertionError(f"Page JS errors: {page_errs}")
            page.wait_for_selector("#loginUsername", state="visible", timeout=10000)
            page.fill("#loginUsername", "admin")
            page.fill("#loginPassword", "AdminPass123!")
            page.click("#loginSubmit")
            page.wait_for_selector(".media-card", timeout=10000)

            # 1. People Sidebar View + Merge Suggestion Banner
            page.click('.nav-item[data-view="people"]')
            page.wait_for_selector(".kp-person-card", timeout=10000)
            page.wait_for_timeout(350)
            assert page.evaluate("window.__xss_hit") is None, "XSS payload executed in People view!"
            page.screenshot(path=str(preview_dir / "50-m2b-people-view.png"))

            # 2. Search Bar 1-Click People Chips Popover
            page.click('.nav-item[data-view="library"]')
            page.wait_for_selector(".media-card", timeout=10000)
            page.click("#searchInput")
            page.wait_for_selector(".kp-search-person-chip", timeout=8000)
            page.wait_for_timeout(250)
            page.screenshot(path=str(preview_dir / "51-m2b-search-people-chips.png"))

            # Click a person chip and verify pill renders & filters grid
            page.locator(".kp-search-person-chip", has_text="민지").first.click()
            page.wait_for_selector(".kp-search-person-pill", timeout=5000)
            page.wait_for_timeout(250)
            # Clear chip before opening QuickLook
            page.click(".kp-search-pill-x")
            page.keyboard.press("Escape")
            page.wait_for_timeout(250)

            # 3. QuickLook Photo + Right Info Drawer + Face Hover Box + Anchored Face Popover + Smart OCR
            page.locator('.media-card', has_text="jeju_minji").first.click()
            page.wait_for_selector("#qlPhotoImg", state="visible", timeout=8000)
            page.click("#qlPhotoInfoBtn")
            page.wait_for_selector(".ql-info-face-btn", timeout=8000)
            page.wait_for_selector(".ql-info-ocr-text", timeout=8000)
            assert page.evaluate("window.__xss_hit") is None, "XSS payload executed in QuickLook OCR/Faces!"
            page.locator(".ql-info-face-btn").first.click()
            # v1.6.0 F113: an assigned face opens the face popover (detach / reassign);
            # "이 인물 사진 모두 보기" then opens that person's media view.
            page.locator(".ql-face-popover button", has_text="이 인물 사진 모두 보기").first.click()
            page.wait_for_selector("#personDetailWrap:not([hidden])", timeout=5000)
            page.wait_for_timeout(300)
            page.screenshot(path=str(preview_dir / "52-m2b-quicklook-faces-popover.png"))
            page.click("#personDetailBackBtn")
            page.keyboard.press("Escape")
            page.wait_for_selector("#quickLookOverlay", state="hidden", timeout=5000)
            page.wait_for_timeout(250)

            # 4. Settings -> AI · 얼굴 인식 (Immich-style Knobs)
            page.click('.nav-item[data-view="ai-settings"]')
            page.wait_for_selector(".kp-ai-stat-card", timeout=8000)
            page.wait_for_timeout(300)
            page.screenshot(path=str(preview_dir / "53-m2b-settings-ai-knobs.png"))

            browser.close()
    finally:
        server.should_exit = True
        th.join(timeout=5.0)
