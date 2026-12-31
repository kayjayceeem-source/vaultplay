"""A later profile sync stops after consecutive posts that are already saved."""
from __future__ import annotations

from app.auth import utc_now_iso
from app.db import db_conn
from app.downloader_options import save_user_cookies

from test_v172_instagram_batch import COOKIE, _insert_batch, _prepare, env  # noqa: F401


def _cookie(env):
    from pathlib import Path
    from app.config import make_private_tempdir
    from app.downloader_options import materialize_user_cookies

    save_user_cookies(env["settings"], env["mk"], env["uid"], COOKIE, env["tmp_path"])
    cookie_dir = Path(make_private_tempdir(env["settings"], prefix="kp-bck-"))
    return materialize_user_cookies(env["settings"], env["mk"], env["uid"], cookie_dir)


def _expand(env, worker, cookie_path, url):
    from app.instagram_batch import expand_instagram_batch

    batch_id = _insert_batch(env, url)
    expand_instagram_batch(
        worker, batch_id, env["uid"], url, "best",
        {"allow_playlist": True, "use_cookies": False}, None, cookie_path,
    )
    return batch_id


def test_resync_stops_after_known_posts_only_after_a_full_listing(env, monkeypatch):
    worker = _prepare(env, monkeypatch)
    cookie_path = _cookie(env)
    url = "https://www.instagram.com/some.user/reels/"

    first = _expand(env, worker, cookie_path, url)
    with db_conn(env["db_path"]) as con:
        first_count = con.execute(
            "SELECT COUNT(*) AS c FROM download_jobs WHERE batch_id = ?", (first,)
        ).fetchone()["c"]
        synced = con.execute(
            "SELECT section FROM instagram_profile_syncs WHERE owner_id = ? AND username = ?",
            (env["uid"], "some.user"),
        ).fetchall()
    assert first_count == 14
    assert [row["section"] for row in synced] == ["reels"]

    now = utc_now_iso()
    with db_conn(env["db_path"]) as con:
        for i in range(14):
            code = f"R{i:02d}"
            con.execute(
                "INSERT INTO media_items "
                "(id, owner_id, title, video_asset_id, thumb_asset_id, preview_asset_id, source_name, source_video_id, created_at, ingested_at) "
                "VALUES (?, ?, ?, 'a', 't', 'p', ?, ?, ?, ?)",
                (f"m{code}", env["uid"], code, f"{code} [{code}].mp4", code, now, now),
            )
        con.execute("DELETE FROM download_jobs WHERE batch_id = ?", (first,))

    second = _expand(env, worker, cookie_path, url)
    with db_conn(env["db_path"]) as con:
        second_count = con.execute(
            "SELECT COUNT(*) AS c FROM download_jobs WHERE batch_id = ?", (second,)
        ).fetchone()["c"]
        batch = con.execute(
            "SELECT status, error_message FROM download_batches WHERE id = ?", (second,)
        ).fetchone()
    assert second_count == 0
    assert batch["status"] == "ready"
