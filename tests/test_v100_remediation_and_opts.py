"""Comprehensive tests for KeepPlay v1.0.0 security remediation (H1-H2, M1-M3, L1-L4, I1-I4),
Pause All / Resume All downloads, pipeline optimizations (Opt 1-3), and VectorIndex.
"""

from __future__ import annotations

import concurrent.futures
import http.server
import io
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.auth import hash_password
from app.config import Settings
from app.crypto import encrypt_file_with_sha256, generate_master_key, verify_file, write_key_file
from app.db import db_conn, init_db
from app.downloader import URLValidationError, build_ytdlp_command, validate_download_url
from app.downloader_options import parse_safe_extra_flags
from app.ingest import _sha256_file, encrypt_and_register_video, generate_thumb_and_preview
from app.main import create_app
from app.naming import sanitize_export_filename
from app.proxy import generate_proxy_for_media
from app.routes_system import (
    _UNLOCK_ATTEMPTS,
    _UNLOCK_LOCK,
    _check_unlock_rate_limit,
    invalidate_system_info_cache,
    reset_unlock_rate_limit,
)
from app.semantic_search import SemanticSearchService, VectorIndex, _default_http_post, _pack_vector
from app.ytdlp_guard import is_forbidden_ip


def _make_png_bytes(width: int = 900, height: int = 900) -> bytes:
    """Create a noisy ~700-800KB PNG that won't compress to tiny size."""
    raw = os.urandom(width * height * 3)
    img = Image.frombytes("RGB", (width, height), raw)
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def _make_720p_faststart_mp4(dst: Path, duration: int = 4) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate=24:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(dst),
        ],
        check=True,
    )
    return dst


def _make_mp3(dst: Path) -> Path:
    out = dst.with_suffix(".m4a")
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:a", "aac", str(out),
        ],
        check=True,
    )
    return out


def _public_resolver(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


@pytest.fixture()
def env(tmp_path: Path):
    key = generate_master_key()
    key_file = tmp_path / "master.key"
    write_key_file(key_file, key)
    settings = Settings(
        db_path=tmp_path / "app.db",
        vault_dir=tmp_path / "vault",
        inbox_dir=tmp_path / "inbox",
        tmp_dir=tmp_path / "tmp",
        key_file=key_file,
        enable_worker=False,
        proxy_workers=0,
    )
    init_db(settings.db_path)
    with db_conn(settings.db_path) as con:
        con.execute(
            "INSERT INTO users (username, password_hash, is_admin, is_active, created_at) "
            "VALUES (?, ?, 1, 1, '2026-01-01T00:00:00Z')",
            ("admin", hash_password("AdminPass123!")),
        )
    app = create_app(settings)
    app.state.download_worker.set_url_resolver(_public_resolver)
    with TestClient(app) as client:
        yield {"app": app, "client": client, "settings": settings, "key": key, "tmp": tmp_path}


def _login(client: TestClient, username: str, password: str) -> str:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["csrf_token"]


# ---- H1: Tailscale / CGNAT / non-global SSRF ----
def test_h1_cgnat_tailscale_and_mapped_ssrf_blocked():
    blocked = [
        "http://100.97.16.43:8188/",
        "http://100.64.0.1/secret",
        "http://[::ffff:100.64.0.1]/secret",
        "http://198.18.0.1/bench",
        "http://127.0.0.1:8000/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
    ]
    for url in blocked:
        with pytest.raises(URLValidationError):
            validate_download_url(url)
    assert is_forbidden_ip("100.97.16.43") is True
    assert is_forbidden_ip("::ffff:100.64.0.1") is True
    assert is_forbidden_ip("93.184.216.34") is False


# ---- H2: --proto restriction & socket-level redirect SSRF guard ----
def test_h2_proto_flag_and_redirect_ssrf_blocked(tmp_path: Path):
    cmd = build_ytdlp_command(
        Path(sys.executable), "https://example.com/v", tmp_path, "1080p", {}
    )
    assert "ytdlp_guard.py" in cmd[1]
    # v1.1.0.1: "--proto" is a curl flag that yt-dlp rejects (exit 2); protocol
    # restriction is enforced inside ytdlp_guard.py instead.
    assert "--proto" not in cmd
    assert "-all,http,https" not in cmd

    # Spin up a local loopback server that should receive ZERO hits when guarded
    hits = {"count": 0}

    class _SecretHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits["count"] += 1
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"TOP_SECRET")

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _SecretHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # Run a child Python process that installs ytdlp_guard and attempts to connect to 127.0.0.1 & 100.64.0.1
        probe_code = f"""
import urllib.request
from app.ytdlp_guard import install_socket_ssrf_guard
install_socket_ssrf_guard()
for target in ("http://127.0.0.1:{port}/secret", "http://100.64.0.1/tailnet"):
    try:
        urllib.request.urlopen(target, timeout=2)
        raise SystemExit(99)
    except OSError as exc:
        assert "SSRF blocked" in str(exc), f"Unexpected error: {{exc}}"
print("GUARD_BLOCKED_OK")
"""
        proc = subprocess.run(
            [sys.executable, "-c", probe_code],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert "GUARD_BLOCKED_OK" in proc.stdout
        assert hits["count"] == 0
    finally:
        srv.shutdown()
        srv.server_close()

    # file:// scheme rejected
    with pytest.raises(URLValidationError):
        validate_download_url("file:///etc/passwd")


# ---- M1: Copy-edit quota & concurrent upload TOCTOU serialization ----
def test_m1_photo_copy_edit_quota_and_concurrent_uploads(env):
    client = env["client"]
    admin_csrf = _login(client, "admin", "AdminPass123!")
    ah = {"X-CSRF-Token": admin_csrf}

    # Create bob and carol with 1 MB quota each
    for uname in ("bob", "carol"):
        r = client.post(
            "/api/admin/users",
            json={"username": uname, "password": "UserPass123!", "is_admin": False, "quota_mb": 1},
            headers=ah,
        )
        assert r.status_code == 201, r.text

    # 1) bob uploads one ~650KB PNG -> 201, then edit-photo(copy) -> 413
    png_650k = _make_png_bytes(500, 500)
    assert 550_000 < len(png_650k) < 900_000
    bob_client = TestClient(env["app"])
    with bob_client:
        b_csrf = _login(bob_client, "bob", "UserPass123!")
        bh = {"X-CSRF-Token": b_csrf}
        ru = bob_client.post(
            "/api/media/upload",
            files={"file": ("bob1.png", png_650k, "image/png")},
            headers=bh,
        )
        assert ru.status_code == 201, ru.text
        mid = ru.json()["item"]["id"]

        # Copy edit would double storage past 1MB -> MUST return 413
        re = bob_client.post(
            f"/api/media/{mid}/edit-photo",
            json={"rotate": 90, "save_mode": "copy"},
            headers=bh,
        )
        assert re.status_code == 413, f"Expected 413, got {re.status_code}: {re.text}"

    # 2) carol fires 3 concurrent ~650KB distinct PNG uploads -> exactly 1 gets 201, 2 get 413
    pngs = [_make_png_bytes(500, 500) for _ in range(3)]
    for p in pngs:
        assert 550_000 < len(p) < 900_000

    with TestClient(env["app"]) as carol_auth:
        c_csrf = _login(carol_auth, "carol", "UserPass123!")
        c_cookies = dict(carol_auth.cookies)

    barrier = threading.Barrier(3)

    def _upload_one(idx: int) -> int:
        with TestClient(env["app"], cookies=c_cookies) as c:
            barrier.wait(timeout=5.0)
            resp = c.post(
                "/api/media/upload",
                files={"file": (f"carol_{idx}.png", pngs[idx], "image/png")},
                headers={"X-CSRF-Token": c_csrf},
            )
            return resp.status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        codes = sorted(ex.map(_upload_one, range(3)))
    assert codes == [201, 413, 413], f"Expected [201, 413, 413], got {codes}"


# ---- M2: --max-filesize & cumulative tmpdir monitor ----
def test_m2_max_filesize_flag(tmp_path: Path):
    cmd = build_ytdlp_command(
        Path(sys.executable),
        "https://example.com/watch?v=1",
        tmp_path,
        "1080p",
        {},
        max_filesize_bytes=8 * 1024 * 1024,
    )
    assert "--max-filesize" in cmd
    assert cmd[cmd.index("--max-filesize") + 1] == str(8 * 1024 * 1024)


# ---- M3: extra_flags cannot override playlist controls ----
def test_m3_extra_flags_playlist_override_rejected(env):
    with pytest.raises(ValueError):
        parse_safe_extra_flags("--yes-playlist --playlist-items 1-500")
    with pytest.raises(ValueError):
        parse_safe_extra_flags("--no-playlist")

    client = env["client"]
    csrf = _login(client, "admin", "AdminPass123!")
    r = client.post(
        "/api/downloads",
        json={
            "url": "https://example.com/watch?v=1",
            "preset": "1080p",
            "extra_flags": "--yes-playlist --playlist-items 1-500",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 400


# ---- L1: invalid URL port -> 400, huge quota_mb -> 422 ----
def test_l1_invalid_port_and_huge_quota_mb(env):
    client = env["client"]
    csrf = _login(client, "admin", "AdminPass123!")
    h = {"X-CSRF-Token": csrf}

    r_port = client.post(
        "/api/downloads",
        json={"url": "http://example.com:99999/v", "preset": "1080p"},
        headers=h,
    )
    assert r_port.status_code == 400

    r_huge = client.patch("/api/admin/users/1", json={"quota_mb": 10**18}, headers=h)
    assert r_huge.status_code == 422

    r_def = client.patch("/api/admin/settings", json={"storage_quota_default_mb": 10**18}, headers=h)
    assert r_def.status_code == 422


# ---- L2: --socket-timeout 30 & tarpit watchdog ----
def test_l2_socket_timeout_and_tarpit_watchdog(tmp_path: Path):
    cmd = build_ytdlp_command(Path(sys.executable), "https://example.com/v", tmp_path, "1080p", {})
    assert "--socket-timeout" in cmd
    assert cmd[cmd.index("--socket-timeout") + 1] == "30"

    # Build a silent tarpit stub script that emits zero stdout and sleeps 20s
    stub = tmp_path / "tarpit_python.py"
    stub.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(20)\n", encoding="utf-8")
    stub.chmod(0o755)

    key = generate_master_key()
    kf = tmp_path / "master.key"
    write_key_file(kf, key)
    settings = Settings(
        db_path=tmp_path / "tarpit.db",
        vault_dir=tmp_path / "v",
        inbox_dir=tmp_path / "i",
        tmp_dir=tmp_path / "t",
        key_file=kf,
        ytdlp_python=stub,
        download_timeout_sec=1,
        enable_worker=False,
        proxy_workers=0,
    )
    init_db(settings.db_path)
    from app.downloader import DownloadWorker
    worker = DownloadWorker(settings, key)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="제한 시간"):
        worker._run_subprocess_download("job1", "https://example.com/v", "1080p", {}, out_dir)
    elapsed = time.monotonic() - t0
    assert elapsed < 6.0, f"Tarpit watchdog took too long: {elapsed:.2f}s"
    worker.stop()


# ---- L3: regex dot escape & % escape in filename_prefix ----
def test_l3_regex_escape_and_prefix_percent(tmp_path: Path):
    with pytest.raises(ValueError):
        parse_safe_extra_flags("--limit-rate 1a2M")
    with pytest.raises(ValueError):
        parse_safe_extra_flags("--sleep-interval 1x5")
    assert parse_safe_extra_flags("--limit-rate 1.5M") == ["--limit-rate", "1.5M"]

    cmd = build_ytdlp_command(
        Path(sys.executable),
        "https://example.com/v",
        tmp_path,
        "1080p",
        {"filename_prefix": "%(uploader)s"},
    )
    out_tpl = cmd[cmd.index("-o") + 1]
    assert "%%(uploader)s" in out_tpl


# ---- L4: UTF-8 255-byte cross-OS filename truncation ----
def test_l4_korean_255_chars_truncated_to_255_utf8_bytes():
    safe = sanitize_export_filename("가" * 255, ".mp4")
    assert safe.endswith(".mp4")
    assert len(safe.encode("utf-8")) <= 255
    assert len(safe) > 80  # ~83 Korean chars + .mp4 = 253 bytes


# ---- I1, I3, I4 ----
def test_i1_system_info_cache_and_invalidation(env, monkeypatch):
    client = env["client"]
    _login(client, "admin", "AdminPass123!")
    invalidate_system_info_cache()
    calls = {"n": 0}
    orig = env["app"].state.download_worker.engine.get_status

    def _counted():
        calls["n"] += 1
        return orig()

    monkeypatch.setattr(env["app"].state.download_worker.engine, "get_status", _counted)
    assert client.get("/api/system/info").status_code == 200
    assert client.get("/api/system/info").status_code == 200
    assert calls["n"] == 1
    invalidate_system_info_cache()
    assert client.get("/api/system/info").status_code == 200
    assert calls["n"] == 2


def test_i3_unlock_attempts_pruning():
    reset_unlock_rate_limit()
    with _UNLOCK_LOCK:
        for i in range(2100):
            _UNLOCK_ATTEMPTS[f"10.0.{i // 256}.{i % 256}"] = [0.0]
    _check_unlock_rate_limit("198.51.100.7")
    with _UNLOCK_LOCK:
        assert len(_UNLOCK_ATTEMPTS) <= 2
    reset_unlock_rate_limit()


def test_i4_ml_svc_scheme_validation():
    with pytest.raises(ValueError, match="http://"):
        _default_http_post("file:///etc/passwd", {}, {}, 1.0)


# ---- Pause All / Resume All Downloads ----
def test_pause_all_and_resume_all_downloads(env):
    client = env["client"]
    app = env["app"]
    src_mp3 = _make_mp3(env["tmp"] / "pause_test.mp3")
    ran = {"count": 0}

    def _runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        ran["count"] += 1
        shutil.copy2(src_mp3, out_dir / f"track_{job_id[:6]}{src_mp3.suffix}")

    app.state.download_worker.set_runner(_runner)
    csrf = _login(client, "admin", "AdminPass123!")
    h = {"X-CSRF-Token": csrf}

    # Pause all BEFORE enqueuing
    rp = client.post("/api/downloads/pause-all", headers=h)
    assert rp.status_code == 200
    assert rp.json()["all_paused"] is True

    # Enqueue 2 jobs while paused -> must stay 'paused' and NOT run
    r1 = client.post("/api/downloads", json={"url": "https://example.com/a", "preset": "mp3"}, headers=h)
    r2 = client.post("/api/downloads", json={"url": "https://example.com/b", "preset": "mp3"}, headers=h)
    assert r1.status_code == 201 and r1.json()["job"]["status"] == "paused"
    assert r2.status_code == 201 and r2.json()["job"]["status"] == "paused"
    time.sleep(0.25)
    assert ran["count"] == 0

    lst = client.get("/api/downloads?status=active").json()
    assert lst["all_paused"] is True
    assert lst["paused_count"] == 2

    # Resume all -> both complete
    rr = client.post("/api/downloads/resume-all", headers=h)
    assert rr.status_code == 200
    assert rr.json()["all_paused"] is False
    assert rr.json()["resumed_count"] == 2

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        st = client.get("/api/downloads?status=history").json()
        if st["completed_count"] >= 2 and st["active_count"] == 0:
            break
        time.sleep(0.08)
    assert st["completed_count"] == 2
    assert st["all_paused"] is False


# ---- Opt 1: proxy.py skips 720p faststart MP4 with ZERO full-file decrypt ----
def test_opt1_proxy_skip_without_full_decrypt(env, monkeypatch):
    import app.proxy as proxy_mod

    clip = _make_720p_faststart_mp4(env["tmp"] / "fast720.mp4", duration=3)
    mid = encrypt_and_register_video(
        settings=env["settings"],
        master_key=env["key"],
        owner_id=1,
        src_path=clip,
        source_name="fast720.mp4",
        file_size=clip.stat().st_size,
        sha256_hex=None,
    )

    def _forbid_full_decrypt(*args, **kwargs):
        raise AssertionError("_decrypt_to_file should NOT be called for small faststart 720p MP4!")

    monkeypatch.setattr(proxy_mod, "_decrypt_to_file", _forbid_full_decrypt)
    res = generate_proxy_for_media(env["settings"], env["key"], mid)
    assert res == "skipped"


# ---- Opt 2: single-pass encrypt_file_with_sha256 ----
def test_opt2_encrypt_file_with_sha256_matches(tmp_path: Path):
    src = tmp_path / "sample.bin"
    src.write_bytes(os.urandom(512 * 1024))
    dst = tmp_path / "sample.lfme2"
    key = generate_master_key()
    expected_sha = _sha256_file(src)
    hdr, got_sha = encrypt_file_with_sha256(src, dst, key, 1, "aid1")
    assert got_sha == expected_sha
    assert hdr.plain_size == 512 * 1024
    verify_file(dst, key, 1, "aid1")


# ---- Opt 3: combined single-pass generate_thumb_and_preview ----
def test_opt3_generate_thumb_and_preview(tmp_path: Path):
    clip = _make_720p_faststart_mp4(tmp_path / "opt3.mp4", duration=4)
    th = tmp_path / "th.jpg"
    pr = tmp_path / "pr.mp4"
    has_th, has_pr = generate_thumb_and_preview(clip, th, pr, 4.0, threads=2, codec="h264")
    assert has_th is True and th.stat().st_size > 100
    assert has_pr is True and pr.stat().st_size > 100


# ---- VectorIndex: per-owner isolation, lazy load, upsert, delete, numpy vs python accuracy ----
def test_vector_index_isolation_and_accuracy():
    v_idx_np = VectorIndex(use_numpy=True)
    v_idx_py = VectorIndex(use_numpy=False)

    # Lazy load: neither owner loaded initially
    assert v_idx_np.is_loaded(1) is False
    assert v_idx_np.is_loaded(2) is False

    owner1_rows = [
        ("m1", 4, _pack_vector([1.0, 0.0, 0.0, 0.0])),
        ("m2", 4, _pack_vector([0.8, 0.6, 0.0, 0.0])),
        ("m3", 4, _pack_vector([0.0, 0.0, 1.0, 0.0])),
    ]
    owner2_rows = [
        ("other_m1", 4, _pack_vector([1.0, 0.0, 0.0, 0.0])),
    ]
    loader = lambda uid: owner1_rows if uid == 1 else owner2_rows

    res_np = v_idx_np.search(1, [1.0, 0.0, 0.0, 0.0], top_k=5, min_score=0.5, loader=loader)
    res_py = v_idx_py.search(1, [1.0, 0.0, 0.0, 0.0], top_k=5, min_score=0.5, loader=loader)

    # Strict per-owner isolation: owner 1 never sees owner 2's 'other_m1'
    assert [m for m, _ in res_np] == ["m1", "m2"]
    assert [m for m, _ in res_py] == ["m1", "m2"]
    assert math.isclose(res_np[1][1], res_py[1][1], abs_tol=1e-5)
    assert v_idx_np.is_loaded(1) is True
    assert v_idx_np.is_loaded(2) is False

    # Incremental upsert & remove
    v_idx_np.upsert(1, "m4", [0.99, 0.1, 0.0, 0.0])
    v_idx_np.remove(1, "m1")
    res_after = v_idx_np.search(1, [1.0, 0.0, 0.0, 0.0], top_k=5, min_score=0.5, loader=loader)
    assert [m for m, _ in res_after] == ["m4", "m2"]

    # Invalidate owner drops bucket
    v_idx_np.invalidate_owner(1)
    assert v_idx_np.is_loaded(1) is False


# ---- v1.0.0.1: yt-dlp venv detection must compare bin/ dirs, not resolved interpreters ----
def test_resolve_ytdlp_python_distinguishes_venvs_sharing_base_interpreter(tmp_path, monkeypatch):
    from dataclasses import replace

    from app import downloader

    base = Path(sys.executable).resolve()
    venv_a_bin = tmp_path / "venv-a" / "bin"
    venv_b_bin = tmp_path / "venv-b" / "bin"
    venv_a_bin.mkdir(parents=True)
    venv_b_bin.mkdir(parents=True)
    # Both venvs' interpreters are symlinks to the SAME base interpreter,
    # exactly like two real venvs created from /usr/bin/python3.x.
    (venv_a_bin / "python").symlink_to(base)
    (venv_a_bin / "python3").symlink_to(base)
    (venv_b_bin / "python").symlink_to(base)
    assert (venv_a_bin / "python").resolve() == (venv_b_bin / "python").resolve()

    monkeypatch.setattr(downloader.sys, "executable", str(venv_a_bin / "python"))
    base_settings = Settings(
        db_path=tmp_path / "app.db",
        vault_dir=tmp_path / "vault",
        inbox_dir=tmp_path / "inbox",
    )

    # Dedicated yt-dlp venv B while the app runs from venv A -> isolated.
    _, isolated_b = downloader.resolve_ytdlp_python(
        replace(base_settings, ytdlp_python=venv_b_bin / "python")
    )
    assert isolated_b is True

    # Same venv A (different name in the same bin/ dir) -> not isolated.
    _, isolated_a = downloader.resolve_ytdlp_python(
        replace(base_settings, ytdlp_python=venv_a_bin / "python3")
    )
    assert isolated_a is False

    # Default isolated path follows the same rule.
    monkeypatch.setattr(downloader, "DEFAULT_ISOLATED_YTDLP_PYTHON", venv_b_bin / "python")
    assert downloader.resolve_ytdlp_python(base_settings) == (venv_b_bin / "python", True)
    monkeypatch.setattr(downloader, "DEFAULT_ISOLATED_YTDLP_PYTHON", venv_a_bin / "python3")
    assert downloader.resolve_ytdlp_python(base_settings)[1] is False
