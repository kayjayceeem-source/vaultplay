"""해커-도로 v1.6.0 review fixes: M1, L1, L2, L3, I1, I2."""
from __future__ import annotations

import threading
import time

from app.downloader import DownloadWorker
from tests.conftest import login_client


def _worker(env):
    return DownloadWorker(env["settings"], env["master_key"], runner=lambda *a, **k: None)


def _insert(env, job_id, status="queued", owner_id=None):
    from app.auth import utc_now_iso
    from app.db import db_write_conn

    now = utc_now_iso()
    owner = env["user_id"] if owner_id is None else owner_id
    with db_write_conn(env["settings"].db_path) as con:
        con.execute(
            "INSERT INTO download_jobs (id, owner_id, url, preset, options_json, status, progress_pct, speed_text, eta_text, title, format_label, media_ids_json, error_message, dedup_key, created_at, updated_at) "
            "VALUES (?, ?, 'https://example.com/v', 'best', '{}', ?, 0, '', '', '', '', '[]', '', ?, ?, ?)",
            (job_id, owner, status, job_id, now, now),
        )


def _spec(job_id, uid):
    return (job_id, uid, "https://example.com/v", "best", {}, None, {})


def test_m1_duplicate_schedule_does_not_leak_slot(vp_env, monkeypatch):
    w = _worker(vp_env)
    uid = vp_env["user_id"]
    monkeypatch.setattr(w, "_ensure_dispatch_thread", lambda: None)
    _insert(vp_env, "dup1")
    w._schedule_job("dup1", uid, "https://example.com/v", "best", {}, None, {})
    w._schedule_job("dup1", uid, "https://example.com/v", "best", {}, None, {})
    pending = [spec[0] for jobs in w._pending_by_user.values() for spec in jobs]
    assert pending.count("dup1") == 1

    submitted = []
    monkeypatch.setattr(w._pool, "submit", lambda fn, *args: submitted.append(args))
    w._dispatch_once()
    assert w._running_global == 1
    assert len(submitted) == 1
    w._release_run_slot(uid, "dup1")
    assert w._running_global == 0


def test_m1_dispatch_skips_job_already_running(vp_env, monkeypatch):
    w = _worker(vp_env)
    uid = vp_env["user_id"]
    monkeypatch.setattr(w, "_ensure_dispatch_thread", lambda: None)
    submitted = []
    monkeypatch.setattr(w._pool, "submit", lambda fn, *args: submitted.append(args))
    with w._slot_cond:
        w._running_by_user[uid] = {"run1"}
        w._running_global = 1
        w._pending_by_user[uid] = [_spec("run1", uid)]
    w._dispatch_once()
    assert submitted == []
    assert w._running_global == 1
    w._release_run_slot(uid, "run1")
    assert w._running_global == 0


def test_m1_concurrent_enqueue_resume_prioritize_and_requeue(vp_env, monkeypatch):
    w = _worker(vp_env)
    uid = vp_env["user_id"]
    monkeypatch.setattr(w, "_ensure_dispatch_thread", lambda: None)
    ids = [f"race{i}" for i in range(8)]
    for job_id in ids:
        _insert(vp_env, job_id, "queued")

    barrier = threading.Barrier(4)
    errors = []

    def schedule_twice():
        try:
            barrier.wait(timeout=5)
            for job_id in ids:
                w._schedule_job(job_id, uid, "https://example.com/v", "best", {}, None, {})
                w._schedule_job(job_id, uid, "https://example.com/v", "best", {}, None, {})
        except Exception as exc:
            errors.append(exc)

    def resume():
        try:
            barrier.wait(timeout=5)
            w.resume_all(uid)
        except Exception as exc:
            errors.append(exc)

    def prioritize():
        try:
            barrier.wait(timeout=5)
            for job_id in ids:
                w.prioritize_job(uid, job_id)
        except Exception as exc:
            errors.append(exc)

    def requeue():
        try:
            barrier.wait(timeout=5)
            for _ in range(6):
                w._requeue_orphaned_queued()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=fn) for fn in (schedule_twice, resume, prioritize, requeue)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10)
    assert errors == []
    pending = [spec[0] for jobs in w._pending_by_user.values() for spec in jobs]
    assert sorted(pending) == sorted(set(pending))
    assert set(pending) == set(ids)

    submitted = []
    monkeypatch.setattr(w._pool, "submit", lambda fn, *args: submitted.append(args[0]))
    finished = []
    for _ in range(40):
        w._dispatch_once()
        with w._slot_cond:
            running = [jid for jobs in w._running_by_user.values() for jid in jobs]
        for job_id in running:
            w._release_run_slot(uid, job_id)
            finished.append(job_id)
        pending_left = sum(len(jobs) for jobs in w._pending_by_user.values())
        if pending_left == 0 and not running:
            break
    assert sorted(submitted) == sorted(ids)
    assert sorted(finished) == sorted(ids)
    assert w._running_global == 0


def test_l1_pause_all_releases_canary(vp_env):
    w = _worker(vp_env)
    uid = vp_env["user_id"]
    _insert(vp_env, "canary-p", "queued")
    with w._slot_cond:
        w._canary_job_id = "canary-p"
        w._canary_verified = False
    w.pause_all(uid)
    assert w._canary_job_id is None


def test_i1_watchdog_ignores_paused_users_queued_rows(vp_env):
    w = _worker(vp_env)
    uid = vp_env["user_id"]
    _insert(vp_env, "paused-q", "queued")
    with w._slot_cond:
        w._paused_users.add(uid)
    started = time.monotonic() - 120
    assert w._watchdog_check(started, stall_sec=60) is None
    pending = [spec[0] for jobs in w._pending_by_user.values() for spec in jobs]
    assert "paused-q" not in pending


def _csrf(client):
    return login_client(client)


def test_l2_destructive_actions_require_confirm(vp_env):
    client = vp_env["client"]
    csrf = _csrf(client)
    headers = {"X-CSRF-Token": csrf}
    confirmed = {"X-CSRF-Token": csrf, "X-Confirm-Destructive": "1"}

    assert client.post("/api/v1/trash/empty", headers=headers).status_code == 400
    assert client.post("/api/v1/trash/empty", headers=confirmed).status_code == 200
    assert client.post("/api/v1/trash/empty?confirm=true", headers=headers).status_code == 200

    assert client.post("/api/ai/faces/reset", headers=headers).status_code == 400
    assert client.post("/api/ai/faces/reset", headers=confirmed).status_code == 200

    merge = {"target_id": "missing-a", "source_ids": ["missing-b"]}
    assert client.post("/api/people/merge", json=merge, headers=headers).status_code == 400
    # Confirmed request proceeds to ownership/existence checks instead of the confirm gate.
    assert client.post("/api/people/merge", json=merge, headers=confirmed).status_code != 400

    assert client.delete("/api/v1/media/no-such?permanent=1", headers=headers).status_code == 400
    assert client.delete("/api/v1/media/no-such?permanent=1", headers=confirmed).status_code == 404
    # Soft delete stays a single confirmed-by-undo action and does not need the header.
    assert client.delete("/api/v1/media/no-such", headers=headers).status_code == 404


def test_l3_bulk_trash_sets_no_store_and_invalidates(vp_env, monkeypatch):
    client = vp_env["client"]
    csrf = _csrf(client)
    seen = []

    class Warm:
        def invalidate_media(self, media_id, owner_id):
            seen.append(media_id)

    vp_env["app"].state.studio_warmup = Warm()
    # v1.6.1 R2: only IDs that actually changed are invalidated; unknown IDs are ignored.
    from app.db import db_write_conn
    from app.auth import utc_now_iso

    now = utc_now_iso()
    with db_write_conn(vp_env["settings"].db_path) as con:
        con.execute(
            "INSERT INTO media_items (id, owner_id, title, source_name, video_asset_id, thumb_asset_id, preview_asset_id, mime_type, duration_sec, width, height, fps, codec, plain_size, ingested_at, created_at) "
            "VALUES ('real-1', ?, 'clip', 'clip.mp4', 'v', 't', 'p', 'video/mp4', 5, 640, 360, 30, 'h264', 1000, ?, ?)",
            (vp_env["user_id"], now, now),
        )
    r = client.post("/api/media/bulk-trash", json={"media_ids": ["real-1", "abc"]}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200
    assert r.json()["trashed"] == 1
    assert "no-store" in r.headers.get("cache-control", "")
    assert seen == ["real-1"]


def test_i2_maxrate_has_resolution_absolute_cap():
    from app.editor_ffmpeg import _absolute_video_maxrate_bps

    assert _absolute_video_maxrate_bps(1920, 1080) == 15_000_000
    assert _absolute_video_maxrate_bps(3840, 2160) == 35_000_000
    assert _absolute_video_maxrate_bps(1280, 720) == 8_000_000
