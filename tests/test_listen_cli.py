"""v0.2.5: `python -m app --listen` launcher and per-request cookie Secure=auto."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import __main__ as launcher
from app.auth import create_user
from app.config import Settings
from app.db import init_db
from app.main import create_app

LAN_IP = "192.168.68.77"
LAN_ORIGIN = f"http://{LAN_IP}:8095"
LOGIN = {"username": "kayjaycee", "password": "VaultPass123!"}

LAUNCH_ENV = (
    "VAULTPLAY_LISTEN",
    "VAULTPLAY_HOST",
    "VAULTPLAY_BIND_HOST",
    "VAULTPLAY_PORT",
    "VAULTPLAY_BIND_PORT",
    "VAULTPLAY_COOKIE_SECURE",
)


@pytest.fixture(autouse=True)
def clean_launch_env(monkeypatch):
    for name in LAUNCH_ENV:
        monkeypatch.delenv(name, raising=False)


# ===== CLI parsing =====

def test_default_binds_loopback_8095_with_strict_cookie() -> None:
    assert launcher.resolve_launch_options([]) == ("127.0.0.1", 8095, "true", False)


def test_listen_without_value_binds_all_interfaces_auto_cookie() -> None:
    assert launcher.resolve_launch_options(["--listen"]) == ("0.0.0.0", 8095, "auto", True)


def test_listen_with_address_and_port() -> None:
    opts = launcher.resolve_launch_options(["--listen", LAN_IP, "--port", "9000"])
    assert opts == (LAN_IP, 9000, "auto", True)
    # An option after a bare --listen is not swallowed as the address.
    assert launcher.resolve_launch_options(["--listen", "--port", "9001"])[:2] == ("0.0.0.0", 9001)


@pytest.mark.parametrize("name", ["VAULTPLAY_LISTEN", "VAULTPLAY_HOST", "VAULTPLAY_BIND_HOST"])
def test_env_host_fallback(monkeypatch, name: str) -> None:
    monkeypatch.setenv(name, LAN_IP)
    assert launcher.resolve_launch_options([])[0] == LAN_IP
    # Explicit --listen wins over env.
    assert launcher.resolve_launch_options(["--listen", "127.0.0.1"])[0] == "127.0.0.1"


def test_env_listen_precedes_host(monkeypatch) -> None:
    monkeypatch.setenv("VAULTPLAY_HOST", "10.0.0.5")
    monkeypatch.setenv("VAULTPLAY_LISTEN", "10.0.0.6")
    assert launcher.resolve_launch_options([])[0] == "10.0.0.6"


@pytest.mark.parametrize("name", ["VAULTPLAY_PORT", "VAULTPLAY_BIND_PORT"])
def test_env_port_fallback(monkeypatch, name: str) -> None:
    monkeypatch.setenv(name, "9100")
    assert launcher.resolve_launch_options([])[1] == 9100
    assert launcher.resolve_launch_options(["--port", "9200"])[1] == 9200


def test_invalid_port_rejected(monkeypatch) -> None:
    with pytest.raises(SystemExit):
        launcher.resolve_launch_options(["--port", "70000"])
    monkeypatch.setenv("VAULTPLAY_PORT", "abc")
    with pytest.raises(SystemExit):
        launcher.resolve_launch_options([])


def test_explicit_cookie_secure_overrides_lan_auto(monkeypatch) -> None:
    monkeypatch.setenv("VAULTPLAY_COOKIE_SECURE", "1")
    assert launcher.resolve_launch_options(["--listen"])[2:] == ("true", False)
    monkeypatch.setenv("VAULTPLAY_COOKIE_SECURE", "0")
    assert launcher.resolve_launch_options([])[2] == "false"
    assert launcher.resolve_launch_options(["--listen", "--cookie-secure", "false"])[2] == "false"
    monkeypatch.delenv("VAULTPLAY_COOKIE_SECURE")
    assert launcher.resolve_launch_options(["--listen", "--cookie-secure", "true"])[2] == "true"


def test_help_documents_listen(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        launcher.resolve_launch_options(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--listen" in out and "0.0.0.0" in out and "--cookie-secure" in out


# ===== cookie Secure modes =====

def _client(tmp_path: Path, master_key: bytes, mode: str, peer: str, base_url: str) -> TestClient:
    settings = Settings(
        db_path=tmp_path / "db" / "vaultplay.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        poll_interval_sec=60.0,
        stable_checks=1,
        cookie_secure_mode=mode,
        enable_worker=False,
    )
    init_db(settings.db_path)
    create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
    app = create_app(settings=settings, master_key=master_key)
    return TestClient(app, base_url=base_url, client=(peer, 40000))


def _login_cookie(client: TestClient, headers: dict | None = None) -> tuple[str, object]:
    resp = client.post("/api/auth/login", json=LOGIN, headers=headers or {})
    assert resp.status_code == 200, resp.text
    return resp.headers.get("set-cookie", ""), resp


def test_mode_true_always_secure(tmp_path, master_key) -> None:
    with _client(tmp_path, master_key, "true", LAN_IP, LAN_ORIGIN) as client:
        cookie, resp = _login_cookie(client)
        assert cookie.startswith("__Host-vp_session=")
        assert "Secure" in cookie
        assert "strict-transport-security" in resp.headers


def test_mode_false_never_secure(tmp_path, master_key) -> None:
    with _client(tmp_path, master_key, "false", "127.0.0.1", "https://testserver") as client:
        cookie, resp = _login_cookie(client)
        assert cookie.startswith("vp_session=")
        assert "Secure" not in cookie
        assert "strict-transport-security" not in resp.headers


def test_auto_direct_lan_http_is_not_secure(tmp_path, master_key) -> None:
    with _client(tmp_path, master_key, "auto", LAN_IP, LAN_ORIGIN) as client:
        cookie, resp = _login_cookie(client)
        assert cookie.startswith("vp_session=")
        assert "Secure" not in cookie
        assert "strict-transport-security" not in resp.headers
        # The browser would send the plain cookie back over HTTP: session works.
        assert client.get("/api/auth/me").status_code == 200


def test_auto_https_is_secure(tmp_path, master_key) -> None:
    with _client(tmp_path, master_key, "auto", LAN_IP, f"https://{LAN_IP}:8095") as client:
        cookie, resp = _login_cookie(client)
        assert cookie.startswith("__Host-vp_session=")
        assert "Secure" in cookie
        assert "strict-transport-security" in resp.headers


def test_auto_loopback_forwarded_https_is_secure(tmp_path, master_key) -> None:
    with _client(tmp_path, master_key, "auto", "127.0.0.1", "http://vault.example") as client:
        cookie, _ = _login_cookie(client, {"X-Forwarded-Proto": "https"})
        assert cookie.startswith("__Host-vp_session=")
        assert "Secure" in cookie
        # (The test client talks plain http, so it will not send a Secure cookie
        # back; real browsers reach cloudflared over HTTPS.)


def test_auto_loopback_plain_http_is_not_secure(tmp_path, master_key) -> None:
    with _client(tmp_path, master_key, "auto", "127.0.0.1", "http://127.0.0.1:8095") as client:
        cookie, _ = _login_cookie(client)
        assert cookie.startswith("vp_session=")


@pytest.mark.parametrize("peer", [LAN_IP, "10.0.0.9", "testclient"])
def test_auto_non_loopback_spoofed_forwarded_https_ignored(tmp_path, master_key, peer) -> None:
    with _client(tmp_path, master_key, "auto", peer, LAN_ORIGIN) as client:
        cookie, resp = _login_cookie(client, {"X-Forwarded-Proto": "https"})
        assert cookie.startswith("vp_session=")
        assert "Secure" not in cookie
        assert "strict-transport-security" not in resp.headers


# ===== CSRF over LAN =====

def test_lan_same_origin_csrf_ok_and_cross_origin_rejected(tmp_path, master_key) -> None:
    with _client(tmp_path, master_key, "auto", LAN_IP, LAN_ORIGIN) as client:
        resp = client.post(
            "/api/auth/login",
            json=LOGIN,
            headers={"Origin": LAN_ORIGIN, "Referer": LAN_ORIGIN + "/"},
        )
        assert resp.status_code == 200, resp.text
        csrf = resp.json()["csrf_token"]

        ok = client.post(
            "/api/collections",
            json={"name": "lan"},
            headers={"X-CSRF-Token": csrf, "Origin": LAN_ORIGIN, "Referer": LAN_ORIGIN + "/"},
        )
        assert ok.status_code == 201, ok.text

        # Cross-origin page cannot read the CSRF token; without it -> 403.
        forged = client.post(
            "/api/collections",
            json={"name": "evil"},
            headers={"Origin": "http://evil.example", "Referer": "http://evil.example/"},
        )
        assert forged.status_code == 403
        wrong = client.post(
            "/api/collections",
            json={"name": "evil"},
            headers={"X-CSRF-Token": "wrong", "Origin": "http://evil.example"},
        )
        assert wrong.status_code == 403

        out = client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf, "Origin": LAN_ORIGIN})
        assert out.status_code == 200
        assert out.headers.get("set-cookie", "").startswith("vp_session=")
        assert client.get("/api/auth/me").status_code == 401


def test_uvicorn_factory_entry_still_exists() -> None:
    from app.main import app_factory

    assert callable(app_factory)
