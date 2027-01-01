from contextlib import contextmanager

from app import routes_media
from tests.conftest import login_client
from tests.test_v172_firstload_paging import _seed


def test_cursor_pages_skip_counts_and_new_first_page_recounts(vp_env, monkeypatch):
    client = vp_env["client"]
    login_client(client)
    db = vp_env["settings"].db_path
    _seed(db, vp_env["user_id"], 25)

    queries = []
    original = routes_media.db_conn

    @contextmanager
    def traced(path):
        with original(path) as con:
            con.set_trace_callback(queries.append)
            try:
                yield con
            finally:
                con.set_trace_callback(None)

    monkeypatch.setattr(routes_media, "db_conn", traced)

    def counts():
        return [
            q for q in queries
            if "COUNT(*) FROM media_items" in q
            or "AS d FROM media_items" in q
            or "AS trash_count" in q
        ]

    first = client.get("/api/v1/media", params={"paged": 1, "limit": 10})
    assert first.status_code == 200
    first = first.json()
    assert first["matched_total"] == 25
    assert sum(first["date_counts"].values()) == 25
    assert len(counts()) == 3

    queries.clear()
    second = client.get("/api/v1/media", params={"cursor": first["next_cursor"], "limit": 10})
    assert second.status_code == 200
    second = second.json()
    assert len(second["items"]) == 10
    assert not {i["id"] for i in first["items"]} & {i["id"] for i in second["items"]}
    assert counts() == []
    for key in ("matched_total", "date_counts", "trash_count", "edited_count"):
        assert second[key] is None

    _seed(db, vp_env["user_id"], 1)
    refreshed = client.get("/api/v1/media", params={"paged": 1, "limit": 10}).json()
    assert refreshed["matched_total"] == 26
    assert sum(refreshed["date_counts"].values()) == 26

    legacy = client.get("/api/v1/media").json()
    assert len(legacy["items"]) == 26
    assert legacy["trash_count"] == 0
    assert legacy["edited_count"] == 0
