"""MeTube inbox watcher & LFMEv2 ingest pipeline tests."""

from __future__ import annotations

from pathlib import Path

from app.crypto import MAGIC
from app.db import db_conn
from tests.conftest import make_synthetic_video


def test_ingest_stability_ignores_partial_encrypts_and_unlinks(vp_env, tmp_path: Path) -> None:
    app = vp_env["app"]
    settings = vp_env["settings"]
    worker = app.state.ingest_worker

    # Partial / ignored files must never be touched.
    (settings.inbox_dir / "downloading.mp4.part").write_bytes(b"partial-data")
    (settings.inbox_dir / ".hidden.mp4").write_bytes(b"hidden")
    (settings.inbox_dir / "notes.txt").write_text("ignore me", encoding="utf-8")

    # Symlink outside inbox must be ignored.
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside")
    (settings.inbox_dir / "link.mp4").symlink_to(outside)

    # Real completed synthetic video.
    clip_path = settings.inbox_dir / "TechChannel - Synthetic Demo.mp4"
    make_synthetic_video(clip_path, duration_sec=6, width=640, height=360)

    # Scan 1: stability_checks=2 -> not yet ready, original still in inbox.
    assert worker.scan_once() == []
    assert clip_path.exists()

    # Scan 2: unchanged (size, mtime_ns) -> encrypted, verified, committed, then unlinked.
    ids = worker.scan_once()
    assert len(ids) == 1
    assert not clip_path.exists(), "Plaintext source should be unlinked after verified ingest"

    # Ignored files remain untouched.
    assert (settings.inbox_dir / "downloading.mp4.part").exists()
    assert (settings.inbox_dir / ".hidden.mp4").exists()
    assert (settings.inbox_dir / "notes.txt").exists()
    assert outside.exists()

    # Vault contains 3 LFMEv2 assets (video, thumb, preview).
    lfme_files = list(settings.vault_dir.glob("*.lfme2"))
    assert len(lfme_files) == 3
    for f in lfme_files:
        assert f.read_bytes()[:6] == MAGIC + b"\x00\x02"

    # Metadata & ingest job recorded cleanly.
    with db_conn(settings.db_path) as con:
        m = con.execute("SELECT * FROM media_items WHERE id = ?", (ids[0],)).fetchone()
        assert m is not None
        assert m["title"] == "TechChannel - Synthetic Demo"  # F124: keep text before " - "
        assert m["channel"] == "TechChannel"
        assert m["width"] == 640
        assert m["height"] == 360
        assert m["duration_sec"] >= 5.0

        job = con.execute("SELECT * FROM ingest_jobs WHERE media_id = ?", (ids[0],)).fetchone()
        assert job is not None
        assert job["status"] == "done"


def test_ingest_failure_preserves_original_and_cleans_vault(vp_env) -> None:
    app = vp_env["app"]
    settings = vp_env["settings"]
    worker = app.state.ingest_worker

    corrupt = settings.inbox_dir / "BrokenChannel - Corrupt Clip.mp4"
    corrupt.write_bytes(b"not-a-valid-mp4-container" * 100)

    # 2 scans to pass stability gate -> ffprobe fails -> original MUST remain!
    assert worker.scan_once() == []
    assert worker.scan_once() == []
    assert corrupt.exists(), "Original file MUST be preserved on ingest failure"
    assert list(settings.vault_dir.glob("*.lfme2")) == []

    with db_conn(settings.db_path) as con:
        job = con.execute(
            "SELECT status, error FROM ingest_jobs WHERE filename = ?",
            (corrupt.name,),
        ).fetchone()
        assert job is not None
        assert job["status"] == "failed"
        assert "ffprobe" in job["error"].lower() or "failed" in job["error"].lower()
