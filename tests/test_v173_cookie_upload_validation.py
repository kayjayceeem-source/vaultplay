"""Cookie uploads must contain at least one cookie and preserve existing cookies otherwise."""
import pytest

from app.crypto import decrypt_all
from app.downloader_options import user_cookies_path
from tests.conftest import login_client


def upload(env, headers, content: bytes):
    return env["client"].post(
        "/api/downloads/cookies",
        files={"file": ("cookies.txt", content, "text/plain")},
        headers=headers,
    )


def stored(env) -> bytes:
    path = user_cookies_path(env["settings"], env["user_id"])
    return decrypt_all(path, env["master_key"], env["user_id"], f"cookies-{env['user_id']}")


INSTAGRAM = b".instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tsynthetic-instagram\n"
YOUTUBE = b".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tsynthetic-youtube\n"


@pytest.mark.parametrize("prefix", [
    b"",
    b"# Netscape HTTP Cookie File\n",
    b"# HTTP Cookie File\n",
])
def test_single_cookie_line_is_saved(vp_env, prefix):
    headers = {"X-CSRF-Token": login_client(vp_env["client"])}
    content = prefix + INSTAGRAM
    response = upload(vp_env, headers, content)
    assert response.status_code == 200, response.text
    assert response.json()["has_cookies"] is True
    assert stored(vp_env) == content


def test_httponly_cookie_line_is_saved(vp_env):
    headers = {"X-CSRF-Token": login_client(vp_env["client"])}
    content = b"# Netscape HTTP Cookie File\n#HttpOnly_" + INSTAGRAM
    assert upload(vp_env, headers, content).status_code == 200
    assert stored(vp_env) == content


@pytest.mark.parametrize("content", [
    b"# Netscape HTTP Cookie File\n",
    b"# Netscape HTTP Cookie File\n# only a comment\n\n",
    b"# Netscape HTTP Cookie File\nthis is not a cookie\n",
    b"# Netscape HTTP Cookie File\n\tTRUE\t/\tTRUE\t2147483647\tsid\tvalue\n",
])
def test_upload_without_cookie_lines_keeps_existing_cookies(vp_env, content):
    headers = {"X-CSRF-Token": login_client(vp_env["client"])}
    assert upload(vp_env, headers, YOUTUBE).status_code == 200
    path = user_cookies_path(vp_env["settings"], vp_env["user_id"])
    before = path.read_bytes()

    response = upload(vp_env, headers, content)
    assert response.status_code == 400
    assert "쿠키가 없습니다" in response.json()["detail"]
    assert path.read_bytes() == before
    assert stored(vp_env) == YOUTUBE


def test_header_only_upload_does_not_create_cookies(vp_env):
    headers = {"X-CSRF-Token": login_client(vp_env["client"])}
    response = upload(vp_env, headers, b"# Netscape HTTP Cookie File\n")
    assert response.status_code == 400
    assert not user_cookies_path(vp_env["settings"], vp_env["user_id"]).exists()
