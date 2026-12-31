"""KeepPlay v1.0.1 tests: thumbnail LRU+WebP+?v= cache, Extract Audio, lazy editor manifest."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

from PIL import Image

from app.auth import create_user
from app.db import db_conn
from app.audio_extract import resolve_mp3_ffmpeg
from app.thumb_cache import ThumbLRUCache, detect_image_mime, maybe_transcode_webp
from tests.conftest import login_client, make_synthetic_video


def _make_silent_video(out_path: Path, duration_sec: int = 3) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24:duration={duration_sec}",
            "-an",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return out_path


def _make_mp3(out_path: Path, duration_sec: int = 4) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            resolve_mp3_ffmpeg(), "-y", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency=523:duration={duration_sec}",
            "-c:a", "libmp3lame", "-b:a", "128k",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return out_path


def _upload(client, csrf: str, path: Path) -> str:
    with path.open("rb") as fh:
        resp = client.post(
            "/api/media/upload",
            files={"file": (path.name, fh, "application/octet-stream")},
            headers={"X-CSRF-Token": csrf},
        )
    assert resp.status_code in (200, 201), resp.text
    d = resp.json(); return d.get("id") or d.get("media_id") or d["item"]["id"]


def _make_png(out_path: Path) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (640, 360), (42, 118, 220))
    img.save(out_path, format="PNG")
    return out_path


def test_thumb_cache_unit_bounds_and_webp():
    buf = io.BytesIO()
    Image.new("RGB", (640, 360), (90, 140, 210)).save(buf, format="JPEG", quality=90)
    jpg = buf.getvalue()
    assert detect_image_mime(jpg) == "image/jpeg"
    webp, mime = maybe_transcode_webp(jpg, "image/jpeg")
    assert mime == "image/webp"
    assert detect_image_mime(webp) == "image/webp"

    cache = ThumbLRUCache(max_entries=2, max_bytes=1024 * 1024)
    cache.put(1, "a1", "webp", b"111", "image/webp")
    cache.put(1, "a2", "webp", b"222", "image/webp")
    assert cache.get(1, "a1", "webp") == (b"111", "image/webp")  # promote a1
    cache.put(1, "a3", "webp", b"333", "image/webp")  # evicts a2
    assert cache.get(1, "a2", "webp") is None
    assert cache.get(1, "a1", "webp") == (b"111", "image/webp")
    assert cache.evict_asset(1, "a1") == 1
    assert cache.get(1, "a1", "webp") is None


def test_thumb_v_param_r_fallback_webp_etag_and_owner_isolation(vp_env, tmp_path):
    client = vp_env["client"]
    settings = vp_env["settings"]
    master_key = vp_env["master_key"]
    uid = vp_env["user_id"]

    csrf = login_client(client)
    clip = make_synthetic_video(tmp_path / "inbox_src" / "sample.mp4", duration_sec=3)
    media_id = _upload(client, csrf, clip)
    assert media_id
    meta = client.get(f"/api/media/{media_id}").json()
    thumb_rev = meta["thumb_rev"]
    assert thumb_rev

    # 1. Account-scoped URL with Accept: image/webp -> private cache + image/webp + Vary: Cookie, Accept
    r_webp = client.get(f"/api/media/{media_id}/thumb/account/{uid}/{thumb_rev}", headers={"Accept": "image/webp,*/*"})
    assert r_webp.status_code == 200
    assert r_webp.headers["content-type"] == "image/webp"
    assert r_webp.headers["cache-control"] == "private, max-age=86400, stale-while-revalidate=2592000"  # v1.7.2 account-scoped cache
    assert "Accept" in r_webp.headers["vary"]
    assert "Cookie" in r_webp.headers["vary"]
    etag_w = r_webp.headers["etag"]

    # 2. Account-scoped URL for a JPEG client also gets private caching
    r_legacy = client.get(f"/api/media/{media_id}/thumb/account/{uid}/{thumb_rev}", headers={"Accept": "image/jpeg"})
    assert r_legacy.status_code == 200
    assert r_legacy.headers["content-type"] == "image/jpeg"
    assert r_legacy.headers["cache-control"] == "private, max-age=86400, stale-while-revalidate=2592000"  # v1.7.2 account-scoped cache
    etag_j = r_legacy.headers["etag"]
    assert etag_w != etag_j
    assert len(r_webp.content) < len(r_legacy.content)

    # 3. 304 ETag matching for both formats
    r_304w = client.get(
        f"/api/media/{media_id}/thumb/account/{uid}/{thumb_rev}",
        headers={"Accept": "image/webp", "If-None-Match": etag_w},
    )
    assert r_304w.status_code == 304
    r_304j = client.get(
        f"/api/media/{media_id}/thumb/account/{uid}/{thumb_rev}",
        headers={"Accept": "image/jpeg", "If-None-Match": etag_j},
    )
    assert r_304j.status_code == 304

    # 4. Unversioned request is private and not stored either (v1.6.3)
    r_unver = client.get(f"/api/media/{media_id}/thumb", headers={"Accept": "image/webp"})
    assert r_unver.status_code == 200
    assert r_unver.headers["cache-control"] == "private, no-store"

    # 5. Collection cover URLs use ?v= instead of ?r=
    col = client.post("/api/collections", json={"name": "ThumbCol"}, headers={"X-CSRF-Token": csrf}).json()
    client.post(f"/api/collections/{col['id']}/items", json={"media_id": media_id}, headers={"X-CSRF-Token": csrf})
    cols = client.get("/api/collections").json()["items"]
    c_match = [c for c in cols if c["id"] == col["id"]][0]
    assert f"?v={thumb_rev}" in c_match["cover_thumb_url"]
    assert "?r=" not in c_match["cover_thumb_url"]

    # 6. Cross-user LRU isolation: user 2 cannot fetch user 1's cached thumbnail
    create_user(settings.db_path, "otheruser", "OtherPass123!", is_admin=False)
    client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
    csrf2 = login_client(client, "otheruser", "OtherPass123!")
    r_other = client.get(f"/api/media/{media_id}/thumb?v={thumb_rev}", headers={"Accept": "image/webp"})
    assert r_other.status_code == 404

    # 7. Permanent delete evicts from LRU and returns 404
    client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf2})
    csrf1 = login_client(client)
    assert client.delete(f"/api/media/{media_id}", headers={"X-CSRF-Token": csrf1}).status_code == 200
    assert client.delete(f"/api/media/{media_id}?permanent=true", headers={"X-CSRF-Token": csrf1, "X-Confirm-Destructive": "1"}).status_code == 200
    assert vp_env["app"].state.thumb_cache.get(uid, thumb_rev, "webp") is None
    assert client.get(f"/api/media/{media_id}/thumb?v={thumb_rev}", headers={"Accept": "image/webp"}).status_code == 404


def test_extract_audio_video_and_audio_save_download_and_security(vp_env, tmp_path):
    client = vp_env["client"]
    settings = vp_env["settings"]
    master_key = vp_env["master_key"]
    uid = vp_env["user_id"]

    clip = make_synthetic_video(tmp_path / "src" / "music_video.mp4", duration_sec=4)
    silent = _make_silent_video(tmp_path / "src" / "silent.mp4", duration_sec=2)
    mp3_src = _make_mp3(tmp_path / "src" / "track.mp3", duration_sec=4)
    png_src = _make_png(tmp_path / "src" / "photo.png")

    csrf = login_client(client)
    vid_id = _upload(client, csrf, clip)
    silent_id = _upload(client, csrf, silent)
    mp3_id = _upload(client, csrf, mp3_src)
    photo_id = _upload(client, csrf, png_src)

    # 1. Full MP3 save from video (inherits thumbnail cover art)
    r_mp3 = client.post(
        f"/api/v1/media/{vid_id}/extract-audio",
        json={"format": "mp3", "mode": "save"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_mp3.status_code == 200, r_mp3.text
    saved_mp3 = r_mp3.json()
    assert saved_mp3["media_kind"] == "audio"
    assert saved_mp3["mime_type"] == "audio/mpeg"
    assert saved_mp3["codec"] == "mp3"
    assert saved_mp3["parent_media_id"] == vid_id
    assert saved_mp3["thumb_url"] is not None  # inherited cover art
    assert saved_mp3["duration_sec"] >= 3.5

    # Stream the newly saved audio item
    r_stream = client.get(saved_mp3["stream_url"])
    assert r_stream.status_code == 200
    assert len(r_stream.content) > 5000

    # 2. Trimmed M4A save from video (0.5s -> 2.0s)
    r_m4a = client.post(
        f"/api/v1/media/{vid_id}/extract-audio",
        json={"start_sec": 0.5, "end_sec": 2.0, "format": "m4a", "mode": "save"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_m4a.status_code == 200, r_m4a.text
    saved_m4a = r_m4a.json()
    assert saved_m4a["mime_type"] == "audio/mp4"
    assert saved_m4a["codec"] == "aac"
    assert 1.0 <= saved_m4a["duration_sec"] <= 2.1

    # 3. Trimmed audio-from-audio extraction
    r_aud = client.post(
        f"/api/v1/media/{mp3_id}/extract-audio",
        json={"start_sec": 0.5, "end_sec": 2.5, "format": "mp3", "mode": "save"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_aud.status_code == 200, r_aud.text
    assert 1.5 <= r_aud.json()["duration_sec"] <= 2.6

    # 4. Direct download (mode=download) + zero temp-file leak
    r_dl = client.post(
        f"/api/v1/media/{vid_id}/extract-audio",
        json={"start_sec": 0.0, "end_sec": 1.5, "format": "mp3", "mode": "download"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_dl.status_code == 200
    assert r_dl.headers["content-type"] == "audio/mpeg"
    assert "attachment;" in r_dl.headers["content-disposition"]
    assert len(r_dl.content) > 2000
    # Ensure tmp_dir has zero leftover vp-aext-* directories
    leftovers = list(settings.tmp_dir.glob("vp-aext-*")) if settings.tmp_dir.exists() else []
    assert leftovers == []

    # 5. Video with NO audio stream -> 400 with Korean message
    r_noaudio = client.post(
        f"/api/v1/media/{silent_id}/extract-audio",
        json={"format": "mp3", "mode": "save"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_noaudio.status_code == 400
    assert "오디오 트랙이 없습니다" in r_noaudio.json()["detail"]

    # 6. Photo -> 400
    r_photo = client.post(
        f"/api/v1/media/{photo_id}/extract-audio",
        json={"format": "mp3", "mode": "save"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_photo.status_code == 400

    # 7. Invalid range & allow_inf_nan=False
    r_bad_range = client.post(
        f"/api/v1/media/{vid_id}/extract-audio",
        json={"start_sec": 2.0, "end_sec": 1.0, "format": "mp3", "mode": "save"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_bad_range.status_code == 400

    r_nan = client.post(
        f"/api/v1/media/{vid_id}/extract-audio",
        content=b'{"start_sec": NaN, "format": "mp3", "mode": "save"}',
        headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
    )
    assert r_nan.status_code == 422

    # 8. Quota enforcement on mode=save (413 + zero orphan files)
    with db_conn(settings.db_path) as con:
        con.execute("INSERT OR REPLACE INTO user_quotas (user_id, quota_bytes, updated_at) VALUES (?, 100, '2026-12-26T00:00:00Z')", (uid,))
    vault_before = set(settings.vault_dir.rglob("*.lfme2"))
    r_quota = client.post(
        f"/api/v1/media/{vid_id}/extract-audio",
        json={"format": "mp3", "mode": "save"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_quota.status_code == 413
    vault_after = set(settings.vault_dir.rglob("*.lfme2"))
    assert vault_after == vault_before

    # 9. Cross-user isolation
    create_user(settings.db_path, "bob", "BobPass123!", is_admin=False)
    client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
    csrf_bob = login_client(client, "bob", "BobPass123!")
    r_bob = client.post(
        f"/api/v1/media/{vid_id}/extract-audio",
        json={"format": "mp3", "mode": "save"},
        headers={"X-CSRF-Token": csrf_bob},
    )
    assert r_bob.status_code == 404


def test_version_patch_notes_and_lazy_editor_assets(vp_env):
    client = vp_env["client"]
    h = client.get("/healthz").json()
    assert h["ok"] is True
    assert h["version"] == "1.7.2.1"

    login_client(client)
    pn = client.get("/api/system/patch-notes").json()
    notes = pn["notes"]
    assert notes[0]["version"] == "1.7.2.1"
    # Ensure QuickView naming rule (never Quick Look in v1.0.1 notes)
    serialized = json.dumps(notes[0], ensure_ascii=False)
    assert "Quick Look" not in serialized

    # Initial HTML must expose data-asset-token and NOT eagerly load editor-*.js / editor.css
    html = client.get("/").text
    token = vp_env["app"].state.asset_token
    assert f'data-asset-token="{token}"' in html
    assert "editor-video.js" not in html
    assert "editor-audio.js" not in html
    assert "editor-photo.js" not in html
    assert "editor.css" not in html

    # Lazy modules served with immutable cache when versioned with asset_token
    for fname in ("editor-video.js", "editor-audio.js", "editor-photo.js", "editor.css"):
        r = client.get(f"/static/{fname}?v={token}")
        assert r.status_code == 200
        assert "immutable" in r.headers["cache-control"]

