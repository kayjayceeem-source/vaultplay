"""v1.7.2 first load: media keyset pages, sort-date index, stored people counts."""
from __future__ import annotations

import uuid

from app.db import db_conn
from tests.conftest import login_client

NOW = "2026-12-01T00:00:00+00:00"


def _seed(db, owner, n):
    ids = []
    with db_conn(db) as con:
        for i in range(n):
            mid = f"m{i:04d}-" + uuid.uuid4().hex[:8]
            day = 1 + (i % 27)
            ts = f"2026-11-{day:02d}T{i % 24:02d}:00:00+00:00"
            con.execute(
                "INSERT INTO media_items (id, owner_id, title, mime_type, width, height, duration_sec, plain_size, "
                "video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at, taken_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'v', 't', 'p', ?, ?, ?)",
                (mid, owner, f"item {i % 50}", "video/mp4" if i % 3 else "image/jpeg",
                 640 if i % 2 else 360, 360 if i % 2 else 640, float(i % 90), 1000 * (i % 70),
                 NOW, ts, ts if i % 4 else None),
            )
            ids.append(mid)
    return ids


def test_legacy_callers_without_paged_still_get_full_list(vp_env):
    client = vp_env["client"]
    login_client(client)
    _seed(vp_env["settings"].db_path, vp_env["user_id"], 300)
    full = client.get("/api/v1/media?limit=5").json()
    assert len(full["items"]) == 300
    assert "next_cursor" not in full


def test_paged_list_walks_every_sort_in_the_same_order(vp_env):
    client = vp_env["client"]
    login_client(client)
    _seed(vp_env["settings"].db_path, vp_env["user_id"], 300)
    for sort in ["newest", "oldest", "title", "size", "size_asc", "duration", "duration_asc"]:
        full = [it["id"] for it in client.get(f"/api/v1/media?sort={sort}").json()["items"]]
        got, cursor, pages = [], None, 0
        while True:
            params = {"sort": sort, "paged": 1, "limit": 40}
            if cursor:
                params["cursor"] = cursor
            page = client.get("/api/v1/media", params=params).json()
            pages += 1
            if cursor:
                assert page["matched_total"] is None
                assert page["date_counts"] is None
            else:
                assert page["matched_total"] == 300
            assert len(page["items"]) <= 40
            got += [it["id"] for it in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        assert pages == 8
        assert len(got) == len(set(got)) == 300
        assert set(got) == set(full)
        if sort in ("newest", "oldest", "title"):
            assert got == full, sort


def test_paged_filters_and_bad_cursor(vp_env):
    client = vp_env["client"]
    login_client(client)
    _seed(vp_env["settings"].db_path, vp_env["user_id"], 120)
    photos = client.get("/api/v1/media", params={"paged": 1, "limit": 500, "kinds": "photo"}).json()
    assert photos["matched_total"] == 40
    assert len(photos["items"]) == 40
    assert photos["next_cursor"] is None
    assert sum(photos["date_counts"].values()) == 40
    assert client.get("/api/v1/media", params={"paged": 1, "cursor": "@@bad"}).status_code == 422
    first = client.get("/api/v1/media", params={"paged": 1, "limit": 10, "sort": "newest"}).json()
    wrong = client.get("/api/v1/media", params={"paged": 1, "limit": 10, "sort": "oldest", "cursor": first["next_cursor"]})
    assert wrong.status_code == 422


def test_sort_date_index_exists_and_serves_newest_page(vp_env):
    db = vp_env["settings"].db_path
    _seed(db, vp_env["user_id"], 50)
    with db_conn(db) as con:
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert "idx_media_owner_del_sortdate" in names
        plan = " ".join(
            str(r[3]) for r in con.execute(
                "EXPLAIN QUERY PLAN SELECT m.id FROM media_items m WHERE m.owner_id = ? AND m.deleted_at IS NULL "
                "ORDER BY COALESCE(NULLIF(m.taken_at, ''), m.ingested_at) DESC, m.ingested_at DESC, m.id DESC LIMIT 121",
                (vp_env["user_id"],),
            )
        )
    assert "idx_media_owner_del_sortdate" in plan
    assert "TEMP B-TREE" not in plan


def _people(db, owner, n_people, faces_each):
    out = []
    with db_conn(db) as con:
        media = _seed(db, owner, 6)
        for i in range(n_people):
            pid = uuid.uuid4().hex
            con.execute(
                "INSERT INTO people (id, owner_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (pid, owner, f"P{i}" if i % 2 == 0 else "", NOW, NOW),
            )
            for k in range(faces_each):
                con.execute(
                    "INSERT INTO media_faces (id, media_id, owner_id, person_id, bbox_x, bbox_y, bbox_w, bbox_h, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 0, 0, 1, 1, ?, ?)",
                    (uuid.uuid4().hex, media[(i + k) % len(media)], owner, pid, NOW, NOW),
                )
            out.append(pid)
    return out, media


def _counts(payload):
    return {p["id"]: (p["media_count"], p["face_count"]) for p in payload["named"] + payload["unnamed"]}


def test_people_counts_are_stored_and_invalidated(vp_env):
    client = vp_env["client"]
    login_client(client)
    db = vp_env["settings"].db_path
    people, media = _people(db, vp_env["user_id"], 8, 3)
    before = _counts(client.get("/api/people").json())
    assert len(before) == 8
    with db_conn(db) as con:
        stored = {r[0]: (r[1], r[2]) for r in con.execute("SELECT person_id, media_count, face_count FROM people_list_counts")}
    assert stored == before

    # Trash one media item: counts of people on it must drop.
    with db_conn(db) as con:
        con.execute("UPDATE media_items SET deleted_at = ? WHERE id = ?", (NOW, media[0]))
        dirty = con.execute("SELECT COUNT(*) FROM people_list_counts WHERE dirty = 1").fetchone()[0]
    assert dirty > 0
    after = _counts(client.get("/api/people").json())
    with db_conn(db) as con:
        expected = {}
        for pid in people:
            row = con.execute(
                "SELECT COUNT(DISTINCT CASE WHEN m.deleted_at IS NULL THEN f.media_id END), "
                "COUNT(CASE WHEN m.deleted_at IS NULL THEN f.id END) FROM media_faces f "
                "JOIN media_items m ON m.id = f.media_id WHERE f.person_id = ?",
                (pid,),
            ).fetchone()
            expected[pid] = (row[0], row[1])
    for pid, val in after.items():
        assert val == expected[pid]
    assert after != before

    # Restore it: counts come back.
    with db_conn(db) as con:
        con.execute("UPDATE media_items SET deleted_at = NULL WHERE id = ?", (media[0],))
    assert _counts(client.get("/api/people").json()) == before


def test_people_optional_paging(vp_env):
    client = vp_env["client"]
    login_client(client)
    _people(vp_env["settings"].db_path, vp_env["user_id"], 10, 3)
    full = client.get("/api/people").json()
    order = [p["id"] for p in full["named"]] + [p["id"] for p in full["unnamed"]]
    got = []
    offset = 0
    while True:
        page = client.get("/api/people", params={"limit": 3, "offset": offset}).json()
        got += [p["id"] for p in page["named"]] + [p["id"] for p in page["unnamed"]]
        assert page["named_total"] == len(full["named"])
        offset += 3
        if not page["has_more"]:
            break
    assert got == order
