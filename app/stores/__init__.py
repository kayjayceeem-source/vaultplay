"""Domain data-access layer (stores).

Moves SQL queries out of HTTP route handlers into focused per-domain modules.
"""
from .download_store import count_queued_jobs, list_download_presets
from .media_store import count_media_badges, fetch_media_by_id, fetch_trash_and_edited_counts
from .people_store import fetch_people_list_rows

__all__ = [
    "count_media_badges",
    "count_queued_jobs",
    "fetch_media_by_id",
    "fetch_people_list_rows",
    "fetch_trash_and_edited_counts",
    "list_download_presets",
]
