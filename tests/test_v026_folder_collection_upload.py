"""v0.2.6: automatic "업로드" collection, collection-as-folder uploads, rename validation."""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image

from app.auth import create_user
from app.db import db_conn, init_db
from app.upload_collections import UPLOAD_COLLECTION_NAME
from tests.conftest import login_client, make_synthetic_video

UPLOAD = "/api/v1/media/upload"


def _video_bytes(tmp_path: Path, name: str, freq: int = 440) -> bytes:
    p = make_synthetic_video(tmp_path / name, duration_sec=2, freq=freq)
    return p.read_bytes()


def _image_bytes(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 200), color).save(buf, format="PNG")
    return buf.getvalue()


def _upload(client, csrf, name, data, **params):
    return client.post(
        UPLOAD,
        files={"file": (name, data, "application/octet-stream")},
        params=params,
        headers={"X-CSRF-Token": csrf},
    )


def _collections(client) -> list[dict]:
    r = client.get("/api/collections")
    assert r.status_code == 200, r.text
    return r.json()["items"]


def _by_name(client, name) -> list[dict]:
    return [c for c in _collections(client) if c["name"] == name]


def _create_collection(client, csrf, name) -> str:
    r = client.post("/api/collections", json={"name": name}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_upload_video_and_image_create_and_reuse_uploads_collection(vp_env, tmp_path):
    client = vp_env["client"]
    csrf = login_client(client)
    r1 = _upload(client, csrf, "clip-a.mp4", _video_bytes(tmp_path, "a.mp4"))
    assert r1.status_code == 201, r1.text
    body = r1.json()
    ups = _by_name(client, UPLOAD_COLLECTION_NAME)
    assert len(ups) == 1
    assert body["item"]["id"] in ups[0]["media_ids"]
    assert body["target_collection"] is None

    r2 = _upload(client, csrf, "photo-a.png", _image_bytes((200, 40, 40)))
    assert r2.status_code == 201, r2.text
    ups = _by_name(client, UPLOAD_COLLECTION_NAME)
    assert len(ups) == 1
    assert r2.json()["item"]["id"] in ups[0]["media_ids"]
    assert ups[0]["item_count"] == 2
    assert ups[0]["id"] in r2.json()["item"]["collection_ids"]


def _insert_legacy_upload(db: Path, owner: int, mid: str, channel: str, deleted: str | None = None):
    with db_conn(db) as con:
        con.execute(
            "INSERT INTO media_items (id, owner_id, title, channel, video_asset_id, thumb_asset_id, "
            "preview_asset_id, source_sha256, deleted_at, created_at, ingested_at) "
            "VALUES (?, ?, ?, ?, 'v', 't', 'p', ?, ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            (mid, owner, mid, channel, "sha-" + mid, deleted),
        )


def test_startup_backfill_runs_once_and_does_not_resurrect(vp_env):
    db = vp_env["settings"].db_path
    uid = vp_env["user_id"]
    # Simulate a pre-v0.2.6 DB: drop the flag and add legacy rows.
    with db_conn(db) as con:
        con.execute("DELETE FROM schema_meta WHERE key = 'backfilled_uploads_collection_v026'")
        con.execute("DELETE FROM collections")
    _insert_legacy_upload(db, uid, "legacy1", "직접 업로드")
    _insert_legacy_upload(db, uid, "legacy2", "직접 업로드")
    _insert_legacy_upload(db, uid, "legacytrash", "직접 업로드", deleted="2026-01-02T00:00:00Z")
    _insert_legacy_upload(db, uid, "metube1", "Some Channel")

    init_db(db)
    init_db(db)  # idempotent
    with db_conn(db) as con:
        cols = con.execute(
            "SELECT id FROM collections WHERE owner_id = ? AND name = ?", (uid, UPLOAD_COLLECTION_NAME)
        ).fetchall()
        assert len(cols) == 1
        linked = {
            r["media_id"]
            for r in con.execute(
                "SELECT media_id FROM collection_items WHERE collection_id = ?", (cols[0]["id"],)
            ).fetchall()
        }
        assert linked == {"legacy1", "legacy2"}
        # User deletes the uploads collection later.
        con.execute("DELETE FROM collections WHERE id = ?", (cols[0]["id"],))

    init_db(db)
    with db_conn(db) as con:
        n = con.execute(
            "SELECT COUNT(*) FROM collections WHERE name = ?", (UPLOAD_COLLECTION_NAME,)
        ).fetchone()[0]
        assert n == 0


def test_upload_with_collection_id_adds_to_target_and_uploads(vp_env, tmp_path):
    client = vp_env["client"]
    csrf = login_client(client)
    cid = _create_collection(client, csrf, "여행")
    r = _upload(client, csrf, "clip-b.mp4", _video_bytes(tmp_path, "b.mp4", 520), collection_id=cid)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["target_collection"] == {"id": cid, "name": "여행"}
    cols = set(body["item"]["collection_ids"])
    ups = _by_name(client, UPLOAD_COLLECTION_NAME)[0]
    assert cid in cols and ups["id"] in cols


def test_upload_with_foreign_or_missing_collection_id_is_404(vp_env, tmp_path):
    client = vp_env["client"]
    csrf = login_client(client)
    other = create_user(vp_env["settings"].db_path, "other", "OtherPass123!", is_admin=False)
    with db_conn(vp_env["settings"].db_path) as con:
        con.execute(
            "INSERT INTO collections (id, owner_id, name, created_at) VALUES ('foreign1', ?, '남의 것', 't')",
            (other,),
        )
    data = _video_bytes(tmp_path, "c.mp4", 600)
    for bad in ("foreign1", "does-not-exist", "x" * 200):
        r = _upload(client, csrf, "clip-c.mp4", data, collection_id=bad)
        assert r.status_code == 404, (bad, r.status_code, r.text)
    with db_conn(vp_env["settings"].db_path) as con:
        n = con.execute("SELECT COUNT(*) FROM media_items WHERE owner_id = ?", (vp_env["user_id"],)).fetchone()[0]
    assert n == 0
    with db_conn(vp_env["settings"].db_path) as con:
        n = con.execute("SELECT COUNT(*) FROM collection_items WHERE collection_id = 'foreign1'").fetchone()[0]
    assert n == 0


def test_upload_with_folder_name_creates_and_reuses_owner_collection(vp_env, tmp_path):
    client = vp_env["client"]
    csrf = login_client(client)
    r1 = _upload(client, csrf, "f1.mp4", _video_bytes(tmp_path, "f1.mp4", 300), folder_name="  여름여행  ")
    assert r1.status_code == 201, r1.text
    folder = _by_name(client, "여름여행")
    assert len(folder) == 1
    assert r1.json()["target_collection"]["id"] == folder[0]["id"]

    r2 = _upload(client, csrf, "f2.png", _image_bytes((10, 200, 90)), folder_name="여름여행")
    assert r2.status_code == 201, r2.text
    folder = _by_name(client, "여름여행")
    assert len(folder) == 1 and folder[0]["item_count"] == 2
    ups = _by_name(client, UPLOAD_COLLECTION_NAME)[0]
    assert ups["item_count"] == 2


def test_folder_name_invalid_or_reserved_is_ignored(vp_env, tmp_path):
    client = vp_env["client"]
    csrf = login_client(client)
    cases = ["   ", "bad\x01name", "x" * 121, "업로드"]
    for i, name in enumerate(cases):
        r = _upload(client, csrf, f"g{i}.png", _image_bytes((i * 40, 80, 120)), folder_name=name)
        assert r.status_code == 201, (repr(name), r.text)
        assert r.json()["target_collection"] is None
    names = [c["name"] for c in _collections(client)]
    assert names.count(UPLOAD_COLLECTION_NAME) == 1
    assert len(names) == 1


def test_collection_id_takes_precedence_over_folder_name(vp_env, tmp_path):
    client = vp_env["client"]
    csrf = login_client(client)
    cid = _create_collection(client, csrf, "선택")
    r = _upload(client, csrf, "p.mp4", _video_bytes(tmp_path, "p.mp4", 700), collection_id=cid, folder_name="폴더")
    assert r.status_code == 201, r.text
    assert r.json()["target_collection"]["id"] == cid
    assert _by_name(client, "폴더") == []


def test_duplicate_upload_links_existing_item_to_target(vp_env, tmp_path):
    client = vp_env["client"]
    csrf = login_client(client)
    data = _video_bytes(tmp_path, "d.mp4", 810)
    first = _upload(client, csrf, "d.mp4", data)
    assert first.status_code == 201
    mid = first.json()["item"]["id"]
    cid = _create_collection(client, csrf, "중복대상")

    dup = _upload(client, csrf, "d-again.mp4", data, collection_id=cid)
    assert dup.status_code == 200, dup.text
    body = dup.json()
    assert body["duplicate"] is True and body["media_id"] == mid
    assert body["target_collection"]["id"] == cid
    assert cid in body["item"]["collection_ids"]
    assert "중복대상" in body["detail"]

    dup2 = _upload(client, csrf, "d-again.mp4", data, folder_name="폴더중복")
    assert dup2.status_code == 200
    folder = _by_name(client, "폴더중복")[0]
    assert mid in folder["media_ids"]

    with db_conn(vp_env["settings"].db_path) as con:
        n = con.execute("SELECT COUNT(*) FROM media_items WHERE owner_id = ?", (vp_env["user_id"],)).fetchone()[0]
    assert n == 1


def test_folder_name_is_isolated_per_owner(vp_env, tmp_path):
    client = vp_env["client"]
    csrf = login_client(client)
    _upload(client, csrf, "o1.png", _image_bytes((1, 2, 3)), folder_name="공유이름")
    create_user(vp_env["settings"].db_path, "bob", "BobPass123!", is_admin=False)
    csrf2 = login_client(client, "bob", "BobPass123!")
    r = _upload(client, csrf2, "o2.png", _image_bytes((4, 5, 6)), folder_name="공유이름")
    assert r.status_code == 201, r.text
    bob_cols = _by_name(client, "공유이름")
    assert len(bob_cols) == 1
    with db_conn(vp_env["settings"].db_path) as con:
        rows = con.execute("SELECT owner_id FROM collections WHERE name = '공유이름'").fetchall()
    assert len(rows) == 2
    assert len({int(r["owner_id"]) for r in rows}) == 2
    # bob sees only his own uploads collection
    assert len(_by_name(client, UPLOAD_COLLECTION_NAME)) == 1


def test_rename_collection_validation(vp_env):
    client = vp_env["client"]
    csrf = login_client(client)
    h = {"X-CSRF-Token": csrf}
    a = _create_collection(client, csrf, "하나")
    _create_collection(client, csrf, "둘")

    ok = client.patch(f"/api/collections/{a}", json={"name": "  새이름 "}, headers=h)
    assert ok.status_code == 200, ok.text
    assert ok.json()["name"] == "새이름"

    same = client.patch(f"/api/collections/{a}", json={"name": "새이름"}, headers=h)
    assert same.status_code == 200

    dup = client.patch(f"/api/collections/{a}", json={"name": "둘"}, headers=h)
    assert dup.status_code == 409

    blank = client.patch(f"/api/collections/{a}", json={"name": "   "}, headers=h)
    assert blank.status_code == 400

    ctrl = client.patch(f"/api/collections/{a}", json={"name": "a\x07b"}, headers=h)
    assert ctrl.status_code == 400

    missing = client.patch("/api/collections/nope", json={"name": "무엇"}, headers=h)
    assert missing.status_code == 404

    other = create_user(vp_env["settings"].db_path, "eve", "EvePass123!", is_admin=False)
    with db_conn(vp_env["settings"].db_path) as con:
        con.execute(
            "INSERT INTO collections (id, owner_id, name, created_at) VALUES ('eve1', ?, '이브', 't')",
            (other,),
        )
    foreign = client.patch("/api/collections/eve1", json={"name": "탈취"}, headers=h)
    assert foreign.status_code == 404
