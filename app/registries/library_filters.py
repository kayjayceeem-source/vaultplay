"""Registry for library media filters (e.g., edited, originals).

To add a new library filter, call `register_library_filter(name, sql_where)`.
`routes_media.py` queries this registry automatically.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LibraryFilterSpec:
    name: str
    sql_where: str
    description: str = ""


_FILTERS: dict[str, LibraryFilterSpec] = {}


def register_library_filter(name: str, sql_where: str, *, description: str = "") -> LibraryFilterSpec:
    key = name.strip().lower()
    spec = LibraryFilterSpec(name=key, sql_where=sql_where, description=description)
    _FILTERS[key] = spec
    return spec


def get_library_filter_sql(name: str | None) -> str | None:
    if not name:
        return None
    spec = _FILTERS.get(name.strip().lower())
    return spec.sql_where if spec is not None else None


def list_library_filters() -> list[LibraryFilterSpec]:
    return list(_FILTERS.values())


# Built-in library filters
register_library_filter(
    "edited",
    "(m.parent_media_id IS NOT NULL OR m.edited_at IS NOT NULL)",
    description="Edited or derived media items",
)
register_library_filter(
    "originals",
    "m.parent_media_id IS NULL",
    description="Original unedited media items",
)
