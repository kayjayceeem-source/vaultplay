"""Authentication, CSRF, lockout, and zero-leak 401 tests."""

from __future__ import annotations

from pathlib import Path

from tests.conftest import login_client


def test_healthz_minimal_and_security_headers(vp_env) -> None:
    client = vp_env["client"]
    resp = client.get("/healthz")
    assert resp.status_code == 200
    expected = (Path(__file__).resolve().parent.parent / "VERSION").read_text().strip()
    assert resp.json() == {"ok": True, "version": expected}
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert "default-src 'self'" in resp.headers["content-security-policy"]


def test_unauthenticated_401_on_all_protected_routes(vp_env) -> None:
    client = vp_env["client"]
    protected_gets = [
        "/api/auth/me",
        "/api/media",
        "/api/media/nonexistent",
        "/api/media/nonexistent/stream",
        "/api/media/nonexistent/thumb",
        "/api/media/nonexistent/preview",
        "/api/media/nonexistent/progress",
        "/api/history",
        "/api/collections",
        "/api/channels",
        "/api/tags",
        "/api/ingest/jobs",
    ]
    for path in protected_gets:
        r = client.get(path)
        assert r.status_code == 401, f"GET {path} returned {r.status_code}"

    protected_posts = [
        ("/api/auth/logout", {}),
        ("/api/collections", {"name": "Test"}),
        ("/api/ingest/scan", {}),
        ("/api/ingest/jobs/abc/retry", {}),
    ]
    for path, body in protected_posts:
        r = client.post(path, json=body)
        assert r.status_code == 401, f"POST {path} returned {r.status_code}"


def test_csrf_required_and_logout_invalidates_session(vp_env) -> None:
    client = vp_env["client"]
    csrf = login_client(client)

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["user"]["username"] == "kayjaycee"

    # Mutating without CSRF -> 403
    r_no_csrf = client.post("/api/collections", json={"name": "NoCSRF"})
    assert r_no_csrf.status_code == 403

    # Mutating with wrong CSRF -> 403
    r_bad_csrf = client.post(
        "/api/collections",
        json={"name": "BadCSRF"},
        headers={"X-CSRF-Token": "wrong-token"},
    )
    assert r_bad_csrf.status_code == 403

    # Mutating with valid CSRF -> 201
    r_ok = client.post(
        "/api/collections",
        json={"name": "GoodCSRF"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_ok.status_code == 201

    # Logout requires CSRF too
    assert client.post("/api/auth/logout").status_code == 403
    assert client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200

    # Session is now dead
    assert client.get("/api/auth/me").status_code == 401


def test_failed_login_lockout_429(vp_env) -> None:
    client = vp_env["client"]
    for _ in range(5):
        r = client.post("/api/auth/login", json={"username": "kayjaycee", "password": "WrongPassword!"})
        assert r.status_code == 401

    # 6th attempt is locked out even with the real password
    r_locked = client.post("/api/auth/login", json={"username": "kayjaycee", "password": "VaultPass123!"})
    assert r_locked.status_code == 429


def test_cli_init_key_and_user_management(tmp_path) -> None:
    import io
    import os
    import stat
    from app import cli

    key_out = tmp_path / "master.key"
    assert cli.main(["init-key", "--out", str(key_out)]) == 0
    assert stat.S_IMODE(os.stat(key_out).st_mode) == 0o600
    # Refuses overwrite without --force
    assert cli.main(["init-key", "--out", str(key_out)]) == 1

    db_file = tmp_path / "cli.db"
    orig_stdin = cli.sys.stdin
    try:
        cli.sys.stdin = io.StringIO("CliSecretPass123!\n")
        assert cli.main(["create-user", "--username", "admin1", "--admin", "--db", str(db_file)]) == 0
    finally:
        cli.sys.stdin = orig_stdin
    assert cli.main(["list-users", "--db", str(db_file)]) == 0
