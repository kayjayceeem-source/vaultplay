"""Regression tests for the v0.2.0 security review fixes (M1, L1, L2, L3, I2, I3)."""

from __future__ import annotations

import os
import stat
import subprocess
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app import editor as editor_mod
from app.config import Settings
from app.crypto import VaultCryptoError, generate_master_key, load_master_key
from app.db import init_db
from app.ingest import _walk_inbox_candidates
from app.main import create_app
from tests.conftest import login_client, make_synthetic_video


def _vp_leftovers(tmp_dir: Path | None) -> list[str]:
    if tmp_dir is None or not tmp_dir.exists():
        return []
    return sorted(p.name for p in tmp_dir.iterdir() if p.name.startswith("vp-"))


def _upload_clip(client: TestClient, csrf: str, clip: Path) -> str:
    with open(clip, "rb") as fh:
        resp = client.post(
            "/api/v1/media/upload",
            headers={"X-CSRF-Token": csrf},
            files={"file": (clip.name, fh, "video/mp4")},
        )
    assert resp.status_code == 201, resp.text
    return resp.json()["item"]["id"]


def _multipart_body(boundary: str, filename: str, payload: bytes) -> bytes:
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: video/mp4\r\n\r\n"
    ).encode()
    return head + payload + f"\r\n--{boundary}--\r\n".encode()


# ---------------------------------------------------------------- M1


def test_m1_upload_limit_by_content_length(vp_env, tmp_path: Path) -> None:
    settings = vp_env["settings"]
    object.__setattr__(settings, "max_upload_bytes", 1024)
    client = vp_env["client"]
    csrf = login_client(client)

    resp = client.post(
        "/api/media/upload",
        headers={"X-CSRF-Token": csrf},
        files={"file": ("big.mp4", b"x" * 2048, "video/mp4")},
    )
    assert resp.status_code == 413, resp.text
    assert _vp_leftovers(settings.tmp_dir) == []


def test_m1_upload_limit_mid_stream_without_content_length(vp_env) -> None:
    settings = vp_env["settings"]
    object.__setattr__(settings, "max_upload_bytes", 1024)
    client = vp_env["client"]
    csrf = login_client(client)
    boundary = "vpboundary0123"
    body = _multipart_body(boundary, "big.mp4", b"y" * 2048)

    def chunks():
        for i in range(0, len(body), 300):
            yield body[i:i + 300]

    resp = client.post(
        "/api/v1/media/upload",
        headers={
            "X-CSRF-Token": csrf,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        content=chunks(),
    )
    assert resp.status_code == 413, resp.text
    assert _vp_leftovers(settings.tmp_dir) == []


def test_m1_upload_streams_into_private_tmp_dir(vp_env, tmp_path: Path, monkeypatch) -> None:
    settings = vp_env["settings"]
    client = vp_env["client"]
    csrf = login_client(client)
    clip = make_synthetic_video(tmp_path / "clip.mp4", duration_sec=2)

    seen: list[Path] = []
    real_mkdtemp = editor_mod.tempfile.mkdtemp if hasattr(editor_mod, "tempfile") else None
    import tempfile as tempfile_mod

    real_mkdtemp = tempfile_mod.mkdtemp

    def spy_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        seen.append(Path(path))
        return path

    monkeypatch.setattr(tempfile_mod, "mkdtemp", spy_mkdtemp)
    _upload_clip(client, csrf, clip)

    uploads = [p for p in seen if p.name.startswith("vp-upload-")]
    assert uploads, "upload did not create a vp-upload-* work dir"
    for p in uploads:
        assert p.parent == settings.tmp_dir
    assert stat.S_IMODE(settings.tmp_dir.stat().st_mode) == 0o700
    assert _vp_leftovers(settings.tmp_dir) == []


# ---------------------------------------------------------------- L2


def test_l2_edit_and_frame_temp_dirs_live_in_tmp_dir(vp_env, tmp_path: Path, monkeypatch) -> None:
    import tempfile as tempfile_mod

    settings = vp_env["settings"]
    client = vp_env["client"]
    csrf = login_client(client)
    clip = make_synthetic_video(tmp_path / "clip.mp4", duration_sec=3)
    media_id = _upload_clip(client, csrf, clip)

    seen: list[tuple[Path, int]] = []
    real_mkdtemp = tempfile_mod.mkdtemp

    def spy_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        seen.append((Path(path), stat.S_IMODE(os.stat(path).st_mode)))
        return path

    monkeypatch.setattr(tempfile_mod, "mkdtemp", spy_mkdtemp)

    job = client.post(
        f"/api/v1/media/{media_id}/edit",
        headers={"X-CSRF-Token": csrf},
        json={"rotate": 90, "save_mode": "copy"},
    )
    assert job.status_code == 202, job.text
    job_id = job.json()["id"]
    deadline = time.time() + 60
    status = ""
    while time.time() < deadline:
        items = client.get("/api/v1/jobs/edit").json()["items"]
        status = next(j["status"] for j in items if j["id"] == job_id)
        if status in ("done", "failed", "canceled"):
            break
        time.sleep(0.15)
    assert status == "done", status

    for url, body in (
        (f"/api/videos/{media_id}/frames/extract", {"at_sec": 0.5}),
        (f"/api/videos/{media_id}/frames/contact-sheet", {"count": 4}),
        (f"/api/v1/media/{media_id}/poster", {"at_sec": 0.5}),
    ):
        resp = client.post(url, headers={"X-CSRF-Token": csrf}, json=body)
        assert resp.status_code in (200, 201), (url, resp.text)

    names = [p.name for p, _ in seen]
    for prefix in ("vp-edit-", "vp-frame-", "vp-sheet-", "vp-poster-"):
        assert any(n.startswith(prefix) for n in names), (prefix, names)
    for p, mode in seen:
        if p.name.startswith("vp-"):
            assert p.parent == settings.tmp_dir or str(p.parent).startswith("/dev/shm/keepplay-ram-"), p
            assert mode == 0o700, (p, oct(mode))
    assert stat.S_IMODE(settings.tmp_dir.stat().st_mode) == 0o700
    assert _vp_leftovers(settings.tmp_dir) == []


def test_l2_startup_purges_stale_vp_entries_but_not_symlinks(tmp_path: Path, master_key: bytes) -> None:
    settings = Settings(
        db_path=tmp_path / "vaultplay.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        enable_worker=False,
    )
    tmp_dir = settings.tmp_dir
    assert tmp_dir == tmp_path / ".tmp"
    tmp_dir.mkdir()
    (tmp_dir / "vp-edit-stale").mkdir()
    (tmp_dir / "vp-edit-stale" / "in.mp4").write_bytes(b"plain")
    (tmp_dir / "vp-upload-file").write_bytes(b"plain")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (tmp_dir / "vp-link").symlink_to(outside, target_is_directory=True)
    (tmp_dir / "other-dir").mkdir()

    init_db(settings.db_path)
    app = create_app(settings=settings, master_key=master_key)
    with TestClient(app):
        pass

    assert not (tmp_dir / "vp-edit-stale").exists()
    assert not (tmp_dir / "vp-upload-file").exists()
    assert (tmp_dir / "vp-link").is_symlink()
    assert (outside / "keep.txt").exists()
    assert (tmp_dir / "other-dir").exists()
    assert stat.S_IMODE(tmp_dir.stat().st_mode) == 0o700


# ---------------------------------------------------------------- L1


def test_l1_per_user_edit_queue_cap_returns_429(vp_env, tmp_path: Path, monkeypatch) -> None:
    settings = vp_env["settings"]
    object.__setattr__(settings, "max_user_edit_jobs", 2)
    client = vp_env["client"]
    csrf = login_client(client)
    clip = make_synthetic_video(tmp_path / "clip.mp4", duration_sec=2)
    media_id = _upload_clip(client, csrf, clip)

    gate = threading.Event()
    worker = vp_env["app"].state.edit_worker

    def blocked_run(*_args, **_kwargs) -> None:
        gate.wait(30)

    monkeypatch.setattr(worker, "_run_job", blocked_run)
    try:
        for _ in range(2):
            resp = client.post(
                f"/api/v1/media/{media_id}/edit",
                headers={"X-CSRF-Token": csrf},
                json={"rotate": 90},
            )
            assert resp.status_code == 202, resp.text
        over = client.post(
            f"/api/v1/media/{media_id}/edit",
            headers={"X-CSRF-Token": csrf},
            json={"rotate": 90},
        )
        assert over.status_code == 429, over.text
    finally:
        gate.set()


def test_l1_ffmpeg_timeout_marks_job_failed(vp_env, tmp_path: Path, monkeypatch) -> None:
    settings = vp_env["settings"]
    object.__setattr__(settings, "ffmpeg_timeout_sec", 1)
    client = vp_env["client"]
    csrf = login_client(client)
    clip = make_synthetic_video(tmp_path / "clip.mp4", duration_sec=2)
    media_id = _upload_clip(client, csrf, clip)

    real_popen = subprocess.Popen

    def hanging_popen(cmd, *args, **kwargs):
        # Simulate an ffmpeg that never finishes and never prints progress.
        if isinstance(cmd, list) and cmd and os.path.basename(str(cmd[0])) == "ffmpeg" and "-progress" in cmd:
            return real_popen(["sleep", "60"], *args, **kwargs)
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(editor_mod.subprocess, "Popen", hanging_popen)
    started = time.time()
    resp = client.post(
        f"/api/v1/media/{media_id}/edit",
        headers={"X-CSRF-Token": csrf},
        json={"rotate": 180},
    )
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["id"]
    status = ""
    error = ""
    while time.time() - started < 30:
        items = client.get("/api/v1/jobs/edit").json()["items"]
        job = next(j for j in items if j["id"] == job_id)
        status, error = job["status"], job["error"]
        if status in ("done", "failed", "canceled"):
            break
        time.sleep(0.15)
    assert status == "failed", (status, error)
    assert "시간 초과" in error
    assert time.time() - started < 20
    assert _vp_leftovers(settings.tmp_dir) == []


def test_l1_frame_extraction_slots_limited_to_two() -> None:
    """The cap scales with CPU count (2..8), so assert against the configured value."""
    from app.config import auto_worker_defaults

    limit = auto_worker_defaults()["frame_extract_slots"]
    assert 2 <= limit <= 8, limit
    slots = editor_mod.FRAME_EXTRACT_SLOTS
    acquired = 0
    extra_acquired = False
    try:
        for _ in range(limit):
            assert slots.acquire(blocking=False), f"slot {acquired + 1}/{limit} unavailable"
            acquired += 1
        extra_acquired = slots.acquire(blocking=False)
        assert not extra_acquired, f"frame extraction allowed more than {limit} slots"
    finally:
        if extra_acquired:
            slots.release()
        for _ in range(acquired):
            slots.release()


# ---------------------------------------------------------------- L3


def test_l3_non_finite_floats_are_rejected(vp_env, tmp_path: Path) -> None:
    client = vp_env["client"]
    csrf = login_client(client)
    clip = make_synthetic_video(tmp_path / "clip.mp4", duration_sec=2)
    media_id = _upload_clip(client, csrf, clip)
    headers = {"X-CSRF-Token": csrf, "Content-Type": "application/json"}

    cases = [
        (f"/api/videos/{media_id}/comments", '{"body": "memo", "at_sec": Infinity}'),
        (f"/api/videos/{media_id}/comments", '{"body": "memo", "at_sec": NaN}'),
        (f"/api/videos/{media_id}/comments", '{"body": "memo", "at_sec": -Infinity}'),
        (f"/api/videos/{media_id}/frames/extract", '{"at_sec": Infinity}'),
        (f"/api/videos/{media_id}/frames/extract", '{"at_sec": NaN}'),
        (f"/api/v1/media/{media_id}/poster", '{"at_sec": Infinity}'),
        (f"/api/v1/media/{media_id}/poster", '{"at_sec": NaN}'),
        (f"/api/v1/media/{media_id}/edit", '{"rotate": 90, "crop": {"x": NaN, "y": 0, "w": 0.5, "h": 0.5}}'),
        (f"/api/v1/media/{media_id}/edit", '{"crop": {"x": Infinity, "y": 0, "w": 0.5, "h": 0.5}}'),
        (f"/api/v1/media/{media_id}/edit", '{"trim_start": NaN, "trim_end": 1.0}'),
        (f"/api/v1/media/{media_id}/edit", '{"trim_start": 0.0, "trim_end": Infinity}'),
    ]
    for url, body in cases:
        resp = client.post(url, headers=headers, content=body)
        assert resp.status_code in (400, 422), (url, body, resp.status_code, resp.text)

    comments = client.get(f"/api/videos/{media_id}/comments").json()["items"]
    assert comments == []


def test_l3_validate_edit_params_rejects_non_finite_directly() -> None:
    import pytest

    for raw in (
        {"trim_start": float("nan"), "trim_end": 1.0},
        {"trim_start": 0.0, "trim_end": float("inf")},
        {"rotate": 90, "crop": {"x": float("nan"), "y": 0.0, "w": 0.5, "h": 0.5}},
    ):
        with pytest.raises(ValueError):
            editor_mod.validate_edit_params(raw, 5.0)


# ---------------------------------------------------------------- I2 / I3


def test_i2_inbox_walk_depth_is_bounded(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    deep = inbox
    for i in range(20):
        deep = deep / f"d{i}"
    deep.mkdir(parents=True)
    (deep / "deep.mp4").write_bytes(b"x" * 10)
    shallow = inbox / "a" / "b"
    shallow.mkdir(parents=True)
    (shallow / "ok.mp4").write_bytes(b"x" * 10)

    names = {rel for rel, _p, _s, _m in _walk_inbox_candidates(inbox.resolve())}
    assert "a/b/ok.mp4" in names
    assert not any(n.endswith("deep.mp4") for n in names)


def test_i3_relative_credentials_directory_is_not_trusted(tmp_path: Path, monkeypatch) -> None:
    key = generate_master_key()
    cred_dir = tmp_path / "creds"
    cred_dir.mkdir()
    kf = cred_dir / "vaultplay_master_key"
    kf.write_bytes(key)
    os.chmod(kf, 0o440)

    real_stat = os.stat

    class FakeStat:
        def __init__(self, st):
            self.st_uid = 0
            self.st_mode = stat.S_IFREG | 0o440
            self.st_size = st.st_size

    monkeypatch.setattr(os, "stat", lambda p, *a, **k: FakeStat(real_stat(p)))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", "creds")
    try:
        load_master_key(key_file=kf)
        raise AssertionError("relative CREDENTIALS_DIRECTORY must not be trusted")
    except VaultCryptoError:
        pass

    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(cred_dir))
    assert load_master_key(key_file=kf) == key
