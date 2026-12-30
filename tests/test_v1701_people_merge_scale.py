import math
import time
import uuid

import pytest

import numpy as np

from app import face_engine
from app.auth import create_user
from app.db import db_conn


def _seed(db_path, owner_id, n=5200):
    now = "2026-12-30T00:00:00"
    rng = np.random.default_rng(7)
    media_id = uuid.uuid4().hex
    with db_conn(db_path) as con:
        con.execute(
            "INSERT INTO media_items (id, owner_id, title, video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at) "
            "VALUES (?, ?, 'seed', 'v', 't', 'p', ?, ?)",
            (media_id, owner_id, now, now),
        )
        for i in range(n):
            pid = uuid.uuid4().hex
            name = f"person {i}" if i % 20 == 0 else ""
            con.execute(
                "INSERT INTO people (id, owner_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (pid, owner_id, name, now, now),
            )
            faces = 3 if i % 3 == 0 else 1
            for _ in range(faces):
                vec = rng.normal(size=32)
                con.execute(
                    "INSERT INTO media_faces (id, media_id, owner_id, person_id, bbox_x, bbox_y, bbox_w, bbox_h, embedding, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 0, 0, 1, 1, ?, ?, ?)",
                    (uuid.uuid4().hex, media_id, owner_id, pid, face_engine.pack_embedding(vec), now, now),
                )


def test_merge_suggestions_large_people_set_is_fast(vp_env):
    _seed(vp_env["settings"].db_path, vp_env["user_id"])
    start = time.perf_counter()
    out = face_engine.find_merge_suggestions(vp_env["settings"].db_path, vp_env["user_id"], max_distance=0.5)
    elapsed = time.perf_counter() - start
    assert isinstance(out, list)
    assert elapsed < 4.0, elapsed


@pytest.mark.parametrize("limit", [0, 1, 6, 10])
def test_merge_suggestions_keeps_closest_and_stable_ties_for_one_owner(vp_env, limit):
    db_path = vp_env["settings"].db_path
    owner = vp_env["user_id"]
    other = create_user(db_path, "other-merge-user", "AnotherMockPass123!", is_admin=False)
    now = "2026-12-30T00:00:00"

    with db_conn(db_path) as con:
        def add_group(user, prefix, vectors):
            media = uuid.uuid4().hex
            con.execute(
                "INSERT INTO media_items (id, owner_id, title, video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at) "
                "VALUES (?, ?, 'seed', 'v', 't', 'p', ?, ?)",
                (media, user, now, now),
            )
            for i, vec in enumerate(vectors):
                pid = f"{prefix}-{i:03d}"
                con.execute(
                    "INSERT INTO people (id, owner_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (pid, user, "", now, now),
                )
                for _ in range(3):
                    con.execute(
                        "INSERT INTO media_faces (id, media_id, owner_id, person_id, bbox_x, bbox_y, bbox_w, bbox_h, embedding, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, 0, 0, 1, 1, ?, ?, ?)",
                        (uuid.uuid4().hex, media, user, pid, face_engine.pack_embedding(vec), now, now),
                    )

        vectors = [[math.cos(0.04 * i), math.sin(0.04 * i), 0.0, 0.0] for i in range(70)]
        vectors += [[0.0, 0.0, 1.0, 0.0], [0.0, 0.0, 1.0, 0.0]]
        vectors += [[1.0, 0.0], [0.9, 0.2]]
        add_group(owner, "own", vectors)
        add_group(other, "other", vectors[:3])

    from app import people_suggestions
    people_suggestions.full_build(db_path, owner, 0.5)
    actual = face_engine.find_merge_suggestions(db_path, owner, max_distance=0.5, limit=limit)
    everyone = face_engine.find_merge_suggestions(db_path, owner, max_distance=0.5, limit=100000)
    assert len(everyone) > 1024
    assert actual == everyone[:limit]
    assert {everyone[0]["target_id"], everyone[0]["source_id"]} == {"own-070", "own-071"}
    assert everyone[0]["distance"] == 0.0
    assert all(
        item["target_id"].startswith("own-") and item["source_id"].startswith("own-")
        for item in everyone
    )


def test_merge_suggestions_identical_people_keep_listing_order(vp_env):
    db_path = vp_env["settings"].db_path
    owner = vp_env["user_id"]
    now = "2026-12-30T00:00:00"
    media = uuid.uuid4().hex
    emb = face_engine.pack_embedding(np.array([1.0, 0.0]))
    with db_conn(db_path) as con:
        con.execute(
            "INSERT INTO media_items (id, owner_id, title, video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at) "
            "VALUES (?, ?, 'seed', 'v', 't', 'p', ?, ?)",
            (media, owner, now, now),
        )
        for i in range(60):
            pid = f"same-{i:03d}"
            con.execute(
                "INSERT INTO people (id, owner_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (pid, owner, "Named" if i == 2 else "", now, now),
            )
            for _ in range(3):
                con.execute(
                    "INSERT INTO media_faces (id, media_id, owner_id, person_id, bbox_x, bbox_y, bbox_w, bbox_h, embedding, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 0, 0, 1, 1, ?, ?, ?)",
                    (uuid.uuid4().hex, media, owner, pid, emb, now, now),
                )
        order = [
            r["id"] for r in con.execute(
                "SELECT DISTINCT p.id FROM people p "
                "JOIN media_faces f ON f.person_id = p.id AND f.owner_id = p.owner_id "
                "JOIN media_items m ON m.id = f.media_id AND m.owner_id = p.owner_id AND m.deleted_at IS NULL "
                "WHERE p.owner_id = ? AND p.is_hidden = 0 AND f.embedding IS NOT NULL",
                (owner,),
            )
        ]

    expected = []
    for i in range(len(order)):
        for j in range(i + 1, len(order)):
            a, b = order[i], order[j]
            expected.append({a, b})
    from app import people_suggestions
    people_suggestions.full_build(db_path, owner, 0.5)
    actual = face_engine.find_merge_suggestions(db_path, owner, limit=6)
    assert [{item["target_id"], item["source_id"]} for item in actual] == expected[:6]
    assert face_engine.find_merge_suggestions(db_path, 999999) == []
