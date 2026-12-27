"""Regression tests for 해커-도로 2C review fixes (M1 filmstrip encryption, L1 tiny blur,
2B backlog R1 stale media_embeddings) and the filmstrip build semaphore."""

from __future__ import annotations

import stat
import subprocess
import threading
import time
from pathlib import Path

from app import media_timeline_cache as mtc
from app.color_blur import build_ffmpeg_timed_blur_chain
from app.db import db_conn

from test_v130_m2c import _login, _make_sample_video, _upload_file, _wait_edit_job, vp_env  # noqa: F401


def _owner_of(cfg, mid: str) -> int:
    with db_conn(cfg.db_path) as con:
        return int(con.execute("SELECT owner_id FROM media_items WHERE id = ?", (mid,)).fetchone()["owner_id"])


def test_filmstrip_cache_is_lfmev2_encrypted_and_legacy_plaintext_removed(vp_env):
    _app, client, cfg, tmp_path = vp_env
    csrf = _login(client)
    vid = _make_sample_video(tmp_path / "fs_enc.mp4", duration=2.0, fps=30)
    mid = _upload_file(client, csrf, vid, "video/mp4", title="fs-enc")["id"]
    owner_id = _owner_of(cfg, mid)
    cdir = mtc.timeline_cache_root(cfg.vault_dir) / str(owner_id) / mid.lower()

    # Simulate a legacy plaintext filmstrip left by an older build.
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "filmstrip.jpg").write_bytes(b"\xff\xd8\xff\xe0legacy")

    r1 = client.get(f"/api/media/{mid}/filmstrip")
    assert r1.status_code == 200 and r1.content[:3] == b"\xff\xd8\xff"
    r2 = client.get(f"/api/media/{mid}/filmstrip")  # cache hit path decrypts in memory
    assert r2.status_code == 200 and r2.content == r1.content

    root = mtc.timeline_cache_root(cfg.vault_dir)
    files = [p for p in root.rglob("*") if p.is_file()]
    assert files
    for p in files:
        assert p.read_bytes()[:3] != b"\xff\xd8\xff", f"plaintext JPEG left on disk: {p}"
    assert not list(root.rglob("filmstrip.jpg"))
    enc = cdir / "filmstrip.jpg.enc"
    assert enc.is_file() and enc.read_bytes()[:4] == b"LFME"
    assert stat.S_IMODE(enc.stat().st_mode) == 0o600


def test_filmstrip_build_semaphore_is_bounded():
    assert mtc.FILMSTRIP_BUILD_CONCURRENCY == 2
    slots = mtc._FILMSTRIP_BUILD_SLOTS
    assert slots.acquire(blocking=False)
    assert slots.acquire(blocking=False)
    try:
        assert not slots.acquire(blocking=False), "third concurrent build must wait"
    finally:
        slots.release()
        slots.release()


def test_tiny_timed_blur_region_on_320x180_succeeds(vp_env):
    _app, client, cfg, tmp_path = vp_env
    csrf = _login(client)
    vid = _make_sample_video(tmp_path / "tiny_blur.mp4", duration=2.0, fps=30, size="320x180")
    mid = _upload_file(client, csrf, vid, "video/mp4", title="tiny-blur")["id"]

    for mode in ("blur", "mosaic"):
        lines, _ = build_ffmpeg_timed_blur_chain(
            "[v0]", "t",
            [{"start": 0.0, "end": 1.0, "x": 0.1, "y": 0.1, "w": 0.02, "h": 0.02, "strength": 16, "mode": mode}],
            320, 180,
        )
        assert lines

    r_job = client.post(
        f"/api/media/{mid}/edit",
        json={
            "save_mode": "copy",
            "timed_blurs": [
                {"start": 0.0, "end": 1.0, "x": 0.1, "y": 0.1, "w": 0.02, "h": 0.02, "strength": 16, "mode": "blur"},
                {"start": 0.5, "end": 1.5, "x": 0.5, "y": 0.5, "w": 0.1, "h": 0.03, "strength": 20, "mode": "blur"},
            ],
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r_job.status_code == 202, r_job.text
    job = _wait_edit_job(client, r_job.json()["id"])
    assert job["status"] == "done", job


def test_remove_media_deletes_sqlite_media_embeddings_row(vp_env):
    app, client, cfg, tmp_path = vp_env
    csrf = _login(client)
    vid = _make_sample_video(tmp_path / "emb.mp4", duration=1.5, fps=30)
    mid = _upload_file(client, csrf, vid, "video/mp4", title="emb")["id"]
    owner_id = _owner_of(cfg, mid)
    with db_conn(cfg.db_path) as con:
        con.execute(
            "INSERT OR REPLACE INTO media_embeddings (media_id, owner_user_id, model, dim, vector, updated_at) "
            "VALUES (?, ?, 'test', 2, ?, '2026-12-27T00:00:00Z')",
            (mid, owner_id, b"\x00" * 8),
        )

    app.state.semantic_service.remove_media(owner_id, mid)

    with db_conn(cfg.db_path) as con:
        n = con.execute("SELECT COUNT(*) FROM media_embeddings WHERE media_id = ?", (mid,)).fetchone()[0]
    assert n == 0


def test_remove_media_tolerates_missing_embeddings_table(vp_env):
    app, _client, cfg, _tmp_path = vp_env
    with db_conn(cfg.db_path) as con:
        con.execute("DROP TABLE media_embeddings")
    app.state.semantic_service.remove_media(1, "0" * 32)
