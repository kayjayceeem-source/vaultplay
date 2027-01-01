"""KeepPlay v1.1.0 — unlimited download queue + indexed pre-download duplicate detection."""

from __future__ import annotations

import shutil
import socket
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import db_conn
from app.downloader import canonical_download_url
from app.downloader_options import normalize_options
from tests.test_v100_keepplay import _login, _make_mp4, kp_env  # noqa: F401  (fixture import)


def _pause(client, headers):
    r = client.post("/api/downloads/bulk/pause-all", headers=headers)
    if r.status_code == 404:
        r = client.post("/api/downloads/pause-all", headers=headers)
    assert r.status_code == 200, r.text


def test_canonical_youtube_urls():
    keys = {
        canonical_download_url("https://youtu.be/dQw4w9WgXcQ"),
        canonical_download_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10s&si=abc"),
        canonical_download_url("https://youtube.com/shorts/dQw4w9WgXcQ"),
        canonical_download_url("https://m.youtube.com/watch?v=dQw4w9WgXcQ"),
    }
    assert keys == {"youtube:dQw4w9WgXcQ"}
    assert canonical_download_url("https://example.com/a/?utm_source=x") == canonical_download_url("http://example.com/a".replace("http", "https"))


def test_playlist_unlimited_omits_playlist_end():
    assert normalize_options("best", {})["max_items"] is None
    assert normalize_options("best", {"max_items": 5000})["max_items"] == 5000


def test_queue_over_1000_without_cap_and_fast_listing(kp_env):
    client = kp_env["client"]
    app = kp_env["app"]
    csrf, _ = _login(client, "kaycee", "AdminPass123!")
    headers = {"X-CSRF-Token": csrf}
    _pause(client, headers)
    ran = []
    app.state.download_worker.set_runner(lambda **kw: ran.append(kw))

    urls = [f"https://example.com/video/{i}" for i in range(1200)]
    t0 = time.perf_counter()
    r = client.post("/api/downloads/batch", json={"urls": urls, "preset": "best"}, headers=headers)
    enqueue_sec = time.perf_counter() - t0
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["count"] == 1200, body["count"]
    assert body["skipped_count"] == 0

    listing = client.get("/api/downloads?limit=50&offset=0").json()
    assert listing["total_count"] == 1200
    assert listing["active_count"] == 1200

    t1 = time.perf_counter()
    page = client.get("/api/downloads?limit=50&offset=1000")
    page_ms = (time.perf_counter() - t1) * 1000
    assert page.status_code == 200 and len(page.json()["jobs"]) == 50
    t2 = time.perf_counter()
    assert client.get("/healthz").status_code == 200
    health_ms = (time.perf_counter() - t2) * 1000
    print(f"enqueue 1200: {enqueue_sec:.2f}s, page: {page_ms:.1f}ms, healthz: {health_ms:.1f}ms")
    assert page_ms < 50, page_ms
    assert health_ms < 50, health_ms
    assert enqueue_sec < 30, enqueue_sec

    with db_conn(kp_env["settings"].db_path) as con:
        plan = " ".join(
            str(row["detail"]) for row in con.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM download_jobs WHERE owner_id = ? AND dedup_key = ? "
                "AND status IN ('queued','done')", (1, "x")
            ).fetchall()
        )
        idx = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_download_jobs_owner_dedup'"
        ).fetchone()
    assert idx is not None
    assert "idx_download_jobs_owner_dedup" in plan, plan


def test_duplicate_same_url_same_preset_skipped_before_download(kp_env):
    client = kp_env["client"]
    app = kp_env["app"]
    csrf, _ = _login(client, "kaycee", "AdminPass123!")
    headers = {"X-CSRF-Token": csrf}
    _pause(client, headers)

    r1 = client.post("/api/downloads", json={"url": "https://youtu.be/dQw4w9WgXcQ", "preset": "720p"}, headers=headers)
    assert r1.status_code == 201, r1.text
    assert not r1.json()["job"].get("duplicate")

    t0 = time.perf_counter()
    r2 = client.post(
        "/api/downloads",
        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=xyz", "preset": "720p"},
        headers=headers,
    )
    dup_ms = (time.perf_counter() - t0) * 1000
    assert r2.status_code == 201, r2.text
    assert r2.json()["job"]["duplicate"] is True
    assert r2.json()["job"]["id"] == r1.json()["job"]["id"]
    assert dup_ms < 50, dup_ms

    # Different resolution/preset is allowed.
    r3 = client.post("/api/downloads", json={"url": "https://youtu.be/dQw4w9WgXcQ", "preset": "1080p"}, headers=headers)
    assert r3.status_code == 201 and not r3.json()["job"].get("duplicate")
    r4 = client.post("/api/downloads", json={"url": "https://youtu.be/dQw4w9WgXcQ", "preset": "mp3"}, headers=headers)
    assert r4.status_code == 201 and not r4.json()["job"].get("duplicate")

    rb = client.post(
        "/api/downloads/batch",
        json={"urls": ["https://youtube.com/shorts/dQw4w9WgXcQ", "https://example.com/new/1"], "preset": "720p"},
        headers=headers,
    )
    assert rb.status_code == 201, rb.text
    assert rb.json()["count"] == 1 and rb.json()["skipped_count"] == 1

    total = client.get("/api/downloads?limit=50").json()["total_count"]
    assert total == 4, total


def test_done_duplicate_only_when_media_still_in_library(kp_env):
    client = kp_env["client"]
    app = kp_env["app"]
    tmp = kp_env["tmp_path"]
    src = _make_mp4(tmp / "dup_src.mp4")

    def runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        shutil.copy2(src, out_dir / "dup.mp4")

    app.state.download_worker.set_runner(runner)
    csrf, _ = _login(client, "kaycee", "AdminPass123!")
    headers = {"X-CSRF-Token": csrf}
    r1 = client.post("/api/downloads", json={"url": "https://example.com/done/1", "preset": "best"}, headers=headers)
    jid = r1.json()["job"]["id"]
    for _ in range(200):
        job = client.get(f"/api/downloads/{jid}")
        jobs = client.get("/api/downloads?limit=50").json()["jobs"]
        mine = [j for j in jobs if j["id"] == jid][0]
        if mine["status"] in ("done", "failed"):
            break
        time.sleep(0.05)
    assert mine["status"] == "done", mine

    r2 = client.post("/api/downloads", json={"url": "https://example.com/done/1", "preset": "best"}, headers=headers)
    assert r2.json()["job"].get("duplicate") is True

    media_id = mine["media_ids"][0]
    rd = client.delete(f"/api/media/{media_id}", headers=headers)
    if rd.status_code >= 400:
        rd = client.post(f"/api/media/{media_id}/trash", headers=headers)
    assert rd.status_code < 400, rd.text
    with db_conn(kp_env["settings"].db_path) as con:
        con.execute("UPDATE media_items SET deleted_at = '2026-12-26T00:00:00+00:00' WHERE id = ?", (media_id,))
    r3 = client.post("/api/downloads", json={"url": "https://example.com/done/1", "preset": "best"}, headers=headers)
    assert not r3.json()["job"].get("duplicate"), r3.text


def test_fair_share_round_robin_lets_second_user_start_quickly(kp_env):
    client = kp_env["client"]
    app = kp_env["app"]
    worker = app.state.download_worker
    global_slots = worker.get_concurrency()[0]  # CPU-scaled default (4..12)
    assert 1 <= global_slots <= 12, global_slots

    gate = __import__("threading").Event()
    started: list[tuple[str, float]] = []
    lock = __import__("threading").Lock()

    def runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        with lock:
            started.append((url, time.monotonic()))
        gate.wait(15)

    worker.set_runner(runner)
    csrf_a, _ = _login(client, "kaycee", "AdminPass123!")
    urls = [f"https://example.com/bulk/{i}" for i in range(40)]
    ra = client.post("/api/downloads/batch", json={"urls": urls, "preset": "best"}, headers={"X-CSRF-Token": csrf_a})
    assert ra.status_code == 201 and ra.json()["count"] == 40
    time.sleep(1.0)
    with lock:
        a_started = len(started)
    assert a_started == global_slots, (a_started, global_slots)  # single active user may use all slots

    csrf_b, _ = _login(client, "dad", "DadPass1234!")
    t_b = time.monotonic()
    rb = client.post("/api/downloads", json={"url": "https://example.com/dad/one", "preset": "best"}, headers={"X-CSRF-Token": csrf_b})
    assert rb.status_code == 201, rb.text
    # Free one slot by letting... slots are busy; B must start on the next freed slot.
    # Release the gate briefly so running jobs finish one by one.
    gate.set()
    deadline = time.monotonic() + 10
    b_start = None
    while time.monotonic() < deadline:
        with lock:
            hits = [t for u, t in started if u == "https://example.com/dad/one"]
        if hits:
            b_start = hits[0]
            break
        time.sleep(0.05)
    assert b_start is not None, "User B never started"
    with lock:
        a_after_b = len([1 for u, t in started if u.startswith("https://example.com/bulk/") and t < b_start])
    print(f"B waited {b_start - t_b:.2f}s; A jobs started before B: {a_after_b}")
    # B did not wait behind A's 40 queued jobs (same slack as the original < 12 for 4 slots).
    assert a_after_b < max(12, 3 * global_slots), (a_after_b, global_slots)
    assert a_after_b < 40, a_after_b


def test_manual_pause_is_never_auto_resumed(kp_env):
    client = kp_env["client"]
    worker = kp_env["app"].state.download_worker
    csrf, _ = _login(client, "kaycee", "AdminPass123!")
    headers = {"X-CSRF-Token": csrf}
    _pause(client, headers)
    r = client.post("/api/downloads", json={"url": "https://example.com/manual/1", "preset": "best"}, headers=headers)
    jid = r.json()["job"]["id"]
    owner = kp_env["admin_id"]
    worker._sleep_for_rate_limit(owner, jid)
    worker._auto_resume_rate_limited()
    time.sleep(0.3)
    with db_conn(kp_env["settings"].db_path) as con:
        row = con.execute("SELECT status, pause_reason FROM download_jobs WHERE id = ?", (jid,)).fetchone()
    assert row["status"] == "paused" and row["pause_reason"] == "manual", dict(row)


def _status(kp_env, jid):
    with db_conn(kp_env["settings"].db_path) as con:
        row = con.execute(
            "SELECT status, pause_reason, sleep_attempts, wake_at FROM download_jobs WHERE id = ?", (jid,)
        ).fetchone()
    return dict(row)


def test_sleeping_canary_wake_backoff_and_manual_pause(kp_env, monkeypatch):
    import app.downloader as dl

    monkeypatch.setattr(dl, "SLEEP_BACKOFF_SCHEDULE", (0.4, 0.8, 1.6, 3.2))
    monkeypatch.setattr(dl, "SLEEP_TIME_SCALE", 1.0)
    monkeypatch.setattr(dl, "WAKE_POLL_SEC", 0.05)
    monkeypatch.setattr(dl, "BULK_DISPATCH_JITTER_SEC", (0.0, 0.0))

    client = kp_env["client"]
    worker = kp_env["app"].state.download_worker
    # The global YouTube clock controls probes: 60 s -> 0.6 s, 180 s -> 1.8 s.
    monkeypatch.setattr(worker._yt_clock, "_scale", 0.01)
    monkeypatch.setattr(worker._yt_pace, "_scale", 0.01)
    owner = kp_env["admin_id"]
    csrf, _ = _login(client, "kaycee", "AdminPass123!")
    headers = {"X-CSRF-Token": csrf}

    mode = {"fail_429": True}
    runs: list[str] = []
    lock = __import__("threading").Lock()

    def runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        with lock:
            runs.append(url)
        if mode["fail_429"]:
            raise RuntimeError("HTTP Error 429: Too Many Requests")
        report_progress(50.0)
        (_make_mp4(Path(out_dir) / "clip.mp4"))

    worker.set_runner(runner)
    ids = []
    for i in range(3):
        r = client.post("/api/downloads", json={"url": f"https://www.youtube.com/watch?v=sleepcan{i:03d}", "preset": "best"}, headers=headers)
        assert r.status_code == 201, r.text
        ids.append(r.json()["job"]["id"])
    r = client.post("/api/downloads", json={"url": "https://www.youtube.com/watch?v=manualpause1", "preset": "best"}, headers=headers)
    manual_id = r.json()["job"]["id"]
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and not all(_status(kp_env, j)["status"] == "sleeping" for j in ids):
        time.sleep(0.05)
    # manual job stays paused by user
    with db_conn(kp_env["settings"].db_path) as con:
        con.execute("UPDATE download_jobs SET status = 'paused', pause_reason = 'manual' WHERE id = ?", (manual_id,))
    for jid in ids:
        st = _status(kp_env, jid)
        assert st["status"] == "sleeping", st
        assert st["sleep_attempts"] >= 1
    assert _status(kp_env, manual_id)["status"] == "paused"


    # Wait for canary: first canary fails with 429 -> re-sleep with increased backoff.
    deadline = time.monotonic() + 8
    saw_second = False
    while time.monotonic() < deadline:
        attempts = [_status(kp_env, j)["sleep_attempts"] for j in ids]
        if max(attempts) >= 2:
            saw_second = True
            break
        time.sleep(0.05)
    assert saw_second, [_status(kp_env, j) for j in ids]
    sleeping = [j for j in ids if _status(kp_env, j)["status"] == "sleeping"]
    assert len(sleeping) >= 2, [_status(kp_env, j) for j in ids]

    # Now let the canary succeed: verified progress wakes the rest.
    mode["fail_429"] = False
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if all(_status(kp_env, j)["status"] == "done" for j in ids):
            break
        time.sleep(0.1)
    with db_conn(kp_env["settings"].db_path) as con:
        errs = [dict(r) for r in con.execute("SELECT status, error_message FROM download_jobs WHERE id IN (%s)" % ",".join("?"*len(ids)), ids)]
    assert all(_status(kp_env, j)["status"] == "done" for j in ids), [_status(kp_env, j) for j in ids]
    m = _status(kp_env, manual_id)
    assert m["status"] == "paused" and m["pause_reason"] == "manual", m


def test_backoff_schedule_and_retry_after(monkeypatch):
    import app.downloader as dl
    from app.downloader import DownloadWorker, _parse_retry_after

    monkeypatch.setattr(dl, "SLEEP_BACKOFF_SCHEDULE", (60.0, 180.0, 420.0, 900.0))
    monkeypatch.setattr(dl, "SLEEP_TIME_SCALE", 1.0)
    w = DownloadWorker.__new__(DownloadWorker)
    for attempts, base in ((1, 60.0), (2, 180.0), (3, 420.0), (4, 900.0), (9, 900.0)):
        d = w._sleep_delay_for(attempts)
        assert base * 0.85 <= d <= base * 1.15, (attempts, d)
    d = w._sleep_delay_for(1, retry_after=120.0)
    assert 120.0 * 0.85 <= d <= 120.0 * 1.15
    assert _parse_retry_after("HTTP Error 429: Too Many Requests. Retry-After: 45") == 45.0


def test_bulk_pacing_flags_and_small_queue_immediate():
    from app.downloader import build_ytdlp_command

    opts = normalize_options("best", {"embed_subs": True})
    bulk = build_ytdlp_command(Path("yt-dlp"), "https://www.youtube.com/watch?v=abc", Path("/tmp/o"), "best", opts, smart_pacing_sleep=True)
    assert "--sleep-requests" not in bulk
    for flag, val in (("--sleep-interval", "2"), ("--max-sleep-interval", "5"), ("--sleep-subtitles", "2")):
        assert flag in bulk and bulk[bulk.index(flag) + 1] == val, (flag, bulk)
    small = build_ytdlp_command(Path("yt-dlp"), "https://www.youtube.com/watch?v=abc", Path("/tmp/o"), "best", opts, smart_pacing_sleep=False)
    assert "--sleep-interval" not in small and "--sleep-requests" not in small
