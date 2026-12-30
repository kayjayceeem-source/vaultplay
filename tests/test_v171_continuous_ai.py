"""Background face scanning picks up new uploads while earlier scans are running."""
import io
import threading

from PIL import Image

from app.db import db_conn
from test_v163_face_scan_race import EmptyOcr, FaceBackend


def test_new_upload_is_scanned_before_running_batch_finishes(vp_env, monkeypatch):
    client = vp_env["client"]
    login = client.post("/api/auth/login", json={
        "username": vp_env["username"], "password": vp_env["password"],
    })
    csrf = login.json()["csrf_token"]

    def upload(i):
        buf = io.BytesIO()
        Image.new("RGB", (320, 240), (30 + i * 40, 80, 160)).save(buf, "JPEG")
        r = client.post(
            "/api/media/upload",
            files={"file": (f"photo{i}.jpg", buf.getvalue(), "image/jpeg")},
            headers={"X-CSRF-Token": csrf},
        )
        assert r.status_code in (200, 201), r.text
        body = r.json()
        return (body.get("item") or body.get("media") or body)["id"]

    engine = vp_env["app"].state.ai_engine
    engine.set_face_backend(FaceBackend())
    engine.set_ocr_backend(EmptyOcr())
    first = upload(0)
    first_started = threading.Event()
    release_first = threading.Event()
    later_finished = threading.Event()
    original = engine.run_faces_for_media
    calls = []

    def controlled(owner_id, media_id, **kwargs):
        calls.append(media_id)
        if media_id == first:
            first_started.set()
            assert release_first.wait(15)
        result = original(owner_id, media_id, **kwargs)
        if media_id != first:
            later_finished.set()
        return result

    monkeypatch.setattr(engine, "run_faces_for_media", controlled)
    engine.notify_owner(vp_env["user_id"])
    engine.start()
    try:
        assert first_started.wait(10)
        later = upload(1)
        assert later_finished.wait(10), "new upload waited for the running batch"
        with db_conn(vp_env["settings"].db_path) as con:
            row = con.execute("SELECT face_scanned_at FROM media_items WHERE id = ?", (later,)).fetchone()
        assert row["face_scanned_at"] is not None
        assert not release_first.is_set()
    finally:
        release_first.set()
        engine.stop()
    assert calls.count(first) == 1


def test_rescan_backfill_leaves_never_scanned_video_to_first_scan(vp_env, monkeypatch):
    from test_v150_ui_kit_and_refactor import _upload_photos
    from pathlib import Path

    _, ids = _upload_photos(vp_env, Path(vp_env["settings"].db_path).parent, 2)
    engine = vp_env["app"].state.ai_engine
    with db_conn(vp_env["settings"].db_path) as con:
        con.execute("UPDATE media_items SET mime_type = 'video/mp4', face_scanned_at = NULL, video_face_rule = 0")
        con.execute("UPDATE media_items SET face_scanned_at = '2026-01-01' WHERE id = ?", (ids[1],))
    rescanned = []
    monkeypatch.setattr(
        engine, "_rescan_video_preserving_manual",
        lambda owner_id, media_id: rescanned.append(media_id),
    )
    engine.backfill_video_faces(vp_env["user_id"])
    assert rescanned == [ids[1]]
