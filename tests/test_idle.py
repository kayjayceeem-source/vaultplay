"""Idle resource & FD leak tests."""

from __future__ import annotations

import os
from pathlib import Path

from tests.conftest import login_client


def _open_fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


def test_idle_scans_no_db_writes_and_flat_fds(vp_env) -> None:
    app = vp_env["app"]
    client = vp_env["client"]
    settings = vp_env["settings"]
    worker = app.state.ingest_worker

    login_client(client)

    # Warm up one call so SQLite WAL files exist.
    assert client.get("/api/media").status_code == 200
    db_mtime_before = settings.db_path.stat().st_mtime_ns
    wal_path = Path(str(settings.db_path) + "-wal")
    wal_size_before = wal_path.stat().st_size if wal_path.exists() else 0

    fd_before = _open_fd_count()

    # 25 idle inbox scans should perform zero DB writes and zero FD leaks.
    for _ in range(25):
        assert worker.scan_once() == []

    assert settings.db_path.stat().st_mtime_ns == db_mtime_before
    wal_size_after = wal_path.stat().st_size if wal_path.exists() else 0
    assert wal_size_after == wal_size_before

    # 20 API reads should also leave open FD count flat.
    for _ in range(20):
        assert client.get("/api/media").status_code == 200
        assert client.get("/api/collections").status_code == 200
        assert client.get("/api/ingest/jobs").status_code == 200

    fd_after = _open_fd_count()
    assert fd_after - fd_before <= 2, f"FD count grew unexpectedly: {fd_before} -> {fd_after}"
