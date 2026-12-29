"""Scope addition 5: download queue must keep starting jobs."""
from __future__ import annotations

import time
from pathlib import Path

from app.downloader import DownloadWorker


def _worker(env, runner=None):
    w = DownloadWorker(env["settings"], env["master_key"], runner=runner or (lambda *a, **k: None))
    return w


def _insert(env, job_id, status="queued"):
    from app.db import db_write_conn
    from app.auth import utc_now_iso
    now = utc_now_iso()
    with db_write_conn(env["settings"].db_path) as con:
        con.execute(
            "INSERT INTO download_jobs (id, owner_id, url, preset, options_json, status, progress_pct, speed_text, eta_text, title, format_label, media_ids_json, error_message, dedup_key, created_at, updated_at) "
            "VALUES (?, ?, 'https://example.com/v', 'best', '{}', ?, 0, '', '', '', '', '[]', '', ?, ?, ?)",
            (job_id, env["user_id"], status, job_id, now, now),
        )


def test_canceled_queued_canary_is_released(vp_env):
    w = _worker(vp_env)
    uid = vp_env["user_id"]
    _insert(vp_env, "canary1", "queued")
    _insert(vp_env, "sleep1", "sleeping")
    with w._slot_cond:
        w._canary_job_id = "canary1"
        w._pending_by_user[uid] = [("canary1", uid, "https://example.com/v", "best", {}, None, {})]
    w.cancel(uid, "canary1")
    w._dispatch_once()
    assert w._canary_job_id is None


def test_paused_queued_canary_is_released(vp_env):
    w = _worker(vp_env)
    uid = vp_env["user_id"]
    _insert(vp_env, "canary2", "queued")
    with w._slot_cond:
        w._canary_job_id = "canary2"
        w._pending_by_user[uid] = [("canary2", uid, "https://example.com/v", "best", {}, None, {})]
    w.pause_job(uid, "canary2")
    w._dispatch_once()
    assert w._canary_job_id is None


def test_run_slot_released_when_tmpdir_fails(vp_env, monkeypatch):
    w = _worker(vp_env)
    uid = vp_env["user_id"]

    def boom(*_a, **_k):
        raise OSError("no staging dir")

    monkeypatch.setattr("app.downloader.make_download_staging_dir", boom)
    with w._slot_cond:
        w._running_global = 1
        w._running_by_user[uid] = {"jobx"}
    w._run_job("jobx", uid, "https://example.com/v", "best", {}, None, {}, True)
    assert w._running_global == 0
    assert "jobx" not in w._running_by_user.get(uid, set())


def test_restart_reschedules_queued_and_downloading(vp_env):
    started = []

    def runner(job_id, *args, **kwargs):
        started.append(job_id)

    _insert(vp_env, "q1", "queued")
    _insert(vp_env, "d1", "downloading")
    w = _worker(vp_env, runner=runner)
    n = w.recover_pending_jobs()
    assert n == 2
    deadline = time.time() + 8
    while time.time() < deadline and len(set(started)) < 2:
        time.sleep(0.1)
    assert set(started) >= {"q1", "d1"}


def test_admin_scheduler_status_is_admin_only(vp_env):
    client = vp_env["client"]
    r = client.post("/api/auth/login", json={"username": vp_env["username"], "password": vp_env["password"]})
    assert r.status_code == 200
    ok = client.get("/api/admin/downloads/scheduler")
    assert ok.status_code == 200, ok.text
    body = ok.json()
    for key in ("running_global", "pending", "canary_job_id", "paused_users", "cooldown_remaining_sec"):
        assert key in body


def test_watchdog_requeues_orphaned_queued_job(vp_env):
    started = []
    w = _worker(vp_env, runner=lambda job_id, *a, **k: started.append(job_id))
    _insert(vp_env, "orphan1", "queued")
    since = w._watchdog_check(None, stall_sec=60)
    assert since is not None
    w._watchdog_check(since - 61, stall_sec=60)
    deadline = time.time() + 8
    while time.time() < deadline and "orphan1" not in started:
        time.sleep(0.1)
    assert "orphan1" in started


def test_non_admin_cannot_read_scheduler(vp_env):
    from app.auth import create_user
    create_user(vp_env["settings"].db_path, "bob", "BobPass123!", is_admin=False)
    client = vp_env["client"]
    r = client.post("/api/auth/login", json={"username": "bob", "password": "BobPass123!"})
    assert r.status_code == 200, r.text
    denied = client.get("/api/admin/downloads/scheduler")
    assert denied.status_code == 403


def test_two_hundred_queued_jobs_finish_automatically(vp_env, tmp_path):
    import shutil
    import subprocess
    from app.db import db_conn

    sample = tmp_path / "sample.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=10:duration=0.4",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(sample)],
        check=True,
    )

    def runner(*, out_dir, **_kwargs):
        shutil.copy(sample, Path(out_dir) / "clip.mp4")

    for i in range(200):
        _insert(vp_env, f"bulk{i:03d}", "queued")
    w = _worker(vp_env, runner=runner)
    t0 = time.time()
    assert w.recover_pending_jobs() == 200
    deadline = t0 + 180
    done = 0
    while time.time() < deadline:
        with db_conn(vp_env["settings"].db_path) as con:
            rows = con.execute(
                "SELECT status, COUNT(*) AS n FROM download_jobs WHERE id LIKE 'bulk%' GROUP BY status"
            ).fetchall()
        counts = {str(r["status"]): int(r["n"]) for r in rows}
        done = counts.get("done", 0)
        if done == 200:
            break
        if counts.get("failed", 0):
            with db_conn(vp_env["settings"].db_path) as con:
                msg = con.execute("SELECT error_message FROM download_jobs WHERE status='failed' LIMIT 1").fetchone()[0]
            raise AssertionError((counts, msg))
        time.sleep(0.4)
    elapsed = time.time() - t0
    print(f"bulk200 done={done} elapsed={elapsed:.2f}s rate={done / max(elapsed, 0.001):.2f}/s")
    assert done == 200, counts
