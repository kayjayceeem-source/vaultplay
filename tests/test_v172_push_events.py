"""Unified per-user SSE: event payloads, isolation and cursor recovery."""
from __future__ import annotations

import io
import json
import queue
import sqlite3
import threading
import time
import uuid

import httpx
import pytest

from app.auth import create_user
from test_v161_d_behavior_extra import _Server


def _png(color="red") -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(out, format="PNG")
    return out.getvalue()


class Stream:
    def __init__(self, base, client, since=None):
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.cursor = None
        headers = {}
        if since is not None:
            headers["Last-Event-ID"] = str(since)
        self.client = httpx.Client(base_url=base, cookies=client.cookies, timeout=10)
        self.headers = headers
        self.response = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        ready = self.wait("ready")
        self.cursor = ready["cursor"]

    def _run(self):
        try:
            with self.client.stream("GET", "/api/v1/events", headers=self.headers) as response:
                self.response = response
                name = "message"
                for line in response.iter_lines():
                    if self.stop.is_set():
                        break
                    if line.startswith("event: "):
                        name = line[7:]
                    elif line.startswith("data: "):
                        data = json.loads(line[6:])
                        self.events.put((name, data))
        except (httpx.HTTPError, RuntimeError):
            pass

    def wait(self, kind, predicate=lambda data: True, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                name, data = self.events.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                break
            if isinstance(data, dict) and isinstance(data.get("id"), int):
                self.cursor = data["id"]
            if (name == kind) or (name == "delta" and data.get("type") == kind):
                if predicate(data):
                    return data
        raise AssertionError(f"Did not receive {kind}; queued={self.drain()}")

    def drain(self):
        out = []
        while True:
            try:
                out.append(self.events.get_nowait())
            except queue.Empty:
                return out

    def close(self):
        self.stop.set()
        try:
            if self.response is not None:
                self.response.close()
        except Exception:
            pass
        self.client.close()


@pytest.fixture
def env(tmp_path):
    with _Server(tmp_path) as srv:
        db = tmp_path / "vaultplay.db"
        create_user(db, "other", "Password123!")
        clients = []
        streams = []

        def login(name):
            c = httpx.Client(base_url=srv.base, timeout=10)
            r = c.post("/api/auth/login", json={"username": name, "password": "Password123!"})
            assert r.status_code == 200, r.text
            c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
            c.user = r.json()["user"]
            clients.append(c)
            return c

        def open_stream(c, since=None):
            st = Stream(srv.base, c, since)
            streams.append(st)
            return st

        def sql(query, args=()):
            from app.db import db_conn

            with db_conn(db) as con:
                return con.execute(query, args).fetchall()

        me = login("tester")
        try:
            yield {
                "srv": srv, "me": me, "login": login, "stream": open_stream,
                "sql": sql, "owner": me.user["id"],
            }
        finally:
            hub = getattr(srv.app.state, "event_hub", None)
            if hub:
                hub.close_all()
            for st in streams:
                st.close()
            for c in clients:
                c.close()


def upload(c, color="red"):
    r = c.post("/api/media/upload", files={"file": (uuid.uuid4().hex + ".png", _png(color), "image/png")})
    assert r.status_code in (200, 201), r.text
    return r.json()["item"]


def add_download(env, owner=None, status="sleeping", batch=None):
    jid = uuid.uuid4().hex
    env["sql"](
        "INSERT INTO download_jobs(id,owner_id,url,status,title,batch_id,created_at,updated_at) "
        "VALUES (?,?,'https://example.invalid/v',?,'Synthetic download',?,datetime('now'),datetime('now'))",
        (jid, owner or env["owner"], status, batch),
    )
    return jid


@pytest.mark.parametrize("kind", [
    "download_changed",
    "download_removed",
    "media_added",
    "media_updated",
    "media_trashed",
    "media_restored",
    "media_removed",
    "storage_changed",
    "background_job_changed",
    "background_edit_completed",
    "background_studio_completed",
    "background_face_scan_completed",
    "people_changed",
    "collection_changed",
])
def test_each_pushed_event_type(env, kind):
    c, sql, owner = env["me"], env["sql"], env["owner"]
    media = None
    if kind.startswith("media_") and kind != "media_added" or kind == "background_face_scan_completed":
        media = upload(c)["id"]
    if kind == "media_restored":
        sql("UPDATE media_items SET deleted_at=datetime('now') WHERE id=?", (media,))

    job = None
    if kind == "download_removed":
        job = add_download(env)

    s = env["stream"](c)
    expected = kind

    if kind == "download_changed":
        job = add_download(env)
        created = s.wait("download_changed", lambda d: d["entity_id"] == job)
        assert created["job"]["status"] == "sleeping"
        sql("UPDATE download_jobs SET status='downloading', progress_pct=42 WHERE id=?", (job,))
        ev = s.wait(kind, lambda d: d["entity_id"] == job and d["job"]["progress_pct"] == 42)
        assert ev["job"]["status"] == "downloading"
    elif kind == "download_removed":
        sql("DELETE FROM download_jobs WHERE id=?", (job,))
        ev = s.wait(kind, lambda d: d["entity_id"] == job)
        assert ev["job"] is None
    elif kind == "media_added":
        media = upload(c)["id"]
        ev = s.wait(kind, lambda d: d["entity_id"] == media)
        assert ev["item"]["thumb_url"] and ev["item"]["stream_url"]
    elif kind == "media_updated":
        sql("UPDATE media_items SET title='Changed title' WHERE id=?", (media,))
        ev = s.wait(kind, lambda d: d["entity_id"] == media)
        assert ev["item"]["title"] == "Changed title"
    elif kind == "media_trashed":
        r = c.delete(f"/api/media/{media}")
        assert r.status_code in (200, 204), r.text
        ev = s.wait(kind, lambda d: d["entity_id"] == media)
        assert ev["item"]["deleted_at"]
    elif kind == "media_restored":
        r = c.post(f"/api/media/{media}/restore")
        assert r.status_code == 200, r.text
        ev = s.wait(kind, lambda d: d["entity_id"] == media)
        assert ev["item"]["deleted_at"] is None
    elif kind == "media_removed":
        sql("DELETE FROM media_items WHERE id=?", (media,))
        ev = s.wait(kind, lambda d: d["entity_id"] == media)
        assert ev["item"] is None
    elif kind == "storage_changed":
        media_item = upload(c)
        ev = s.wait(kind)
        assert ev["used_bytes"] == media_item["plain_size"]
    elif kind in ("background_job_changed", "background_edit_completed"):
        job = uuid.uuid4().hex
        sql(
            "INSERT INTO edit_jobs(id,owner_id,save_mode,params_json,status,created_at,updated_at) "
            "VALUES (?,?,'copy','{}','running',datetime('now'),datetime('now'))",
            (job, owner),
        )
        ev = s.wait("background_job_changed", lambda d: d["entity_id"] == job)
        assert ev["job"]["status"] == "running"
        if kind == "background_edit_completed":
            sql("UPDATE edit_jobs SET status='done',progress=100 WHERE id=?", (job,))
            ev = s.wait("background_job_completed", lambda d: d["entity_id"] == job)
            assert ev["kind"] == "edit" and ev["job"]["status"] == "done"
    elif kind == "background_studio_completed":
        job = uuid.uuid4().hex
        sql(
            "INSERT INTO studio_jobs(job_id,user_id,title,mode,status,created_at,updated_at) "
            "VALUES (?,?,'Export','save','running',datetime('now'),datetime('now'))",
            (job, owner),
        )
        sql("UPDATE studio_jobs SET status='done',progress=100 WHERE job_id=?", (job,))
        ev = s.wait("background_job_completed", lambda d: d["entity_id"] == job)
        assert ev["kind"] == "studio" and ev["job"]["status"] == "done"
    elif kind == "background_face_scan_completed":
        sql("UPDATE media_items SET face_scanned_at=datetime('now') WHERE id=?", (media,))
        ev = s.wait("background_job_completed", lambda d: d["entity_id"] == media)
        assert ev["kind"] == "face_scan"
    elif kind == "people_changed":
        pid = uuid.uuid4().hex
        sql(
            "INSERT INTO people(id,owner_id,name,created_at,updated_at) "
            "VALUES (?,?,'Person A',datetime('now'),datetime('now'))",
            (pid, owner),
        )
        ev = s.wait(kind, lambda d: d["entity_id"] == pid)
        assert ev["person"]["name"] == "Person A"
    elif kind == "collection_changed":
        cid = uuid.uuid4().hex
        sql(
            "INSERT INTO collections(id,owner_id,name,created_at) VALUES (?,?,'Collection A',datetime('now'))",
            (cid, owner),
        )
        ev = s.wait(kind, lambda d: d["entity_id"] == cid)
        assert ev["collection"]["name"] == "Collection A"

    assert str(ev["user_id"]) == str(owner)
    assert ev["type"] in (expected, "background_job_completed")


def test_account_isolation_and_logout(env):
    other = env["login"]("other")
    a = env["stream"](env["me"])
    b = env["stream"](other)

    private = add_download(env, owner=other.user["id"], status="paused")
    own = add_download(env, status="paused")

    assert b.wait("download_changed", lambda d: d["entity_id"] == private)["job"]["id"] == private
    event = a.wait("download_changed")
    assert event["entity_id"] == own

    replay = env["me"].get("/api/v1/events/since", params={"since": 0}).json()
    assert all(e["user_id"] == env["owner"] for e in replay["events"])
    assert private not in json.dumps(replay)

    unauth = httpx.get(env["srv"].base + "/api/v1/events", timeout=5)
    assert unauth.status_code == 401

    r = env["me"].post("/api/auth/logout")
    assert r.status_code == 200
    a.wait("session_expired")


def test_reconnect_replays_missed_events_and_resets_expired_cursor(env):
    c = env["me"]
    first = env["stream"](c)
    cursor = first.cursor
    first.close()

    job = add_download(env, status="paused")
    env["sql"]("UPDATE download_jobs SET status='failed' WHERE id=?", (job,))

    fallback = c.get("/api/v1/events/since", params={"since": cursor}).json()
    assert any(e["type"] == "download_changed" and e["job"]["status"] == "failed" for e in fallback["events"])

    resumed = env["stream"](c, since=cursor)
    ev = resumed.wait("download_changed", lambda d: d["entity_id"] == job)
    assert ev["job"]["status"] == "failed"

    latest = fallback["cursor"]
    env["sql"]("INSERT OR REPLACE INTO user_event_meta(key,value) VALUES ('pruned',?)", (latest,))
    reset = c.get("/api/v1/events/since", params={"since": cursor}).json()
    assert reset["reset"] is True
