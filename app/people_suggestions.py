"""Stored per-person centroids and stored merge suggestions (v1.7.1).

Read path: if the owner's stored suggestions match the current data_version
(triggers in people_cache_schema bump it on every relevant change), return them.
Otherwise refresh only dirty centroids, rebuild suggestions once, store, return.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np

from .auth import utc_now_iso
from .db import db_conn, db_write_conn
from .people_cache_schema import CACHE_FORMAT

# Parsed payloads kept in memory per DB file, keyed by the stored built_at stamp.
_PARSED: dict[tuple[str, int], tuple[str, list[dict[str, Any]]]] = {}

# Rows per block when comparing centroids; bounds the temporary similarity block.
_BLOCK = 512


def _unpack(blob: bytes | None) -> np.ndarray | None:
    from .face_engine import unpack_embedding

    return unpack_embedding(blob)


def _load_person_faces(con: Any, owner_id: int, person_ids: list[str] | None) -> dict[str, dict[str, Any]]:
    """Group visible face embeddings by person, in the same row order as the old query."""
    sql = (
        "SELECT p.id AS person_id, f.embedding "
        "FROM people p "
        "JOIN media_faces f ON f.person_id = p.id AND f.owner_id = p.owner_id "
        "JOIN media_items m ON m.id = f.media_id AND m.owner_id = p.owner_id AND m.deleted_at IS NULL "
        "WHERE p.owner_id = ? AND f.embedding IS NOT NULL"
    )
    params: list[Any] = [int(owner_id)]
    if person_ids is not None:
        if not person_ids:
            return {}
        sql += " AND p.id IN (" + ",".join("?" for _ in person_ids) + ")"
        params.extend(person_ids)
    grouped: dict[str, dict[str, Any]] = {}
    for r in con.execute(sql, params):
        pid = str(r["person_id"])
        entry = grouped.setdefault(pid, {"vecs": []})
        emb = _unpack(r["embedding"])
        if emb is not None:
            entry["vecs"].append(emb)
    return grouped


def _centroid(vecs: list[np.ndarray]) -> tuple[int, np.ndarray | None, int]:
    """Same centroid math as the original find_merge_suggestions."""
    if not vecs:
        return 0, None, 0
    dim = vecs[0].shape[0]
    same = [v for v in vecs if v.shape[0] == dim]
    if not same:
        return int(dim), None, 0
    c = np.mean(np.stack(same, axis=0), axis=0)
    norm = float(np.linalg.norm(c))
    if norm <= 0:
        return int(dim), None, len(same)
    return int(dim), np.asarray(c / norm, dtype=np.float64), len(same)


def _visible_counts(con: Any, owner_id: int) -> dict[str, int]:
    """Face counts as the People list counts them (all faces on non-trashed media)."""
    rows = con.execute(
        "SELECT f.person_id AS pid, COUNT(*) AS c FROM media_faces f "
        "JOIN media_items m ON m.id = f.media_id AND m.owner_id = f.owner_id AND m.deleted_at IS NULL "
        "WHERE f.owner_id = ? AND f.person_id IS NOT NULL GROUP BY f.person_id",
        (int(owner_id),),
    ).fetchall()
    return {str(r["pid"]): int(r["c"]) for r in rows}


def refresh_dirty_centroids(con: Any, owner_id: int) -> int:
    """Recompute centroids only for people whose faces changed. Returns how many were refreshed."""
    known = {
        str(r["person_id"]): int(r["dirty"])
        for r in con.execute(
            "SELECT person_id, dirty FROM people_centroids WHERE owner_id = ?", (int(owner_id),)
        )
    }
    people = [
        str(r["id"]) for r in con.execute("SELECT id FROM people WHERE owner_id = ?", (int(owner_id),))
    ]
    todo = [pid for pid in people if known.get(pid, 1) == 1]
    if not todo:
        return 0
    grouped = _load_person_faces(con, owner_id, todo)
    visible = _visible_counts(con, owner_id)
    for pid in todo:
        dim, c, count = _centroid(grouped.get(pid, {"vecs": []})["vecs"])
        con.execute(
            "INSERT INTO people_centroids(person_id, owner_id, dim, face_count, visible_face_count, centroid, dirty) "
            "VALUES (?, ?, ?, ?, ?, ?, 0) "
            "ON CONFLICT(person_id) DO UPDATE SET dim = excluded.dim, face_count = excluded.face_count, "
            "visible_face_count = excluded.visible_face_count, centroid = excluded.centroid, dirty = 0",
            (
                pid, int(owner_id), dim, count, visible.get(pid, 0),
                None if c is None else c.tobytes(),
            ),
        )
    return len(todo)


def _person_order(con: Any, owner_id: int) -> list[str]:
    """Person ids in the row order the original suggestion query produced (first appearance)."""
    seen: dict[str, None] = {}
    for r in con.execute(
        "SELECT p.id AS person_id "
        "FROM people p "
        "JOIN media_faces f ON f.person_id = p.id AND f.owner_id = p.owner_id "
        "JOIN media_items m ON m.id = f.media_id AND m.owner_id = p.owner_id AND m.deleted_at IS NULL "
        "WHERE p.owner_id = ? AND p.is_hidden = 0 AND f.embedding IS NOT NULL",
        (int(owner_id),),
    ):
        seen.setdefault(str(r["person_id"]), None)
    return list(seen)


def _topk_pairs(mat: np.ndarray, threshold: float, k: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Candidate pairs from per-person top-k neighbour search, returned in triu order.

    A pair among the global closest k is among the k nearest of each endpoint, so
    keeping each person's k nearest (plus ties at the k-th distance) keeps every
    pair the old all-pairs selection could return.
    """
    n = mat.shape[0]
    left_parts: list[np.ndarray] = []
    right_parts: list[np.ndarray] = []
    dist_parts: list[np.ndarray] = []
    kk = min(max(k, 1), n - 1)
    for start in range(0, n, _BLOCK):
        stop = min(n, start + _BLOCK)
        dists = np.maximum(0.0, 1.0 - (mat[start:stop] @ mat.T))
        for bi in range(stop - start):
            i = start + bi
            row = dists[bi].copy()
            row[i] = np.inf
            if kk >= n - 1:
                cutoff = threshold
            else:
                others = np.delete(row, i)
                cutoff = min(threshold, float(np.partition(others, kk - 1)[kk - 1]))
            js = np.flatnonzero((row <= threshold) & (row <= cutoff + 1e-9))
            js = js[js > i] if True else js
            # pairs where i is the smaller index are collected here; pairs where the
            # neighbour is smaller are collected when that neighbour is the row only
            # if i is within its top-k. Collect both directions, then dedupe.
            js_all = np.flatnonzero((row <= threshold) & (row <= cutoff + 1e-9))
            a = np.minimum(i, js_all)
            b = np.maximum(i, js_all)
            left_parts.append(a)
            right_parts.append(b)
            dist_parts.append(row[js_all])
    if not left_parts:
        empty = np.zeros(0, dtype=np.intp)
        return empty, empty, np.zeros(0)
    left = np.concatenate(left_parts)
    right = np.concatenate(right_parts)
    dist = np.concatenate(dist_parts)
    order = np.lexsort((right, left))
    left, right, dist = left[order], right[order], dist[order]
    keep = np.ones(left.size, dtype=bool)
    if left.size > 1:
        keep[1:] = (left[1:] != left[:-1]) | (right[1:] != right[:-1])
    return left[keep], right[keep], dist[keep]


def build_suggestions(con: Any, owner_id: int, max_distance: float) -> list[dict[str, Any]]:
    """Build the full ordered suggestion list from stored centroids."""
    from .face_engine import _closest_merge_candidates

    order = _person_order(con, owner_id)
    if len(order) < 2:
        return []
    meta = {
        str(r["id"]): r
        for r in con.execute("SELECT id, name FROM people WHERE owner_id = ?", (int(owner_id),))
    }
    stored = {
        str(r["person_id"]): r
        for r in con.execute(
            "SELECT person_id, dim, face_count, visible_face_count, centroid FROM people_centroids WHERE owner_id = ?",
            (int(owner_id),),
        )
    }
    entries: list[dict[str, Any]] = []
    for pid in order:
        row = stored.get(pid)
        if row is None or row["centroid"] is None:
            continue
        entries.append({
            "id": pid,
            "name": str(meta[pid]["name"] or "") if pid in meta else "",
            "count": int(row["face_count"]),
            "visible": int(row["visible_face_count"]),
            "dim": int(row["dim"]),
            "c": np.frombuffer(row["centroid"], dtype=np.float64),
        })

    threshold = min(1.5, float(max_distance) * 1.25)
    by_dim: dict[int, list[int]] = {}
    for idx, e in enumerate(entries):
        by_dim.setdefault(e["dim"], []).append(idx)

    left_parts: list[np.ndarray] = []
    right_parts: list[np.ndarray] = []
    dist_parts: list[np.ndarray] = []
    for dim_indices in by_dim.values():
        if len(dim_indices) < 2:
            continue
        mat = np.stack([entries[k]["c"] for k in dim_indices]).astype(np.float64, copy=False)
        left, right, dists = _topk_pairs(mat, threshold, len(dim_indices))
        mapping = np.asarray(dim_indices, dtype=np.intp)
        left_parts.append(mapping[left])
        right_parts.append(mapping[right])
        dist_parts.append(dists)

    if not dist_parts:
        return []
    distances = np.concatenate(dist_parts)
    left = np.concatenate(left_parts)
    right = np.concatenate(right_parts)
    suggestions: list[dict[str, Any]] = []
    for h in range(int(distances.size)):
        info_a = entries[int(left[h])]
        info_b = entries[int(right[h])]
        dist = float(distances[h])
        if info_b["name"] and not info_a["name"]:
            t, s = info_b, info_a
        else:
            t, s = info_a, info_b
        suggestions.append({
            "target_id": t["id"],
            "target_name": t["name"],
            "target_count": t["count"],
            "source_id": s["id"],
            "source_name": s["name"],
            "source_count": s["count"],
            "distance": round(dist, 4),
            "similarity": round(max(0.0, 1.0 - dist), 4),
            "_distance": dist,
            "_target_visible": t["visible"],
            "_source_visible": s["visible"],
        })
    # Keep pair (triu) order; the stable sort by distance happens in _select.
    return suggestions


def _select(suggestions: list[dict[str, Any]], limit: int, min_visible: int) -> list[dict[str, Any]]:
    from .face_engine import _closest_merge_candidates

    if min_visible > 1:
        suggestions = [
            s for s in suggestions
            if s["_target_visible"] >= min_visible and s["_source_visible"] >= min_visible
        ]
    if not suggestions:
        return []
    # Use the unrounded distances, like the original selection.
    distances = np.asarray([s["_distance"] for s in suggestions], dtype=np.float64)
    picked = [suggestions[h] for h in _closest_merge_candidates(distances, limit)]
    picked.sort(key=lambda s: s["distance"])
    out = []
    for s in picked[:limit]:
        out.append({k: v for k, v in s.items() if not k.startswith("_")})
    return out


def get_stored_merge_suggestions(
    db_path: Path,
    owner_id: int,
    *,
    max_distance: float = 0.5,
    limit: int = 10,
    min_visible_faces: int = 0,
) -> list[dict[str, Any]]:
    """Return merge suggestions from storage; rebuild once only when data or settings changed."""
    oid = int(owner_id)
    with db_conn(db_path) as con:
        state = con.execute(
            "SELECT data_version, built_version, built_max_distance, built_format, payload, build_seq "
            "FROM people_suggestion_state WHERE owner_id = ?",
            (oid,),
        ).fetchone()
        dirty = con.execute(
            "SELECT 1 FROM people_centroids WHERE owner_id = ? AND dirty = 1 LIMIT 1", (oid,)
        ).fetchone()
        clean = (
            state is not None
            and dirty is None
            and int(state["built_version"]) == int(state["data_version"])
            and int(state["built_format"]) == CACHE_FORMAT
            and state["built_max_distance"] is not None
            and float(state["built_max_distance"]) == float(max_distance)
        )
        if clean:
            key = (str(db_path), oid)
            stamp = str(state["build_seq"])
            hit = _PARSED.get(key)
            if hit is not None and hit[0] == stamp:
                payload = hit[1]
            else:
                payload = json.loads(state["payload"])
                _PARSED[key] = (stamp, payload)
            return _select(payload, limit, min_visible_faces)

    with db_write_conn(db_path) as con:
        con.execute(
            "INSERT INTO people_suggestion_state(owner_id) VALUES (?) ON CONFLICT(owner_id) DO NOTHING",
            (oid,),
        )
        version = int(
            con.execute(
                "SELECT data_version FROM people_suggestion_state WHERE owner_id = ?", (oid,)
            ).fetchone()["data_version"]
        )
        refresh_dirty_centroids(con, oid)
        payload = build_suggestions(con, oid, max_distance)
        con.execute(
            "UPDATE people_suggestion_state SET built_version = ?, built_max_distance = ?, "
            "built_format = ?, payload = ?, built_at = ?, build_seq = build_seq + 1 WHERE owner_id = ?",
            (version, float(max_distance), CACHE_FORMAT, json.dumps(payload), utc_now_iso(), oid),
        )
    return _select(payload, limit, min_visible_faces)
