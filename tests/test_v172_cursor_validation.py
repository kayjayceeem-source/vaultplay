import base64
import json

import pytest

from tests.conftest import login_client
from test_v172_firstload_paging import _seed


def _cursor(k):
    raw = json.dumps({"s": "newest", "k": k, "id": "m1"}).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.parametrize("k", [
    {},
    {"a": 1, "b": 2},
    "ab",
    None,
    [{"x": 1}, "2026-12-01"],
    [[], "2026-12-01"],
    ["2026-12-01", {"x": 1}],
    [True, "2026-12-01"],
    [2 ** 80, "2026-12-01"],
])
def test_cursor_with_invalid_key_types_returns_422(vp_env, k):
    client = vp_env["client"]
    login_client(client)
    response = client.get("/api/v1/media", params={"paged": 1, "cursor": _cursor(k)})
    assert response.status_code == 422, response.text


def test_cursor_with_valid_scalar_keys_still_pages(vp_env):
    client = vp_env["client"]
    login_client(client)
    _seed(vp_env["settings"].db_path, vp_env["user_id"], 5)
    for sort in ["newest", "title", "size", "aspect"]:
        first = client.get("/api/v1/media", params={"paged": 1, "limit": 2, "sort": sort})
        assert first.status_code == 200
        second = client.get("/api/v1/media", params={
            "paged": 1, "limit": 2, "sort": sort, "cursor": first.json()["next_cursor"]
        })
        assert second.status_code == 200
        assert len(second.json()["items"]) == 2
