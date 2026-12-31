"""Keyset (cursor) pagination for the media list.

v1.7.2 first load: the library asks for a first page (paged=1) and then follows
next_cursor. Each sort maps to an ordered list of key expressions; the cursor
stores the last row's key values plus its id, so the next page continues exactly
after that row even when rows share the same sort value.

Callers that do not send paged=1 or cursor keep the old behaviour (full list),
because older callers send limit=N and expect every item.
"""
from __future__ import annotations

import base64
import json
import math
from typing import Any, Optional

SORT_DATE = "COALESCE(NULLIF(m.taken_at, ''), m.ingested_at)"

# sort name -> list of (sql expression, "ASC" | "DESC") before the final m.id tiebreak.
SORT_KEYS: dict[str, list[tuple[str, str]]] = {
    "newest": [(SORT_DATE, "DESC"), ("m.ingested_at", "DESC")],
    "oldest": [(SORT_DATE, "ASC"), ("m.ingested_at", "ASC")],
    "title": [("LOWER(m.title)", "ASC"), ("m.ingested_at", "DESC")],
    "duration": [("m.duration_sec", "DESC"), ("m.ingested_at", "DESC")],
    "duration_asc": [("m.duration_sec", "ASC"), ("m.ingested_at", "DESC")],
    "recent": [("COALESCE(wp.updated_at, '')", "DESC"), ("m.ingested_at", "DESC")],
    "edited_recent": [("COALESCE(m.edited_at, m.ingested_at)", "DESC")],
    "parent": [
        ("LOWER(COALESCE(mp.title, m.title))", "ASC"),
        ("COALESCE(m.edited_at, m.ingested_at)", "DESC"),
    ],
    "aspect": [("(CAST(m.width AS REAL) / MAX(1, m.height))", "DESC"), ("m.ingested_at", "DESC")],
    "size": [("m.plain_size", "DESC"), ("m.ingested_at", "DESC")],
    "size_asc": [("m.plain_size", "ASC"), ("m.ingested_at", "DESC")],
}
COLLECTION_ORDER: list[tuple[str, str]] = [("ci.position", "ASC"), ("ci.added_at", "ASC")]

DEFAULT_PAGE = 120
MAX_PAGE = 500


def sort_keys(sort: str, collection_order: bool) -> list[tuple[str, str]]:
    keys = COLLECTION_ORDER if collection_order else SORT_KEYS[sort]
    # The id tiebreak follows the direction of the last key so one index scan works.
    return list(keys) + [("m.id", keys[-1][1])]


def order_by_sql(keys: list[tuple[str, str]]) -> str:
    return ", ".join(f"{expr} {direction}" for expr, direction in keys)


def select_key_sql(keys: list[tuple[str, str]]) -> str:
    return ", ".join(f"{expr} AS _k{i}" for i, (expr, _) in enumerate(keys[:-1]))


def encode_cursor(sort_id: str, row: Any, key_count: int) -> str:
    payload = {"s": sort_id, "k": [row[f"_k{i}"] for i in range(key_count)], "id": str(row["id"])}
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str, sort_id: str, key_count: int) -> tuple[list[Any], str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        values = payload["k"]
        if not isinstance(values, list):
            raise ValueError("Invalid cursor key")
        for value in values:
            if value is None or isinstance(value, str):
                if isinstance(value, str):
                    value.encode("utf-8")
                continue
            if type(value) is int and -(2 ** 63) <= value < 2 ** 63:
                continue
            if type(value) is float and math.isfinite(value):
                continue
            raise ValueError("Invalid cursor key")
        last_id = str(payload["id"])
        last_id.encode("utf-8")
    except Exception as exc:  # noqa: BLE001 - any malformed cursor is a client error
        raise ValueError("Invalid cursor") from exc
    if payload.get("s") != sort_id or len(values) != key_count:
        raise ValueError("Cursor does not match the current sort")
    return values, last_id


def keyset_where(keys: list[tuple[str, str]], values: list[Any], last_id: str) -> tuple[str, list[Any]]:
    """Rows strictly after (values..., last_id) in the sort order.

    Expands to OR of prefixes: k0 past v0, or k0 = v0 and k1 past v1, ...
    """
    all_values = list(values) + [last_id]
    clauses: list[str] = []
    params: list[Any] = []
    for i, (expr, direction) in enumerate(keys):
        parts: list[str] = []
        for j in range(i):
            parts.append(f"{keys[j][0]} IS ?")
            params.append(all_values[j])
        op = "<" if direction == "DESC" else ">"
        parts.append(f"{expr} {op} ?")
        params.append(all_values[i])
        clauses.append("(" + " AND ".join(parts) + ")")
    return "(" + " OR ".join(clauses) + ")", params


def sort_id_for(sort: str, collection_order: bool) -> str:
    return "collection" if collection_order else sort


def clamp_limit(limit: Optional[int]) -> int:
    if limit is None:
        return DEFAULT_PAGE
    return max(1, min(MAX_PAGE, int(limit)))
