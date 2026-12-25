"""Regression test for L2 (v0.1.2 review): unlink-pending leftovers must not
be re-ingested after the VaultPlay process restarts."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from app.ingest import UNLINK_PENDING_MARK, IngestWorker
from tests.conftest import make_synthetic_video


def _count(db_path: Path, table: str) -> int:
    con = sqlite3.connect(db_path)
    try:
        return int(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        con.close()


def _scan(worker: IngestWorker, times: int) -> list[str]:
    ids: list[str] = []
    for _ in range(times):
        ids.extend(worker.scan_once())
    return ids


def test_unlink_pending_leftover_not_duplicated_after_restart(vp_env, monkeypatch):
    settings = vp_env["settings"]
    key = vp_env["master_key"]
    inbox = settings.inbox_dir
    inbox.mkdir(parents=True, exist_ok=True)
    src = make_synthetic_video(inbox / "Keep - Me.mp4", freq=440)
    passes = max(1, settings.stable_checks) + 1

    real_unlink = os.unlink

    def deny_source_unlink(path, *args, **kwargs):
        if Path(path).name == src.name:
            raise PermissionError(13, "Permission denied")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", deny_source_unlink)
    first = IngestWorker(settings, key)
    assert len(_scan(first, passes)) == 1
    monkeypatch.setattr(os, "unlink", real_unlink)

    assert src.exists(), "source must remain when unlink fails"
    assert _count(settings.db_path, "media_items") == 1
    con = sqlite3.connect(settings.db_path)
    try:
        status, error = con.execute(
            "SELECT status, error FROM ingest_jobs WHERE filename = ?", (src.name,)
        ).fetchone()
    finally:
        con.close()
    assert status == "done"
    assert UNLINK_PENDING_MARK in error

    # Full process restart: a brand-new worker has empty in-memory sets.
    restarted = IngestWorker(settings, key)
    assert restarted._failed_sigs == {}
    assert _scan(restarted, passes) == []
    assert _count(settings.db_path, "media_items") == 1
    assert src.exists(), "leftover source must be preserved for manual cleanup"

    # Another restart plus repeated scans still does not add jobs or media.
    jobs_before = _count(settings.db_path, "ingest_jobs")
    again = IngestWorker(settings, key)
    assert _scan(again, passes + 2) == []
    assert _count(settings.db_path, "media_items") == 1
    assert _count(settings.db_path, "ingest_jobs") == jobs_before

    # A genuinely different file still ingests as item #2.
    make_synthetic_video(inbox / "Other - Clip.mp4", freq=660, source="smptebars")
    fresh = IngestWorker(settings, key)
    assert len(_scan(fresh, passes)) == 1
    assert _count(settings.db_path, "media_items") == 2
    assert src.exists()


def test_same_name_and_size_but_different_content_still_ingests(vp_env, monkeypatch):
    settings = vp_env["settings"]
    key = vp_env["master_key"]
    inbox = settings.inbox_dir
    inbox.mkdir(parents=True, exist_ok=True)
    src = make_synthetic_video(inbox / "Keep - Me.mp4", freq=440)
    passes = max(1, settings.stable_checks) + 1

    real_unlink = os.unlink

    def deny_source_unlink(path, *args, **kwargs):
        if Path(path).name == src.name:
            raise PermissionError(13, "Permission denied")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", deny_source_unlink)
    assert len(_scan(IngestWorker(settings, key), passes)) == 1
    monkeypatch.setattr(os, "unlink", real_unlink)
    size = src.stat().st_size

    # Replace the leftover with different content padded to the same byte size.
    replacement = make_synthetic_video(inbox / ".replacement.mp4", freq=880, duration_sec=3)
    data = replacement.read_bytes()
    replacement.unlink()
    assert len(data) < size
    src.write_bytes(data + b"\0" * (size - len(data)))
    assert src.stat().st_size == size

    restarted = IngestWorker(settings, key)
    assert len(_scan(restarted, passes)) == 1
    assert _count(settings.db_path, "media_items") == 2


def test_leftover_reingests_after_its_media_row_was_deleted(vp_env, monkeypatch):
    """Deleting the library item must not permanently block the same source."""
    settings = vp_env["settings"]
    key = vp_env["master_key"]
    inbox = settings.inbox_dir
    inbox.mkdir(parents=True, exist_ok=True)
    src = make_synthetic_video(inbox / "Keep - Me.mp4", freq=440)
    passes = max(1, settings.stable_checks) + 1

    real_unlink = os.unlink

    def deny_source_unlink(path, *args, **kwargs):
        if Path(path).name == src.name:
            raise PermissionError(13, "Permission denied")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", deny_source_unlink)
    assert len(_scan(IngestWorker(settings, key), passes)) == 1
    monkeypatch.setattr(os, "unlink", real_unlink)

    con = sqlite3.connect(settings.db_path)
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("DELETE FROM media_items")
        con.commit()
        assert con.execute(
            "SELECT COUNT(*) FROM ingest_jobs WHERE media_id IS NOT NULL"
        ).fetchone()[0] == 0
    finally:
        con.close()

    restarted = IngestWorker(settings, key)
    assert len(_scan(restarted, passes)) == 1
    assert _count(settings.db_path, "media_items") == 1
