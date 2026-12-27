"""v0.2.2 polish: security review M1/L1/L2 and proxy worker wake-up."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app import preview_hd
from app.auth import create_user
from app.db import db_conn, init_db
from tests.conftest import login_client, make_synthetic_video
from tests.test_v023_preview_zoom import _register


def _indexes(db: Path) -> dict[str, str]:
    with db_conn(db) as con:
        rows = con.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'media_items'"
        ).fetchall()
    return {str(r["name"]): str(r["sql"] or "") for r in rows}


def _upload(client: TestClient, csrf: str, path: Path):
    with open(path, "rb") as fh:
        return client.post(
            "/api/v1/media/upload",
            headers={"X-CSRF-Token": csrf},
            files={"file": ("clip.mp4", fh, "video/mp4")},
        )


def test_m1_same_bytes_allowed_across_users_but_deduped_per_user(vp_env, tmp_path: Path) -> None:
    settings = vp_env["settings"]
    # Simulate a DB created by an older build that had the GLOBAL unique index.
    with db_conn(settings.db_path) as con:
        con.execute("DROP INDEX IF EXISTS idx_media_owner_source_sha256_unique")
        con.execute(
            "CREATE UNIQUE INDEX idx_media_source_sha256_unique "
            "ON media_items(source_sha256) WHERE source_sha256 IS NOT NULL"
        )
    init_db(settings.db_path)
    idx = _indexes(settings.db_path)
    assert "idx_media_source_sha256_unique" not in idx
    assert "owner_id" in idx["idx_media_owner_source_sha256_unique"]

    clip = make_synthetic_video(tmp_path / "same.mp4", duration_sec=2)
    csrf_a = login_client(vp_env["client"])
    up_a = _upload(vp_env["client"], csrf_a, clip)
    assert up_a.status_code == 201, up_a.text

    create_user(settings.db_path, "bob", "BobPass123!", is_admin=False)
    bob = TestClient(vp_env["app"])
    csrf_b = login_client(bob, "bob", "BobPass123!")
    up_b = _upload(bob, csrf_b, clip)
    assert up_b.status_code == 201, up_b.text

    again = _upload(vp_env["client"], csrf_a, clip)
    assert again.status_code == 200, again.text
    assert again.json()["duplicate"] is True
    assert again.json()["media_id"] == up_a.json()["item"]["id"]

    with db_conn(settings.db_path) as con:
        n = con.execute("SELECT COUNT(*) FROM media_items").fetchone()[0]
    assert n == 2


def test_m1_migration_is_idempotent(vp_env) -> None:
    init_db(vp_env["settings"].db_path)
    init_db(vp_env["settings"].db_path)
    idx = _indexes(vp_env["settings"].db_path)
    assert "idx_media_owner_source_sha256_unique" in idx


def test_l1_preview_generation_bounds_plaintext_temp_dirs(vp_env, tmp_path: Path, monkeypatch) -> None:
    settings = vp_env["settings"]
    ids = []
    for i in range(8):
        src = make_synthetic_video(
            tmp_path / f"c{i}.mp4", duration_sec=12, width=1280, height=720, freq=300 + i * 40
        )
        ids.append(_register(vp_env, src))

    real_mkdtemp = preview_hd.make_private_tempdir
    real_decrypt = preview_hd._decrypt_to_file
    lock = threading.Lock()
    live = {"peak": 0}

    def slow_decrypt(*args, **kwargs):
        time.sleep(0.4)  # hold the plaintext window open so overlap is observable
        return real_decrypt(*args, **kwargs)

    monkeypatch.setattr(preview_hd, "_decrypt_to_file", slow_decrypt)

    stop = threading.Event()

    def sampler() -> None:
        tmp = settings.tmp_dir
        while not stop.is_set():
            n = len(list(tmp.glob("vp-prevvar-*"))) if tmp.exists() else 0
            with lock:
                live["peak"] = max(live["peak"], n)
            time.sleep(0.02)

    sampler_thread = threading.Thread(target=sampler, daemon=True)
    sampler_thread.start()

    client = vp_env["client"]
    login_client(client)
    threads = []

    def hit(mid: str) -> None:
        client.get(f"/api/media/{mid}/preview?quality=hd")

    for mid in ids:
        for _ in range(3):
            t = threading.Thread(target=hit, args=(mid,))
            t.start()
            threads.append(t)
    for t in threads:
        t.join()
    preview_hd.wait_for_preview_jobs(timeout=180)
    stop.set()
    sampler_thread.join(timeout=5)

    assert live["peak"] >= 1, "no preview generation observed"
    limit = preview_hd._MAX_CONCURRENT_ENCODES  # CPU-scaled pool size (2..4)
    assert live["peak"] <= limit, (live, limit)
    leftovers = list(settings.tmp_dir.glob("vp-prevvar-*")) if settings.tmp_dir.exists() else []
    assert leftovers == []
    workers = [t for t in threading.enumerate() if t.name.startswith("vp-prev-")]
    assert len(workers) <= limit, ([t.name for t in workers], limit)


def test_l1_full_queue_falls_back_without_marking_in_flight(vp_env, monkeypatch) -> None:
    import queue

    full = queue.Queue(maxsize=1)
    full.put_nowait("occupied")
    monkeypatch.setattr(preview_hd, "_jobs", full)
    before = set(preview_hd._in_flight)
    assert preview_hd._ensure_cached(
        vp_env["settings"], vp_env["master_key"], "missing", "abc123", "hd"
    ) is None
    assert preview_hd._in_flight == before


def test_l2_service_hides_dev_shm() -> None:
    unit = Path(__file__).resolve().parents[1] / "deploy" / "vaultplay.service"
    lines = [ln.strip() for ln in unit.read_text().splitlines()]
    assert "PrivateDevices=false" in lines
    assert "DevicePolicy=closed" in lines
    assert "TemporaryFileSystem=/dev/shm:ro" in lines


def test_proxy_worker_skips_trashed_and_wakes_on_notify(vp_env, tmp_path: Path) -> None:
    from app import proxy

    settings = vp_env["settings"]
    trashed = _register(vp_env, make_synthetic_video(tmp_path / "t.mp4", duration_sec=2))
    with db_conn(settings.db_path) as con:
        con.execute("UPDATE media_items SET deleted_at = '2026-01-01T00:00:00Z' WHERE id = ?", (trashed,))
    worker = proxy.ProxyWorker(settings, vp_env["master_key"])
    assert worker._claim_next() is None

    proxy.notify_proxy_workers()  # no running worker: harmless no-op
    worker.start()
    try:
        live = _register(vp_env, make_synthetic_video(tmp_path / "n.mp4", duration_sec=2, freq=520))
        deadline = time.monotonic() + 30
        rel = None
        while time.monotonic() < deadline:
            with db_conn(settings.db_path) as con:
                rel = con.execute("SELECT proxy_relpath FROM media_items WHERE id = ?", (live,)).fetchone()[0]
            if rel is not None:
                break
            time.sleep(0.2)
        assert rel is not None, "proxy worker was not woken after ingest"
        with db_conn(settings.db_path) as con:
            assert con.execute("SELECT proxy_relpath FROM media_items WHERE id = ?", (trashed,)).fetchone()[0] is None
    finally:
        worker.stop()
    assert worker not in proxy._active_workers
