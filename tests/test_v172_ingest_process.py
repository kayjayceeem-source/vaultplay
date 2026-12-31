
"""Background ingest runs in a separate process while direct uploads stay interactive."""
from __future__ import annotations

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app import ffmpeg_admission as fa
from app.crypto import decrypt_all
from app.db import db_conn
from app.ingest import asset_path, encrypt_and_register_video
from app.ingest_process import IngestProcess
from app.upload_priority import upload_processing
from tests.conftest import make_synthetic_video


def _ingest(env, src: Path) -> str:
    return encrypt_and_register_video(
        settings=env["settings"],
        master_key=env["master_key"],
        owner_id=env["user_id"],
        src_path=src,
        source_name=src.name,
        file_size=src.stat().st_size,
    )


def _thumb(env, mid: str) -> bytes:
    cfg = env["settings"]
    with db_conn(cfg.db_path) as con:
        row = con.execute(
            "SELECT thumb_asset_id FROM media_items WHERE id = ? AND owner_id = ?",
            (mid, env["user_id"]),
        ).fetchone()
    assert row is not None
    aid = row["thumb_asset_id"]
    return decrypt_all(asset_path(cfg.vault_dir, aid), env["master_key"], env["user_id"], aid)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux process priority")
def test_background_ingest_uses_separate_low_priority_process(vp_env, tmp_path):
    first = make_synthetic_video(tmp_path / "one.mp4", duration_sec=1, width=160, height=160)
    second = make_synthetic_video(tmp_path / "two.mp4", duration_sec=1, width=192, height=160)
    third = make_synthetic_video(tmp_path / "three.mp4", duration_sec=1, width=224, height=160)
    manager = IngestProcess(vp_env["settings"])
    manager.start()
    parent_nice = os.getpriority(os.PRIO_PROCESS, 0)
    try:
        assert manager.channel is None  # lazy: nothing runs before there is work
        with ThreadPoolExecutor(max_workers=2) as pool:
            mids = list(pool.map(lambda p: _ingest(vp_env, p), [first, second]))
        assert len(set(mids)) == 2
        proc = manager.channel.proc
        assert proc.pid != os.getpid()
        assert os.getpriority(os.PRIO_PROCESS, proc.pid) >= 15
        assert os.getpriority(os.PRIO_PROCESS, 0) == parent_nice
        for mid in mids:
            assert _thumb(vp_env, mid).startswith(b"\xff\xd8")
        assert fa.FFMPEG_PERMITS.in_use == 0

        # Duplicate detection still works across the process boundary.
        assert _ingest(vp_env, first) == mids[0]

        proc.kill()
        proc.wait()
        # A direct upload does not start or use the background worker.
        with upload_processing():
            uploaded = _ingest(vp_env, third)
        assert _thumb(vp_env, uploaded).startswith(b"\xff\xd8")
        assert manager.channel.proc.pid == proc.pid

        invalid = tmp_path / "invalid.mp4"
        invalid.write_bytes(b"not a video")
        with pytest.raises(RuntimeError):
            _ingest(vp_env, invalid)
        replacement = manager.channel.proc
        assert replacement.pid != proc.pid

        # Keep the original file available if background processing fails.
        assert invalid.exists()
    finally:
        manager.stop()
    assert replacement.poll() is not None
    assert fa.FFMPEG_PERMITS.in_use == 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux process priority")
def test_background_ffmpeg_priority_and_upload_priority():
    from app.background_priority import background_ingest
    from app.ffmpeg_bin import ffmpeg_bin

    def launch():
        p = subprocess.Popen(
            [ffmpeg_bin(), "-nostdin", "-v", "error", "-re", "-f", "lavfi",
             "-i", "testsrc2=size=160x120:rate=10", "-t", "10", "-f", "null", "-"],
        )
        try:
            return os.getpriority(os.PRIO_PROCESS, p.pid)
        finally:
            p.terminate()
            p.wait()

    background = background_ingest(launch)
    normal = launch()
    assert background() >= 15
    with upload_processing():
        assert background() == normal
    assert launch() == normal
