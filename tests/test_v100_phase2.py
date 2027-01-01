"""Comprehensive tests for KeepPlay v1.0.0 Phase 2 (all 8 scope areas + steering requirements)."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth import create_user
from app.config import Settings
from app.crypto import (
    VaultCryptoError,
    _cli_main,
    load_master_key,
    resolve_master_key,
    unwrap_master_key,
    wrap_master_key,
    write_key_file,
)
from app.db import db_conn, init_db
from app.downloader import DownloadWorker, build_ytdlp_command
from app.downloader_options import (
    detect_url_kind,
    is_youtube_url,
    parse_safe_extra_flags,
    user_cookies_path,
)
from app.ingest import encrypt_and_register_video
from app.main import create_app
from app.naming import (
    MAX_NAME_LEN,
    build_content_disposition,
    sanitize_export_filename,
    validate_display_name,
)
from app.routes_system import reset_unlock_rate_limit


def _fake_public_resolver(*_args, **_kwargs):
    return [(2, 1, 6, "", ("93.184.216.34", 0))]


def _make_mp3(path: Path, freq: int = 440) -> Path:
    res = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=1",
            "-c:a", "libmp3lame", "-b:a", "128k", str(path),
        ],
        capture_output=True,
    )
    if res.returncode == 0 and path.exists() and path.stat().st_size > 0:
        return path
    # Portable fallback when ffmpeg lacks libmp3lame (e.g., minimal conda builds):
    # MPEG-1 Layer 3, 128 kbps, 44.1 kHz, stereo silent frames (417 bytes/frame, ~1s = 38 frames).
    frame = b"\xff\xfb\x90\x00" + (b"\x00" * 413)
    path.write_bytes(frame * 38)
    return path


def _login(client: TestClient, username: str, password: str) -> str:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["csrf_token"]


@pytest.fixture()
def p2_env(tmp_path: Path):
    cfg = Settings(
        db_path=tmp_path / "keepplay.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        enable_worker=False,
    )
    key = os.urandom(32)
    app = create_app(settings=cfg, master_key=key)
    app.state.download_worker.set_url_resolver(_fake_public_resolver)
    admin_id = create_user(cfg.db_path, "admin", "AdminPass123!", is_admin=True)
    member_id = create_user(cfg.db_path, "member", "MemberPass123!", is_admin=False)
    with TestClient(app) as client:
        yield {
            "app": app,
            "client": client,
            "settings": cfg,
            "key": key,
            "tmp_path": tmp_path,
            "admin_id": admin_id,
            "member_id": member_id,
        }


# ---------------------------------------------------------------------------
# 1. Cross-OS Safe Naming
# ---------------------------------------------------------------------------

def test_cross_os_naming_rules_and_api_wiring(p2_env):
    assert validate_display_name("My Vacation 2026") == "My Vacation 2026"
    assert len(validate_display_name("a" * MAX_NAME_LEN)) == MAX_NAME_LEN

    bad_names = [
        "",
        "   ",
        "a" * (MAX_NAME_LEN + 1),
        "bad/slash",
        "bad\\backslash",
        "bad:colon",
        "bad*star",
        "bad?question",
        'bad"quote',
        "bad<lt",
        "bad>gt",
        "bad|pipe",
        "bad\x00null",
        "bad\x1fctrl",
        "bad\x7fdel",
        "bad\u202ebidi",
        "bad\u200bzwsp",
        "trailing_space ",
        "trailing_dot.",
        "CON",
        "con.txt",
        "NUL",
        "COM1",
        "lpt9.mp4",
    ]
    for bad in bad_names:
        with pytest.raises(ValueError):
            validate_display_name(bad)

    safe = sanitize_export_filename("CON:bad/name?.mp4.", ".mp4")
    assert safe.endswith(".mp4")
    assert len(safe) <= MAX_NAME_LEN
    assert "/" not in safe and ":" not in safe and "?" not in safe
    assert build_content_disposition("CON.mp4").startswith('attachment; filename="_CON.mp4"')

    # API wiring: collection create/rename rejects forbidden OS names with 400
    client = p2_env["client"]
    csrf = _login(client, "admin", "AdminPass123!")
    h = {"X-CSRF-Token": csrf}

    r_bad = client.post("/api/collections", json={"name": "bad:col"}, headers=h)
    assert r_bad.status_code == 400
    r_win = client.post("/api/collections", json={"name": "NUL"}, headers=h)
    assert r_win.status_code == 400

    r_ok = client.post("/api/collections", json={"name": "Safe Collection"}, headers=h)
    assert r_ok.status_code == 201
    cid = r_ok.json()["id"]
    r_ren_bad = client.patch(f"/api/collections/{cid}", json={"name": "trailing."}, headers=h)
    assert r_ren_bad.status_code == 400


# ---------------------------------------------------------------------------
# 2. High-Ceiling Downloader: 9 Presets, URL Detection, Safe Flags, Cookies, Pagination, Smart Pacing
# ---------------------------------------------------------------------------

def test_granular_presets_and_url_detection(tmp_path: Path):
    py = Path("/usr/bin/python3")
    for preset in ("best", "2160p", "1440p", "1080p", "720p", "480p", "360p", "audio_best", "mp3"):
        cmd = build_ytdlp_command(
            py,
            "https://www.youtube.com/watch?v=abc123",
            tmp_path,
            preset,
            {
                "video_codec": "h264",
                "container": "mkv",
                "filename_prefix": "Study",
                "embed_subs": True,
                "sub_langs": "ko,en",
                "sponsorblock": "sponsor",
            },
        )
        assert "--no-exec" in cmd
        assert "--download-archive" not in cmd

    assert is_youtube_url("https://www.youtube.com/watch?v=1")
    assert is_youtube_url("https://youtu.be/1")
    assert is_youtube_url("https://music.youtube.com/watch?v=1")
    assert not is_youtube_url("https://vimeo.com/12345")

    assert detect_url_kind("https://www.youtube.com/@mkbhd")["kind"] == "channel"
    assert detect_url_kind("https://www.youtube.com/channel/UC123")["kind"] == "channel"
    assert detect_url_kind("https://www.youtube.com/playlist?list=PL123")["kind"] == "playlist"
    assert detect_url_kind("https://www.youtube.com/watch?v=abc")["kind"] == "single"


def test_safe_extra_flags_allowlist_and_blocks(p2_env):
    ok_flags = parse_safe_extra_flags(
        "--limit-rate 5M --embed-chapters --sleep-requests 1 --dateafter 20250101"
    )
    assert "--limit-rate" in ok_flags and "5M" in ok_flags
    assert "--sleep-requests" in ok_flags and "1" in ok_flags

    dangerous = [
        "--exec 'rm -rf /'",
        "--exec-before-download id",
        "--paths /tmp",
        "-P /tmp",
        "--output /tmp/x",
        "-o /tmp/x",
        "--config-locations /etc/passwd",
        "--cookies /etc/shadow",
        "--cookies-from-browser chrome",
        "--proxy http://127.0.0.1:8080",
        "--postprocessor-args '-v'",
        "--download-archive /tmp/a.txt",
        "--unknown-flag",
        '--limit-rate "unclosed',
    ]
    for bad in dangerous:
        with pytest.raises(ValueError):
            parse_safe_extra_flags(bad)

    client = p2_env["client"]
    csrf = _login(client, "admin", "AdminPass123!")
    r = client.post(
        "/api/downloads",
        json={"url": "https://example.com/v", "preset": "1080p", "extra_flags": "--exec id"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 400
    assert "--exec" in r.json()["detail"]


def test_encrypted_cookies_lifecycle_and_temp_cleanup(p2_env):
    client = p2_env["client"]
    settings = p2_env["settings"]
    csrf = _login(client, "admin", "AdminPass123!")
    h = {"X-CSRF-Token": csrf}

    # Reject invalid non-Netscape payload
    r_bad = client.post(
        "/api/downloads/cookies",
        files={"file": ("cookies.txt", b"not a valid cookie file", "text/plain")},
        headers=h,
    )
    assert r_bad.status_code == 400

    # Upload valid Netscape cookies.txt -> encrypted LFME2 at rest (never plaintext!)
    sample_cookie = (
        b"# Netscape HTTP Cookie File\n"
        b".youtube.com\tTRUE\t/\tTRUE\t1900000000\tSID\tsuper_secret_cookie_val\n"
    )
    r_up = client.post(
        "/api/downloads/cookies",
        files={"file": ("cookies.txt", sample_cookie, "text/plain")},
        headers=h,
    )
    assert r_up.status_code == 200
    assert r_up.json()["has_cookies"] is True

    enc_path = user_cookies_path(settings, p2_env["admin_id"])
    assert enc_path.exists()
    on_disk = enc_path.read_bytes()
    assert b"super_secret_cookie_val" not in on_disk
    assert on_disk.startswith(b"LFME\x00\x02")

    # Member user cannot see admin's cookies
    with TestClient(p2_env["app"]) as m_client:
        _login(m_client, "member", "MemberPass123!")
        assert m_client.get("/api/downloads/cookies").json()["has_cookies"] is False

    # Delete cookies
    r_del = client.delete("/api/downloads/cookies", headers=h)
    assert r_del.status_code == 200
    assert client.get("/api/downloads/cookies").json()["has_cookies"] is False


def test_downloads_pagination_and_bulk_actions(p2_env):
    client = p2_env["client"]
    app = p2_env["app"]
    tmp = p2_env["tmp_path"]
    src_mp3 = _make_mp3(tmp / "p.mp3", freq=440)

    def _fast_runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        shutil.copy2(src_mp3, out_dir / f"Track-{job_id[:6]}.mp3")

    app.state.download_worker.set_runner(_fast_runner)
    csrf = _login(client, "admin", "AdminPass123!")
    h = {"X-CSRF-Token": csrf}

    # Batch enqueue 5 URLs
    urls = [f"https://example.com/track/{i}" for i in range(5)]
    rb = client.post("/api/downloads/batch", json={"urls": urls, "preset": "mp3"}, headers=h)
    assert rb.status_code == 201
    assert rb.json()["count"] == 5

    # Wait for all 5 to complete
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        st = client.get("/api/downloads?status=history&limit=2&offset=0").json()
        if st["total_history"] >= 5 and st["active_count"] == 0:
            break
        time.sleep(0.08)

    p1 = client.get("/api/downloads?status=history&limit=2&offset=0").json()
    assert len(p1["items"]) == 2
    assert p1["total_history"] == 5
    assert p1["completed_count"] == 5
    assert p1["has_more"] is True

    p3 = client.get("/api/downloads?status=history&limit=2&offset=4").json()
    assert len(p3["items"]) == 1
    assert p3["has_more"] is False

    # Bulk clear completed
    rc = client.post("/api/downloads/bulk/clear-done", headers=h)
    assert rc.status_code == 200 and rc.json()["deleted"] == 5
    assert client.get("/api/downloads?status=history").json()["total_history"] == 0


def test_smart_youtube_pacing_and_429_backoff(tmp_path: Path):
    cfg = Settings(
        db_path=tmp_path / "yt.db",
        inbox_dir=tmp_path / "in",
        vault_dir=tmp_path / "v",
        enable_worker=False,
    )
    init_db(cfg.db_path)
    uid = create_user(cfg.db_path, "ytuser", "Pass1234!", is_admin=True)
    clock = {"t": 1000.0}
    worker = DownloadWorker(
        cfg,
        os.urandom(32),
        url_resolver=_fake_public_resolver,
        now_fn=lambda: clock["t"],
        cooldown_schedule=(60.0, 180.0, 600.0),
    )

    # Single YT video -> no batch pacing; playlist -> batch pacing with sleep flags
    py = Path("/usr/bin/python3")
    cmd_single = build_ytdlp_command(py, "https://www.youtube.com/watch?v=1", tmp_path, "1080p", {}, smart_pacing_sleep=False)
    assert "--sleep-interval" not in cmd_single
    cmd_batch = build_ytdlp_command(py, "https://www.youtube.com/playlist?list=PL1", tmp_path, "1080p", {"allow_playlist": True}, smart_pacing_sleep=True)
    assert "--sleep-interval" in cmd_batch and "--max-sleep-interval" in cmd_batch and "--sleep-requests" not in cmd_batch

    # Simulate HTTP 429 failure -> exponential cooldown 60s -> 180s
    calls: list[str] = []

    def _fail_429(**kw):
        calls.append(kw["url"])
        raise RuntimeError("ERROR: HTTP Error 429: Too Many Requests")

    # list_jobs() orders by created_at, which has one-second precision.
    # Wait on the specific job instead of trusting jobs[0].
    def wait_sleeping(job):
        deadline = time.monotonic() + 10.0
        last = None
        while time.monotonic() < deadline:
            last = next((j for j in worker.list_jobs(uid) if j["id"] == job["id"]), None)
            if last and last["status"] == "sleeping":
                return last
            time.sleep(0.05)
        raise AssertionError(f"job {job['id']} did not enter sleeping state: {last}")

    try:
        worker.set_runner(_fail_429)
        j1 = worker.enqueue(owner_id=uid, url="https://www.youtube.com/watch?v=rate1", preset="mp3")
        assert "YouTube가 잠시 막았어요" in wait_sleeping(j1)["error_message"]
        assert 55.0 <= worker.get_youtube_cooldown_remaining() <= 60.0

        # Immediate second YT job during cooldown is blocked cleanly without calling runner
        called = {"n": 0}
        def _should_not_run(**_kw):
            called["n"] += 1
        worker.set_runner(_should_not_run)
        j2 = worker.enqueue(owner_id=uid, url="https://www.youtube.com/watch?v=rate2", preset="mp3")
        blocked = wait_sleeping(j2)
        assert called["n"] == 0
        assert "YouTube가 잠시 막았어요" in blocked["error_message"]

        # Advance mock clock past 60s -> next 429 bumps cooldown to 180s
        clock["t"] += 61.0
        assert worker.get_youtube_cooldown_remaining() == 0.0
        worker.set_runner(_fail_429)
        j3 = worker.enqueue(owner_id=uid, url="https://www.youtube.com/watch?v=rate3", preset="mp3")
        wait_sleeping(j3)
        assert calls == [
            "https://www.youtube.com/watch?v=rate1",
            "https://www.youtube.com/watch?v=rate3",
        ]
        assert 175.0 <= worker.get_youtube_cooldown_remaining() <= 180.0
    finally:
        worker.stop()


# ---------------------------------------------------------------------------
# 3. OS-Portable Encryption Key Management (Auto 0600 File + Passphrase Lock/Unlock + CLI)
# ---------------------------------------------------------------------------

def test_portable_key_modes_lock_unlock_and_cli(tmp_path: Path, monkeypatch):
    reset_unlock_rate_limit()

    # Auto-generate 0600 master.key on first run
    cfg_auto = Settings(
        db_path=tmp_path / "auto.db",
        inbox_dir=tmp_path / "in_auto",
        vault_dir=tmp_path / "v_auto",
        enable_worker=False,
    )
    cfg_auto.vault_dir.mkdir(parents=True, exist_ok=True)
    key, mode, kpath = resolve_master_key(cfg_auto)
    assert key is not None and len(key) == 32 and mode == "file"
    assert kpath == cfg_auto.vault_dir / "master.key" and kpath.exists()
    assert (os.stat(kpath).st_mode & 0o077) == 0

    # CLI wrap-key / unwrap-key roundtrip
    enc_path = tmp_path / "v_enc" / "master.key.enc"
    unwrapped_path = tmp_path / "unwrapped.key"
    monkeypatch.setenv("KP_TEST_PW", "MyStrongVaultPass!")
    assert _cli_main(["wrap-key", str(kpath), str(enc_path), "--passphrase-env", "KP_TEST_PW"]) == 0
    assert _cli_main(["unwrap-key", str(enc_path), str(unwrapped_path), "--passphrase-env", "KP_TEST_PW"]) == 0
    assert load_master_key(key_file=unwrapped_path) == key

    # Locked boot in passphrase mode -> 503 on vault routes, unlocks into RAM on correct passphrase
    cfg_lock = Settings(
        db_path=tmp_path / "lock.db",
        inbox_dir=tmp_path / "in_lock",
        vault_dir=tmp_path / "v_enc",
        key_mode="passphrase",
        enable_worker=False,
    )
    app = create_app(settings=cfg_lock)
    create_user(cfg_lock.db_path, "owner", "OwnerPass123!", is_admin=True)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/system/unlock-status").json() == {"locked": True, "key_mode": "passphrase"}
        assert client.get("/api/media").status_code == 503

        # Wrong passphrase -> 403
        assert client.post("/api/system/unlock", json={"passphrase": "wrong"}).status_code == 403
        # Correct passphrase -> 200 + unlocked
        assert client.post("/api/system/unlock", json={"passphrase": "MyStrongVaultPass!"}).status_code == 200
        assert client.get("/api/system/unlock-status").json()["locked"] is False
        _login(client, "owner", "OwnerPass123!")
        assert client.get("/api/media").status_code == 200

    # Rate limit after 5 unlock attempts -> 429
    reset_unlock_rate_limit()
    app2 = create_app(settings=cfg_lock)
    with TestClient(app2) as client2:
        for _ in range(5):
            assert client2.post("/api/system/unlock", json={"passphrase": "bad"}).status_code == 403
        assert client2.post("/api/system/unlock", json={"passphrase": "bad"}).status_code == 429
    reset_unlock_rate_limit()


# ---------------------------------------------------------------------------
# 4. Decoupled Semantic Search (Per-User Isolation + Mock ml-svc + Fallback)
# ---------------------------------------------------------------------------

def test_semantic_search_per_user_isolation_and_fallback(tmp_path: Path):
    cfg = Settings(
        db_path=tmp_path / "sem.db",
        inbox_dir=tmp_path / "in",
        vault_dir=tmp_path / "v",
        enable_worker=False,
        ml_svc_url="http://mock-ml-svc.local",
    )
    key = os.urandom(32)
    app = create_app(settings=cfg, master_key=key)
    u1 = create_user(cfg.db_path, "alice", "AlicePass123!", is_admin=True)
    u2 = create_user(cfg.db_path, "bob", "BobPass1234!", is_admin=False)

    mp3_a = _make_mp3(tmp_path / "calm_piano.mp3", freq=440)
    mp3_b = _make_mp3(tmp_path / "secret_piano.mp3", freq=520)

    mid_a = encrypt_and_register_video(
        settings=cfg, master_key=key, owner_id=u1,
        src_path=mp3_a, source_name="Midnight Melody.mp3",
        file_size=mp3_a.stat().st_size, sha256_hex="a" * 64,
    )
    mid_b = encrypt_and_register_video(
        settings=cfg, master_key=key, owner_id=u2,
        src_path=mp3_b, source_name="Bob Private Piano.mp3",
        file_size=mp3_b.stat().st_size, sha256_hex="b" * 64,
    )

    def _mock_ml(url, payload, headers, timeout):
        txt = (payload.get("text") or "").lower()
        if "melody" in txt or "piano" in txt or "잔잔한" in txt:
            return {"vector": [0.9, 0.1, 0.0, 0.0], "model": "mock-v1"}
        return {"vector": [0.0, 0.0, 0.9, 0.1], "model": "mock-v1"}

    app.state.semantic_service.set_http_client(_mock_ml)
    assert app.state.semantic_service.index_pending_once(batch_size=10) == 2

    with TestClient(app) as client:
        csrf_a = _login(client, "alice", "AlicePass123!")
        # Semantic query "잔잔한" does not appear in "Midnight Melody", yet returns mid_a ONLY (never bob's mid_b!)
        r_sem = client.get("/api/media?q=잔잔한")
        assert r_sem.status_code == 200
        # v1.6.1 A3: semantic-only hits are separated into similar_items, never mixed into primary items.
        body_sem = r_sem.json()
        ids = [it["id"] for it in body_sem["items"]]
        similar_ids = [it["id"] for it in body_sem.get("similar_items", [])]
        assert mid_a not in ids
        assert mid_a in similar_ids
        assert mid_b not in ids and mid_b not in similar_ids

        # Admin reindex endpoint works
        r_re = client.post("/api/admin/semantic/reindex", headers={"X-CSRF-Token": csrf_a})
        assert r_re.status_code == 200 and r_re.json()["ok"] is True

        # Offline ml-svc falls back silently to lexical search
        def _offline(*_a, **_k):
            raise ConnectionError("ml-svc down")
        app.state.semantic_service.set_http_client(_offline)
        r_lex = client.get("/api/media?q=Midnight")
        assert r_lex.status_code == 200
        assert [it["id"] for it in r_lex.json()["items"]] == [mid_a]
