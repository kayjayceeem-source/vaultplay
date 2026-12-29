"""v1.6.3: v1.6.2 review backlog L1, L2, I1 and the compression estimate range."""
from __future__ import annotations

import threading
from pathlib import Path

import app.routes_export as routes_export
import app.routes_media as routes_media
from app.db import db_conn, db_write_conn
from test_v161_d_features import _make_app, _upload
from test_v161_review_fixes import CONFIRM, _login, _row
from test_v161_d_behavior_extra import _make_normal_video


def _set_quota(app, user_id: int, quota_bytes: int) -> None:
    with db_write_conn(app.state.settings.db_path) as con:
        con.execute(
            "INSERT INTO user_quotas (user_id, quota_bytes, updated_at) VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(user_id) DO UPDATE SET quota_bytes = excluded.quota_bytes",
            (user_id, quota_bytes),
        )


def _uid(app) -> int:
    with db_conn(app.state.settings.db_path) as con:
        return int(con.execute("SELECT id FROM users WHERE username = 'tester'").fetchone()[0])


def test_l1_full_quota_reupload_of_trashed_file_restores_it(tmp_path: Path):
    app = _make_app(tmp_path)
    src = tmp_path / "quota_again.mp4"
    _make_normal_video(src, dur=2.0)
    client = _login(app)
    try:
        mid = _upload(client, src)["id"]
        assert client.delete(f"/api/media/{mid}").status_code == 200
        _set_quota(app, _uid(app), 1)  # quota is full
        with src.open("rb") as fh:
            r = client.post("/api/media/upload", files={"file": ("quota_again.mp4", fh, "video/mp4")})
        assert r.status_code == 200, (r.status_code, r.text)
        assert r.json().get("restored") is True, r.json()
        assert _row(app, mid)["deleted_at"] is None
    finally:
        client.__exit__(None, None, None)


def test_l1_full_quota_still_rejects_a_new_file(tmp_path: Path):
    app = _make_app(tmp_path)
    src = tmp_path / "quota_new.mp4"
    _make_normal_video(src, dur=2.0)
    client = _login(app)
    try:
        _set_quota(app, _uid(app), 1)
        with src.open("rb") as fh:
            r = client.post("/api/media/upload", files={"file": ("quota_new.mp4", fh, "video/mp4")})
        assert r.status_code == 413, (r.status_code, r.text)
    finally:
        client.__exit__(None, None, None)


def test_i1_duplicate_deleted_during_restore_falls_back_to_new_item(tmp_path: Path, monkeypatch):
    app = _make_app(tmp_path)
    src = tmp_path / "race.mp4"
    _make_normal_video(src, dur=2.0)
    client = _login(app)
    try:
        mid = _upload(client, src)["id"]
        real_restore = routes_export._restore_if_trashed

        def restore_then_vanish(db_path, owner_id, media_id):
            result = real_restore(db_path, owner_id, media_id)
            # Simulate a permanent delete landing between lookup and load.
            with db_write_conn(db_path) as con:
                con.execute("DELETE FROM media_items WHERE id = ?", (media_id,))
            return result

        monkeypatch.setattr(routes_export, "_restore_if_trashed", restore_then_vanish)
        with src.open("rb") as fh:
            r = client.post("/api/media/upload", files={"file": ("race.mp4", fh, "video/mp4")})
        assert r.status_code == 201, (r.status_code, r.text)
        new_id = r.json()["item"]["id"]
        assert new_id != mid
    finally:
        client.__exit__(None, None, None)


def test_l2_empty_trash_does_not_purge_item_restored_meanwhile(tmp_path: Path, monkeypatch):
    """A restore that lands while empty_trash runs must keep the item and its derived rows."""
    app = _make_app(tmp_path)
    src = tmp_path / "empty_race.mp4"
    _make_normal_video(src, dur=2.0)
    client = _login(app)
    try:
        mid = _upload(client, src)["id"]
        assert client.delete(f"/api/media/{mid}").status_code == 200
        db_path = app.state.settings.db_path
        uid = _uid(app)
        with db_write_conn(db_path) as con:
            con.execute(
                "INSERT OR REPLACE INTO media_ocr (media_id, owner_id, text, updated_at) "
                "VALUES (?, ?, 'race', datetime('now'))",
                (mid, uid),
            )

        def restore() -> None:
            with db_write_conn(db_path) as con:
                con.execute("UPDATE media_items SET deleted_at = NULL WHERE id = ?", (mid,))

        # Old order purged derived data before deleting rows: a restore landing just
        # before the purge kept the row but lost its OCR. Hook the purge call.
        ai = getattr(app.state, "ai_engine", None)
        assert ai is not None
        real_purge = ai.purge_media

        def purge_with_restore(owner_id, media_id):
            restore()
            return real_purge(owner_id, media_id)

        monkeypatch.setattr(ai, "purge_media", purge_with_restore)

        # New order deletes inside one write transaction first. A restore that starts
        # just before that transaction must either win (item kept intact) or lose
        # (item deleted); it must never leave a live item without its OCR.
        real_write = routes_media.db_write_conn
        fired = []

        def write_with_restore(path):
            if not fired:
                fired.append(True)
                t = threading.Thread(target=restore, daemon=True)
                t.start()
                t.join(0.3)  # waits if the write lock is already held
            return real_write(path)

        monkeypatch.setattr(routes_media, "db_write_conn", write_with_restore)
        r = client.post("/api/trash/empty", headers=CONFIRM)
        assert r.status_code == 200, r.text
        with db_conn(db_path) as con:
            row = con.execute("SELECT deleted_at FROM media_items WHERE id = ?", (mid,)).fetchone()
            ocr = con.execute("SELECT 1 FROM media_ocr WHERE media_id = ?", (mid,)).fetchone()
        if row is not None:
            assert ocr is not None, "item survived empty_trash but its OCR rows were purged"
    finally:
        client.__exit__(None, None, None)


def test_single_estimate_uses_sample_encode_and_is_accurate(tmp_path: Path):
    from test_v161_d_features import _make_high_bitrate_video

    app = _make_app(tmp_path)
    src = tmp_path / "est_single.mp4"
    _make_high_bitrate_video(src, dur=5.0)
    client = _login(app)
    try:
        mid = _upload(client, src)["id"]
        est = client.post("/api/media/compress/estimate", json={"media_ids": [mid], "codec": "h264"}).json()
        assert est["estimate_method"] == "sample", est
        assert est["total_estimated_bytes_low"] == est["total_estimated_bytes_high"] == est["total_estimated_bytes"]
        # M2: no temp dirs left behind in settings.tmp_dir
        leftovers = list(app.state.settings.tmp_dir.glob("vp-comp-*"))
        assert leftovers == [], leftovers
        res = client.post(f"/api/media/{mid}/compress", json={"save_mode": "copy"}).json()
        actual = res.get("after_bytes")
        assert actual and not res.get("skipped"), res
        err_pct = abs(est["total_estimated_bytes"] - actual) / actual
        assert err_pct <= 0.20, f"sample estimate off by {err_pct:.1%}: est={est['total_estimated_bytes']} actual={actual}"
    finally:
        client.__exit__(None, None, None)


def test_batch_estimate_reports_range_containing_actual_size(tmp_path: Path):
    from test_v161_d_features import _make_high_bitrate_video

    app = _make_app(tmp_path)
    s1, s2 = tmp_path / "est_b1.mp4", tmp_path / "est_b2.mp4"
    _make_high_bitrate_video(s1, dur=3.0)
    _make_high_bitrate_video(s2, dur=3.2)
    client = _login(app)
    try:
        m1 = _upload(client, s1)["id"]
        m2 = _upload(client, s2)["id"]
        est = client.post("/api/media/compress/estimate", json={"media_ids": [m1, m2], "codec": "h264"}).json()
        assert est["estimate_method"] == "range", est
        low = est["total_estimated_bytes_low"]
        high = est["total_estimated_bytes_high"]
        assert low == est["total_estimated_bytes"]
        assert high > low
        r1 = client.post(f"/api/media/{m1}/compress", json={"save_mode": "copy"}).json()
        r2 = client.post(f"/api/media/{m2}/compress", json={"save_mode": "copy"}).json()
        actual = (r1.get("after_bytes") or 0) + (r2.get("after_bytes") or 0)
        if actual and not r1.get("skipped") and not r2.get("skipped"):
            assert low <= actual <= high, (low, actual, high)
    finally:
        client.__exit__(None, None, None)


def test_sample_estimate_files_are_private_during_encoding_check(tmp_path: Path, monkeypatch):
    import os
    import stat
    import app.compress as compress
    from test_v161_d_features import _make_high_bitrate_video

    app = _make_app(tmp_path)
    src = tmp_path / "est_private.mp4"
    _make_high_bitrate_video(src, dur=5.0)
    client = _login(app)
    observed: list[dict[str, int]] = []
    real_probe = compress._probe_video_dims

    def probe(path):
        if Path(path).name == "sample.mp4":
            observed.append({
                p.name: stat.S_IMODE(p.stat().st_mode)
                for p in Path(path).parent.iterdir() if p.is_file()
            })
        return real_probe(path)

    monkeypatch.setattr(compress, "_probe_video_dims", probe)
    previous_umask = os.umask(0o022)
    try:
        mid = _upload(client, src)["id"]
        est = client.post("/api/media/compress/estimate", json={"media_ids": [mid], "codec": "h264"}).json()
        assert est["estimate_method"] == "sample", est
        assert observed, "sample output was not inspected"
        for modes in observed:
            assert set(modes) == {"src.mp4", "sample.mp4"}, modes
            assert all(mode == 0o600 for mode in modes.values()), {k: oct(v) for k, v in modes.items()}
        assert list(app.state.settings.tmp_dir.glob("vp-comp-*")) == []
    finally:
        os.umask(previous_umask)
        client.__exit__(None, None, None)


def test_full_quota_rejects_large_new_upload_before_reading_body(tmp_path: Path, monkeypatch):
    from starlette.requests import Request

    app = _make_app(tmp_path)
    src = tmp_path / "quota_early.mp4"
    _make_normal_video(src, dur=2.0)
    # An MP4 free box makes the fixture larger than normal multipart overhead.
    padding = 128 * 1024
    with src.open("ab") as fh:
        fh.write((padding + 8).to_bytes(4, "big") + b"free" + b"\0" * padding)
    original = src.read_bytes()
    client = _login(app)
    try:
        mid = _upload(client, src)["id"]
        _set_quota(app, _uid(app), 1)

        reads: list[int] = []
        real_stream = Request.stream

        async def tracked_stream(self):
            async for chunk in real_stream(self):
                reads.append(len(chunk))
                yield chunk

        monkeypatch.setattr(Request, "stream", tracked_stream)
        new_file = original + (padding + 8).to_bytes(4, "big") + b"free" + b"\0" * padding
        for url in ("/api/media/upload", "/api/v1/media/upload"):
            r = client.post(url, files={"file": ("new.mp4", new_file, "video/mp4")})
            assert r.status_code == 413, (r.status_code, r.text)
        assert reads == [], f"rejected upload still read {sum(reads)} body bytes"
        assert list(app.state.settings.tmp_dir.glob("vp-upload-*")) == []

        # Duplicate restoration must still work for a user whose quota is full.
        assert client.delete(f"/api/media/{mid}").status_code == 200
        restored = client.post("/api/media/upload", files={"file": ("same.mp4", original, "video/mp4")})
        assert restored.status_code == 200, restored.text
        assert restored.json()["restored"] is True

        # A new file that exactly fits must not fail because of multipart headers.
        different = tmp_path / "quota_exact.mp4"
        _make_normal_video(different, dur=2.5)
        with different.open("ab") as fh:
            fh.write((padding + 8).to_bytes(4, "big") + b"free" + b"\0" * padding)
        _set_quota(app, _uid(app), len(original) + different.stat().st_size)
        exact = client.post(
            "/api/media/upload",
            files={"file": ("exact.mp4", different.read_bytes(), "video/mp4")},
        )
        assert exact.status_code == 201, exact.text
    finally:
        client.__exit__(None, None, None)
