"""Ingest error sanitization: stored and returned errors must not expose server paths."""

from __future__ import annotations

from app.db import db_conn
from app.ingest import sanitize_ingest_error
from tests.conftest import login_client

BROKEN_NAME = "BrokenStream - 손상된 테스트 파일.mp4"
ABS_PREFIXES = ("/tmp/", "/mnt/", "/home/", "/var/", "/root/")


def _assert_clean(error: str) -> None:
    assert error, "error reason should be kept"
    for prefix in ABS_PREFIXES:
        assert prefix not in error, f"absolute path leaked: {error!r}"
    assert BROKEN_NAME in error, f"filename should be kept: {error!r}"


def test_sanitize_ingest_error_strips_directories_keeps_name_and_reason() -> None:
    raw = (
        "ffprobe failed: [mov,mp4,m4a,3gp,3g2,mj2 @ 0x56234b366f80] moov atom not found\n"
        f"/tmp/vp-e2e-abc/inbox/{BROKEN_NAME}: Invalid data found when processing input"
    )
    clean = sanitize_ingest_error(raw)
    _assert_clean(clean)
    assert "ffprobe failed" in clean
    assert "Invalid data found when processing input" in clean

    quoted = sanitize_ingest_error(
        f"[Errno 2] No such file or directory: '/mnt/vault-nvme/vaultplay/inbox/{BROKEN_NAME}'"
    )
    _assert_clean(quoted)
    assert "No such file or directory" in quoted

    # Non-path text is preserved.
    assert sanitize_ingest_error("No video stream found in file") == "No video stream found in file"


def test_failed_ingest_job_stores_and_returns_sanitized_error(vp_env) -> None:
    app = vp_env["app"]
    client = vp_env["client"]
    settings = vp_env["settings"]
    worker = app.state.ingest_worker

    corrupt = settings.inbox_dir / BROKEN_NAME
    corrupt.write_bytes(b"corrupt-mp4" * 40)
    assert worker.scan_once() == []
    assert worker.scan_once() == []
    assert corrupt.exists()

    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT status, error FROM ingest_jobs WHERE filename = ?",
            (BROKEN_NAME,),
        ).fetchone()
    assert row["status"] == "failed"
    _assert_clean(row["error"])
    assert str(settings.inbox_dir) not in row["error"]

    # Simulate a legacy row written before v0.1.1: API output must still be clean.
    legacy = f"ffprobe failed: {corrupt.resolve()}: Invalid data found when processing input"
    with db_conn(settings.db_path) as con:
        con.execute("UPDATE ingest_jobs SET error = ? WHERE filename = ?", (legacy, BROKEN_NAME))

    login_client(client)
    resp = client.get("/api/ingest/jobs")
    assert resp.status_code == 200
    jobs = [j for j in resp.json()["items"] if j["filename"] == BROKEN_NAME]
    assert len(jobs) == 1
    _assert_clean(jobs[0]["error"])
    assert str(settings.inbox_dir) not in jobs[0]["error"]
