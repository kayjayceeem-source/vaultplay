"""KeepPlay v1.1.0 second review fixes: L1 concurrent preview save, I1 dispatcher, M1 batch DNS/body, M2 disk guard."""

from __future__ import annotations

import json
import shutil
import socket
import threading
import time
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.db import db_conn
from app.downloader import build_ytdlp_command, resolve_ytdlp_python
from app.downloader_options import normalize_options
from tests.test_v100_keepplay import _login, _make_mp4, kp_env  # noqa: F401
from tests.test_v110_projects_jobs import _media_count, _upload, _wait_done
from tests.test_v110_studio import _make_video


def _admin(kp_env):
    client = kp_env["client"]
    csrf, _ = _login(client, "kaycee", "AdminPass123!")
    return client, {"X-CSRF-Token": csrf}


def _vault_files(vault_dir: Path) -> set[Path]:
    return {p for p in vault_dir.rglob("*") if p.is_file()}


# ===== L1: concurrent preview save is idempotent =====

def test_concurrent_preview_save_returns_200_and_one_item(kp_env, tmp_path):
    client, headers = _admin(kp_env)
    settings = kp_env["settings"]
    mid = _upload(client, headers["X-CSRF-Token"], _make_video(tmp_path / "conc.mp4", duration=2.0))
    r = client.post(
        "/api/v1/studio/render",
        json={"title": "동시 저장", "clips": [{"media_id": mid, "out_sec": 1.5}], "mode": "preview"},
        headers=headers,
    )
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    assert _wait_done(client, job_id)["status"] == "done"

    before = _vault_files(settings.vault_dir)
    barrier = threading.Barrier(6)

    def save(_i):
        barrier.wait()
        return client.post(f"/api/v1/studio/jobs/{job_id}/save", headers=headers)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(save, range(6)))

    assert [x.status_code for x in results] == [200] * 6, [x.text for x in results]
    media_ids = {x.json()["result_media"]["id"] for x in results}
    assert len(media_ids) == 1
    assert all(x.json()["status"] == "saved" for x in results)
    assert _media_count(settings.db_path) == 1
    # Only the one saved video (+ its thumbnail) was added; losing racers left no orphans.
    added = _vault_files(settings.vault_dir) - before
    assert 1 <= len(added) <= 2, added
    assert kp_env["app"].state.studio_worker._save_locks == {}


def test_preview_save_of_identical_existing_media_is_not_500(kp_env, tmp_path):
    client, headers = _admin(kp_env)
    settings = kp_env["settings"]
    mid = _upload(client, headers["X-CSRF-Token"], _make_video(tmp_path / "same.mp4", duration=2.0))
    ids = []
    for _ in range(2):
        r = client.post(
            "/api/v1/studio/render",
            json={"title": "같은 내용", "clips": [{"media_id": mid, "out_sec": 1.5}], "mode": "preview"},
            headers=headers,
        )
        job_id = r.json()["job_id"]
        assert _wait_done(client, job_id)["status"] == "done"
        rs = client.post(f"/api/v1/studio/jobs/{job_id}/save", headers=headers)
        assert rs.status_code == 200, rs.text
        ids.append(rs.json()["result_media"]["id"])
    assert _media_count(settings.db_path) <= 2


# ===== I1: dispatcher survives unexpected errors =====

def test_dispatch_loop_survives_transient_error(kp_env, monkeypatch):
    worker = kp_env["app"].state.download_worker
    calls = {"n": 0}
    original = worker._dispatch_once

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient")
        return original()

    monkeypatch.setattr(worker, "_dispatch_once", flaky)
    worker._dispatch_loop_once_for_test = None
    t = threading.Thread(target=worker._dispatch_loop, daemon=True)
    t.start()
    time.sleep(1.2)
    alive = t.is_alive()
    worker._stop_event.set()
    with worker._slot_cond:
        worker._slot_cond.notify_all()
    t.join(timeout=3)
    worker._stop_event.clear()
    assert alive
    assert calls["n"] >= 2


# ===== M1: batch DNS memoization + body byte cap, no count cap =====

def test_large_same_host_batch_resolves_dns_once_and_blocks_ssrf(kp_env):
    client, headers = _admin(kp_env)
    worker = kp_env["app"].state.download_worker
    client.post("/api/downloads/pause-all", headers=headers)
    lookups: list[str] = []

    def resolver(host, port, *args, **kwargs):
        lookups.append(host)
        ip = "10.0.0.7" if host == "internal.example" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    worker.set_url_resolver(resolver)
    urls = [f"https://www.youtube.com/watch?v=vid{i:06d}" for i in range(3000)]
    t0 = time.perf_counter()
    r = client.post("/api/downloads/batch", json={"urls": urls, "preset": "best"}, headers=headers)
    elapsed = time.perf_counter() - t0
    assert r.status_code == 201, r.text
    assert r.json()["count"] == 3000
    assert lookups.count("www.youtube.com") == 1, lookups[:5]
    assert elapsed < 20

    lookups.clear()
    bad = [f"https://internal.example/v/{i}" for i in range(5)]
    rb = client.post("/api/downloads/batch", json={"urls": bad, "preset": "best"}, headers=headers)
    assert rb.status_code == 400, rb.text
    assert lookups.count("internal.example") == 1
    for literal in ("http://127.0.0.1/x", "http://100.97.16.43:8188/", "http://[::1]/x"):
        assert client.post("/api/downloads/batch", json={"urls": [literal]}, headers=headers).status_code == 400


def test_oversized_batch_body_returns_413(kp_env):
    client, headers = _admin(kp_env)
    client.post("/api/downloads/pause-all", headers=headers)
    big = {"urls": ["https://example.com/" + "a" * 2000] * 1100, "preset": "best"}
    raw = json.dumps(big).encode()
    assert len(raw) > 2 * 1024 * 1024
    r = client.post(
        "/api/downloads/batch",
        content=raw,
        headers={**headers, "Content-Type": "application/json"},
    )
    assert r.status_code == 413, r.text
    bad = client.post(
        "/api/downloads/batch",
        content=b"{not json",
        headers={**headers, "Content-Type": "application/json"},
    )
    assert bad.status_code == 422
    ok = client.post("/api/downloads/batch", json={"urls": []}, headers=headers)
    assert ok.status_code == 422


# ===== M2: playlist stays unlimited by default, absurd max_items rejected, disk reserve =====

def test_max_items_bounds_and_default_unlimited(kp_env):
    client, headers = _admin(kp_env)
    client.post("/api/downloads/pause-all", headers=headers)
    r = client.post(
        "/api/downloads",
        json={"url": "https://www.youtube.com/playlist?list=PLabc", "allow_playlist": True, "max_items": 10**12},
        headers=headers,
    )
    assert r.status_code == 422, r.text
    rb = client.post(
        "/api/downloads/batch",
        json={"urls": ["https://www.youtube.com/playlist?list=PLxyz"], "max_items": 10**12},
        headers=headers,
    )
    assert rb.status_code == 422, rb.text
    assert normalize_options("best", {})["max_items"] is None
    py_path, _ = resolve_ytdlp_python(kp_env["settings"])
    cmd = build_ytdlp_command(
        py_path, "https://www.youtube.com/playlist?list=PLabc", kp_env["tmp_path"], "best",
        normalize_options("best", {"allow_playlist": True}),
    )
    assert "--playlist-end" not in cmd


def _wait_job(client, jid, timeout=20):
    end = time.time() + timeout
    mine = None
    while time.time() < end:
        jobs = client.get("/api/downloads?limit=200").json()["jobs"]
        mine = next(j for j in jobs if j["id"] == jid)
        if mine["status"] in ("done", "failed", "canceled"):
            return mine
        time.sleep(0.05)
    return mine


def test_low_free_disk_rejects_download_for_unlimited_quota_user(kp_env, monkeypatch):
    client, headers = _admin(kp_env)
    settings = kp_env["settings"]
    src = _make_mp4(kp_env["tmp_path"] / "disk.mp4")
    ran = []

    def runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        ran.append(job_id)
        shutil.copy2(src, out_dir / "disk.mp4")

    kp_env["app"].state.download_worker.set_runner(runner)
    Usage = namedtuple("Usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: Usage(100, 99, 1))
    monkeypatch.setenv("KEEPPLAY_MIN_FREE_DISK_BYTES", str(5 * 1024**3))

    r = client.post("/api/downloads", json={"url": "https://example.com/disk/low"}, headers=headers)
    assert r.status_code == 201, r.text
    mine = _wait_job(client, r.json()["job"]["id"])
    assert mine["status"] == "failed", mine
    assert "디스크 여유 공간이 부족하여 다운로드를 중단했습니다" in mine["error_message"]
    assert ran == []
    leftovers = [p for p in settings.tmp_dir.glob("vp-dl-*")] if settings.tmp_dir.exists() else []
    assert leftovers == []


def test_disk_reserve_disabled_allows_download(kp_env, monkeypatch):
    client, headers = _admin(kp_env)
    src = _make_mp4(kp_env["tmp_path"] / "disk_ok.mp4")

    def runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        shutil.copy2(src, out_dir / "disk_ok.mp4")

    kp_env["app"].state.download_worker.set_runner(runner)
    monkeypatch.setenv("KEEPPLAY_MIN_FREE_DISK_BYTES", "0")
    r = client.post("/api/downloads", json={"url": "https://example.com/disk/ok"}, headers=headers)
    mine = _wait_job(client, r.json()["job"]["id"])
    assert mine["status"] == "done", mine


# ===== Library filter: 1080p+ uses short-side resolution =====

def test_1080p_vertical_filter_excludes_tall_720p(kp_env, tmp_path):
    from tests.test_v024_features import _make_test_mp4, _upload_media

    client, headers = _admin(kp_env)
    csrf = headers["X-CSRF-Token"]
    ids = {}
    for name, w, h in (("v720x1280", 720, 1280), ("v720x1920", 720, 1920), ("v1080x1920", 1080, 1920),
                       ("h1920x1080", 1920, 1080), ("h1280x720", 1280, 720)):
        path = tmp_path / f"{name}.mp4"
        _make_test_mp4(path, w, h, 1.0)
        ids[name] = _upload_media(client, csrf, path, "video/mp4")["id"]

    r = client.get("/api/v1/media?orientations=vertical&qualities=1080p")
    assert r.status_code == 200, r.text
    got = {it["id"] for it in r.json()["items"]}
    assert ids["v1080x1920"] in got
    assert ids["v720x1280"] not in got
    assert ids["v720x1920"] not in got
    assert ids["h1920x1080"] not in got

    r2 = client.get("/api/v1/media?qualities=1080p")
    got2 = {it["id"] for it in r2.json()["items"]}
    assert {ids["v1080x1920"], ids["h1920x1080"]} <= got2
    assert not ({ids["v720x1280"], ids["v720x1920"], ids["h1280x720"]} & got2)
