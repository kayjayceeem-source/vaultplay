"""VaultPlay v0.2.2 regression tests: DB migration, proxies, download, cache, retry."""

from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key, read_header
from app.db import db_conn, init_db
from app.ingest import asset_path, encrypt_and_register_video
from app.main import create_app
from app.proxy import (
    PROXY_SKIPPED,
    build_proxy_command,
    count_video_frames,
    generate_proxy_for_media,
    proxy_asset_id,
    proxy_needed,
)
from fastapi.testclient import TestClient
from tests.conftest import login_client, make_synthetic_video

V013_MEDIA_SQL = """
CREATE TABLE media_items (
    id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    duration_sec REAL NOT NULL DEFAULT 0,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    fps REAL NOT NULL DEFAULT 0,
    codec TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT 'video/mp4',
    plain_size INTEGER NOT NULL DEFAULT 0,
    video_asset_id TEXT NOT NULL,
    thumb_asset_id TEXT NOT NULL,
    preview_asset_id TEXT NOT NULL,
    source_name TEXT NOT NULL DEFAULT '',
    source_sha256 TEXT NOT NULL DEFAULT '',
    favorite INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);
"""


def _register(settings, key, uid, path: Path) -> str:
    return encrypt_and_register_video(
        settings=settings, master_key=key, owner_id=uid, src_path=path,
        source_name=path.name, file_size=path.stat().st_size,
        sha256_hex=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def _wait_job(client, job_id, timeout=60.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for j in client.get("/api/v1/jobs/edit").json()["items"]:
            if j["id"] == job_id and j["status"] in ("done", "failed", "canceled"):
                return j
        time.sleep(0.15)
    raise AssertionError("edit job timeout")


def test_v013_db_migration_relaxes_source_sha256_and_preserves_data(tmp_path: Path) -> None:
    db = tmp_path / "vaultplay.db"
    init_db(db)
    uid = create_user(db, "owner", "VaultPass123!", is_admin=True)
    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("DROP TABLE media_items")
    con.executescript(V013_MEDIA_SQL)
    con.execute(
        "INSERT INTO media_items (id, owner_id, title, video_asset_id, thumb_asset_id, "
        "preview_asset_id, source_sha256, created_at, ingested_at) "
        "VALUES ('m1', ?, 'clip', 'vid_a', 'thb_a', 'prv_a', 'abc', 't', 't')",
        (uid,),
    )
    con.execute("INSERT INTO tags (owner_id, name) VALUES (?, 'tagx')", (uid,))
    con.execute("INSERT INTO media_tags (media_id, tag_id) VALUES ('m1', 1)")
    con.execute("INSERT INTO collections (id, owner_id, name, created_at) VALUES ('c1', ?, 'col', 't')", (uid,))
    con.execute(
        "INSERT INTO collection_items (collection_id, media_id, added_at) VALUES ('c1', 'm1', 't')"
    )
    con.execute(
        "INSERT INTO video_comments (id, media_id, owner_id, body_ct, body_nonce, created_at, updated_at) "
        "VALUES ('cm1', 'm1', ?, x'00', x'01', 't', 't')",
        (uid,),
    )
    con.commit()
    info = {r[1]: r for r in con.execute("PRAGMA table_info(media_items)")}
    assert info["source_sha256"][3] == 1
    con.close()

    init_db(db)

    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    info = {r["name"]: r for r in con.execute("PRAGMA table_info(media_items)")}
    assert info["source_sha256"]["notnull"] == 0
    assert "proxy_relpath" in info and "parent_media_id" in info
    assert con.execute("SELECT title, source_sha256 FROM media_items WHERE id='m1'").fetchone()["title"] == "clip"
    assert con.execute("SELECT COUNT(*) FROM media_tags").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM collection_items").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM video_comments").fetchone()[0] == 1
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    con.execute(
        "INSERT INTO media_items (id, owner_id, title, video_asset_id, thumb_asset_id, "
        "preview_asset_id, source_sha256, parent_media_id, created_at, ingested_at) "
        "VALUES ('m2', ?, 'copy', 'vid_b', 'thb_b', 'prv_b', NULL, 'm1', 't', 't')",
        (uid,),
    )
    con.execute(
        "INSERT INTO media_items (id, owner_id, title, video_asset_id, thumb_asset_id, "
        "preview_asset_id, source_sha256, parent_media_id, created_at, ingested_at) "
        "VALUES ('m3', ?, 'copy2', 'vid_c', 'thb_c', 'prv_c', NULL, 'm1', 't', 't')",
        (uid,),
    )
    con.commit()
    con.close()
    init_db(db)  # idempotent second run
    with db_conn(db) as con2:
        before_events = con2.execute(
            "SELECT COALESCE(MAX(id), 0) FROM user_events"
        ).fetchone()[0]
        con2.execute("DELETE FROM media_tags WHERE media_id='m1'")
        con2.execute("UPDATE media_items SET title='migrated clip' WHERE id='m1'")
        events = {
            r[0] for r in con2.execute(
                "SELECT type FROM user_events WHERE id > ? AND entity_id='m1'", (before_events,)
            )
        }
        assert "media_updated" in events
        checks = con2.execute(
            "SELECT COUNT(*) FROM user_events WHERE id > ? AND type='media_updated' AND entity_id='m1'",
            (before_events,),
        ).fetchone()[0]
        assert checks == 2
    with db_conn(db) as con2:
        assert con2.execute("SELECT COUNT(*) FROM media_items").fetchone()[0] == 3


def test_proxy_eligibility_rules(tmp_path: Path) -> None:
    small = make_synthetic_video(tmp_path / "s.mp4", duration_sec=1)
    size = small.stat().st_size
    p = lambda h, codec="h264": SimpleNamespace(height=h, codec=codec)
    assert proxy_needed(small, p(480), "a.mp4", size) is False
    assert proxy_needed(small, p(720), "a.mp4", size) is False
    assert proxy_needed(small, p(1080), "a.mp4", size) is True
    assert proxy_needed(small, p(1440), "a.webm", size) is True
    assert proxy_needed(small, p(2160, "av1"), "a.webm", size) is True
    assert proxy_needed(small, p(720), "a.mkv", size) is True
    assert proxy_needed(small, p(720), "a.mp4", 30 * 1024 * 1024) is True


def test_proxy_frame_accurate_encrypted_and_tmp_clean(vp_env, tmp_path: Path) -> None:
    settings = vp_env["settings"]
    key = vp_env["master_key"]
    src = tmp_path / "big.mp4"
    make_synthetic_video(src, duration_sec=3, width=1920, height=1080)
    original_frames = count_video_frames(src)
    mid = _register(settings, key, vp_env["user_id"], src)
    assert generate_proxy_for_media(settings, key, mid) == "done"
    with db_conn(settings.db_path) as con:
        row = con.execute("SELECT proxy_relpath, proxy_size_bytes FROM media_items WHERE id=?", (mid,)).fetchone()
    aid = proxy_asset_id(row["proxy_relpath"])
    assert aid and row["proxy_size_bytes"] > 0
    enc = asset_path(settings.vault_dir, aid)
    assert enc.exists()
    assert enc.read_bytes()[:4] != b"\x00\x00\x00"  # not a plain MP4 box stream
    read_header(enc)  # valid LFMEv2 header
    from app.crypto import decrypt_all
    plain = decrypt_all(enc, key, vp_env["user_id"], aid)
    out = tmp_path / "proxy_check.mp4"
    out.write_bytes(plain)
    assert count_video_frames(out) == original_frames
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=codec_name,height,pix_fmt", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True,
    ).stdout.strip()
    assert probe.startswith("h264,720,yuv420p")
    leftovers = [c for c in settings.tmp_dir.iterdir() if c.name.startswith("vp-proxy-")]
    assert leftovers == []

    # Stream chooses proxy by default, original on request; download is original.
    client = vp_env["client"]
    login_client(client)
    r = client.get(f"/api/media/{mid}/stream")
    assert r.status_code == 200 and r.headers["x-vp-stream-source"] == "proxy"
    assert r.content == plain
    r2 = client.get(f"/api/media/{mid}/stream?quality=original")
    assert r2.headers["x-vp-stream-source"] == "original"
    dl = client.get(f"/api/media/{mid}/download")
    assert dl.status_code == 200
    assert dl.headers["content-disposition"].startswith("attachment;")
    assert "filename*=UTF-8''" in dl.headers["content-disposition"]
    assert dl.content == r2.content
    assert dl.content != plain


def test_small_480p_video_skips_proxy(vp_env, tmp_path: Path) -> None:
    settings = vp_env["settings"]
    src = make_synthetic_video(tmp_path / "small.mp4", duration_sec=2, width=640, height=480)
    mid = _register(settings, vp_env["master_key"], vp_env["user_id"], src)
    assert generate_proxy_for_media(settings, vp_env["master_key"], mid) == "skipped"
    with db_conn(settings.db_path) as con:
        row = con.execute("SELECT proxy_relpath FROM media_items WHERE id=?", (mid,)).fetchone()
    assert row["proxy_relpath"] == PROXY_SKIPPED
    client = vp_env["client"]
    login_client(client)
    assert client.get(f"/api/media/{mid}/stream").headers["x-vp-stream-source"] == "original"


def test_proxy_nvenc_command_keeps_passthrough() -> None:
    cmd = build_proxy_command(Path("a"), Path("b"), "", 2, "h264_nvenc")
    assert "h264_nvenc" in cmd and "passthrough" in cmd
    assert cmd[cmd.index("-g") + 1] == "30" and cmd[cmd.index("-bf") + 1] == "0"


def test_download_auth_and_idor(vp_env, tmp_path: Path) -> None:
    settings = vp_env["settings"]
    src = make_synthetic_video(tmp_path / "d.mp4", duration_sec=1)
    mid = _register(settings, vp_env["master_key"], vp_env["user_id"], src)
    anon = TestClient(vp_env["app"])
    assert anon.get(f"/api/media/{mid}/download").status_code == 401
    create_user(settings.db_path, "bob", "BobPass123!", is_admin=False)
    bob = TestClient(vp_env["app"])
    login_client(bob, "bob", "BobPass123!")
    assert bob.get(f"/api/media/{mid}/download").status_code == 404
    assert bob.get(f"/api/media/{mid}/stream?quality=original").status_code == 404


def test_thumbnail_cache_headers_and_304(vp_env, tmp_path: Path) -> None:
    settings = vp_env["settings"]
    src = make_synthetic_video(tmp_path / "t.mp4", duration_sec=1)
    mid = _register(settings, vp_env["master_key"], vp_env["user_id"], src)
    client = vp_env["client"]
    login_client(client)
    with db_conn(settings.db_path) as con:
        rev = con.execute("SELECT thumb_asset_id FROM media_items WHERE id=?", (mid,)).fetchone()[0]
    r = client.get(f"/api/media/{mid}/thumb/account/{vp_env['user_id']}/{rev}")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "private, max-age=86400, stale-while-revalidate=2592000"
    r2 = client.get(f"/api/media/{mid}/thumb")
    assert r2.headers["cache-control"] == "private, no-store"
    etag = r2.headers["etag"]
    r3 = client.get(f"/api/media/{mid}/thumb", headers={"If-None-Match": etag})
    assert r3.status_code == 304
    listed = client.get("/api/media").json()["items"][0]
    assert listed["thumb_rev"] == rev
    assert TestClient(vp_env["app"]).get(f"/api/media/{mid}/thumb").status_code == 401


def test_head_root_and_session_attribute(vp_env) -> None:
    client = vp_env["client"]
    r = client.head("/")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "private, no-store, no-transform"  # v1.6.3: no Cloudflare HTML rewrite
    from app import __version__
    assert client.get("/healthz").json()["version"] == __version__
    login_client(client)
    assert 'data-has-session="1"' in client.get("/").text.split("<body", 1)[1][:80]


def test_edit_quality_validation_and_render_from_original(vp_env, tmp_path: Path, monkeypatch) -> None:
    settings = vp_env["settings"]
    src = tmp_path / "q.mp4"
    make_synthetic_video(src, duration_sec=3, width=1920, height=1080)
    mid = _register(settings, vp_env["master_key"], vp_env["user_id"], src)
    generate_proxy_for_media(settings, vp_env["master_key"], mid)
    client = vp_env["client"]
    csrf = login_client(client)
    h = {"X-CSRF-Token": csrf}
    bad = client.post(f"/api/media/{mid}/edit", json={"mute": True, "quality": "ultra"}, headers=h)
    assert bad.status_code == 422

    import app.editor as editor_mod
    seen: list[str] = []
    real = editor_mod._decrypt_to_file

    def spy(enc_path, *a, **k):
        seen.append(Path(enc_path).name)
        return real(enc_path, *a, **k)

    monkeypatch.setattr(editor_mod, "_decrypt_to_file", spy)
    with db_conn(settings.db_path) as con:
        vid = con.execute("SELECT video_asset_id FROM media_items WHERE id=?", (mid,)).fetchone()[0]
    for q in ("original", "high", "balanced"):
        res = client.post(
            f"/api/media/{mid}/edit",
            json={"trim_start": 0.5, "trim_end": 2.0, "quality": q, "save_mode": "copy"},
            headers=h,
        )
        assert res.status_code == 202, res.text
        job = _wait_job(client, res.json()["id"])
        assert job["status"] == "done", job
        assert job["params"]["quality"] == q
    assert seen and all(name == f"{vid}.lfme2" for name in seen)


def test_retry_failed_edit_job_owner_and_csrf(vp_env, tmp_path: Path) -> None:
    settings = vp_env["settings"]
    src = make_synthetic_video(tmp_path / "r.mp4", duration_sec=2)
    mid = _register(settings, vp_env["master_key"], vp_env["user_id"], src)
    client = vp_env["client"]
    csrf = login_client(client)
    h = {"X-CSRF-Token": csrf}
    res = client.post(f"/api/media/{mid}/edit", json={"mute": True}, headers=h)
    job_id = res.json()["id"]
    _wait_job(client, job_id)
    with db_conn(settings.db_path) as con:
        con.execute("UPDATE edit_jobs SET status='failed', error='x' WHERE id=?", (job_id,))

    assert client.post(f"/api/edit/jobs/{job_id}/retry").status_code == 403
    create_user(settings.db_path, "bob", "BobPass123!", is_admin=False)
    bob = TestClient(vp_env["app"])
    bob_csrf = login_client(bob, "bob", "BobPass123!")
    assert bob.post(f"/api/edit/jobs/{job_id}/retry", headers={"X-CSRF-Token": bob_csrf}).status_code == 404
    assert TestClient(vp_env["app"]).post(f"/api/edit/jobs/{job_id}/retry").status_code == 401

    ok = client.post(f"/api/edit/jobs/{job_id}/retry", headers=h)
    assert ok.status_code == 202, ok.text
    done = _wait_job(client, job_id)
    assert done["status"] == "done", done
    again = client.post(f"/api/edit/jobs/{job_id}/retry", headers=h)
    assert again.status_code == 409
