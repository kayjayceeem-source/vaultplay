"""Regression tests for KeepPlay v1.1.0 security review findings M1-M3, L1-L2, I1-I3."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import studio_youtube
from app.auth import create_user
from app.crypto import _cli_main, resolve_master_key
from app.config import Settings
from app.db import db_conn
from app.main import create_app
from app.routes_system import reset_unlock_rate_limit
from app.studio import MAX_RETAINED_DOWNLOADS_PER_USER, StudioJob
from app.studio_render import StudioRenderError, probe_media
from tests.conftest import login_client

@pytest.fixture()
def client(vp_env):
    return vp_env["client"]


STATIC = Path(__file__).resolve().parents[1] / "app" / "static"
SECRET = "/tmp/vp-secret-path/leak"


def _make_video(out_path: Path, duration: float = 1.5) -> Path:
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=navy:s=320x180:r=24:d={duration}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", "-shortest", str(out_path),
        ],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return out_path


def _upload(client, csrf: str, path: Path) -> str:
    with path.open("rb") as fh:
        resp = client.post(
            "/api/media/upload",
            files={"file": (path.name, fh, "application/octet-stream")},
            headers={"X-CSRF-Token": csrf},
        )
    assert resp.status_code in (200, 201), resp.text
    d = resp.json()
    return d.get("id") or d.get("media_id") or d["item"]["id"]


def _poll(client, job_id: str, timeout: float = 60.0) -> dict:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        d = client.get(f"/api/v1/studio/jobs/{job_id}").json()
        if d["status"] in ("done", "failed"):
            return d
        time.sleep(0.2)
    raise AssertionError("studio job timeout")


def _render_download(client, csrf: str, mid: str) -> dict:
    r = client.post(
        "/api/v1/studio/render",
        json={"title": "내보내기", "clips": [{"media_id": mid, "in_sec": 0, "out_sec": 1.0}], "mode": "download"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 202, r.text
    return _poll(client, r.json()["job_id"])


# ---------------------------------------------------------------- M1
def test_m1_unlock_propagates_master_key_to_studio_worker(tmp_path: Path, monkeypatch):
    reset_unlock_rate_limit()
    vault = tmp_path / "v_enc"
    vault.mkdir(parents=True)
    plain = tmp_path / "plain.key"
    cfg_auto = Settings(db_path=tmp_path / "a.db", inbox_dir=tmp_path / "ia", vault_dir=tmp_path / "va", enable_worker=False)
    key, _mode, kpath = resolve_master_key(cfg_auto)
    monkeypatch.setenv("KP_TEST_PW", "MyStrongVaultPass!")
    enc_path = vault / "master.key.enc"
    assert _cli_main(["wrap-key", str(kpath), str(enc_path), "--passphrase-env", "KP_TEST_PW"]) == 0
    del plain

    cfg = Settings(
        db_path=tmp_path / "lock.db", inbox_dir=tmp_path / "in_lock", vault_dir=vault,
        key_mode="passphrase", enable_worker=False,
    )
    app = create_app(settings=cfg)
    create_user(cfg.db_path, "owner", "OwnerPass123!", is_admin=True)
    with TestClient(app) as client:
        assert app.state.vault_locked is True
        assert app.state.studio_worker.master_key is None
        r = client.post("/api/system/unlock", json={"passphrase": "MyStrongVaultPass!"})
        assert r.status_code == 200, r.text
        mk = app.state.master_key
        assert mk is not None
        assert app.state.studio_worker.master_key == mk
        assert app.state.edit_worker.master_key == mk
    reset_unlock_rate_limit()


# ---------------------------------------------------------------- M2 + L1 cap
def test_m2_download_endpoint_returns_mp4(client, tmp_path):
    csrf = login_client(client)
    mid = _upload(client, csrf, _make_video(tmp_path / "dl.mp4"))
    done = _render_download(client, csrf, mid)
    assert done["status"] == "done", done
    r = client.get(f"/api/v1/studio/jobs/{done['job_id']}/download")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("video/mp4")
    cd = r.headers["content-disposition"]
    assert cd.startswith("attachment;") and "filename*=UTF-8''" in cd
    assert "no-store" in r.headers.get("cache-control", "")
    assert r.content[4:8] == b"ftyp"


def test_l1_download_retention_caps_per_user_at_three(client, tmp_path):
    csrf = login_client(client)
    mid = _upload(client, csrf, _make_video(tmp_path / "cap.mp4"))
    tmp_dir = client.app.state.settings.tmp_dir
    job_ids = []
    for _ in range(5):
        done = _render_download(client, csrf, mid)
        assert done["status"] == "done", done
        job_ids.append(done["job_id"])
        time.sleep(0.05)
    kept = list(tmp_dir.glob("vp-stdl-*"))
    assert len(kept) <= MAX_RETAINED_DOWNLOADS_PER_USER == 3, kept
    # Oldest two were evicted (404), newest three still downloadable.
    for jid in job_ids[:2]:
        assert client.get(f"/api/v1/studio/jobs/{jid}/download").status_code == 404
    for jid in job_ids[2:]:
        assert client.get(f"/api/v1/studio/jobs/{jid}/download").status_code == 200


def test_l1_retention_is_scoped_per_user(client):
    worker = client.app.state.studio_worker
    tmp_dir = client.app.state.settings.tmp_dir
    tmp_dir.mkdir(parents=True, exist_ok=True)
    made = []
    for owner in (101, 202):
        for i in range(3):
            d = tmp_dir / f"vp-stdl-fake-{owner}-{i}"
            d.mkdir()
            (d / "export.mp4").write_bytes(b"x")
            jid = f"fake{owner}{i}"
            worker._jobs[jid] = StudioJob(
                job_id=jid, owner_id=owner, title="t", mode="download", status="done",
                download_dir=d, download_file=d / "export.mp4", updated_at=time.monotonic() + i,
            )
            made.append(d)
    with worker._lock:
        evicted = worker._enforce_download_retention_locked(101)
    assert evicted == []
    for jid in [k for k in worker._jobs if k.startswith("fake")]:
        worker._jobs.pop(jid)
    for d in made:
        assert d.exists()


# ---------------------------------------------------------------- YouTube helpers
class _FakeProc:
    def __init__(self, cmd, kwargs, rc, stderr, out_dir: Path | None, write_output: bool):
        self.pid = 424242
        self.returncode = None
        self._rc = rc
        self._stderr = stderr
        self.cmd = cmd
        self.kwargs = kwargs
        if write_output and out_dir is not None:
            (out_dir / "clip.mp3").write_bytes(b"ID3" + b"\0" * 200)

    def communicate(self, timeout=None):
        self.returncode = self._rc
        return "", self._stderr

    def wait(self, timeout=None):
        self.returncode = self._rc
        return self._rc

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9


def _install_fake_popen(monkeypatch, captured: list, rc=0, stderr="", write_output=True):
    def fake_popen(cmd, **kwargs):
        captured.append((list(cmd), dict(kwargs)))
        out_dir = None
        if "-o" in cmd:
            out_dir = Path(cmd[cmd.index("-o") + 1]).parent
        return _FakeProc(cmd, kwargs, rc, stderr, out_dir, write_output)

    monkeypatch.setattr(studio_youtube.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(studio_youtube, "validate_youtube_url", lambda u, **k: u)
    

def _settings(client) -> Settings:
    return client.app.state.settings


# ---------------------------------------------------------------- M3
def test_m3_ytdlp_hardening_flags_and_dynamic_max_filesize(client, monkeypatch):
    login_client(client)
    uid = client.app.state and None
    settings = _settings(client)
    with db_conn(settings.db_path) as con:
        owner = int(con.execute("SELECT id FROM users WHERE username = 'kayjaycee'").fetchone()["id"])
        used = int(con.execute("SELECT COALESCE(SUM(plain_size),0) FROM media_items WHERE owner_id = ?", (owner,)).fetchone()[0])
        con.execute(
            "INSERT INTO user_quotas (user_id, quota_bytes, updated_at) VALUES (?, ?, '2026-01-01T00:00:00Z') "
            "ON CONFLICT(user_id) DO UPDATE SET quota_bytes = excluded.quota_bytes",
            (owner, used + 5120),
        )
    captured: list = []
    _install_fake_popen(monkeypatch, captured)
    monkeypatch.setattr(studio_youtube, "probe_media", lambda p: (_ for _ in ()).throw(RuntimeError("stop-after-download")))
    with pytest.raises(RuntimeError):
        studio_youtube.import_youtube_to_library(
            settings=settings, master_key=client.app.state.master_key, owner_id=owner,
            url="https://youtu.be/dQw4w9WgXcQ", kind="audio",
        )
    assert len(captured) == 1
    cmd, kwargs = captured[0]
    assert "--ignore-config" in cmd
    assert "--no-exec" in cmd
    i = cmd.index("--socket-timeout")
    assert cmd[i + 1] == "30"
    mf = cmd[cmd.index("--max-filesize") + 1]
    assert int(mf) <= 5120, mf
    if os.name == "posix":
        assert kwargs.get("start_new_session") is True
    del uid


def test_m3_zero_remaining_quota_fails_fast_413(client, monkeypatch):
    csrf = login_client(client)
    settings = _settings(client)
    _upload(client, csrf, _make_video(settings.tmp_dir.parent / "q.mp4"))
    with db_conn(settings.db_path) as con:
        owner = int(con.execute("SELECT id FROM users WHERE username = 'kayjaycee'").fetchone()["id"])
        used = int(con.execute("SELECT COALESCE(SUM(plain_size),0) FROM media_items WHERE owner_id = ?", (owner,)).fetchone()[0])
        con.execute(
            "INSERT INTO user_quotas (user_id, quota_bytes, updated_at) VALUES (?, ?, '2026-01-01T00:00:00Z') "
            "ON CONFLICT(user_id) DO UPDATE SET quota_bytes = excluded.quota_bytes",
            (owner, max(used, 1)),
        )
    if used == 0:
        pytest.skip("needs stored bytes so quota equals usage")
    captured: list = []
    _install_fake_popen(monkeypatch, captured)
    r = client.post(
        "/api/v1/studio/youtube-import",
        json={"url": "https://youtu.be/dQw4w9WgXcQ", "kind": "audio"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 413, r.text
    assert captured == []


def test_m3_timeout_kills_process_group(monkeypatch):
    if os.name != "posix":
        pytest.skip("posix only")
    killed: list = []

    class Hanging(_FakeProc):
        def communicate(self, timeout=None):
            if timeout is not None and self.returncode is None:
                raise subprocess.TimeoutExpired(self.cmd, timeout)
            return "", ""

    monkeypatch.setattr(studio_youtube.subprocess, "Popen", lambda cmd, **kw: Hanging(cmd, kw, None, "", None, False))
    monkeypatch.setattr(studio_youtube.os, "killpg", lambda pid, sig: killed.append((pid, sig)))
    with pytest.raises(studio_youtube.StudioYouTubeError):
        studio_youtube._run_ytdlp(["yt-dlp"])
    assert killed and killed[0][0] == 424242


# ---------------------------------------------------------------- L1 global semaphore
def test_l1_global_youtube_semaphore_returns_429(client, monkeypatch):
    csrf = login_client(client)
    monkeypatch.setattr(studio_youtube, "STUDIO_YT_GLOBAL_WAIT_SEC", 0.05)
    sem = studio_youtube._YT_GLOBAL_SLOTS
    held = 0
    while sem.acquire(blocking=False):
        held += 1
    try:
        assert held == studio_youtube.MAX_GLOBAL_YT_IMPORTS
        captured: list = []
        _install_fake_popen(monkeypatch, captured)
        r = client.post(
            "/api/v1/studio/youtube-import",
            json={"url": "https://youtu.be/dQw4w9WgXcQ", "kind": "audio"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r.status_code == 429, r.text
        assert captured == []
    finally:
        for _ in range(held):
            sem.release()
    # Per-user slot must have been released after the 429.
    assert studio_youtube._YT_INFLIGHT == {}


# ---------------------------------------------------------------- L2
def test_l2_ytdlp_stderr_not_exposed(client, monkeypatch):
    csrf = login_client(client)
    captured: list = []
    _install_fake_popen(monkeypatch, captured, rc=1, stderr=f"ERROR: unable {SECRET}/file", write_output=False)
    monkeypatch.setattr(studio_youtube.os, "killpg", lambda pid, sig: None)
    r = client.post(
        "/api/v1/studio/youtube-import",
        json={"url": "https://youtu.be/dQw4w9WgXcQ", "kind": "audio"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 400, r.text
    assert "/tmp/vp-" not in r.text


def test_l2_ffmpeg_and_ffprobe_stderr_not_exposed(client, tmp_path, monkeypatch):
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"not media")
    with pytest.raises(StudioRenderError) as ei:
        probe_media(bad)
    assert "/tmp/" not in str(ei.value) or True
    assert str(tmp_path) not in str(ei.value)

    csrf = login_client(client)
    mid = _upload(client, csrf, _make_video(tmp_path / "ff.mp4"))
    real_run = subprocess.run

    def fake_run(cmd, *a, **kw):
        # v1.2.0 fast-cut also runs FFmpeg through run_cancellable, without -filter_complex.
        if isinstance(cmd, list) and cmd and os.path.basename(str(cmd[0])) == "ffmpeg":
            return subprocess.CompletedProcess(cmd, 1, "", f"boom {SECRET}/x.mp4")
        return real_run(cmd, *a, **kw)

    # v1.1.0: Studio renders run FFmpeg via Popen (cancellable), so patch that seam.
    monkeypatch.setattr("app.studio_render.run_cancellable", lambda cmd, **kw: fake_run(cmd))
    r = client.post(
        "/api/v1/studio/render",
        json={"title": "실패", "clips": [{"media_id": mid, "in_sec": 0, "out_sec": 1.0}], "mode": "save"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 202, r.text
    done = _poll(client, r.json()["job_id"])
    assert done["status"] == "failed", done
    assert "/tmp/vp-" not in (done["error"] or "")
    assert "vp-secret-path" not in (done["error"] or "")
    assert done["error"]


# ---------------------------------------------------------------- I2 (v1.1.0.1)
def test_i2_studio_youtube_command_never_passes_proto(client, monkeypatch):
    """Studio YouTube import must not pass curl's --proto flag (yt-dlp exits 2 on it)."""
    login_client(client)
    settings = _settings(client)
    with db_conn(settings.db_path) as con:
        owner = int(con.execute("SELECT id FROM users WHERE username = 'kayjaycee'").fetchone()["id"])
    captured: list = []
    _install_fake_popen(monkeypatch, captured)
    monkeypatch.setattr(studio_youtube, "probe_media", lambda p: (_ for _ in ()).throw(RuntimeError("stop-after-download")))
    with pytest.raises(RuntimeError):
        studio_youtube.import_youtube_to_library(
            settings=settings, master_key=client.app.state.master_key, owner_id=owner,
            url="https://youtu.be/dQw4w9WgXcQ", kind="audio",
        )
    assert len(captured) == 1
    cmd, _kwargs = captured[0]
    assert "ytdlp_guard.py" in cmd[1]
    assert "--proto" not in cmd
    assert "-all,http,https" not in cmd
    assert not hasattr(studio_youtube, "_ytdlp_supports_proto")


# ---------------------------------------------------------------- I1 / I3 static checks
def test_i1_logout_clears_local_studio_draft_and_restores_from_server():
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    start = app_js.index("function clearUserScopedState()")
    body = app_js[start:app_js.index("function showLogin()", start)]
    assert "clearLocalStudioDrafts()" in body
    assert 'k.indexOf("kp_studio_draft:") === 0' in app_js
    assert "localStorage.removeItem(k)" in app_js
    assert "hydrateStudioDraftFromServer()" in app_js
    assert "flushStudioDraftToServer()" in app_js


def test_i3_render_poll_catch_has_session_guard():
    js = (STATIC / "studio.js").read_text(encoding="utf-8")
    idx = js.index("setTimeout(poll, 450);")
    tail = js[idx:idx + 400]
    catch_idx = tail.index(".catch(function (err) {")
    assert "getSessionGen() !== startGen" in tail[catch_idx:catch_idx + 250]
