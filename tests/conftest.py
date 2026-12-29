"""Shared pytest fixtures for VaultPlay tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.main import create_app


def make_synthetic_video(
    out_path: Path,
    *,
    duration_sec: int = 6,
    width: int = 640,
    height: int = 360,
    source: str = "testsrc2",
    freq: int = 440,
) -> Path:
    """Generate a real H.264/AAC MP4 clip using ffmpeg for deterministic testing."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"{source}=size={width}x{height}:rate=24:duration={duration_sec}",
        "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={duration_sec}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k",
        "-movflags", "+faststart",
        str(out_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, f"ffmpeg synthetic clip failed: {proc.stderr}"
    return out_path


@pytest.fixture()
def master_key() -> bytes:
    return generate_master_key()


@pytest.fixture()
def vp_env(tmp_path: Path, master_key: bytes):
    """Build an isolated VaultPlay app + TestClient + admin user."""
    settings = Settings(
        db_path=tmp_path / "vaultplay.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        poll_interval_sec=60.0,
        stable_checks=2,
        cookie_secure=False,
        enable_worker=False,
    )
    init_db(settings.db_path)
    uid = create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
    app = create_app(settings=settings, master_key=master_key)
    with TestClient(app) as client:
        yield {
            "app": app,
            "client": client,
            "settings": settings,
            "master_key": master_key,
            "user_id": uid,
            "username": "kayjaycee",
            "password": "VaultPass123!",
        }


def login_client(client: TestClient, username: str = "kayjaycee", password: str = "VaultPass123!") -> str:
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()["csrf_token"]


def pytest_terminal_summary(terminalreporter) -> None:
    # Workflow tests register their rows here so the step/time table prints once per run.
    try:
        from test_v163_workflows import pytest_terminal_summary as _wf_summary
    except Exception:
        return
    _wf_summary(terminalreporter)
