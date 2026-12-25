"""Static asset cache busting: versioned URLs plus smart Cache-Control."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from urllib.parse import parse_qs

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

# Matches href/src pointing at a /static/*.css or /static/*.js file, with or
# without an existing query string, so every reference gets the current token.
_ASSET_REF = re.compile(
    r'(?P<attr>\b(?:href|src)="/static/(?P<file>[^"]+?\.(?:css|js)))(?:\?[^"]*)?"'
)

IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
REVALIDATE_CACHE = "no-cache, must-revalidate"


def compute_asset_token(static_dir: Path, version: str) -> str:
    """Return "<version>-<sha256[:8]>" over every static file's name and bytes.

    Deterministic for identical content, so restarts without changes keep the
    same URLs (and the browser cache), while any asset edit changes the token.
    """
    digest = hashlib.sha256()
    for path in sorted(p for p in static_dir.rglob("*") if p.is_file()):
        digest.update(path.relative_to(static_dir).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return f"{version}-{digest.hexdigest()[:8]}"


def inject_asset_token(html: str, token: str) -> str:
    """Append ?v=<token> to every /static/*.css and /static/*.js reference."""

    def _replace(match: re.Match[str]) -> str:
        return f'{match.group("attr")}?v={token}"'

    return _ASSET_REF.sub(_replace, html)


class VersionedStaticFiles(StaticFiles):
    """StaticFiles that marks responses immutable only for the current ?v= token.

    Unversioned or stale-token requests get no-cache so browsers and Cloudflare
    must revalidate instead of serving an old asset next to new HTML.
    """

    def __init__(self, *, directory: str, asset_token: str) -> None:
        super().__init__(directory=directory)
        self.asset_token = asset_token

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        requested = query.get("v", [""])
        if len(requested) == 1 and requested[0] == self.asset_token:
            response.headers["Cache-Control"] = IMMUTABLE_CACHE
        else:
            response.headers["Cache-Control"] = REVALIDATE_CACHE
        return response
