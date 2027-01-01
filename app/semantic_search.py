"""Compatibility facade — implementation lives in app/stores/semantic_store.py."""

from .stores.semantic_store import *  # noqa: F401,F403
from .stores.semantic_store import default_http_post as _default_http_post  # noqa: F401
from .stores.semantic_store import pack_vector as _pack_vector  # noqa: F401
