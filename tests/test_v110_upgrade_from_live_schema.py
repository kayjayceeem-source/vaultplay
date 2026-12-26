"""Upgrade path: init_db must succeed on a database created by v1.0.0.1 (live schema)."""

import sqlite3
from pathlib import Path

from app.db import init_db

# sqlite_master dump of the live accel-agi DB while it ran v1.0.0.1 (schema only, no rows).
LIVE_V1001_SCHEMA = Path(__file__).parent / "fixtures" / "schema_v1.0.0.1.sql"


def _columns(db_path: Path, table: str) -> set[str]:
    con = sqlite3.connect(str(db_path))
    try:
        return {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
    finally:
        con.close()


def test_init_db_upgrades_v1001_database(tmp_path: Path) -> None:
    db_path = tmp_path / "vaultplay.db"
    con = sqlite3.connect(str(db_path))
    con.executescript(LIVE_V1001_SCHEMA.read_text())
    con.execute(
        "INSERT INTO users (username, password_hash, created_at) VALUES ('u', 'x', '2026-01-01')"
    )
    con.execute(
        "INSERT INTO download_jobs (id, owner_id, url, status, created_at, updated_at) "
        "VALUES ('j1', 1, 'https://example.com/v', 'done', '2026-01-01', '2026-01-01')"
    )
    con.commit()
    con.close()
    assert "dedup_key" not in _columns(db_path, "download_jobs")

    init_db(db_path)
    init_db(db_path)  # idempotent on the second start

    cols = _columns(db_path, "download_jobs")
    assert {"dedup_key", "pause_reason", "wake_at", "sleep_attempts"} <= cols
    con = sqlite3.connect(str(db_path))
    try:
        indexes = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "idx_download_jobs_owner_dedup" in indexes
        row = con.execute("SELECT status, dedup_key FROM download_jobs WHERE id='j1'").fetchone()
        assert row[0] == "done"
        assert row[1]
        table_sql = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='download_jobs'"
        ).fetchone()[0]
        assert "'sleeping'" in table_sql
    finally:
        con.close()


def test_init_db_fresh_database_has_dedup_index(tmp_path: Path) -> None:
    db_path = tmp_path / "fresh.db"
    init_db(db_path)
    con = sqlite3.connect(str(db_path))
    try:
        indexes = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    finally:
        con.close()
    assert "idx_download_jobs_owner_dedup" in indexes
