"""Admin API responses are never stored by browsers or intermediary caches."""
from fastapi.testclient import TestClient

from app.auth import create_user
from tests.conftest import login_client


def assert_no_store(response, expected):
    assert response.status_code == expected, (response.request.method, response.request.url.path, response.status_code)
    assert response.headers.get("cache-control") == "no-store", (
        response.request.method, response.request.url.path, response.status_code, response.headers.get("cache-control")
    )


def test_admin_responses_are_no_store_for_every_access_level(vp_env):
    app = vp_env["app"]
    db = vp_env["settings"].db_path
    create_user(db, "regular", vp_env["password"], is_admin=False)
    paths = ["/api/admin/counts", "/api/admin/overview", "/api/admin/settings/concurrency"]

    with TestClient(app) as anonymous:
        for path in paths:
            assert_no_store(anonymous.get(path), 401)

    with TestClient(app) as regular:
        login_client(regular, "regular", vp_env["password"])
        for path in paths:
            assert_no_store(regular.get(path), 403)

    with TestClient(app) as admin:
        login_client(admin)
        for path in paths:
            assert_no_store(admin.get(path), 200)
        assert_no_store(admin.patch("/api/admin/settings", json={}), 403)  # missing CSRF token
        assert_no_store(admin.get("/api/admin/does-not-exist"), 404)

        app.state.vault_locked = True
        try:
            locked = admin.get("/api/admin/counts")
            assert locked.status_code == 503
            assert locked.headers.get("cache-control") == "no-store"
        finally:
            app.state.vault_locked = False


def test_unhandled_admin_500_is_no_store(vp_env, monkeypatch):
    from app.stores import admin_store

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic unhandled error")

    with TestClient(vp_env["app"], raise_server_exceptions=False) as client:
        login_client(client)
        monkeypatch.setattr(admin_store, "db_conn", fail)
        response = client.get("/api/admin/counts")
        assert_no_store(response, 500)
        assert response.text == "Internal Server Error"

        # Other endpoints keep the same generic error response.
        app = vp_env["app"]

        @app.get("/api/test-unhandled")
        def other_failure():
            raise RuntimeError("synthetic unhandled error")

        other = client.get("/api/test-unhandled")
        assert other.status_code == 500
        assert other.text == "Internal Server Error"
