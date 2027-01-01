"""v1.7.3 download rate-limit tests. Fake runner only; no network, temp dirs only."""
from __future__ import annotations

import os
import shutil
import socket
import statistics
import subprocess
import threading
import time
from pathlib import Path

import pytest

from app.config import Settings
from app.crypto import generate_master_key
from app.db import db_conn, init_db
from app.auth import create_user
from app.downloader import DownloadWorker
from app.youtube_rate_limit import (
    YoutubeLimitClock,
    YoutubePace,
    backoff_seconds,
    classify_youtube_limit,
)

RATE_429 = "ERROR: HTTP Error 429: Too Many Requests"
BOT = "ERROR: [youtube] abc: Sign in to confirm you're not a bot. Use --cookies"


@pytest.fixture()
def iso(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("VAULTPLAY_YTDLP_PYTHON", str(tmp_path / "ytdlp-venv" / "bin" / "python"))
    monkeypatch.setenv("KEEPPLAY_DL_SLEEP_SCALE", "0.05")
    monkeypatch.setattr("app.downloader.SLEEP_TIME_SCALE", 0.05)
    monkeypatch.setattr("app.downloader.WAKE_POLL_SEC", 0.1)
    settings = Settings(
        db_path=tmp_path / "db.sqlite",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        poll_interval_sec=60.0,
        stable_checks=2,
        cookie_secure=False,
        enable_worker=False,
    )
    init_db(settings.db_path)
    uid = create_user(settings.db_path, "tester", "VaultPass123!", is_admin=True)
    return {"settings": settings, "uid": uid, "key": generate_master_key(), "tmp": tmp_path}


def make_worker(iso, runner):
    w = DownloadWorker(
        iso["settings"], iso["key"], runner=runner,
        url_resolver=lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    w.start()
    return w


def counts(iso):
    with db_conn(iso["settings"].db_path) as con:
        return {r["status"]: r["n"] for r in con.execute("SELECT status, COUNT(*) n FROM download_jobs GROUP BY status")}


def test_classify_and_backoff_bot_longer_than_429():
    assert classify_youtube_limit(BOT) == "bot_check"
    assert classify_youtube_limit(RATE_429) == "http_429"
    for step in range(1, 8):
        assert backoff_seconds(step, "bot_check") > backoff_seconds(step, "http_429") or backoff_seconds(step, "http_429") == 3600
    assert [backoff_seconds(i, "http_429") for i in range(1, 7)] == [60, 180, 420, 900, 1800, 3600]
    assert backoff_seconds(20, "bot_check") == 3600


def test_clock_one_probe_and_parallel_failures_do_not_escalate():
    now = [0.0]
    clock = YoutubeLimitClock(lambda: now[0])
    assert clock.note_limit("http_429") == 60
    clock.note_limit("http_429")  # second in-flight job fails during the same wait
    assert clock.snapshot()["step"] == 1
    assert not clock.claim_probe("a")
    now[0] = 61
    assert clock.claim_probe("a")
    assert not clock.claim_probe("b")
    assert clock.note_limit("http_429") == 180
    assert clock.note_success() is True
    assert not clock.is_limited()


def test_pace_is_uncapped_until_limit_and_learns_rate():
    now = [100.0]
    pace = YoutubePace(lambda: now[0], rng=lambda a, b: a, wall_clock=lambda: now[0])
    assert pace.budget is None
    assert pace.concurrency() == 2
    pace.note_limit()
    assert pace.budget is None  # no observed rate: do not invent a cap
    for _ in range(300):
        now[0] += 10
        pace.note_completion()
    pace.note_limit()
    assert pace.budget == 240
    assert pace.concurrency() == 2
    pace.note_recovered()
    assert pace.budget == 240
    now[0] += 3599
    assert pace.budget == 240
    now[0] += 1
    assert pace.budget == 300
    now[0] += 3 * 3600
    assert pace.budget is None


def test_short_burst_only_adds_minute_spacing():
    now = [100.0]
    pace = YoutubePace(lambda: now[0], rng=lambda a, b: a, wall_clock=lambda: now[0])
    for _ in range(30):
        now[0] += 1
        pace.note_completion()
    pace.note_limit()
    assert pace.budget is None
    assert pace.burst_per_minute == 24
    pace.note_recovered()
    assert pace.burst_per_minute == 24


def test_hourly_budget_has_floor():
    now = [100.0]
    pace = YoutubePace(lambda: now[0], rng=lambda a, b: a, wall_clock=lambda: now[0])
    for _ in range(300):
        now[0] += 10
        pace.note_completion()
    pace.note_limit()
    for _ in range(4):
        pace.note_recovered()
        pace.note_limit()
    assert pace.budget == 200


def test_global_probe_spacing_after_fix(iso):
    calls = []
    lock = threading.Lock()

    def runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        with lock:
            calls.append(time.monotonic())
        time.sleep(0.3)
        raise RuntimeError(RATE_429)

    w = make_worker(iso, runner)
    for i in range(40):
        w.enqueue(owner_id=iso["uid"], url=f"https://www.youtube.com/watch?v=after{i:05d}x", preset="best")
    time.sleep(30)
    w._stop_event.set()
    gaps = [b - a for a, b in zip(calls, calls[1:])]
    # scale 0.05: waits 3, 9, 21 s. Old code probed every ~2 s (instant) / ~6 s (4 s probe).
    late = [g for g in gaps if g > 1.0]
    assert len(calls) <= 7, (len(calls), gaps)
    assert min(late) >= 2.5, gaps
    with db_conn(iso["settings"].db_path) as con:
        rows = con.execute("SELECT error_message, wake_at FROM download_jobs WHERE status='sleeping'").fetchall()
    assert rows
    assert all("YouTube가 잠시 막았어요" in r["error_message"] for r in rows)
    assert len({r["wake_at"] for r in rows}) == 1


def _first_wait(iso, msg):
    def runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        raise RuntimeError(msg)

    w = make_worker(iso, runner)
    w.enqueue(owner_id=iso["uid"], url="https://www.youtube.com/watch?v=waitkind001", preset="best")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not w._yt_clock.is_limited():
        time.sleep(0.05)
    rem = w._yt_clock.remaining()
    kind = w._yt_clock.snapshot()["kind"]
    w._stop_event.set()
    return kind, rem


def test_bot_check_waits_longer_than_429(iso, tmp_path):
    kind429, rem429 = _first_wait(iso, RATE_429)
    assert kind429 == "http_429"
    assert 2.0 <= rem429 <= 3.1, rem429  # 60 s * 0.05


def test_bot_check_wait_is_longer(iso):
    kind, rem = _first_wait(iso, BOT)
    assert kind == "bot_check", kind
    assert 8.0 <= rem <= 9.1, rem  # 180 s * 0.05


def test_manual_pause_not_auto_resumed(iso):
    def runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        raise RuntimeError(RATE_429)

    w = make_worker(iso, runner)
    ids = [w.enqueue(owner_id=iso["uid"], url=f"https://www.youtube.com/watch?v=man{i:05d}xxx", preset="best")["id"] for i in range(4)]
    time.sleep(2)
    w.pause_all(iso["uid"])
    time.sleep(6)
    w._stop_event.set()
    c = counts(iso)
    assert c.get("paused", 0) == 4, c
    assert c.get("queued", 0) == 0, c


def test_cookie_sites_summary_never_returns_values():
    from app.downloader_options import summarize_cookie_sites
    raw = (
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t1893456000\tSID\tSECRETVALUE\n"
        "#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t1900000000\tSESSIONID\tOTHERSECRET\n"
    ).encode()
    sites = summarize_cookie_sites(raw)
    names = [s["site"] for s in sites]
    assert "YouTube" in names and "Instagram" in names
    blob = str(sites)
    assert "SECRETVALUE" not in blob and "OTHERSECRET" not in blob and "SID" not in blob


def test_youtube_cookie_mode_default_fallback(iso, monkeypatch):
    from app.downloader import youtube_cookies_mode
    monkeypatch.delenv("KEEPPLAY_YOUTUBE_COOKIES", raising=False)
    assert youtube_cookies_mode(iso["settings"]) == "fallback"
    monkeypatch.setenv("KEEPPLAY_YOUTUBE_COOKIES", "always")
    assert youtube_cookies_mode(iso["settings"]) == "always"


def test_instagram_backoff_starts_at_60():
    from app.instagram_limits import InstagramGate
    gate = InstagramGate()
    assert gate.note_block("rate_limit") == 60
    gate._cooldown_until = 0
    assert gate.note_block("rate_limit") == 180
    assert gate.note_block("login") == 1800


def test_learned_pace_survives_success_and_restart(iso):
    w = DownloadWorker(iso["settings"], iso["key"], runner=lambda **kw: None)
    assert w._yt_pace.budget is None
    for i in range(100):
        # Spread completions across the previous hour: an hourly pattern, not a burst.
        w._yt_pace._completions.append(time.monotonic() - 30 + i * 0.3 - 3)
    w._record_youtube_rate_limit("http_429")
    assert w._yt_pace.budget == 200
    w._record_youtube_rate_limit("http_429")  # same episode
    assert w._yt_pace.budget == 200
    w._clear_youtube_rate_limit()
    assert not w._yt_clock.is_limited()
    assert w._yt_pace.budget == 200
    restarted = DownloadWorker(iso["settings"], iso["key"], runner=lambda **kw: None)
    assert restarted._yt_pace.budget == 200
    assert restarted._yt_pace.concurrency() == 2


def test_burst_pace_survives_restart(iso):
    w = DownloadWorker(iso["settings"], iso["key"], runner=lambda **kw: None)
    for _ in range(20):
        w._yt_pace.note_completion()
    w._record_youtube_rate_limit("http_429")
    assert w._yt_pace.budget is None
    restarted = DownloadWorker(iso["settings"], iso["key"], runner=lambda **kw: None)
    assert restarted._yt_pace.budget is None
    assert restarted._yt_pace.burst_per_minute == 16
