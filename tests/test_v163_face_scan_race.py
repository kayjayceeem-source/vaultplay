
"""Background face scans must preserve faces and people saved by a concurrent scan."""
import io

import numpy as np
import pytest
from PIL import Image

from app.db import db_conn
from app.face_engine import DetectedFace, cluster_owner_faces


class FaceBackend:
    name = "mock-face"

    def __init__(self):
        self.calls = 0

    def detect_and_embed(self, _im, *, min_score=0.7):
        self.calls += 1
        emb = np.zeros(4, dtype=np.float32)
        emb[0] = 1.0
        return [DetectedFace(bbox_x=0.3, bbox_y=0.2, bbox_w=0.4, bbox_h=0.5, score=0.95, embedding=emb)]

    def unload(self):
        pass


class EmptyOcr:
    def detect_boxes(self, _im):
        return []

    def recognize_boxes(self, _im, _boxes):
        return []

    def unload(self):
        pass


@pytest.fixture()
def face_env(vp_env):
    client = vp_env["client"]
    login = client.post("/api/auth/login", json={
        "username": vp_env["username"], "password": vp_env["password"],
    })
    csrf = login.json()["csrf_token"]
    ids = []
    for i in range(2):
        buf = io.BytesIO()
        Image.new("RGB", (320, 240), (30 + i * 40, 80, 160)).save(buf, "JPEG")
        r = client.post(
            "/api/media/upload",
            files={"file": (f"photo{i}.jpg", buf.getvalue(), "image/jpeg")},
            headers={"X-CSRF-Token": csrf},
        )
        assert r.status_code in (200, 201), r.text
        body = r.json()
        ids.append((body.get("item") or body.get("media") or body)["id"])
    engine = vp_env["app"].state.ai_engine
    backend = FaceBackend()
    engine.set_face_backend(backend)
    engine.set_ocr_backend(EmptyOcr())
    with db_conn(vp_env["settings"].db_path) as con:
        con.execute("DELETE FROM media_faces")
        con.execute("UPDATE media_items SET face_scanned_at = NULL")
    return {**vp_env, "ids": ids, "engine": engine, "backend": backend, "csrf": csrf}


def face_assignments(env):
    with db_conn(env["settings"].db_path) as con:
        return [
            tuple(r) for r in con.execute(
                "SELECT id, media_id, person_id FROM media_faces ORDER BY media_id, id"
            )
        ]


def scan_and_cluster(env):
    uid = env["user_id"]
    for mid in env["ids"]:
        env["engine"].run_faces_for_media(uid, mid, auto_cluster=False)
    cluster_owner_faces(env["settings"].db_path, uid, min_faces=2)
    return face_assignments(env)


@pytest.mark.parametrize("stage", ["queued", "in_flight"])
def test_background_scan_preserves_faces_saved_by_another_scan(face_env, monkeypatch, stage):
    env = face_env
    engine = env["engine"]
    uid = env["user_id"]
    saved = {}

    def intervene():
        if not saved:
            saved["started"] = True
            saved["faces"] = scan_and_cluster(env)
            saved["calls"] = env["backend"].calls

    if stage == "queued":
        original = engine.run_faces_for_media

        def run_after_other_scan(owner_id, media_id, **kwargs):
            # The first background item is still queued; finish all items first.
            intervene()
            return original(owner_id, media_id, **kwargs)

        monkeypatch.setattr(engine, "run_faces_for_media", run_after_other_scan)
    else:
        original_preview = engine._decrypt_media_preview

        def preview_after_other_scan(owner_id, row):
            import sys
            data = original_preview(owner_id, row)
            # OCR uses the same preview reader; only interrupt the face scan.
            if sys._getframe(1).f_code.co_name == "run_faces_for_media":
                intervene()
            return data

        monkeypatch.setattr(engine, "_decrypt_media_preview", preview_after_other_scan)

    engine.scan_missing_for_owner(uid)
    assert len(saved["faces"]) == 2
    assert all(person is not None for _, _, person in saved["faces"])
    assert face_assignments(env) == saved["faces"]
    if stage == "queued":
        assert env["backend"].calls == saved["calls"]


def test_explicit_detection_and_reset_can_scan_again(face_env):
    env = face_env
    engine = env["engine"]
    uid = env["user_id"]
    engine.scan_missing_for_owner(uid)
    assert len(face_assignments(env)) == 2

    before = env["backend"].calls
    r = env["client"].post(
        f"/api/media/{env['ids'][0]}/faces/detect",
        headers={"X-CSRF-Token": env["csrf"]},
    )
    assert r.status_code == 200, r.text
    assert env["backend"].calls == before + 1

    engine.reset_owner_faces(uid)
    assert face_assignments(env) == []
    engine.scan_missing_for_owner(uid)
    assert len(face_assignments(env)) == 2
