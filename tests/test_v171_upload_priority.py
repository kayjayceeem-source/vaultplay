"""Uploads produce thumbnails before a backlog of background derivatives starts."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import ingest, proxy
from app.db import db_conn
from tests.conftest import login_client, make_synthetic_video
from test_v163_face_scan_race import EmptyOcr, FaceBackend


@pytest.mark.parametrize("fail_upload", [False, True])
def test_upload_thumbnail_precedes_background_backlog(vp_env, tmp_path, monkeypatch, fail_upload):
    client = vp_env["client"]
    headers = {"X-CSRF-Token": login_client(client)}
    video = make_synthetic_video(tmp_path / "synthetic.mp4", duration_sec=1, width=320, height=180)

    def upload(index):
        # Distinct trailing data prevents duplicate detection.
        data = video.read_bytes() + bytes([index])
        return client.post(
            "/api/v1/media/upload",
            files={"file": (f"clip-{index}.mp4", data, "video/mp4")},
            headers=headers,
        )

    backlog = []
    for i in range(2):
        response = upload(i)
        assert response.status_code == 201, response.text
        body = response.json()
        backlog.append((body.get("item") or body.get("media") or body)["id"])

    app = vp_env["app"]
    worker = proxy.ProxyWorker(vp_env["settings"], vp_env["master_key"])
    engine = app.state.ai_engine
    engine.set_face_backend(FaceBackend())
    engine.set_ocr_backend(EmptyOcr())

    in_thumbnail = threading.Event()
    release_thumbnail = threading.Event()
    background_started = threading.Event()
    proxy_claimed = threading.Event()
    ai_submitted = threading.Event()
    starts = []
    lock = threading.Lock()

    original_thumb = ingest.generate_thumb_and_preview
    original_proxy = proxy.generate_proxy_for_media
    original_faces = engine.run_faces_for_media
    original_claim = worker._claim_next

    def held_thumbnail(*args, **kwargs):
        in_thumbnail.set()
        assert release_thumbnail.wait(15)
        if fail_upload:
            raise RuntimeError("synthetic thumbnail failure")
        return original_thumb(*args, **kwargs)

    def record(kind, mid):
        with lock:
            starts.append((kind, mid, not release_thumbnail.is_set()))
        background_started.set()

    def tracked_proxy(settings, key, mid, **kwargs):
        record("proxy", mid)
        return original_proxy(settings, key, mid, **kwargs)

    def tracked_faces(owner, mid, **kwargs):
        record("faces", mid)
        return original_faces(owner, mid, **kwargs)

    def tracked_claim():
        mid = original_claim()
        if mid is not None:
            proxy_claimed.set()
        return mid

    monkeypatch.setattr(ingest, "generate_thumb_and_preview", held_thumbnail)
    monkeypatch.setattr(proxy, "generate_proxy_for_media", tracked_proxy)
    monkeypatch.setattr(engine, "run_faces_for_media", tracked_faces)
    monkeypatch.setattr(worker, "_claim_next", tracked_claim)

    def scan():
        ai_submitted.set()
        return engine.scan_missing_for_owner(vp_env["user_id"], max_items=10, follow_new=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        uploaded = pool.submit(upload, 2)
        scanned = None
        try:
            assert in_thumbnail.wait(10)
            worker.start()
            scanned = pool.submit(scan)
            assert proxy_claimed.wait(10)
            assert ai_submitted.wait(10)

            # Both background queues are now active. Give a violating worker a
            # bounded chance to reveal itself; the event returns immediately on failure.
            violated = background_started.wait(0.3)
            with lock:
                observed = list(starts)
            assert not violated, observed

            release_thumbnail.set()
            response = uploaded.result(timeout=15)
            assert response.status_code == (400 if fail_upload else 201), response.text
            scanned.result(timeout=15)

            expected = set(backlog)
            if not fail_upload:
                body = response.json()
                expected.add((body.get("item") or body.get("media") or body)["id"])

            deadline = time.monotonic() + 15
            tick = threading.Event()
            while True:
                with db_conn(vp_env["settings"].db_path) as con:
                    rows = con.execute(
                        "SELECT id, thumb_asset_id, proxy_relpath, face_scanned_at FROM media_items"
                    ).fetchall()
                by_id = {r["id"]: r for r in rows}
                if all(
                    mid in by_id and by_id[mid]["proxy_relpath"] is not None
                    and by_id[mid]["face_scanned_at"] is not None
                    for mid in expected
                ):
                    break
                assert time.monotonic() < deadline, [dict(r) for r in rows]
                tick.wait(0.02)

            assert all(by_id[mid]["thumb_asset_id"] for mid in expected)
            assert starts and not any(during for _, _, during in starts)
            assert expected <= {mid for kind, mid, _ in starts if kind == "proxy"}
            assert set(backlog) <= {mid for kind, mid, _ in starts if kind == "faces"}
        finally:
            release_thumbnail.set()
            worker.stop()


def test_queued_proxy_conversions_start_with_longest_video(vp_env, tmp_path, monkeypatch):
    from app.upload_priority import upload_processing

    client = vp_env["client"]
    headers = {"X-CSRF-Token": login_client(client)}
    video = make_synthetic_video(tmp_path / "short.mp4", duration_sec=1)
    ids = []
    for i in range(3):
        response = client.post(
            "/api/v1/media/upload",
            files={"file": (f"clip-{i}.mp4", video.read_bytes() + bytes([i]), "video/mp4")},
            headers=headers,
        )
        assert response.status_code == 201, response.text
        body = response.json()
        ids.append((body.get("item") or body.get("media") or body)["id"])

    with db_conn(vp_env["settings"].db_path) as con:
        for mid, duration in zip(ids, (10, 60, 180)):
            con.execute(
                "UPDATE media_items SET duration_sec = ?, height = 1080 WHERE id = ?",
                (duration, mid),
            )

    worker = proxy.ProxyWorker(vp_env["settings"], vp_env["master_key"])
    worker.workers = 1
    order = []
    finished = threading.Event()
    claimed = threading.Event()
    original_claim = worker._claim_next

    def track_claim():
        mid = original_claim()
        if mid is not None:
            claimed.set()
        return mid

    def complete(settings, key, mid):
        with db_conn(settings.db_path) as con:
            con.execute("UPDATE media_items SET proxy_relpath = 'test-done' WHERE id = ?", (mid,))
        order.append(mid)
        if len(order) == 3:
            finished.set()
        return "done"

    monkeypatch.setattr(worker, "_claim_next", track_claim)
    monkeypatch.setattr(proxy, "generate_proxy_for_media", complete)
    for mid in ids:
        worker.notify(mid)
    try:
        with upload_processing():
            worker.start()
            assert claimed.wait(10)
        assert finished.wait(10)
    finally:
        worker.stop()
    assert order == [ids[2], ids[1], ids[0]]


def test_proxy_worker_can_stop_while_waiting_for_upload(vp_env, tmp_path, monkeypatch):
    from app.upload_priority import upload_processing

    worker = proxy.ProxyWorker(vp_env["settings"], vp_env["master_key"])
    worker.workers = 1
    claimed = threading.Event()
    called = threading.Event()

    def claim():
        if claimed.is_set():
            return None
        mid = "synthetic-pending"
        with worker._lock:
            worker._in_flight.add(mid)
        claimed.set()
        return mid

    monkeypatch.setattr(worker, "_claim_next", claim)
    monkeypatch.setattr(proxy, "generate_proxy_for_media", lambda *args: called.set())
    with upload_processing():
        worker.start()
        assert claimed.wait(10)
        threads = list(worker._threads)
        worker.stop()
        assert not any(t.is_alive() for t in threads)
    assert not called.is_set()
