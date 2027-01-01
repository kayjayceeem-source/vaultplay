"""Compatibility facade — implementation lives in app/stores/semantic_store.py."""

from .stores.semantic_store import *  # noqa: F401,F403
from .stores.semantic_store import (  # noqa: F401
    _default_http_post,
    _pack_vector,
)
