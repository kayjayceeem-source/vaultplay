"""v1.6.1 review fixes (해커-도로 M1-M5, L1-L4, I1-I2): behavior tests.

Each test reproduces one finding through the API or the browser.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import db_conn, db_write_conn
from app.ingest import asset_path
from test_v161_d_features import (
    _make_app,
    _make_high_bitrate_video,
    _make_tiny_compressed_video,
    _upload,
)

CONFIRM = {"X-Confirm-Destructive": "1"}


def _login(app) -> TestClient:
    client = TestClient(app)
    client.__enter__()
    lr = client.post("/api/auth/login", json={"username": "tester", "password": "Password123!"})
    assert lr.status_code == 200, lr.text
    client.headers["X-CSRF-Token"] = lr.json()["csrf_token"]
    return client


def _row(app, mid: str) -> dict:
    with db_conn(app.state.settings.db_path) as conn:
        return dict(conn.execute("SELECT * FROM media_items WHERE id = ?", (mid,)).fetchone())


def _asset_exists(app, aid: str) -> bool:
    return bool(aid) and asset_path(app.state.settings.vault_dir, aid).exists()


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args], check=True)


def _trash_and_purge(client: TestClient, mid: str) -> None:
    assert client.delete(f"/api/media/{mid}").status_code == 200
    r = client.delete(f"/api/media/{mid}?permanent=true", headers=CONFIRM)
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------- M1
def test_m1_purging_compressed_copy_keeps_original_thumb_and_preview(tmp_path: Path):
    app = _make_app(tmp_path)
    src = tmp_path / "big.mp4"
    _make_high_bitrate_video(src, dur=3.0)
    client = _login(app)
    try:
        orig = _upload(client, src)
        r = client.post(f"/api/media/{orig['id']}/compress", json={"save_mode": "copy"})
        assert r.status_code == 200 and not r.json()["skipped"], r.text
        copy_id = r.json()["result_media_id"]
        o, c = _row(app, orig["id"]), _row(app, copy_id)
        assert c["thumb_asset_id"] and c["thumb_asset_id"] != o["thumb_asset_id"], "copy must own its thumbnail"
        assert c["preview_asset_id"] != o["preview_asset_id"], "copy must own its preview"
        assert _asset_exists(app, c["thumb_asset_id"]) and _asset_exists(app, c["preview_asset_id"])
        assert client.get(f"/api/media/{copy_id}/thumb").status_code == 200

        _trash_and_purge(client, copy_id)
        assert _asset_exists(app, o["thumb_asset_id"]), "original thumbnail deleted with the copy"
        assert _asset_exists(app, o["preview_asset_id"]), "original preview deleted with the copy"
        assert client.get(f"/api/media/{orig['id']}/thumb").status_code == 200
    finally:
        client.__exit__(None, None, None)


def test_m1_legacy_shared_assets_survive_purge_of_either_row(tmp_path: Path):
    """Copies created before the fix still share assets; purging must not delete shared files."""
    app = _make_app(tmp_path)
    src = tmp_path / "big.mp4"
    _make_high_bitrate_video(src, dur=3.0)
    client = _login(app)
    try:
        a = _upload(client, src)
        src_b = tmp_path / "big_b.mp4"
        _make_high_bitrate_video(src_b, dur=3.5)  # identical bytes would dedupe to the same row
        b = _upload(client, src_b)
        assert b["id"] != a["id"]
        ra, rb = _row(app, a["id"]), _row(app, b["id"])
        # Simulate the legacy shared state.
        with db_write_conn(app.state.settings.db_path) as conn:
            conn.execute(
                "UPDATE media_items SET thumb_asset_id = ?, preview_asset_id = ? WHERE id = ?",
                (ra["thumb_asset_id"], ra["preview_asset_id"], b["id"]),
            )
        _trash_and_purge(client, b["id"])
        assert _asset_exists(app, ra["thumb_asset_id"])
        assert _asset_exists(app, ra["preview_asset_id"])
        # Once nothing references them any more, purging the last row removes them.
        _trash_and_purge(client, a["id"])
        assert not _asset_exists(app, ra["thumb_asset_id"])
        assert not _asset_exists(app, rb["video_asset_id"])
    finally:
        client.__exit__(None, None, None)


def test_m1_empty_trash_keeps_assets_referenced_by_live_rows(tmp_path: Path):
    app = _make_app(tmp_path)
    src = tmp_path / "big.mp4"
    _make_high_bitrate_video(src, dur=3.0)
    client = _login(app)
    try:
        a = _upload(client, src)
        src_b = tmp_path / "big_b.mp4"
        _make_high_bitrate_video(src_b, dur=3.5)  # identical bytes would dedupe to the same row
        b = _upload(client, src_b)
        assert b["id"] != a["id"]
        ra = _row(app, a["id"])
        with db_write_conn(app.state.settings.db_path) as conn:
            conn.execute(
                "UPDATE media_items SET thumb_asset_id = ?, preview_asset_id = ? WHERE id = ?",
                (ra["thumb_asset_id"], ra["preview_asset_id"], b["id"]),
            )
        assert client.delete(f"/api/media/{b['id']}").status_code == 200
        r = client.post("/api/trash/empty", headers=CONFIRM)
        assert r.status_code == 200, r.text
        assert _asset_exists(app, ra["thumb_asset_id"])
        assert _asset_exists(app, ra["preview_asset_id"])
    finally:
        client.__exit__(None, None, None)


# ---------------------------------------------------------------- M2
def _watch_plaintext_inputs(monkeypatch) -> list[Path]:
    seen: list[Path] = []
    real_popen = subprocess.Popen

    class SpyPopen(real_popen):
        def __init__(self, cmd, *a, **k):
            if isinstance(cmd, (list, tuple)) and "-i" in cmd:
                p = Path(str(cmd[list(cmd).index("-i") + 1]))
                if p.suffix == ".mp4" and p.exists():
                    seen.append(p)
            super().__init__(cmd, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", SpyPopen)
    real_run = subprocess.run

    def spy_run(cmd, *a, **k):
        if isinstance(cmd, (list, tuple)) and "-i" in cmd:
            p = Path(str(cmd[list(cmd).index("-i") + 1]))
            if p.suffix == ".mp4" and p.exists():
                seen.append(p)
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy_run)
    return seen


def test_m2_compress_and_detect_crop_use_private_tmp_dir(tmp_path: Path, monkeypatch):
    app = _make_app(tmp_path)
    src = tmp_path / "big.mp4"
    _make_high_bitrate_video(src, dur=3.0)
    client = _login(app)
    try:
        item = _upload(client, src)
        tmp_root = Path(app.state.settings.tmp_dir).resolve()
        seen = _watch_plaintext_inputs(monkeypatch)
        r = client.post(f"/api/media/{item['id']}/compress", json={"save_mode": "copy"})
        assert r.status_code == 200, r.text
        d = client.post(f"/api/media/{item['id']}/detect-crop")
        assert d.status_code == 200, d.text
        # Background staging (proxy/preview workers) reads its own RAM-staged copy under /dev/shm;
        # that path is private to the service and is not what M2 is about.
        seen = [p for p in seen if not any(part.startswith("kp_stg_") for part in p.parts)]
        assert seen, "no ffmpeg input observed"
        for p in seen:
            rp = p.resolve()
            assert tmp_root in rp.parents, f"plaintext outside private tmp dir: {rp}"
            assert any(part.startswith("vp-") for part in rp.parts), rp
        leftovers = [c.name for c in tmp_root.iterdir() if c.name.startswith(("vp-comp-", "vp-cropdet-"))]
        assert leftovers == [], leftovers
        assert not list(Path("/tmp").glob("kp_comp_*")) and not list(Path("/tmp").glob("kp_cropdet_*"))
    finally:
        client.__exit__(None, None, None)


def test_m2_startup_purge_removes_stale_compress_dirs(tmp_path: Path):
    from app.config import purge_stale_temp

    app = _make_app(tmp_path)
    root = Path(app.state.settings.tmp_dir)
    root.mkdir(parents=True, exist_ok=True)
    stale = root / "vp-comp-stale"
    stale.mkdir()
    (stale / "src.mp4").write_bytes(b"x")
    stale2 = root / "vp-cropdet-stale"
    stale2.mkdir()
    purge_stale_temp(app.state.settings)
    assert not stale.exists() and not stale2.exists()

    # N3: the dirs startup removes must be the ones compress / detect-crop actually create,
    # i.e. under settings.tmp_dir. Record where those work dirs are created.
    import tempfile as _tempfile

    created: list[Path] = []
    real_mkdtemp = _tempfile.mkdtemp

    def spy_mkdtemp(*a, **k):
        path = real_mkdtemp(*a, **k)
        created.append(Path(path))
        return path

    src = tmp_path / "n3.mp4"
    _make_high_bitrate_video(src, dur=2.0)
    client = _login(app)
    try:
        item = _upload(client, src)
        _tempfile.mkdtemp = spy_mkdtemp
        try:
            assert client.post(f"/api/media/{item['id']}/compress", json={"save_mode": "copy"}).status_code == 200
            assert client.post(f"/api/media/{item['id']}/detect-crop").status_code == 200
        finally:
            _tempfile.mkdtemp = real_mkdtemp
    finally:
        client.__exit__(None, None, None)
    work = [c for c in created if c.name.startswith(("vp-comp-", "vp-cropdet-"))]
    assert len(work) >= 2, f"compress/detect-crop work dirs not observed: {[c.name for c in created]}"
    for c in work:
        assert c.parent.resolve() == root.resolve(), f"work dir outside settings.tmp_dir: {c}"


# ---------------------------------------------------------------- M3
@pytest.mark.parametrize("change", ["asset", "trash"])
def test_m3_overwrite_aborts_when_item_changed_during_encoding(tmp_path: Path, monkeypatch, change):
    import app.compress as compress

    app = _make_app(tmp_path)
    src = tmp_path / "big.mp4"
    _make_high_bitrate_video(src, dur=3.0)
    client = _login(app)
    try:
        item = _upload(client, src)
        mid = item["id"]
        before = _row(app, mid)
        real = compress._reencode_same_resolution

        def racing(*a, **k):
            out = real(*a, **k)
            with db_write_conn(app.state.settings.db_path) as conn:
                if change == "asset":
                    conn.execute("UPDATE media_items SET video_asset_id = ? WHERE id = ?", ("newer_edit_asset", mid))
                else:
                    conn.execute("UPDATE media_items SET deleted_at = '2026-12-29T00:00:00+00:00' WHERE id = ?", (mid,))
            return out

        monkeypatch.setattr(compress, "_reencode_same_resolution", racing)
        vault = Path(app.state.settings.vault_dir)
        files_before = {p for p in vault.rglob("*") if p.is_file()}
        r = client.post(f"/api/media/{mid}/compress", json={"save_mode": "overwrite"}, headers=CONFIRM)
        after = _row(app, mid)
        if change == "asset":
            assert after["video_asset_id"] == "newer_edit_asset", "newer edit was overwritten"
        else:
            assert after["video_asset_id"] == before["video_asset_id"], "trashed item was modified"
        assert r.status_code != 200 or not r.json().get("ok") or r.json().get("skipped"), r.text
        files_after = {p for p in vault.rglob("*") if p.is_file()}
        assert files_after <= files_before, f"orphan files left: {files_after - files_before}"
    finally:
        client.__exit__(None, None, None)


def test_m3_successful_overwrite_changes_thumb_revision(tmp_path: Path):
    app = _make_app(tmp_path)
    src = tmp_path / "big.mp4"
    _make_high_bitrate_video(src, dur=3.0)
    client = _login(app)
    try:
        item = _upload(client, src)
        before = _row(app, item["id"])
        r = client.post(f"/api/media/{item['id']}/compress", json={"save_mode": "overwrite"}, headers=CONFIRM)
        assert r.status_code == 200 and not r.json()["skipped"], r.text
        after = _row(app, item["id"])
        assert after["video_asset_id"] != before["video_asset_id"]
        assert after["thumb_asset_id"] != before["thumb_asset_id"], "thumb_rev must change after overwrite"
        assert _asset_exists(app, after["thumb_asset_id"])
        assert not _asset_exists(app, before["video_asset_id"])
    finally:
        client.__exit__(None, None, None)


# ---------------------------------------------------------------- M4
def test_m4_batch_limit_and_disk_space_check(tmp_path: Path, monkeypatch):
    import app.compress as compress

    app = _make_app(tmp_path)
    src = tmp_path / "big.mp4"
    _make_high_bitrate_video(src, dur=3.0)
    client = _login(app)
    try:
        item = _upload(client, src)
        limit = compress.MAX_BATCH_ITEMS
        assert limit <= 50
        r = client.post("/api/media/compress/batch", json={"media_ids": [item["id"]] * (limit + 1)})
        assert r.status_code in (400, 413, 422), r.text

        real_usage = shutil.disk_usage

        def no_space(path):
            u = real_usage(path)
            return type(u)(u.total, u.total, 0)

        monkeypatch.setattr(compress.shutil, "disk_usage", no_space)
        r = client.post(f"/api/media/{item['id']}/compress", json={"save_mode": "copy"})
        body = r.json()
        assert r.status_code >= 400 or body.get("ok") is False, body
        assert _row(app, item["id"])["video_asset_id"]
    finally:
        client.__exit__(None, None, None)


def test_m4_concurrent_compressions_respect_global_slot_limit(tmp_path: Path, monkeypatch):
    import app.compress as compress

    app = _make_app(tmp_path)
    src = tmp_path / "big.mp4"
    _make_high_bitrate_video(src, dur=3.0)
    client = _login(app)
    try:
        ids = [_upload(client, src)["id"] for _ in range(3)]
        active = [0]
        peak = [0]
        lock = threading.Lock()
        real = compress._reencode_same_resolution

        def slow(*a, **k):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            try:
                time.sleep(0.8)
                return real(*a, **k)
            finally:
                with lock:
                    active[0] -= 1

        monkeypatch.setattr(compress, "_reencode_same_resolution", slow)
        results = []

        def run(mid):
            c = TestClient(app)
            c.cookies = client.cookies
            results.append(c.post(f"/api/media/{mid}/compress", json={}, headers={"X-CSRF-Token": client.headers["X-CSRF-Token"]}))

        threads = [threading.Thread(target=run, args=(m,)) for m in ids]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
        assert len(results) == 3
        assert peak[0] <= compress.COMPRESS_SLOTS_COUNT, f"peak concurrent encodes {peak[0]}"
    finally:
        client.__exit__(None, None, None)


def test_m4_ffmpeg_timeout_kills_process_group(tmp_path: Path):
    import app.compress as compress

    marker = tmp_path / "child_alive"
    script = tmp_path / "slow.sh"
    # Parent shell spawns a child that would create the marker after 3 s unless the whole group is killed.
    script.write_text(f"#!/bin/sh\n(sleep 3; touch {marker}) &\nsleep 30\n")
    script.chmod(0o755)
    t0 = time.monotonic()
    rc, _out, _err = compress.run_killable([str(script)], timeout=1)
    assert time.monotonic() - t0 < 10
    assert rc != 0
    time.sleep(3.5)
    assert not marker.exists(), "child process survived the timeout"


# ---------------------------------------------------------------- L1
def test_l1_overwrite_and_bloated_replace_require_confirmation(tmp_path: Path):
    app = _make_app(tmp_path)
    src = tmp_path / "big.mp4"
    _make_high_bitrate_video(src, dur=3.0)
    client = _login(app)
    try:
        item = _upload(client, src)
        before = _row(app, item["id"])["video_asset_id"]
        r = client.post(f"/api/media/{item['id']}/compress", json={"save_mode": "overwrite"})
        assert r.status_code == 400, r.text
        r = client.post("/api/media/compress/batch", json={"media_ids": [item["id"]], "save_mode": "overwrite"})
        assert r.status_code == 400, r.text
        r = client.post("/api/media/bloated-edits/compress")
        assert r.status_code == 400, r.text
        assert _row(app, item["id"])["video_asset_id"] == before
        # Copy mode stays available without the destructive header.
        r = client.post(f"/api/media/{item['id']}/compress", json={"save_mode": "copy"})
        assert r.status_code == 200, r.text
    finally:
        client.__exit__(None, None, None)


# ---------------------------------------------------------------- L2
def test_l2_encode_failure_hides_paths_and_ffmpeg_stderr(tmp_path: Path, monkeypatch):
    import app.compress as compress

    app = _make_app(tmp_path)
    src = tmp_path / "big.mp4"
    _make_high_bitrate_video(src, dur=3.0)
    client = _login(app)
    try:
        item = _upload(client, src)
        monkeypatch.setattr(
            compress, "_reencode_same_resolution",
            lambda *a, **k: (False, "/tmp/vp-comp-abc/src.mp4: Invalid data found when processing input"),
        )
        r = client.post(f"/api/media/{item['id']}/compress", json={"save_mode": "copy"})
        assert r.status_code == 400, r.text
        detail = str(r.json().get("detail", ""))
        assert "/" not in detail and "ffmpeg" not in detail.lower() and "Invalid data" not in detail, detail
    finally:
        client.__exit__(None, None, None)


# ---------------------------------------------------------------- L3
def test_l3_odd_resolution_full_width_crop_succeeds(tmp_path: Path):
    app = _make_app(tmp_path)
    src = tmp_path / "odd.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=2", "-vf", "scale=641:361:flags=neighbor", "-c:v", "libx264", "-pix_fmt", "yuv444p", str(src))
    client = _login(app)
    try:
        item = _upload(client, src)
        r = client.post(
            f"/api/media/{item['id']}/edit",
            json={"crop": {"x": 0.0, "y": 0.1, "w": 1.0, "h": 0.8}, "save_mode": "copy"},
        )
        assert r.status_code in (200, 202), r.text
        job = r.json()
        jid = job.get("job_id") or job.get("id")
        status = None
        for _ in range(120):
            jobs = client.get("/api/jobs/edit").json()
            items = jobs if isinstance(jobs, list) else (jobs.get("jobs") or jobs.get("items") or [])
            jd = next((x for x in items if x.get("id") == jid), None)
            if jd and jd["status"] in ("done", "failed", "canceled"):
                status = jd
                break
            time.sleep(0.25)
        assert status and status["status"] == "done", status
    finally:
        client.__exit__(None, None, None)


# ---------------------------------------------------------------- L4
def test_l4_copy_compression_respects_storage_quota(tmp_path: Path):
    app = _make_app(tmp_path)
    src = tmp_path / "big.mp4"
    _make_high_bitrate_video(src, dur=3.0)
    client = _login(app)
    try:
        item = _upload(client, src)
        used = _row(app, item["id"])["plain_size"]
        with db_write_conn(app.state.settings.db_path) as conn:
            conn.execute("INSERT OR REPLACE INTO user_quotas (user_id, quota_bytes, updated_at) VALUES (1, ?, datetime('now'))", (int(used) + 1024,))
        with db_conn(app.state.settings.db_path) as conn:
            n_before = conn.execute("SELECT COUNT(*) AS n FROM media_items").fetchone()["n"]
        r = client.post(f"/api/media/{item['id']}/compress", json={"save_mode": "copy"})
        with db_conn(app.state.settings.db_path) as conn:
            n_after = conn.execute("SELECT COUNT(*) AS n FROM media_items").fetchone()["n"]
        assert r.status_code == 413 or (r.status_code == 200 and r.json().get("ok") is False) or r.status_code == 400, r.text
        assert n_after == n_before, "copy was stored past the quota"
    finally:
        client.__exit__(None, None, None)


# ---------------------------------------------------------------- I1
def test_i1_latest_patch_notes_fit_four_lines():
    import re
    from app.routes_system import PATCH_NOTES

    root = Path(__file__).resolve().parents[1]
    version = (root / "VERSION").read_text(encoding="utf-8").strip()
    matches = [n for n in PATCH_NOTES if n["version"] == version]
    assert len(matches) == 1, f"expected one patch note for current version {version}"
    items = matches[0]["items"]
    assert 1 <= len(items) <= 4, (version, len(items))
    assert all(item.strip() and "\n" not in item for item in items), items

    doc = root / "docs" / f"PATCH_NOTES_v{version}.md"
    if doc.exists():
        bullets = [
            line for line in doc.read_text(encoding="utf-8").splitlines()
            if re.match(r"\s*(?:[-*]|\d+[.)])\s+", line)
        ]
        assert 1 <= len(bullets) <= 4, (str(doc), len(bullets))


# ---------------------------------------------------------------- I2
def test_i2_detect_crop_fallback_respects_rotation_and_clamps(tmp_path: Path):
    from app.editor_ffmpeg import detect_black_bars_crop

    base = tmp_path / "pillar.mp4"
    rot = tmp_path / "pillar_rot.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "color=c=0xd8a040:size=320x360:rate=24:duration=2",
        "-vf", "pad=640:360:160:0:black", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(base),
    )
    _ffmpeg("-display_rotation", "90", "-i", str(base), "-c", "copy", str(rot))
    crop = detect_black_bars_crop(rot, width=0, height=0, duration_sec=2.0)
    assert crop is not None
    assert crop["x"] + crop["w"] <= 1.0 + 1e-9 and crop["y"] + crop["h"] <= 1.0 + 1e-9
    # Displayed frame is 360x640 with bars on top/bottom, so the kept area spans full width.
    assert crop["w"] > 0.95, crop
    assert crop["h"] < 0.7, crop
