"""Pausing between download completion and ingestion must remain resumable."""
import shutil
import threading
import time

import pytest

from app import downloader
from app.db import db_conn
from tests.conftest import make_synthetic_video


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_pause_or_cancel_before_ingestion_is_preserved(vp_env, tmp_path, monkeypatch, action):
    server = vp_env["app"]
    db = vp_env["settings"].db_path
    owner = vp_env["user_id"]
    worker = server.state.download_worker
    sample = tmp_path / "sample.mp4"
    make_synthetic_video(sample, duration_sec=1, width=160, height=120)

    def run(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        shutil.copy2(sample, str(out_dir) + "/sample.mp4")

    worker.set_runner(run)
    worker.set_url_resolver(lambda host, port, **kw: [
        (2, 1, 6, "", ("93.184.216.34", 443))
    ])
    worker.set_master_key(server.state.master_key)

    interrupted = threading.Event()
    original = downloader._collect_downloaded_files

    def collect(out_dir):
        files = original(out_dir)
        if not interrupted.is_set():
            interrupted.set()
            with db_conn(db) as con:
                jid = con.execute("SELECT id FROM download_jobs").fetchone()[0]
            if action == "pause":
                worker.pause_all(owner)
            else:
                worker.cancel(owner, jid)
            # Let the worker finish its transition checks in the background.
        return files

    monkeypatch.setattr(downloader, "_collect_downloaded_files", collect)
    monkeypatch.setattr(downloader, "BULK_DISPATCH_JITTER_SEC", (0.0, 0.0))

    def status():
        with db_conn(db) as con:
            row = con.execute("SELECT status FROM download_jobs").fetchone()
            return row[0] if row else None

    def wait_for(want):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if status() in want:
                return status()
            time.sleep(0.05)
        return status()

    worker.start()
    worker.enqueue(owner_id=owner, url="https://www.youtube.com/watch?v=pauseingest", preset="1080p")
    assert interrupted.wait(10)
    expected = "paused" if action == "pause" else "canceled"

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with worker._slot_cond:
            running = sum(len(v) for v in worker._running_by_user.values())
        if not running:
            break
        time.sleep(0.05)
    assert status() == expected

    if action == "pause":
        worker.resume_all(owner)
        assert wait_for({"done", "failed"}) == "done"
