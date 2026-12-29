"""HTTP Range 206 streaming, media CRUD, collections, and progress tests."""

from __future__ import annotations

from pathlib import Path

from tests.conftest import login_client, make_synthetic_video


def test_range_streaming_matches_plaintext_and_416_on_bad_range(vp_env) -> None:
    app = vp_env["app"]
    client = vp_env["client"]
    settings = vp_env["settings"]
    worker = app.state.ingest_worker

    clip = settings.inbox_dir / "RangeChan - Stream Test.mp4"
    make_synthetic_video(clip, duration_sec=6, width=640, height=360)
    raw_bytes = clip.read_bytes()
    total = len(raw_bytes)
    assert total > 70_000  # Spans multiple 64 KiB LFMEv2 chunks

    worker.scan_once()
    ids = worker.scan_once()
    assert len(ids) == 1
    media_id = ids[0]

    # Must still be 401 before login
    assert client.get(f"/api/media/{media_id}/stream").status_code == 401
    assert client.get(f"/api/media/{media_id}/thumb").status_code == 401
    assert client.get(f"/api/media/{media_id}/preview").status_code == 401

    csrf = login_client(client)

    # Full 200 stream
    r_full = client.get(f"/api/media/{media_id}/stream")
    assert r_full.status_code == 200
    assert r_full.content == raw_bytes
    assert r_full.headers["accept-ranges"] == "bytes"
    assert "no-store" in r_full.headers["cache-control"]

    # Range 206 across 64 KiB chunk boundary
    r_mid = client.get(
        f"/api/media/{media_id}/stream",
        headers={"Range": "bytes=65000-70000"},
    )
    assert r_mid.status_code == 206
    assert r_mid.headers["content-range"] == f"bytes 65000-70000/{total}"
    assert r_mid.content == raw_bytes[65000:70001]

    # Suffix range
    r_sfx = client.get(
        f"/api/media/{media_id}/stream",
        headers={"Range": "bytes=-1024"},
    )
    assert r_sfx.status_code == 206
    assert r_sfx.content == raw_bytes[-1024:]

    # Invalid range -> 416
    r_bad = client.get(
        f"/api/media/{media_id}/stream",
        headers={"Range": f"bytes={total + 100}-{total + 200}"},
    )
    assert r_bad.status_code == 416
    assert r_bad.headers["content-range"] == f"bytes */{total}"

    # Thumb & preview (with Range)
    r_thumb = client.get(f"/api/media/{media_id}/thumb")
    assert r_thumb.status_code == 200
    assert r_thumb.headers["content-type"].startswith("image/jpeg")
    assert r_thumb.content[:2] == b"\xff\xd8"  # JPEG SOI

    r_prev = client.get(
        f"/api/media/{media_id}/preview",
        headers={"Range": "bytes=0-1023"},
    )
    assert r_prev.status_code == 206
    assert len(r_prev.content) == 1024

    # Patch metadata + tags + favorite
    r_patch = client.patch(
        f"/api/media/{media_id}",
        json={"title": "Renamed Title", "favorite": True, "tags": ["demo", "hd"]},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["title"] == "Renamed Title"
    assert r_patch.json()["favorite"] is True
    assert r_patch.json()["tags"] == ["demo", "hd"]

    # Collections & items
    col = client.post(
        "/api/collections",
        json={"name": "Favorites Pack", "description": "Best clips"},
        headers={"X-CSRF-Token": csrf},
    ).json()
    assert client.post(
        f"/api/collections/{col['id']}/items",
        json={"media_id": media_id},
        headers={"X-CSRF-Token": csrf},
    ).status_code == 200

    by_col = client.get(f"/api/media?collection_id={col['id']}").json()
    assert by_col["total"] == 1
    assert by_col["items"][0]["id"] == media_id

    # Progress & watch history
    r_prog = client.put(
        f"/api/media/{media_id}/progress",
        json={"position_sec": 3.5, "duration_sec": 6.0},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_prog.status_code == 200
    assert client.get(f"/api/media/{media_id}/progress").json()["position_sec"] == 3.5
    assert len(client.get("/api/history").json()["items"]) == 1
    assert client.delete("/api/history", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.get("/api/history").json()["items"] == []

    # Soft-delete moves to trash (keeps vault files), permanent=1 cleans vault files
    assert client.delete(f"/api/media/{media_id}", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert len(list(settings.vault_dir.glob("*.lfme2"))) == 3
    assert client.delete(f"/api/media/{media_id}?permanent=1", headers={"X-CSRF-Token": csrf, "X-Confirm-Destructive": "1"}).status_code == 200
    assert list(settings.vault_dir.glob("*.lfme2")) == []
