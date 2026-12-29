"""KeepPlay v1.0.0 comprehensive backend & security test suite."""

from __future__ import annotations

import secrets
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import __version__
from app.auth import hash_password, utc_now_iso
from app.config import APP_NAME, Settings
from app.db import db_conn, init_db
from app.downloader import (
    URLValidationError,
    build_ytdlp_command,
    validate_download_url,
)
from app.main import create_app


def _make_mp4(dst: Path, *, width: int = 320, height: int = 180, dur: float = 1.0, freq: int = 440) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size={width}x{height}:rate=24:duration={dur}",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-c:a", "aac", "-shortest", str(dst),
        ],
        check=True,
        timeout=30,
    )
    return dst


def _make_mp3(dst: Path, *, dur: float = 1.2, freq: int = 520) -> Path:
    proc = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}",
            "-c:a", "libmp3lame", "-b:a", "128k", str(dst),
        ],
        capture_output=True,
        timeout=30,
    )
    if proc.returncode == 0 and dst.exists() and dst.stat().st_size > 0:
        return dst
    # Portable fallback when host ffmpeg lacks libmp3lame: valid MPEG-1 Layer III
    # 128 kbps / 44.1 kHz stereo silent frames (417 bytes each, ~26.12 ms/frame).
    frame = b"\xff\xfb\x90\x00" + bytes([freq % 251]) + (b"\x00" * 412)
    n_frames = max(10, int(dur / 0.02612245))
    dst.write_bytes(frame * n_frames)
    return dst


def _public_resolver(host: str, port: int, type: int = 0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _seed_user(db_path: Path, username: str, password: str, *, is_admin: bool = False) -> int:
    with db_conn(db_path) as con:
        cur = con.execute(
            "INSERT INTO users (username, password_hash, is_admin, is_active, created_at) "
            "VALUES (?, ?, ?, 1, ?)",
            (username, hash_password(password), 1 if is_admin else 0, utc_now_iso()),
        )
        return int(cur.lastrowid)


def _login(client: TestClient, username: str, password: str) -> tuple[str, dict]:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    data = r.json()
    return data["csrf_token"], data


@pytest.fixture()
def kp_env(tmp_path: Path):
    settings = Settings(
        db_path=tmp_path / "vaultplay.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        tmp_dir=tmp_path / ".tmp",
        cookie_secure=False,
        enable_worker=False,
        ytdlp_auto_update_interval_sec=0,
    )
    init_db(settings.db_path)
    admin_id = _seed_user(settings.db_path, "kaycee", "AdminPass123!", is_admin=True)
    dad_id = _seed_user(settings.db_path, "dad", "DadPass1234!", is_admin=False)
    app = create_app(settings=settings, master_key=secrets.token_bytes(32))
    app.state.download_worker.set_url_resolver(_public_resolver)
    with TestClient(app) as client:
        yield {
            "app": app,
            "client": client,
            "settings": settings,
            "admin_id": admin_id,
            "dad_id": dad_id,
            "tmp_path": tmp_path,
        }


# ===== 1. BRAND & VERSION =====

def test_brand_and_version(kp_env):
    assert __version__ == "1.6.3.1"
    assert APP_NAME == "KeepPlay"
    client = kp_env["client"]
    h = client.get("/healthz")
    assert h.status_code == 200
    assert h.json() == {"ok": True, "version": "1.6.3.1"}
    idx = client.get("/")
    assert idx.status_code == 200
    assert "<title>KeepPlay</title>" in idx.text
    assert "KeepPlay" in idx.text


# ===== 2. SSRF & URL VALIDATION + CLI FLAGS =====

@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "file:///etc/passwd",
        "ftp://example.com/a.mp4",
        "javascript:alert(1)",
        "https://user:pass@example.com/watch?v=1",
        "http://localhost/video",
        "http://127.0.0.1:8095/healthz",
        "http://[::1]/video",
        "http://192.168.1.50/a.mp4",
        "http://10.0.0.5/a.mp4",
        "http://172.16.0.1/a.mp4",
        "http://169.254.169.254/latest/meta-data/",
        "http://printer.local/video",
        "http://service.internal/video",
        "https://example.com/ok\n--exec=id",
    ],
)
def test_ssrf_blocks_dangerous_urls(bad_url: str):
    with pytest.raises(URLValidationError):
        validate_download_url(bad_url, resolver=_public_resolver)


def test_ssrf_blocks_dns_resolving_to_private_or_v4mapped_v6():
    def _private_dns(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", port))]

    def _v4mapped_dns(host, port, type=0):
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", port, 0, 0))]

    with pytest.raises(URLValidationError):
        validate_download_url("https://evil.example/watch", resolver=_private_dns)
    with pytest.raises(URLValidationError):
        validate_download_url("https://evil6.example/watch", resolver=_v4mapped_dns)
    assert validate_download_url("https://example.com/watch?v=abc", resolver=_public_resolver) == "https://example.com/watch?v=abc"


def test_build_ytdlp_command_hardened_and_no_archive(tmp_path: Path):
    cmd_mp3 = build_ytdlp_command(
        Path("/opt/vaultplay/ytdlp-venv/bin/python"),
        "https://example.com/watch?v=1",
        tmp_path,
        "mp3",
        {"audio_bitrate": "320k", "allow_playlist": False},
    )
    assert "--ignore-config" in cmd_mp3
    assert "--no-exec" in cmd_mp3
    assert "--windows-filenames" in cmd_mp3
    assert "--no-write-playlist-metafiles" in cmd_mp3
    assert "--download-archive" not in cmd_mp3
    assert "--no-playlist" in cmd_mp3
    assert "-x" in cmd_mp3 and "mp3" in cmd_mp3 and "320k" in cmd_mp3

    cmd_pl = build_ytdlp_command(
        Path("/opt/vaultplay/ytdlp-venv/bin/python"),
        "https://example.com/playlist?list=1",
        tmp_path,
        "1080p",
        {"container": "mp4", "allow_playlist": True},
    )
    assert "--yes-playlist" in cmd_pl
    assert "--merge-output-format" in cmd_pl and "mp4" in cmd_pl
    assert "--download-archive" not in cmd_pl


# ===== 3. SAME-URL MULTI-QUALITY & MP3 DOWNLOAD + IDOR + CANCEL + ZERO TEMP LEAK =====

def _wait_job(client: TestClient, job_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = client.get("/api/downloads")
        assert r.status_code == 200
        for j in r.json()["jobs"]:
            if j["id"] == job_id and j["status"] in ("done", "failed", "canceled"):
                return j
        time.sleep(0.08)
    raise AssertionError(f"Job {job_id} did not finish in {timeout}s")


def test_same_url_multi_resolution_and_mp3_downloads_and_idor(kp_env):
    app = kp_env["app"]
    client = kp_env["client"]
    settings = kp_env["settings"]
    tmp = kp_env["tmp_path"]

    src_1080 = _make_mp4(tmp / "src_1080.mp4", width=320, height=180, freq=440)
    src_720 = _make_mp4(tmp / "src_720.mp4", width=240, height=136, freq=660)
    src_mp3 = _make_mp3(tmp / "src_song.mp3", freq=520)

    def _mock_runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        report_progress(45.0, title=f"Sample {preset}", speed="8.0MiB/s", eta="00:02")
        if preset == "1080p":
            shutil.copy2(src_1080, out_dir / "Sample Video 1080p.mp4")
        elif preset == "720p":
            shutil.copy2(src_720, out_dir / "Sample Video 720p.mp4")
        elif preset == "mp3":
            shutil.copy2(src_mp3, out_dir / "Sample Song.mp3")
        report_progress(95.0)

    app.state.download_worker.set_runner(_mock_runner)
    csrf, _ = _login(client, "kaycee", "AdminPass123!")
    headers = {"X-CSRF-Token": csrf}

    same_url = "https://example.com/watch?v=same123"
    r1 = client.post("/api/downloads", json={"url": same_url, "preset": "1080p"}, headers=headers)
    assert r1.status_code == 201, r1.text
    j1 = _wait_job(client, r1.json()["job"]["id"])
    assert j1["status"] == "done" and len(j1["media_ids"]) == 1

    r2 = client.post("/api/downloads", json={"url": same_url, "preset": "720p"}, headers=headers)
    assert r2.status_code == 201, r2.text
    j2 = _wait_job(client, r2.json()["job"]["id"])
    assert j2["status"] == "done" and len(j2["media_ids"]) == 1

    r3 = client.post("/api/downloads", json={"url": same_url, "preset": "mp3", "audio_bitrate": "320k"}, headers=headers)
    assert r3.status_code == 201, r3.text
    j3 = _wait_job(client, r3.json()["job"]["id"])
    assert j3["status"] == "done" and len(j3["media_ids"]) == 1

    # All 3 produced distinct encrypted media items!
    assert len({j1["media_ids"][0], j2["media_ids"][0], j3["media_ids"][0]}) == 3

    # Verify zero leftover vp-dl-* temp directories!
    leftovers = list(settings.tmp_dir.glob("vp-dl-*"))
    assert leftovers == []

    # Verify MP3 item metadata, audio kind filter, Range streaming & export
    aud_id = j3["media_ids"][0]
    aud_meta = client.get(f"/api/media/{aud_id}")
    assert aud_meta.status_code == 200
    assert aud_meta.json()["media_kind"] == "audio"
    assert aud_meta.json()["mime_type"] == "audio/mpeg"

    only_audio = client.get("/api/media?kinds=audio")
    assert only_audio.status_code == 200
    assert [it["id"] for it in only_audio.json()["items"]] == [aud_id]

    only_video = client.get("/api/media?kinds=video")
    assert only_video.status_code == 200
    assert aud_id not in [it["id"] for it in only_video.json()["items"]]

    st_full = client.get(f"/api/media/{aud_id}/stream")
    assert st_full.status_code == 200
    assert st_full.headers["content-type"].startswith("audio/mpeg")
    assert len(st_full.content) == src_mp3.stat().st_size

    st_range = client.get(f"/api/media/{aud_id}/stream", headers={"Range": "bytes=0-127"})
    assert st_range.status_code == 206
    assert len(st_range.content) == 128

    dl_orig = client.get(f"/api/media/{aud_id}/download")
    assert dl_orig.status_code == 200
    assert len(dl_orig.content) == src_mp3.stat().st_size

    # Cross-user IDOR: dad cannot see, cancel, retry, or delete kaycee's job
    with TestClient(app) as dad_client:
        dad_csrf, _ = _login(dad_client, "dad", "DadPass1234!")
        dad_h = {"X-CSRF-Token": dad_csrf}
        assert dad_client.get("/api/downloads").json()["jobs"] == []
        assert dad_client.post(f"/api/downloads/{j1['id']}/cancel", headers=dad_h).status_code == 404
        assert dad_client.post(f"/api/downloads/{j1['id']}/retry", headers=dad_h).status_code == 404
        assert dad_client.delete(f"/api/downloads/{j1['id']}", headers=dad_h).status_code == 404

    # Owner can delete finished job
    assert client.delete(f"/api/downloads/{j1['id']}", headers=headers).status_code == 200


def test_download_cancel_and_retry(kp_env):
    app = kp_env["app"]
    client = kp_env["client"]
    tmp = kp_env["tmp_path"]
    src_mp3 = _make_mp3(tmp / "retry_song.mp3", freq=600)

    started = threading.Event()
    mode = {"fail_once": False, "block": True}

    def _runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        if mode["block"]:
            started.set()
            for _ in range(100):
                if is_canceled():
                    return
                time.sleep(0.05)
        shutil.copy2(src_mp3, out_dir / "Retry Track.mp3")

    app.state.download_worker.set_runner(_runner)
    csrf, _ = _login(client, "kaycee", "AdminPass123!")
    h = {"X-CSRF-Token": csrf}

    r = client.post("/api/downloads", json={"url": "https://example.com/slow", "preset": "mp3"}, headers=h)
    assert r.status_code == 201
    jid = r.json()["job"]["id"]
    assert started.wait(timeout=5.0)

    c = client.post(f"/api/downloads/{jid}/cancel", headers=h)
    assert c.status_code == 200
    assert c.json()["job"]["status"] == "canceled"

    # Wait briefly for worker slot to release, then retry
    time.sleep(0.2)
    mode["block"] = False
    rt = client.post(f"/api/downloads/{jid}/retry", headers=h)
    assert rt.status_code == 201
    j_done = _wait_job(client, rt.json()["job"]["id"])
    assert j_done["status"] == "done"


# ===== 4. QUOTAS & ADMIN CRUD & PRIVACY =====

def test_multiuser_quotas_and_admin_security(kp_env):
    app = kp_env["app"]
    client = kp_env["client"]
    tmp = kp_env["tmp_path"]
    mp3_file = _make_mp3(tmp / "secret_personal_title.mp3", dur=1.0)

    # Non-admin dad gets 403 on every /api/admin/* endpoint
    with TestClient(app) as dad_client:
        dad_csrf, dad_login = _login(dad_client, "dad", "DadPass1234!")
        dad_h = {"X-CSRF-Token": dad_csrf}
        assert "used_bytes" in dad_login["user"]
        assert "effective_quota_bytes" in dad_login["user"]
        assert dad_client.get("/api/admin/overview").status_code == 403
        assert dad_client.post("/api/admin/users", json={"username": "x", "password": "Password1!"}, headers=dad_h).status_code == 403
        assert dad_client.patch("/api/admin/settings", json={"storage_quota_default_mb": 100}, headers=dad_h).status_code == 403
        assert dad_client.get("/api/admin/ytdlp").status_code == 403
        assert dad_client.post("/api/admin/ytdlp/update", headers=dad_h).status_code == 403

        # Dad uploads an MP3 with a private title
        with open(mp3_file, "rb") as fh:
            up = dad_client.post(
                "/api/media/upload",
                files={"file": ("dad_private_diary_track.mp3", fh, "audio/mpeg")},
                headers=dad_h,
            )
        assert up.status_code == 201, up.text

    # Admin logs in and inspects overview: must see numeric stats ONLY, ZERO private titles/filenames!
    admin_csrf, _ = _login(client, "kaycee", "AdminPass123!")
    admin_h = {"X-CSRF-Token": admin_csrf}

    ov = client.get("/api/admin/overview")
    assert ov.status_code == 200
    assert "dad_private_diary_track" not in ov.text
    assert "secret_personal_title" not in ov.text
    users_by_name = {u["username"]: u for u in ov.json()["users"]}
    assert users_by_name["dad"]["item_count"] == 1
    assert users_by_name["dad"]["used_bytes"] > 0

    # Set default quota to 1 MB, and set kaycee to explicit unlimited (0)
    assert client.patch("/api/admin/settings", json={"storage_quota_default_mb": 1}, headers=admin_h).status_code == 200
    assert client.patch(
        f"/api/admin/users/{kp_env['admin_id']}",
        json={"quota_mode": "unlimited"},
        headers=admin_h,
    ).status_code == 200

    # Dad follows default (1 MB); set dad explicit tiny quota (actually test via direct DB 10-byte limit for fast 413 test)
    with db_conn(kp_env["settings"].db_path) as con:
        con.execute(
            "INSERT INTO user_quotas (user_id, quota_bytes, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET quota_bytes = excluded.quota_bytes",
            (kp_env["dad_id"], 100, utc_now_iso()),
        )

    with TestClient(app) as dad_client:
        dad_csrf, dad_me = _login(dad_client, "dad", "DadPass1234!")
        dad_h = {"X-CSRF-Token": dad_csrf}
        assert dad_me["user"]["effective_quota_bytes"] == 100
        # Upload rejected with 413. v1.6.3 L1: the quota is checked after hashing, so a
        # NEW file is needed here; re-sending the already stored MP3 is a duplicate and
        # adds no bytes (and would restore it if it were in Trash).
        import subprocess
        other_mp3 = Path(mp3_file).with_name("another_new.mp3")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=880:duration=3",
             "-c:a", "libmp3lame", "-b:a", "128k", str(other_mp3)],
            check=True,
        )
        with open(other_mp3, "rb") as fh:
            up_blocked = dad_client.post(
                "/api/media/upload",
                files={"file": ("another.mp3", fh, "audio/mpeg")},
                headers=dad_h,
            )
        assert up_blocked.status_code == 413
        # A duplicate of an item already in the library is reported, not rejected.
        with open(mp3_file, "rb") as fh:
            up_dup = dad_client.post(
                "/api/media/upload",
                files={"file": ("another.mp3", fh, "audio/mpeg")},
                headers=dad_h,
            )
        assert up_dup.status_code == 200 and up_dup.json().get("duplicate") is True
        # Download enqueue also rejected with 413
        dl_blocked = dad_client.post(
            "/api/downloads",
            json={"url": "https://example.com/music", "preset": "mp3"},
            headers=dad_h,
        )
        assert dl_blocked.status_code == 413

    # Self-deactivation & last-admin guards
    assert client.patch(
        f"/api/admin/users/{kp_env['admin_id']}",
        json={"is_active": False},
        headers=admin_h,
    ).status_code == 400
    assert client.patch(
        f"/api/admin/users/{kp_env['admin_id']}",
        json={"is_admin": False},
        headers=admin_h,
    ).status_code == 400

    # Create user, login, then reset password -> old session immediately revoked!
    cr = client.post(
        "/api/admin/users",
        json={"username": "mom", "password": "MomPassword1!", "is_admin": False, "quota_mb": 2048},
        headers=admin_h,
    )
    assert cr.status_code == 201
    mom_id = cr.json()["user"]["id"]
    assert cr.json()["user"]["effective_quota_bytes"] == 2048 * 1024 * 1024

    with TestClient(app) as mom_client:
        _login(mom_client, "mom", "MomPassword1!")
        assert mom_client.get("/api/auth/me").status_code == 200
        # Admin resets mom's password
        rp = client.patch(f"/api/admin/users/{mom_id}", json={"password": "NewMomPass99!"}, headers=admin_h)
        assert rp.status_code == 200
        # Mom's old session is immediately rejected
        assert mom_client.get("/api/auth/me").status_code == 401

        # Mom logs in with new password, then admin deactivates her
        _login(mom_client, "mom", "NewMomPass99!")
        assert client.patch(f"/api/admin/users/{mom_id}", json={"is_active": False}, headers=admin_h).status_code == 200
        assert mom_client.get("/api/auth/me").status_code == 401
        assert mom_client.post("/api/auth/login", json={"username": "mom", "password": "NewMomPass99!"}).status_code == 403


# ===== 5. YT-DLP VERIFY-BEFORE-ACTIVATE, ROLLBACK & SEAMLESS IDLE AUTO-UPDATE =====

def test_ytdlp_update_verify_and_automatic_rollback(kp_env):
    app = kp_env["app"]
    engine = app.state.download_worker.engine

    # Case A: missing/broken yt-dlp degrades gracefully without crashing
    st = engine.get_status(smoke_checker=lambda _p: (False, "", "missing"))
    assert st["available"] is False
    assert st["version"] is None

    # Case B: upgrade succeeds but post-upgrade smoke check fails -> automatic rollback to 2026.12.01!
    state = {"ver": "2026.12.01", "broken": False, "pip_calls": []}

    def _fake_pip(_py: Path, args: list[str]):
        state["pip_calls"].append(args)
        if "yt-dlp" in args:
            state["ver"] = "2026.12.99-broken"
            state["broken"] = True
            return True, "installed broken"
        if any(a == "yt-dlp==2026.12.01" for a in args):
            state["ver"] = "2026.12.01"
            state["broken"] = False
            return True, "rolled back"
        return False, "unexpected"

    def _fake_smoke(_py: Path):
        if state["broken"]:
            return False, state["ver"], "CLI flag smoke check failed"
        return True, state["ver"], ""

    res = engine.update(pip_runner=_fake_pip, smoke_checker=_fake_smoke)
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert res["previous_version"] == "2026.12.01"
    assert res["current_version"] == "2026.12.01"
    assert any("yt-dlp==2026.12.01" in call for call in state["pip_calls"])

    # Case C: seamless idle auto-update respects active jobs & toggle
    worker = app.state.download_worker
    called = {"n": 0}

    def _good_pip(_py: Path, args: list[str]):
        called["n"] += 1
        return True, "ok"

    def _good_smoke(_py: Path):
        return True, "2026.12.26", ""

    # When auto_update disabled, skips
    with db_conn(kp_env["settings"].db_path) as con:
        con.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('ytdlp_auto_update', '0')")
    assert worker.maybe_run_auto_update(pip_runner=_good_pip, smoke_checker=_good_smoke) is None
    assert called["n"] == 0

    # When enabled + idle + elapsed, runs seamlessly
    with db_conn(kp_env["settings"].db_path) as con:
        con.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('ytdlp_auto_update', '1')")
        con.execute("DELETE FROM app_settings WHERE key = 'ytdlp_last_checked_at'")
    auto_res = worker.maybe_run_auto_update(pip_runner=_good_pip, smoke_checker=_good_smoke)
    assert auto_res is not None and auto_res["ok"] is True
    assert called["n"] == 1

