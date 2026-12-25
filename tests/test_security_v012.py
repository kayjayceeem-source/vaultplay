"""Regression tests for v0.1.2 security review fixes (M1, M2, L1-L5, I4)."""

from __future__ import annotations

import os
import stat
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth, cli
from app.auth import create_user
from app.config import Settings
from app.crypto import VaultCryptoError, encrypt_file, generate_master_key, load_master_key
from app.db import db_conn, init_db
from app.ingest import IngestWorker, sanitize_ingest_error
from app.main import create_app
from tests.conftest import login_client, make_synthetic_video


def _settings(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        db_path=tmp_path / "db" / "vaultplay.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        poll_interval_sec=60.0,
        stable_checks=1,
        cookie_secure=False,
        enable_worker=False,
    )
    base.update(overrides)
    return Settings(**base)


def _app(tmp_path: Path, master_key: bytes, **overrides):
    settings = _settings(tmp_path, **overrides)
    init_db(settings.db_path)
    uid = create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
    app = create_app(settings=settings, master_key=master_key)
    return app, settings, uid


# ---------------------------------------------------------------- M1

def _login_ip(app, peer: str, headers: dict | None = None) -> None:
    client = TestClient(app, client=(peer, 40000))
    resp = client.post(
        "/api/auth/login",
        json={"username": "nobody", "password": "wrong-password"},
        headers=headers or {},
    )
    assert resp.status_code == 401, resp.text


def _attempt_keys(settings: Settings) -> set[str]:
    with db_conn(settings.db_path) as con:
        rows = con.execute("SELECT key FROM login_attempts").fetchall()
    return {str(r["key"]) for r in rows}


def test_cf_connecting_ip_honored_only_when_trusted_and_loopback(tmp_path, master_key) -> None:
    app, settings, _ = _app(tmp_path, master_key, trust_cf_connecting_ip=True)
    with TestClient(app):
        _login_ip(app, "127.0.0.1", {"CF-Connecting-IP": "203.0.113.9"})
    keys = _attempt_keys(settings)
    assert "ip_user:203.0.113.9:nobody" in keys
    assert "ip_user:127.0.0.1:nobody" not in keys


def test_cf_connecting_ip_ignored_when_trust_disabled(tmp_path, master_key) -> None:
    app, settings, _ = _app(tmp_path, master_key, trust_cf_connecting_ip=False)
    with TestClient(app):
        _login_ip(app, "127.0.0.1", {"CF-Connecting-IP": "203.0.113.9"})
    keys = _attempt_keys(settings)
    assert "ip_user:127.0.0.1:nobody" in keys
    assert "ip_user:203.0.113.9:nobody" not in keys


def test_cf_connecting_ip_ignored_when_peer_not_loopback(tmp_path, master_key) -> None:
    app, settings, _ = _app(tmp_path, master_key, trust_cf_connecting_ip=True)
    with TestClient(app):
        _login_ip(app, "198.51.100.7", {"CF-Connecting-IP": "203.0.113.9"})
    keys = _attempt_keys(settings)
    assert "ip_user:198.51.100.7:nobody" in keys
    assert "ip_user:203.0.113.9:nobody" not in keys


def test_cf_connecting_ip_invalid_value_ignored(tmp_path, master_key) -> None:
    app, settings, _ = _app(tmp_path, master_key, trust_cf_connecting_ip=True)
    with TestClient(app):
        _login_ip(app, "::1", {"CF-Connecting-IP": "not-an-ip; DROP"})
    keys = _attempt_keys(settings)
    assert "ip_user:::1:nobody" in keys
    assert not any("not-an-ip" in k for k in keys)


def test_argon2_semaphore_rejects_when_slots_busy(tmp_path, master_key) -> None:
    app, _settings, _ = _app(tmp_path, master_key)
    assert auth.verify_concurrency() == 2
    slots = auth._verify_slots
    assert slots.acquire(blocking=False)
    assert slots.acquire(blocking=False)
    try:
        with TestClient(app) as client:
            resp = client.post(
                "/api/auth/login",
                json={"username": "kayjaycee", "password": "VaultPass123!"},
            )
        assert resp.status_code == 429
    finally:
        slots.release()
        slots.release()
    with TestClient(app) as client:
        ok = client.post(
            "/api/auth/login",
            json={"username": "kayjaycee", "password": "VaultPass123!"},
        )
    assert ok.status_code == 200


def test_deploy_docs_require_access_on_both_hosts() -> None:
    root = Path(__file__).resolve().parent.parent / "deploy"
    for name in ("cloudflared-config.yml.example", "README.md"):
        text = (root / name).read_text(encoding="utf-8")
        assert "optional" not in text.lower()
        assert "vault.kayjaycee.fyi" in text
        assert "metube.kayjaycee.fyi" in text
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "둘 다" in readme and "필수" in readme


# ---------------------------------------------------------------- M2

def test_db_directory_and_file_modes(tmp_path, master_key) -> None:
    app, settings, _ = _app(tmp_path, master_key)
    with TestClient(app) as client:
        login_client(client)
    db_dir = settings.db_path.parent
    assert stat.S_IMODE(db_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(settings.db_path.stat().st_mode) == 0o600
    for suffix in ("-wal", "-shm"):
        side = Path(str(settings.db_path) + suffix)
        if side.exists():
            assert stat.S_IMODE(side.stat().st_mode) == 0o600


def test_service_unit_hardening() -> None:
    unit = (Path(__file__).resolve().parent.parent / "deploy" / "vaultplay.service").read_text()
    for line in (
        "UMask=0077",
        "ProtectHome=true",
        "PrivateDevices=true",
        "ProtectKernelTunables=true",
        "ProtectKernelModules=true",
        "ProtectControlGroups=true",
        "CapabilityBoundingSet=",
        "LockPersonality=true",
        "RestrictRealtime=true",
        "ConditionPathIsMountPoint=/mnt/vault-nvme",
        "WorkingDirectory=/opt/vaultplay",
    ):
        assert line in unit, line
    assert "/home/accel" not in unit
    assert "ProtectHome=read-only" not in unit


# ---------------------------------------------------------------- L1

@pytest.mark.parametrize(
    "raw",
    [
        "file:///mnt/vault-nvme/vaultplay/inbox/clip.mp4: bad",
        "open {/mnt/vault-nvme/vaultplay/db} failed",
        "open </mnt/vault-nvme/vaultplay/db> failed",
        "open `/mnt/vault-nvme/vaultplay/inbox/clip.mp4` failed",
    ],
)
def test_sanitize_masks_extra_delimiters(raw: str) -> None:
    clean = sanitize_ingest_error(raw)
    assert "/mnt/vault-nvme" not in clean, clean
    assert "failed" in clean or "bad" in clean


def test_sanitize_keeps_prose_between_two_paths() -> None:
    raw = "Cannot open '/mnt/vault-nvme/vaultplay/inbox/a.mp4' while writing '/tmp/vp/thumb.jpg'"
    clean = sanitize_ingest_error(raw)
    assert clean == "Cannot open 'a.mp4' while writing 'thumb.jpg'"


def test_sanitize_redos_adversarial_inputs_finish_fast() -> None:
    samples = [
        "/" * 200_000,
        ("/mnt/" * 20_000),
        "file://" + "/" * 100_000,
        "{" * 100_000 + "/mnt/" + "a" * 100_000,
        ("'/mnt/x/y' " * 20_000),
    ]
    start = time.perf_counter()
    for sample in samples:
        sanitize_ingest_error(sample)
    elapsed = time.perf_counter() - start
    assert elapsed < 2.0, elapsed


# ---------------------------------------------------------------- L2

def test_encrypt_file_rejects_symlink_source(tmp_path, master_key) -> None:
    real = tmp_path / "real.mp4"
    real.write_bytes(b"video-bytes" * 10)
    link = tmp_path / "link.mp4"
    link.symlink_to(real)
    dst = tmp_path / "out.lfme2"
    with pytest.raises(VaultCryptoError):
        encrypt_file(link, dst, master_key, owner_id=1, asset_id="vid_link")
    assert not dst.exists()
    assert real.exists()


def test_ingest_rejects_symlink_swapped_source(tmp_path, master_key) -> None:
    settings = _settings(tmp_path)
    settings.inbox_dir.mkdir(parents=True)
    init_db(settings.db_path)
    create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
    outside = tmp_path / "secret.mp4"
    make_synthetic_video(outside, duration_sec=2, width=320, height=240)
    swapped = settings.inbox_dir / "swapped.mp4"
    swapped.symlink_to(outside)
    worker = IngestWorker(settings, master_key)
    assert worker._ingest_single(1, "swapped.mp4", swapped, outside.stat().st_size) is None
    assert outside.exists()
    with db_conn(settings.db_path) as con:
        count = con.execute("SELECT COUNT(*) AS c FROM media_items").fetchone()["c"]
        status = con.execute(
            "SELECT status FROM ingest_jobs WHERE filename = 'swapped.mp4'"
        ).fetchone()["status"]
    assert count == 0
    assert status == "failed"


def test_unlink_failure_keeps_committed_media_and_records_warning(
    tmp_path, master_key, monkeypatch
) -> None:
    settings = _settings(tmp_path)
    settings.inbox_dir.mkdir(parents=True)
    init_db(settings.db_path)
    owner = create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
    src = settings.inbox_dir / "Clip - keep.mp4"
    make_synthetic_video(src, duration_sec=2, width=320, height=240)

    real_unlink = os.unlink

    def fail_unlink(path, *args, **kwargs):
        if Path(path) == src:
            raise PermissionError("simulated unlink failure")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", fail_unlink)
    worker = IngestWorker(settings, master_key)
    media_id = worker._ingest_single(owner, src.name, src, src.stat().st_size)
    assert media_id
    assert src.exists()
    with db_conn(settings.db_path) as con:
        media = con.execute("SELECT id FROM media_items WHERE id = ?", (media_id,)).fetchone()
        job = con.execute(
            "SELECT status, error, media_id FROM ingest_jobs WHERE filename = ?",
            (src.name,),
        ).fetchone()
    assert media is not None
    assert job["status"] == "done"
    assert job["media_id"] == media_id
    assert "원본 삭제 대기" in job["error"]
    assert str(settings.inbox_dir) not in job["error"]
    for asset in settings.vault_dir.glob("*.lfme2"):
        assert asset.exists()
    assert list(settings.vault_dir.glob("*.lfme2"))


# ---------------------------------------------------------------- L3

def test_ingest_routes_require_admin(tmp_path, master_key) -> None:
    app, settings, _ = _app(tmp_path, master_key)
    create_user(settings.db_path, "bob", "BobPassword123!", is_admin=False)
    with TestClient(app) as bob:
        csrf = login_client(bob, "bob", "BobPassword123!")
        headers = {"X-CSRF-Token": csrf}
        assert bob.get("/api/ingest/jobs").status_code == 403
        assert bob.post("/api/ingest/scan", headers=headers).status_code == 403
        assert bob.post("/api/ingest/jobs/missing/retry", headers=headers).status_code == 403
    with TestClient(app) as admin:
        csrf = login_client(admin)
        headers = {"X-CSRF-Token": csrf}
        assert admin.get("/api/ingest/jobs").status_code == 200
        assert admin.post("/api/ingest/scan", headers=headers).status_code == 200
        missing = admin.post("/api/ingest/jobs/missing/retry", headers=headers)
        assert missing.status_code == 404


# ---------------------------------------------------------------- L5 + I4

def test_load_master_key_rejects_group_readable_file(tmp_path) -> None:
    key = generate_master_key()
    kf = tmp_path / "master.key"
    kf.write_bytes(key)
    os.chmod(kf, 0o644)
    with pytest.raises(VaultCryptoError):
        load_master_key(key_file=kf)
    os.chmod(kf, 0o640)
    with pytest.raises(VaultCryptoError):
        load_master_key(key_file=kf)
    os.chmod(kf, 0o600)
    assert load_master_key(key_file=kf) == key
    os.chmod(kf, 0o400)
    assert load_master_key(key_file=kf) == key


def test_init_key_exclusive_mode_0600(tmp_path) -> None:
    out = tmp_path / "k.key"
    assert cli.main(["init-key", "--out", str(out)]) == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    before = out.read_bytes()
    assert cli.main(["init-key", "--out", str(out)]) == 1
    assert out.read_bytes() == before


def test_secure_cookie_uses_host_prefix_and_hsts(tmp_path, master_key) -> None:
    app, _settings, _ = _app(tmp_path, master_key, cookie_secure=True)
    with TestClient(app, base_url="https://testserver") as client:
        resp = client.post(
            "/api/auth/login",
            json={"username": "kayjaycee", "password": "VaultPass123!"},
        )
        assert resp.status_code == 200, resp.text
        cookie = resp.headers.get("set-cookie", "")
        assert cookie.startswith("__Host-vp_session=")
        assert "Secure" in cookie
        assert "HttpOnly" in cookie
        assert "Path=/" in cookie
        assert "Domain=" not in cookie
        assert resp.headers.get("strict-transport-security") == (
            "max-age=31536000; includeSubDomains"
        )
        me = client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["user"]["username"] == "kayjaycee"


def test_insecure_cookie_keeps_plain_name_and_no_hsts(tmp_path, master_key) -> None:
    app, _settings, _ = _app(tmp_path, master_key, cookie_secure=False)
    with TestClient(app) as client:
        resp = client.post(
            "/api/auth/login",
            json={"username": "kayjaycee", "password": "VaultPass123!"},
        )
        assert resp.status_code == 200
        assert resp.headers.get("set-cookie", "").startswith("vp_session=")
        assert "strict-transport-security" not in resp.headers
