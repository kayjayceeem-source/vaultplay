"""Account-scoped, versioned thumbnail URLs and their browser cache policy."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

THUMB_CACHE_CONTROL = "private, max-age=86400, stale-while-revalidate=2592000"
CLEAR_BROWSER_CACHE = '"cache"'


def media_thumb_url(owner_id: Any, media_id: Any, thumb_asset_id: Any = None) -> str:
    """Path segments keep account and thumbnail version separate from queries.

    The account segment only separates browser cache entries; the endpoint still
    checks ownership against the authenticated session.
    """
    base = f"/api/media/{media_id}/thumb"
    if owner_id is None:
        return base
    if not thumb_asset_id:
        return f"{base}/account/{int(owner_id)}"
    return f"{base}/account/{int(owner_id)}/{quote(str(thumb_asset_id), safe='')}"
