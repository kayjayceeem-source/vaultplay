import time
import uuid

import numpy as np

from app import face_engine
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
