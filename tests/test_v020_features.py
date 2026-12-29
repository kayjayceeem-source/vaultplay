"""Comprehensive tests for VaultPlay v0.2.0 features, security, and regressions."""

from __future__ import annotations

import io
import os
import sqlite3
import stat
import time
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from app.auth import create_user
from app.config import Settings
from app.crypto import VaultCryptoError, decrypt_all, generate_master_key, load_master_key
from app.db import init_db
from app.ingest import IngestWorker, av1_input_decoder_args, probe_video
from app.main import create_app
from tests.conftest import login_client, make_synthetic_video


def _ingest_all(worker: IngestWorker, settings: Settings) -> list[str]:
    ids: list[str] = []
    for _ in range(max(1, settings.stable_checks) + 1):
        ids.extend(worker.scan_once())
    return ids


def _wait_edit_job(client: TestClient, job_id: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get("/api/v1/jobs/edit")
        assert resp.status_code == 200
        for j in resp.json()["items"]:
            if j["id"] == job_id and j["status"] in ("done", "failed", "canceled"):
                return j
        time.sleep(0.15)
    raise AssertionError(f"Edit job {job_id} did not finish within {timeout}s")


def test_source_sha256_dedupe_and_reingest_after_permanent_delete(vp_env) -> None:
    settings = vp_env["settings"]
    client = vp_env["client"]
    worker = vp_env["app"].state.ingest_worker
    csrf = login_client(client)

    inbox = settings.inbox_dir
    src1 = make_synthetic_video(inbox / "ChannelA - Original.mp4", duration_sec=3, freq=440)
    raw_bytes = src1.read_bytes()
    ids1 = _ingest_all(worker, settings)
    assert len(ids1) == 1
    assert not src1.exists()

    # Renamed copy with identical bytes must be skipped and unlinked.
    src2 = inbox / "CompletelyDifferentName.mp4"
    src2.write_bytes(raw_bytes)
    ids2 = _ingest_all(worker, settings)
    assert ids2 == []
    assert not src2.exists()

    with sqlite3.connect(settings.db_path) as con:
        statuses = [r[0] for r in con.execute("SELECT status FROM ingest_jobs ORDER BY created_at").fetchall()]
        assert "done" in statuses and "skipped" in statuses
        assert con.execute("SELECT COUNT(*) FROM media_items").fetchone()[0] == 1

    # Soft-delete (trash) still blocks duplicate re-ingest.
    assert client.delete(f"/api/v1/media/{ids1[0]}", headers={"X-CSRF-Token": csrf}).status_code == 200
    src3 = inbox / "WhileTrashed.mp4"
    src3.write_bytes(raw_bytes)
    assert _ingest_all(worker, settings) == []
    assert not src3.exists()

    # Permanent delete allows re-ingest!
    assert client.delete(f"/api/v1/media/{ids1[0]}?permanent=1", headers={"X-CSRF-Token": csrf, "X-Confirm-Destructive": "1"}).status_code == 200
    src4 = inbox / "AfterPermanentDelete.mp4"
    src4.write_bytes(raw_bytes)
    ids4 = _ingest_all(worker, settings)
    assert len(ids4) == 1


def test_recursive_subfolder_ingest_cleanup_and_av1_decoder(vp_env, monkeypatch) -> None:
    settings = vp_env["settings"]
    worker = vp_env["app"].state.ingest_worker
    inbox = settings.inbox_dir

    # Hidden .temp directory and partial files must be ignored.
    dot_dir = inbox / ".temp"
    dot_dir.mkdir(parents=True, exist_ok=True)
    make_synthetic_video(dot_dir / "ignored.mp4", duration_sec=2, freq=330)
    (inbox / "downloading.mp4.part").write_bytes(b"partial")

    # Nested playlist subfolder must be ingested and empty dir removed afterwards.
    sub = inbox / "Sample Playlist"
    nested_clip = make_synthetic_video(sub / "dance_cover.mp4", duration_sec=3, freq=520)

    ids = _ingest_all(worker, settings)
    assert len(ids) == 1
    assert not nested_clip.exists()
    assert not sub.exists(), "empty subfolder should be removed"
    assert inbox.exists(), "inbox root must never be removed"
    assert (dot_dir / "ignored.mp4").exists(), ".temp files must remain untouched"

    with sqlite3.connect(settings.db_path) as con:
        ch = con.execute("SELECT channel FROM media_items WHERE id = ?", (ids[0],)).fetchone()[0]
        assert ch == "Sample Playlist"

    # AV1 decoder selection check (portable across ffmpeg builds)
    from app import ingest as _ingest_mod
    monkeypatch.setattr(_ingest_mod, "detect_av1_decoder", lambda: "libdav1d")
    assert av1_input_decoder_args("av1") == ["-c:v", "libdav1d"]
    monkeypatch.setattr(_ingest_mod, "detect_av1_decoder", lambda: "")
    assert av1_input_decoder_args("av1") == []
    assert av1_input_decoder_args("h264") == []

    # Thumbnail failure must not abort ingest!
    from app import ingest as ingest_mod
    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated exotic thumb decode error")
    monkeypatch.setattr(ingest_mod, "generate_thumb", boom)
    clip2 = make_synthetic_video(inbox / "NoThumb - Clip.mp4", duration_sec=2, freq=600)
    ids2 = _ingest_all(worker, settings)
    assert len(ids2) == 1
    assert not clip2.exists()


def test_concurrent_ingest_pool(tmp_path: Path, master_key: bytes) -> None:
    settings = Settings(
        db_path=tmp_path / "vaultplay.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        stable_checks=1,
        enable_worker=False,
        ingest_workers=4,
    )
    init_db(settings.db_path)
    create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
    worker = IngestWorker(settings, master_key)
    try:
        for i in range(4):
            make_synthetic_video(
                settings.inbox_dir / f"Pool - Clip{i}.mp4",
                duration_sec=2,
                freq=400 + i * 60,
            )
        ids = worker.scan_once()
        assert len(ids) == 4
        assert len(list(settings.inbox_dir.glob("*.mp4"))) == 0
    finally:
        worker.stop()


def test_video_editing_rotate_crop_trim_lossless_copy_replace_and_poster(vp_env) -> None:
    settings = vp_env["settings"]
    client = vp_env["client"]
    worker = vp_env["app"].state.ingest_worker
    csrf = login_client(client)

    make_synthetic_video(settings.inbox_dir / "Src - Demo.mp4", duration_sec=5, width=640, height=360, freq=440)
    orig_id = _ingest_all(worker, settings)[0]

    with sqlite3.connect(settings.db_path) as con:
        orig_sha = con.execute("SELECT source_sha256 FROM media_items WHERE id = ?", (orig_id,)).fetchone()[0]
    assert orig_sha

    # Invalid crop bounds rejected
    bad_crop = client.post(
        f"/api/v1/media/{orig_id}/edit",
        headers={"X-CSRF-Token": csrf},
        json={"crop": {"x": 0.8, "y": 0.0, "w": 0.5, "h": 0.5}},
    )
    assert bad_crop.status_code in (400, 422)

    # 1. Rotate 90° + Crop + Trim + Mute -> save_mode="copy"
    r1 = client.post(
        f"/api/v1/media/{orig_id}/edit",
        headers={"X-CSRF-Token": csrf},
        json={
            "rotate": 90,
            "crop": {"x": 0.1, "y": 0.1, "w": 0.5, "h": 0.5},
            "trim_start": 0.5,
            "trim_end": 2.5,
            "mute": True,
            "save_mode": "copy",
        },
    )
    assert r1.status_code == 202, r1.text
    job1 = _wait_edit_job(client, r1.json()["id"])
    assert job1["status"] == "done", job1
    copy_id = job1["result_media_id"]
    assert copy_id and copy_id != orig_id

    # 2. Lossless trim concurrently with another job
    r2 = client.post(
        f"/api/v1/media/{orig_id}/edit",
        headers={"X-CSRF-Token": csrf},
        json={"trim_start": 0.0, "trim_end": 2.0, "trim_mode": "lossless", "save_mode": "copy"},
    )
    assert r2.status_code == 202
    job2 = _wait_edit_job(client, r2.json()["id"])
    assert job2["status"] == "done", job2

    # Verify copy_id metadata: even cropped dims, shorter duration, no audio, source_sha256 IS NULL
    copy_meta = client.get(f"/api/media/{copy_id}").json()
    assert copy_meta["parent_media_id"] == orig_id
    assert copy_meta["is_edited"] is True
    assert copy_meta["width"] % 2 == 0 and copy_meta["height"] % 2 == 0
    assert copy_meta["width"] < 360 and copy_meta["height"] < 640
    assert copy_meta["duration_sec"] <= 2.6

    with sqlite3.connect(settings.db_path) as con:
        row = con.execute(
            "SELECT source_sha256, video_asset_id FROM media_items WHERE id = ?", (copy_id,)
        ).fetchone()
        assert row[0] is None
        # Decrypt and ffprobe to confirm audio was stripped
        vid_bytes = decrypt_all(
            settings.vault_dir / f"{row[1]}.lfme2", vp_env["master_key"], vp_env["user_id"], row[1]
        )
        tmp_probe = settings.inbox_dir / ".probe_check.mp4"
        tmp_probe.write_bytes(vid_bytes)
        try:
            pr = probe_video(tmp_probe)
            assert pr.has_audio is False
        finally:
            tmp_probe.unlink(missing_ok=True)

    # 3. Rotate-only replace mode preserves original source_sha256 and swaps dimensions
    old_vault_files = set(settings.vault_dir.glob("*.lfme2"))
    r3 = client.post(
        f"/api/v1/media/{orig_id}/edit",
        headers={"X-CSRF-Token": csrf},
        json={"rotate": 90, "save_mode": "replace"},
    )
    assert r3.status_code == 202
    job3 = _wait_edit_job(client, r3.json()["id"])
    assert job3["status"] == "done", job3
    assert job3["result_media_id"] == orig_id

    orig_after = client.get(f"/api/media/{orig_id}").json()
    assert orig_after["width"] == 360 and orig_after["height"] == 640
    assert orig_after["is_edited"] is True
    with sqlite3.connect(settings.db_path) as con:
        sha_after = con.execute("SELECT source_sha256 FROM media_items WHERE id = ?", (orig_id,)).fetchone()[0]
    assert sha_after == orig_sha
    # Old vault files for orig_id were unlinked cleanly
    new_vault_files = set(settings.vault_dir.glob("*.lfme2"))
    assert len(old_vault_files - new_vault_files) == 3

    # Filter=edited vs originals
    edited_list = client.get("/api/v1/media?filter=edited").json()["items"]
    assert len(edited_list) == 3  # orig (replaced) + 2 copies
    orig_list = client.get("/api/v1/media?filter=originals").json()["items"]
    assert [x["id"] for x in orig_list] == [orig_id]

    # Set poster frame
    r_poster = client.post(
        f"/api/v1/media/{orig_id}/poster",
        headers={"X-CSRF-Token": csrf},
        json={"at_sec": 1.2},
    )
    assert r_poster.status_code == 200
    assert client.get(f"/api/media/{orig_id}/thumb").status_code == 200


def test_streaming_zip_and_direct_upload_and_trash(vp_env, tmp_path: Path) -> None:
    settings = vp_env["settings"]
    client = vp_env["client"]
    csrf = login_client(client)

    clip_a = make_synthetic_video(tmp_path / "한글 테스트.mp4", duration_sec=2, freq=440)
    clip_b = make_synthetic_video(tmp_path / "ClipB.mp4", duration_sec=2, freq=660)
    bytes_a = clip_a.read_bytes()
    bytes_b = clip_b.read_bytes()

    # Direct streaming upload
    with open(clip_a, "rb") as fh:
        up1 = client.post(
            "/api/v1/media/upload",
            headers={"X-CSRF-Token": csrf},
            files={"file": ("한글 테스트.mp4", fh, "video/mp4")},
        )
    assert up1.status_code == 201, up1.text
    id_a = up1.json()["item"]["id"]

    # Duplicate upload detected by source_sha256
    with open(clip_a, "rb") as fh:
        up_dup = client.post(
            "/api/v1/media/upload",
            headers={"X-CSRF-Token": csrf},
            files={"file": ("renamed_copy.mp4", fh, "video/mp4")},
        )
    assert up_dup.status_code == 200
    assert up_dup.json()["duplicate"] is True
    assert up_dup.json()["media_id"] == id_a

    # Invalid file rejected
    bad_up = client.post(
        "/api/v1/media/upload",
        headers={"X-CSRF-Token": csrf},
        files={"file": ("notes.txt", io.BytesIO(b"not a video"), "text/plain")},
    )
    assert bad_up.status_code == 400

    # Upload second clip
    with open(clip_b, "rb") as fh:
        up2 = client.post(
            "/api/v1/media/upload",
            headers={"X-CSRF-Token": csrf},
            files={"file": ("ClipB.mp4", fh, "video/mp4")},
        )
    assert up2.status_code == 201
    id_b = up2.json()["item"]["id"]

    # Streaming ZIP64 export
    z_resp = client.post(
        "/api/v1/export/zip",
        headers={"X-CSRF-Token": csrf},
        json={"media_ids": [id_a, id_b]},
    )
    assert z_resp.status_code == 200
    assert z_resp.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(z_resp.content)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == 2
        extracted = {zf.read(n) for n in names}
        assert extracted == {bytes_a, bytes_b}

    # Empty selection rejected
    assert client.post(
        "/api/v1/export/zip", headers={"X-CSRF-Token": csrf}, json={"media_ids": []}
    ).status_code == 400

    # Soft-delete -> Trash -> Restore -> Empty Trash
    assert client.delete(f"/api/v1/media/{id_a}", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert len(client.get("/api/v1/media").json()["items"]) == 1
    assert len(client.get("/api/v1/media?trashed=true").json()["items"]) == 1
    assert client.post(f"/api/v1/media/{id_a}/restore", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert len(client.get("/api/v1/media").json()["items"]) == 2
    assert client.delete(f"/api/v1/media/{id_a}", headers={"X-CSRF-Token": csrf}).status_code == 200
    emp = client.post("/api/v1/trash/empty", headers={"X-CSRF-Token": csrf, "X-Confirm-Destructive": "1"})
    assert emp.status_code == 200 and emp.json()["deleted_count"] == 1
    assert len(client.get("/api/v1/media?trashed=true").json()["items"]) == 0


def test_encrypted_comments_and_encrypted_frames_contact_sheet(vp_env, tmp_path: Path) -> None:
    settings = vp_env["settings"]
    client = vp_env["client"]
    csrf = login_client(client)

    clip = make_synthetic_video(tmp_path / "Secret - Clip.mp4", duration_sec=4, freq=440)
    with open(clip, "rb") as fh:
        up = client.post(
            "/api/v1/media/upload",
            headers={"X-CSRF-Token": csrf},
            files={"file": ("Secret - Clip.mp4", fh, "video/mp4")},
        )
    assert up.status_code == 201
    mid = up.json()["item"]["id"]

    secret_note = "SUPER_SECRET_COMMENT_PLAINTEXT_987654"
    c_add = client.post(
        f"/api/videos/{mid}/comments",
        headers={"X-CSRF-Token": csrf},
        json={"body": secret_note, "at_sec": 1.5},
    )
    assert c_add.status_code == 201
    cid = c_add.json()["id"]

    # Verify raw SQLite DB bytes NEVER contain plaintext comment!
    db_raw = settings.db_path.read_bytes()
    wal = Path(str(settings.db_path) + "-wal")
    wal_raw = wal.read_bytes() if wal.exists() else b""
    assert secret_note.encode("utf-8") not in db_raw
    assert secret_note.encode("utf-8") not in wal_raw

    # Read, edit, delete comments
    listed = client.get(f"/api/videos/{mid}/comments").json()["items"]
    assert len(listed) == 1 and listed[0]["body"] == secret_note and listed[0]["at_sec"] == 1.5

    c_upd = client.patch(
        f"/api/videos/{mid}/comments/{cid}",
        headers={"X-CSRF-Token": csrf},
        json={"body": "UPDATED_SECRET_4321", "at_sec": 2.0},
    )
    assert c_upd.status_code == 200 and c_upd.json()["body"] == "UPDATED_SECRET_4321"
    assert client.delete(f"/api/videos/{mid}/comments/{cid}", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.get(f"/api/videos/{mid}/comments").json()["items"] == []

    # Single Frame Extraction (encrypted at rest!)
    f_ext = client.post(
        f"/api/videos/{mid}/frames/extract",
        headers={"X-CSRF-Token": csrf},
        json={"at_sec": 1.0},
    )
    assert f_ext.status_code == 201, f_ext.text
    f_data = f_ext.json()

    # Contact Sheet (12 frames, encrypted at rest!)
    cs = client.post(
        f"/api/videos/{mid}/frames/contact-sheet",
        headers={"X-CSRF-Token": csrf},
        json={"count": 12},
    )
    assert cs.status_code == 201, cs.text
    cs_data = cs.json()
    assert len(cs_data["timestamps"]) == 12

    # Verify disk files do NOT start with PNG magic (they start with LFME)!
    with sqlite3.connect(settings.db_path) as con:
        aids = [r[0] for r in con.execute("SELECT asset_id FROM video_frames WHERE media_id = ?", (mid,)).fetchall()]
    assert len(aids) == 2
    for aid in aids:
        raw = (settings.vault_dir / f"{aid}.lfme2").read_bytes()
        assert raw[:4] == b"LFME"
        assert not raw.startswith(b"\x89PNG")

    # Authenticated image download returns real PNG bytes!
    img1 = client.get(f_data["download_url"])
    assert img1.status_code == 200 and img1.content.startswith(b"\x89PNG\r\n\x1a\n")
    img2 = client.get(cs_data["download_url"])
    assert img2.status_code == 200 and img2.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_systemd_credential_0440_accepted_only_when_root_in_cred_dir(tmp_path: Path, monkeypatch) -> None:
    key = generate_master_key()
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    kf = cred_dir / "vaultplay_master_key"
    kf.write_bytes(key)
    os.chmod(kf, 0o440)

    # Without CREDENTIALS_DIRECTORY -> rejected
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    try:
        load_master_key(key_file=kf)
        raise AssertionError("Expected 0440 outside CREDENTIALS_DIRECTORY to fail")
    except VaultCryptoError:
        pass

    # Inside CREDENTIALS_DIRECTORY but non-root -> rejected
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
    real_stat = os.stat
    class FakeStat:
        def __init__(self, st, uid, mode):
            self.st_uid = uid
            self.st_mode = mode
            self.st_size = st.st_size
    monkeypatch.setattr(os, "stat", lambda p, *a, **k: FakeStat(real_stat(p), 1000, stat.S_IFREG | 0o440))
    try:
        load_master_key(key_file=kf)
        raise AssertionError("Expected non-root 0440 to fail")
    except VaultCryptoError:
        pass

    # Inside CREDENTIALS_DIRECTORY + root (uid 0) + 0440 -> accepted!
    monkeypatch.setattr(os, "stat", lambda p, *a, **k: FakeStat(real_stat(p), 0, stat.S_IFREG | 0o440))
    assert load_master_key(key_file=kf) == key

    # Inside CREDENTIALS_DIRECTORY + root + 0644 (world readable) -> still rejected!
    monkeypatch.setattr(os, "stat", lambda p, *a, **k: FakeStat(real_stat(p), 0, stat.S_IFREG | 0o644))
    try:
        load_master_key(key_file=kf)
        raise AssertionError("Expected 0644 even in CREDENTIALS_DIRECTORY to fail")
    except VaultCryptoError:
        pass


def test_auth_401_and_csrf_403_on_all_new_routes(vp_env) -> None:
    client = vp_env["client"]
    # Unauthenticated 401 checks
    unauth_calls = [
        ("GET", "/api/v1/media"),
        ("GET", "/api/v1/jobs/edit"),
        ("POST", "/api/v1/media/x/edit"),
        ("POST", "/api/v1/media/x/poster"),
        ("POST", "/api/v1/jobs/edit/x/cancel"),
        ("POST", "/api/v1/export/zip"),
        ("POST", "/api/v1/media/upload"),
        ("DELETE", "/api/v1/media/x"),
        ("POST", "/api/v1/media/x/restore"),
        ("POST", "/api/v1/trash/empty"),
        ("GET", "/api/videos/x/comments"),
        ("POST", "/api/videos/x/comments"),
        ("GET", "/api/videos/x/frames"),
        ("POST", "/api/videos/x/frames/extract"),
        ("POST", "/api/videos/x/frames/contact-sheet"),
    ]
    for method, path in unauth_calls:
        r = client.request(method, path)
        assert r.status_code == 401, f"Expected 401 on {method} {path}, got {r.status_code}"

    # Authenticated without CSRF -> 403 checks
    login_client(client)
    csrf_calls = [
        ("POST", "/api/v1/media/x/edit", {"rotate": 90}),
        ("POST", "/api/v1/media/x/poster", {"at_sec": 0}),
        ("POST", "/api/v1/jobs/edit/x/cancel", None),
        ("POST", "/api/v1/export/zip", {"media_ids": ["x"]}),
        ("DELETE", "/api/v1/media/x", None),
        ("POST", "/api/v1/media/x/restore", None),
        ("POST", "/api/v1/trash/empty", None),
        ("POST", "/api/videos/x/comments", {"body": "hi"}),
        ("POST", "/api/videos/x/frames/extract", {"at_sec": 0}),
        ("POST", "/api/videos/x/frames/contact-sheet", {"count": 12}),
    ]
    for method, path, body in csrf_calls:
        r = client.request(method, path, json=body) if body is not None else client.request(method, path)
        assert r.status_code == 403, f"Expected 403 on {method} {path}, got {r.status_code}"
