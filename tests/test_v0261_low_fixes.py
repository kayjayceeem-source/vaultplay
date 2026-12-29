"""v0.2.6.1: regression tests for security review L1 (duplicate collection race) and L2 (trashed duplicate link)."""

from __future__ import annotations

import io
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

from app.db import db_conn
from tests.conftest import login_client

UPLOAD = "/api/v1/media/upload"
TRASH_DETAIL = "휴지통에 있는 동일한 파일입니다. 휴지통에서 복원해 주세요."


def _png(color: tuple[int, int, int]) -> bytes:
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


def _count_named(db_path: Path, owner_id: int, name: str) -> int:
    with db_conn(db_path) as con:
        return int(
            con.execute(
                "SELECT COUNT(*) FROM collections WHERE owner_id = ? AND name = ?",
                (owner_id, name),
            ).fetchone()[0]
        )


def test_sequential_same_name_post_returns_409(vp_env):
    client = vp_env["client"]
    csrf = login_client(client)
    h = {"X-CSRF-Token": csrf}
    first = client.post("/api/collections", json={"name": "같은이름"}, headers=h)
    assert first.status_code == 201, first.text
    again = client.post("/api/collections", json={"name": " 같은이름 "}, headers=h)
    assert again.status_code == 409, again.text
    assert again.json()["detail"] == "같은 이름의 컬렉션이 이미 있습니다."
    assert _count_named(vp_env["settings"].db_path, vp_env["user_id"], "같은이름") == 1


def test_concurrent_post_and_folder_upload_same_name_never_duplicate(vp_env):
    client = vp_env["client"]
    csrf = login_client(client)
    db_path = vp_env["settings"].db_path
    owner = vp_env["user_id"]
    for i in range(20):
        name = f"경쟁{i}"
        data = _png((i * 10 % 255, 40, 200))
        barrier = threading.Barrier(2)

        def do_post():
            barrier.wait()
            return client.post("/api/collections", json={"name": name}, headers={"X-CSRF-Token": csrf})

        def do_folder():
            barrier.wait()
            return _upload(client, csrf, f"f{i}.png", data, folder_name=name)

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_post = pool.submit(do_post)
            fut_folder = pool.submit(do_folder)
            post_res = fut_post.result(timeout=60)
            folder_res = fut_folder.result(timeout=60)

        assert post_res.status_code in (201, 409), post_res.text
        assert folder_res.status_code == 201, folder_res.text
        assert _count_named(db_path, owner, name) == 1, f"round {i}: duplicate collection rows"
        # The uploaded file must be visible inside that single collection.
        cols = client.get("/api/collections").json()["items"]
        match = [c for c in cols if c["name"] == name]
        assert len(match) == 1
        assert folder_res.json()["item"]["id"] in match[0]["media_ids"]


def test_concurrent_same_name_posts_create_one_row(vp_env):
    client = vp_env["client"]
    csrf = login_client(client)
    barrier = threading.Barrier(4)

    def do_post():
        barrier.wait()
        return client.post("/api/collections", json={"name": "동시생성"}, headers={"X-CSRF-Token": csrf}).status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = sorted(f.result(timeout=60) for f in [pool.submit(do_post) for _ in range(4)])
    assert codes == [201, 409, 409, 409], codes
    assert _count_named(vp_env["settings"].db_path, vp_env["user_id"], "동시생성") == 1


def _links(db_path: Path, collection_id: str, media_id: str) -> int:
    with db_conn(db_path) as con:
        return int(
            con.execute(
                "SELECT COUNT(*) FROM collection_items WHERE collection_id = ? AND media_id = ?",
                (collection_id, media_id),
            ).fetchone()[0]
        )


def test_trashed_duplicate_reupload_restores_and_links(vp_env):
    """v1.6.2: re-uploading a trashed file restores it, then files it like any duplicate."""
    client = vp_env["client"]
    csrf = login_client(client)
    db_path = vp_env["settings"].db_path
    h = {"X-CSRF-Token": csrf}
    data = _png((10, 220, 30))

    first = _upload(client, csrf, "t.png", data)
    assert first.status_code == 201, first.text
    mid = first.json()["item"]["id"]
    target = client.post("/api/collections", json={"name": "휴지통대상"}, headers=h).json()["id"]

    trashed = client.delete(f"/api/media/{mid}", headers=h)
    assert trashed.status_code == 200, trashed.text

    dup = _upload(client, csrf, "t-again.png", data, collection_id=target)
    assert dup.status_code == 200, dup.text
    body = dup.json()
    assert body["duplicate"] is True and body["media_id"] == mid
    assert body["in_trash"] is False
    assert body["restored"] is True
    assert "복원" in body["detail"]
    assert _links(db_path, target, mid) == 1
    with db_conn(db_path) as con:
        deleted = con.execute("SELECT deleted_at FROM media_items WHERE id = ?", (mid,)).fetchone()[0]
        total_media = con.execute("SELECT COUNT(*) FROM media_items").fetchone()[0]
    assert deleted is None
    assert total_media == 1

    # Same restore when the duplicate is dropped onto a folder name (kept from the v0.2.61 test).
    assert client.delete(f"/api/media/{mid}", headers=h).status_code == 200
    dup_folder = _upload(client, csrf, "t-again.png", data, folder_name="휴지통폴더")
    assert dup_folder.status_code == 200, dup_folder.text
    body = dup_folder.json()
    assert body["restored"] is True
    assert body["in_trash"] is False
    assert "복원" in body["detail"]
    cols = client.get("/api/collections").json()["items"]
    folder = [c for c in cols if c["name"] == "휴지통폴더"]
    assert len(folder) == 1
    assert _links(db_path, folder[0]["id"], mid) == 1


