"""Declarative HTTP router registry.

Keeps app/main.py thin (low fan-out) and makes adding a new route module a
single line in ROUTE_MODULES.
"""
from __future__ import annotations

import importlib
from typing import Any

ROUTE_MODULES: tuple[str, ...] = (
    "app.routes_system",
    "app.routes_auth",
    "app.routes_compress",
    "app.routes_media",
    "app.routes_media_stream",
    "app.routes_library",
    "app.routes_edit",
    "app.routes_studio",
    "app.routes_export",
    "app.routes_extras",
    "app.routes_downloads",
    "app.routes_admin",
    "app.routes_ai",
    "app.routes_people",
    "app.routes_events",
)


def mount_all_routers(app: Any) -> list[str]:
    """Import and include every registered FastAPI router on `app`."""
    mounted: list[str] = []
    for mod_name in ROUTE_MODULES:
        mod = importlib.import_module(mod_name)
        router = getattr(mod, "router", None)
        if router is not None:
            app.include_router(router)
            mounted.append(mod_name)
    return mounted
