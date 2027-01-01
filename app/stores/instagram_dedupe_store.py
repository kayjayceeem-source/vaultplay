"""Instagram shortcode dedupe against the owner's library and earlier jobs."""
from __future__ import annotations

from typing import Any

from ..instagram_listing import instagram_shortcode


def known_instagram_codes(con: Any, owner_id: int) -> set[str]:
    """Shortcodes already present for this owner, excluding deleted library media."""
    oid = int(owner_id)
    codes: set[str] = set()
    rows = con.execute(
        "SELECT source_video_id FROM media_items "
        "WHERE owner_id = ? AND deleted_at IS NULL AND source_video_id != ''",
        (oid,),
    ).fetchall()
    for row in rows:
        codes.add(str(row["source_video_id"]))

    mapped = con.execute(
        "SELECT s.post_code FROM instagram_media_sources s "
        "JOIN media_items m ON m.id = s.media_item_id "
        "WHERE s.owner_id = ? AND m.deleted_at IS NULL",
        (oid,),
    ).fetchall()
    for row in mapped:
        codes.add(str(row["post_code"]))

    jobs = con.execute(
        "SELECT url, media_ids_json, status FROM download_jobs "
        "WHERE owner_id = ? AND status IN "
        "('queued','paused','sleeping','downloading','ingesting','done')",
        (oid,),
    ).fetchall()
    import json

    for row in jobs:
        code = instagram_shortcode(str(row["url"] or ""))
        if not code:
            continue
        if str(row["status"]) == "done":
            try:
                media_ids = json.loads(row["media_ids_json"] or "[]")
            except ValueError:
                media_ids = []
            if not media_ids:
                continue
            placeholders = ",".join("?" for _ in media_ids)
            alive = con.execute(
                f"SELECT 1 FROM media_items WHERE owner_id = ? AND deleted_at IS NULL "
                f"AND id IN ({placeholders}) LIMIT 1",
                [oid, *[str(m) for m in media_ids]],
            ).fetchone()
            if alive is None:
                continue
        codes.add(code)
    return codes


def record_instagram_source(
    con: Any,
    owner_id: int,
    post_code: str,
    media_item_id: str,
    media_id: str = "",
) -> None:
    con.execute(
        "INSERT OR IGNORE INTO instagram_media_sources "
        "(owner_id, post_code, media_id, media_item_id) VALUES (?, ?, ?, ?)",
        (int(owner_id), post_code, media_id, media_item_id),
    )


def backfill_instagram_media_sources(con: Any) -> int:
    """Map completed Instagram jobs to their saved media. Safe to run repeatedly."""
    import json

    rows = con.execute(
        "SELECT owner_id, url, media_ids_json FROM download_jobs "
        "WHERE status = 'done' AND url LIKE '%instagram.com/%'"
    ).fetchall()
    added = 0
    for row in rows:
        code = instagram_shortcode(str(row["url"] or ""))
        if not code:
            continue
        try:
            media_ids = json.loads(row["media_ids_json"] or "[]")
        except ValueError:
            continue
        if not isinstance(media_ids, list):
            continue
        for media_id in media_ids:
            exists = con.execute(
                "SELECT 1 FROM media_items WHERE id = ? AND owner_id = ?",
                (str(media_id), int(row["owner_id"])),
            ).fetchone()
            if exists is None:
                continue
            already = con.execute(
                "SELECT 1 FROM instagram_media_sources "
                "WHERE owner_id = ? AND post_code = ? AND media_item_id = ? LIMIT 1",
                (int(row["owner_id"]), code, str(media_id)),
            ).fetchone()
            if already is not None:
                continue
            before = con.total_changes
            record_instagram_source(con, int(row["owner_id"]), code, str(media_id), "")
            if con.total_changes > before:
                added += 1
    return added
