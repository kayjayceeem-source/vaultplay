"""v1.7.1 behavior tests: stored People merge suggestions and invalidation (mock DB only)."""

import time
import uuid

import numpy as np
import pytest

from app import face_engine
from app.db import db_conn
from app.people_suggestions import refresh_dirty_centroids

NOW = "2026-12-30T00:00:00"


def _add_media(con, owner, deleted=False):
    mid = uuid.uuid4().hex
    con.execute(
        "INSERT INTO media_items (id, owner_id, title, video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at, deleted_at) "
        "VALUES (?, ?, 'seed', 'v', 't', 'p', ?, ?, ?)",
        (mid, owner, NOW, NOW, NOW if deleted else None),
    )
    return mid


def _add_person(con, owner, name="", hidden=0):
    pid = uuid.uuid4().hex
    con.execute(
        "INSERT INTO people (id, owner_id, name, is_hidden, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (pid, owner, name, hidden, NOW, NOW),
    )
    return pid


def _add_face(con, owner, media, person, vec):
    fid = uuid.uuid4().hex
    con.execute(
        "INSERT INTO media_faces (id, media_id, owner_id, person_id, bbox_x, bbox_y, bbox_w, bbox_h, embedding, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 0, 0, 1, 1, ?, ?, ?)",
        (fid, media, owner, person, face_engine.pack_embedding(vec), NOW, NOW),
    )
    return fid


def _near(base, rng, scale=0.05):
    v = base + rng.normal(size=base.shape) * scale
    return v / np.linalg.norm(v)


class World:
    def __init__(self, db, owner, n=40, seed=3):
        self.db = db
        self.owner = owner
        rng = np.random.default_rng(seed)
        self.people = []
        self.faces = {}
        with db_conn(db) as con:
            self.media = [_add_media(con, owner) for _ in range(3)]
            base = rng.normal(size=32)
            base /= np.linalg.norm(base)
            for i in range(n):
                pid = _add_person(con, owner, name=f"P{i}" if i % 5 == 0 else "")
                self.people.append(pid)
                # Half the people are close to one base vector so suggestions exist.
                vec = _near(base, rng) if i % 2 == 0 else rng.normal(size=32)
                self.faces[pid] = [_add_face(con, owner, self.media[i % 3], pid, vec) for _ in range(3)]

    def stored(self, **kw):
        import time
        from app.people_suggestions import CACHE_FORMAT  # noqa: F401
        md = float(kw.get("max_distance", 0.5))
        out = face_engine.find_merge_suggestions(self.db, self.owner, max_distance=0.5, limit=50, **kw)
        # The first full build runs in the background; wait until it is stored.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with db_conn(self.db) as con:
                row = con.execute(
                    "SELECT built_format, built_max_distance FROM people_suggestion_state WHERE owner_id = ?",
                    (self.owner,),
                ).fetchone()
            if row is not None and int(row["built_format"]) == 2 and row["built_max_distance"] is not None and float(row["built_max_distance"]) == md:
                break
            time.sleep(0.02)
        return face_engine.find_merge_suggestions(self.db, self.owner, max_distance=0.5, limit=50, **kw)

    def reference(self):
        return face_engine.compute_merge_suggestions_uncached(self.db, self.owner, max_distance=0.5, limit=50)

    def state(self):
        with db_conn(self.db) as con:
            row = con.execute(
                "SELECT data_version, built_version FROM people_suggestion_state WHERE owner_id = ?", (self.owner,)
            ).fetchone()
            dirty = con.execute(
                "SELECT COUNT(*) FROM people_centroids WHERE owner_id = ? AND dirty = 1", (self.owner,)
            ).fetchone()[0]
        return (None if row is None else (row[0], row[1]), dirty)


@pytest.fixture()
def world(vp_env):
    return World(vp_env["settings"].db_path, vp_env["user_id"])


def _assert_same(world):
    assert world.stored() == world.reference()


def test_equivalence_and_clean_read_does_not_rebuild(world):
    first = world.stored()
    assert first == world.reference()
    assert len(first) > 0
    # Pair rows and built_version are persisted about 1s after the request.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        (dv, bv), dirty = world.state()
        if dv == bv and dirty == 0:
            break
        time.sleep(0.05)
    (dv, bv), dirty = world.state()
    assert dv == bv and dirty == 0
    with db_conn(world.db) as con:
        built = con.execute("SELECT built_at FROM people_suggestion_state WHERE owner_id = ?", (world.owner,)).fetchone()[0]
    assert world.stored() == first
    with db_conn(world.db) as con:
        again = con.execute("SELECT built_at FROM people_suggestion_state WHERE owner_id = ?", (world.owner,)).fetchone()[0]
    assert built == again


def _mutate_and_check(world, sql, params):
    world.stored()
    before = world.state()[0][0]
    with db_conn(world.db) as con:
        con.execute(sql, params)
    after = world.state()[0][0]
    assert after > before, "write path did not invalidate stored suggestions"
    _assert_same(world)


def test_invalidate_face_assigned_moved_unassigned(world):
    a, b = world.people[1], world.people[3]
    fid = world.faces[a][0]
    _mutate_and_check(world, "UPDATE media_faces SET person_id = ? WHERE id = ?", (b, fid))
    _mutate_and_check(world, "UPDATE media_faces SET person_id = NULL WHERE id = ?", (fid,))
    _mutate_and_check(world, "UPDATE media_faces SET person_id = ? WHERE id = ?", (a, fid))


def test_invalidate_new_face_from_scan(world):
    rng = np.random.default_rng(9)
    world.stored()
    before = world.state()[0][0]
    with db_conn(world.db) as con:
        _add_face(con, world.owner, world.media[0], world.people[2], rng.normal(size=32))
    assert world.state()[0][0] > before
    _assert_same(world)


def test_invalidate_merge_and_merged_pair_disappears(world):
    sugg = world.stored()
    pair = sugg[0]
    t, s = pair["target_id"], pair["source_id"]
    face_engine.merge_people(world.db, world.owner, t, [s])
    after = world.stored()
    assert all(s not in (x["target_id"], x["source_id"]) for x in after)
    assert all(not ({x["target_id"], x["source_id"]} == {t, s}) for x in after)
    _assert_same(world)


def test_invalidate_rename_changes_order(world):
    _mutate_and_check(world, "UPDATE people SET name = 'Zed' WHERE id = ?", (world.people[1],))
    _mutate_and_check(world, "UPDATE people SET name = '' WHERE id = ?", (world.people[0],))


def test_invalidate_hide_unhide_and_hidden_never_reappears(world):
    sugg = world.stored()
    pid = sugg[0]["source_id"]
    _mutate_and_check(world, "UPDATE people SET is_hidden = 1 WHERE id = ?", (pid,))
    assert all(pid not in (x["target_id"], x["source_id"]) for x in world.stored())
    _mutate_and_check(world, "UPDATE people SET is_hidden = 0 WHERE id = ?", (pid,))


def test_invalidate_person_delete(world):
    pid = world.people[4]
    world.stored()
    before = world.state()[0][0]
    with db_conn(world.db) as con:
        con.execute("UPDATE media_faces SET person_id = NULL WHERE person_id = ?", (pid,))
        con.execute("DELETE FROM people WHERE id = ?", (pid,))
    assert world.state()[0][0] > before
    assert all(pid not in (x["target_id"], x["source_id"]) for x in world.stored())
    _assert_same(world)


def test_invalidate_media_trash_restore_and_permanent_delete(world):
    m = world.media[1]
    _mutate_and_check(world, "UPDATE media_items SET deleted_at = ? WHERE id = ?", (NOW, m))
    _mutate_and_check(world, "UPDATE media_items SET deleted_at = NULL WHERE id = ?", (m,))
    world.stored()
    before = world.state()[0][0]
    with db_conn(world.db) as con:
        con.execute("DELETE FROM media_faces WHERE media_id = ?", (m,))
        con.execute("DELETE FROM media_items WHERE id = ?", (m,))
    assert world.state()[0][0] > before
    _assert_same(world)


def test_invalidate_media_row_delete_cascades_faces(world):
    m = world.media[2]
    world.stored()
    before = world.state()[0][0]
    with db_conn(world.db) as con:
        con.execute("DELETE FROM media_items WHERE id = ?", (m,))
    assert world.state()[0][0] > before
    _assert_same(world)


def test_invalidate_owner_face_reset(world):
    world.stored()
    before = world.state()[0][0]
    with db_conn(world.db) as con:
        face_engine.purge_owner_faces_in_tx(con, world.owner)
    assert world.state()[0][0] > before
    assert world.stored() == []


def test_min_visible_faces_hides_small_people_from_suggestions(world):
    with db_conn(world.db) as con:
        # Leave person 0 with one visible face.
        for fid in world.faces[world.people[0]][1:]:
            con.execute("DELETE FROM media_faces WHERE id = ?", (fid,))
    pid = world.people[0]
    full = world.stored()
    filtered = world.stored(min_visible_faces=3)
    assert all(pid not in (x["target_id"], x["source_id"]) for x in filtered)
    assert len(filtered) <= len(full)


def test_max_distance_change_rebuilds(world):
    world.stored()
    face_engine.find_merge_suggestions(world.db, world.owner, max_distance=0.3, limit=50)
    deadline = time.monotonic() + 10
    other = []
    while time.monotonic() < deadline:
        with db_conn(world.db) as con:
            row = con.execute(
                "SELECT built_max_distance FROM people_suggestion_state WHERE owner_id = ?",
                (world.owner,),
            ).fetchone()
        if row is not None and row[0] is not None and float(row[0]) == 0.3:
            other = face_engine.find_merge_suggestions(world.db, world.owner, max_distance=0.3, limit=50)
            break
        time.sleep(0.05)
    ref = face_engine.compute_merge_suggestions_uncached(world.db, world.owner, max_distance=0.3, limit=50)
    assert other == ref
