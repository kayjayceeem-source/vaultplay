"""Stored per-person centroids and stored merge suggestions (v1.7.1).

Read path: if the owner's stored suggestions match the current data_version
(triggers in people_cache_schema bump it on every relevant change), return them.
Otherwise refresh only dirty centroids, rebuild suggestions once, store, return.
"""

from __future__ import annotations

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


def _visible_counts(con: Any, owner_id: int, person_ids: list[str] | None = None) -> dict[str, int]:
    """Face counts as the People list counts them (all faces on non-trashed media)."""
    sql = (
        "SELECT f.person_id AS pid, COUNT(*) AS c FROM media_faces f "
        "JOIN media_items m ON m.id = f.media_id AND m.owner_id = f.owner_id AND m.deleted_at IS NULL "
        "WHERE f.owner_id = ? AND f.person_id IS NOT NULL"
    )
    params: list[Any] = [int(owner_id)]
    if person_ids is not None:
        if not person_ids:
            return {}
        sql += " AND f.person_id IN (" + ",".join("?" for _ in person_ids) + ")"
        params.extend(person_ids)
    rows = con.execute(sql + " GROUP BY f.person_id", params).fetchall()
    return {str(r["pid"]): int(r["c"]) for r in rows}


def refresh_dirty_centroids(con: Any, owner_id: int) -> int:
    """Recompute centroids only for people whose faces changed. Returns how many were refreshed."""
    todo = [
        str(r["id"])
        for r in con.execute(
            "SELECT p.id AS id FROM people p LEFT JOIN people_centroids c ON c.person_id = p.id "
            "WHERE p.owner_id = ? AND (c.person_id IS NULL OR c.dirty = 1)",
            (int(owner_id),),
        )
    ]
    if not todo:
        return 0
    grouped = _load_person_faces(con, owner_id, todo)
    visible = _visible_counts(con, owner_id, todo)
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
            "_left": info_a["id"],
            "_right": info_b["id"],
        })
    # Keep pair (triu) order; the stable sort by distance happens in _select.
    return suggestions


def _select(suggestions: list[dict[str, Any]], limit: int, min_visible: int) -> list[dict[str, Any]]:
    from .face_engine import closest_merge_candidates as _closest_merge_candidates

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



# In-memory copy of stored pairs per DB/owner, keyed by build_seq.
_PAIRS: dict[tuple[str, int], tuple[int, list[dict[str, Any]]]] = {}
# Materialized pair tuples and person info, so an incremental update patches memory
# instead of reloading and rebuilding every stored pair.
_STATE: dict[tuple[str, int], dict[str, Any]] = {}
_BUILDING: set[tuple[str, int]] = set()
_BUILD_LOCK = __import__("threading").Lock()


def _pair_from_suggestion(s: dict[str, Any]) -> tuple[Any, ...]:
    left, right = s["_left"], s["_right"]
    if left == s["target_id"]:
        lc, rc = s["target_count"], s["source_count"]
        lv, rv = s["_target_visible"], s["_source_visible"]
    else:
        lc, rc = s["source_count"], s["target_count"]
        lv, rv = s["_source_visible"], s["_target_visible"]
    return (left, right, float(s["_distance"]), int(lc), int(rc), int(lv), int(rv))


def _write_all_pairs(con: Any, owner_id: int, suggestions: list[dict[str, Any]]) -> None:
    con.execute("DELETE FROM people_suggestion_pairs WHERE owner_id = ?", (int(owner_id),))
    con.executemany(
        "INSERT OR REPLACE INTO people_suggestion_pairs"
        "(owner_id, left_id, right_id, distance, left_count, right_count, left_visible, right_visible) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(int(owner_id),) + _pair_from_suggestion(s) for s in suggestions],
    )


def _refresh_cached_people(
    con: Any,
    owner_id: int,
    affected: set[str],
    cached: dict[str, Any],
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Update cached person info for affected people only; recompute order."""
    info = dict(cached["info"])
    ids = [pid for pid in affected]
    if ids:
        marks = ",".join("?" for _ in ids)
        hidden = {str(r["id"]) for r in con.execute(
            f"SELECT id, is_hidden FROM people WHERE owner_id = ? AND id IN ({marks})", [int(owner_id), *ids]
        ) if int(r["is_hidden"] or 0)}
        meta = {
            str(r["id"]): str(r["name"] or "")
            for r in con.execute(
                f"SELECT id, name, is_hidden FROM people WHERE owner_id = ? AND id IN ({marks})",
                [int(owner_id), *ids],
            )
        }
        stored = {
            str(r["person_id"]): r
            for r in con.execute(
                f"SELECT person_id, dim, face_count, visible_face_count, centroid FROM people_centroids "
                f"WHERE owner_id = ? AND person_id IN ({marks})",
                [int(owner_id), *ids],
            )
        }
        for pid in ids:
            row = stored.get(pid)
            if pid not in meta or pid in hidden or row is None or row["centroid"] is None:
                info.pop(pid, None)
                continue
            info[pid] = {
                "name": meta[pid],
                "count": int(row["face_count"]),
                "visible": int(row["visible_face_count"]),
                "dim": int(row["dim"]),
                "c": np.frombuffer(row["centroid"], dtype=np.float64),
            }
    previous = list(cached.get("order") or [])
    if previous == sorted(previous):
        # The stored query walks idx_media_faces_owner_person, so order is person-id order.
        order = sorted(info)
    else:
        order = [pid for pid in _person_order(con, owner_id) if pid in info]
    return order, info


def _load_people(con: Any, owner_id: int) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Visible person order plus per-person stored centroid info and current name/hidden."""
    order = _person_order(con, owner_id)
    meta = {
        str(r["id"]): {"name": str(r["name"] or ""), "hidden": int(r["is_hidden"] or 0)}
        for r in con.execute("SELECT id, name, is_hidden FROM people WHERE owner_id = ?", (int(owner_id),))
    }
    stored = {
        str(r["person_id"]): r
        for r in con.execute(
            "SELECT person_id, dim, face_count, visible_face_count, centroid FROM people_centroids WHERE owner_id = ?",
            (int(owner_id),),
        )
    }
    info: dict[str, dict[str, Any]] = {}
    kept: list[str] = []
    for pid in order:
        row = stored.get(pid)
        if row is None or row["centroid"] is None or pid not in meta:
            continue
        kept.append(pid)
        info[pid] = {
            "name": meta[pid]["name"],
            "count": int(row["face_count"]),
            "visible": int(row["visible_face_count"]),
            "dim": int(row["dim"]),
            "c": np.frombuffer(row["centroid"], dtype=np.float64),
        }
    return kept, info


def _pairs_for_people(
    affected: set[str],
    order: list[str],
    info: dict[str, dict[str, Any]],
    threshold: float,
) -> list[tuple[Any, ...]]:
    """All under-threshold pairs that touch an affected person (top-K with K = all)."""
    pos = {pid: i for i, pid in enumerate(order)}
    out: dict[tuple[str, str], tuple[Any, ...]] = {}
    by_dim: dict[int, list[str]] = {}
    for pid in order:
        by_dim.setdefault(info[pid]["dim"], []).append(pid)
    for pid in affected:
        if pid not in pos:
            continue
        group = by_dim.get(info[pid]["dim"], [])
        if len(group) < 2:
            continue
        mat = np.stack([info[q]["c"] for q in group])
        dists = np.maximum(0.0, 1.0 - mat @ info[pid]["c"])
        for j, q in enumerate(group):
            if q == pid or float(dists[j]) > threshold:
                continue
            a, b = (pid, q) if pos[pid] < pos[q] else (q, pid)
            out[(a, b)] = (
                a, b, float(dists[j]),
                info[a]["count"], info[b]["count"],
                info[a]["visible"], info[b]["visible"],
            )
    return list(out.values())


def _affected_people(con: Any, owner_id: int) -> set[str]:
    ids = {
        str(r["person_id"])
        for r in con.execute(
            "SELECT person_id FROM people_centroids WHERE owner_id = ? AND dirty = 1", (int(owner_id),)
        )
    }
    ids |= {
        str(r["person_id"])
        for r in con.execute(
            "SELECT person_id FROM people_suggestion_changed WHERE owner_id = ?", (int(owner_id),)
        )
    }
    return ids


def incremental_update(
    con: Any,
    owner_id: int,
    max_distance: float,
    cached: dict[str, Any] | None = None,
) -> tuple[set[str], list[tuple[Any, ...]], list[str], dict[str, dict[str, Any]]]:
    """Refresh only affected centroids and replace only pairs touching affected people."""
    oid = int(owner_id)
    affected = _affected_people(con, oid)
    refresh_dirty_centroids(con, oid)
    if cached is not None and isinstance(cached.get("info"), dict):
        order, info = _refresh_cached_people(con, oid, affected, cached)
    else:
        order, info = _load_people(con, oid)
    threshold = min(1.5, float(max_distance) * 1.25)
    rows = _pairs_for_people(affected, order, info, threshold)
    # Pair rows are persisted in the background; memory is the read source until then.
    return affected, rows, order, info


def _dicts_from_rows(
    rows: list[tuple[Any, ...]],
    order: list[str],
    info: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Turn stored pair tuples into suggestion dicts in triu order of the current person order."""
    pos = {pid: i for i, pid in enumerate(order)}
    items = []
    for left, right, dist, lc, rc, lv, rv in rows:
        if left not in pos or right not in pos:
            continue
        if pos[left] > pos[right]:
            left, right = right, left
            lc, rc, lv, rv = rc, lc, rv, lv
        items.append((pos[left], pos[right], left, right, float(dist), lc, rc, lv, rv))
    items.sort(key=lambda x: (x[0], x[1]))
    out = []
    for _pa, _pb, a, b, dist, ac, bc, av, bv in items:
        na, nb = info[a]["name"], info[b]["name"]
        if nb and not na:
            t, sid, tn, sn, tc, sc, tv, sv = b, a, nb, na, bc, ac, bv, av
        else:
            t, sid, tn, sn, tc, sc, tv, sv = a, b, na, nb, ac, bc, av, bv
        out.append({
            "target_id": t, "target_name": tn, "target_count": int(tc),
            "source_id": sid, "source_name": sn, "source_count": int(sc),
            "distance": round(dist, 4),
            "similarity": round(max(0.0, 1.0 - dist), 4),
            "_distance": dist,
            "_target_visible": int(tv), "_source_visible": int(sv),
            "_left": a, "_right": b,
        })
    return out


def _read_pairs(con: Any, owner_id: int) -> list[dict[str, Any]]:
    """Stored pairs as suggestion dicts, in the same triu order as a full build."""
    oid = int(owner_id)
    order, info = _load_people(con, oid)
    pos = {pid: i for i, pid in enumerate(order)}
    rows = con.execute(
        "SELECT left_id, right_id, distance, left_count, right_count, left_visible, right_visible "
        "FROM people_suggestion_pairs WHERE owner_id = ?",
        (oid,),
    ).fetchall()
    items = []
    for r in rows:
        a, b = str(r["left_id"]), str(r["right_id"])
        if a not in pos or b not in pos:
            continue
        if pos[a] > pos[b]:
            a, b = b, a
            r_counts = (r["right_count"], r["left_count"], r["right_visible"], r["left_visible"])
        else:
            r_counts = (r["left_count"], r["right_count"], r["left_visible"], r["right_visible"])
        items.append((pos[a], pos[b], a, b, float(r["distance"]), r_counts))
    items.sort(key=lambda x: (x[0], x[1]))
    out = []
    for _pa, _pb, a, b, dist, (ac, bc, av, bv) in items:
        na, nb = info[a]["name"], info[b]["name"]
        if nb and not na:
            t, sname, tc, sc, tv, sv = b, a, bc, ac, bv, av
            tn, sn = nb, na
        else:
            t, sname, tc, sc, tv, sv = a, b, ac, bc, av, bv
            tn, sn = na, nb
        out.append({
            "target_id": t,
            "target_name": tn,
            "target_count": int(tc),
            "source_id": sname,
            "source_name": sn,
            "source_count": int(sc),
            "distance": round(dist, 4),
            "similarity": round(max(0.0, 1.0 - dist), 4),
            "_distance": dist,
            "_target_visible": int(tv),
            "_source_visible": int(sv),
            "_left": a,
            "_right": b,
        })
    return out


def full_build(db_path: Path, owner_id: int, max_distance: float) -> None:
    """Full rebuild. Used by the background builder and when the distance setting changes."""
    oid = int(owner_id)
    with db_write_conn(db_path) as con:
        con.execute(
            "INSERT INTO people_suggestion_state(owner_id) VALUES (?) ON CONFLICT(owner_id) DO NOTHING",
            (oid,),
        )
        version = int(con.execute(
            "SELECT data_version FROM people_suggestion_state WHERE owner_id = ?", (oid,)
        ).fetchone()["data_version"])
        refresh_dirty_centroids(con, oid)
        payload = build_suggestions(con, oid, max_distance)
        _write_all_pairs(con, oid, payload)
        con.execute("DELETE FROM people_suggestion_changed WHERE owner_id = ?", (oid,))
        con.execute(
            "UPDATE people_suggestion_state SET built_version = ?, built_max_distance = ?, "
            "built_format = ?, payload = '[]', built_at = ?, build_seq = build_seq + 1 WHERE owner_id = ?",
            (version, float(max_distance), CACHE_FORMAT, utc_now_iso(), oid),
        )


def schedule_full_build(db_path: Path, owner_id: int, max_distance: float) -> None:
    """Start one background full build per owner; never blocks the caller."""
    import threading

    key = (str(db_path), int(owner_id))
    with _BUILD_LOCK:
        if key in _BUILDING:
            return
        _BUILDING.add(key)

    def run() -> None:
        try:
            full_build(db_path, owner_id, max_distance)
        finally:
            with _BUILD_LOCK:
                _BUILDING.discard(key)

    threading.Thread(target=run, name="kp-people-suggestions", daemon=True).start()


def build_all_owners_in_background(db_path: Path) -> None:
    """Startup: build stored suggestions for owners that have none yet."""
    with db_conn(db_path) as con:
        owners = [int(r["id"]) for r in con.execute("SELECT id FROM users")]
        states = {
            int(r["owner_id"]): r
            for r in con.execute("SELECT owner_id, built_format FROM people_suggestion_state")
        }
    for oid in owners:
        st = states.get(oid)
        if st is None or int(st["built_format"]) != CACHE_FORMAT:
            schedule_full_build(db_path, oid, 0.5)



def _load_pair_tuples(con: Any, owner_id: int) -> list[tuple[Any, ...]]:
    rows = con.execute(
        "SELECT left_id, right_id, distance, left_count, right_count, left_visible, right_visible "
        "FROM people_suggestion_pairs WHERE owner_id = ?",
        (int(owner_id),),
    ).fetchall()
    return [
        (str(r["left_id"]), str(r["right_id"]), float(r["distance"]),
         int(r["left_count"]), int(r["right_count"]), int(r["left_visible"]), int(r["right_visible"]))
        for r in rows
    ]


def _order_tuples(pairs: list[tuple[Any, ...]], order: list[str]) -> list[tuple[Any, ...]]:
    pos = {pid: i for i, pid in enumerate(order)}
    keyed = []
    for left, right, dist, lc, rc, lv, rv in pairs:
        if left not in pos or right not in pos:
            continue
        if pos[left] > pos[right]:
            left, right = right, left
            lc, rc, lv, rv = rc, lc, rv, lv
        keyed.append((pos[left], pos[right], left, right, dist, lc, rc, lv, rv))
    keyed.sort(key=lambda x: (x[0], x[1]))
    return [(x[2], x[3], x[4], x[5], x[6], x[7], x[8]) for x in keyed]


def _merge_ordered(
    kept: list[tuple[Any, ...]],
    new_rows: list[tuple[Any, ...]],
    order: list[str],
) -> list[tuple[Any, ...]] | None:
    """Merge new pairs into an already triu-ordered list. None if kept is not ordered for this order."""
    pos = {pid: i for i, pid in enumerate(order)}
    def key(p: tuple[Any, ...]) -> tuple[int, int] | None:
        if p[0] not in pos or p[1] not in pos:
            return None
        a, b = pos[p[0]], pos[p[1]]
        return (a, b) if a < b else (b, a)
    fresh = []
    for left, right, dist, lc, rc, lv, rv in new_rows:
        if left not in pos or right not in pos:
            continue
        if pos[left] > pos[right]:
            left, right = right, left
            lc, rc, lv, rv = rc, lc, rv, lv
        fresh.append((left, right, dist, lc, rc, lv, rv))
    fresh.sort(key=lambda p: (pos[p[0]], pos[p[1]]))
    out = []
    i = j = 0
    while i < len(kept) and j < len(fresh):
        if key(kept[i]) <= key(fresh[j]):
            out.append(kept[i]); i += 1
        else:
            out.append(fresh[j]); j += 1
    out.extend(kept[i:])
    out.extend(fresh[j:])
    return out


def _select_tuples(
    pairs: list[tuple[Any, ...]],
    info: dict[str, dict[str, Any]],
    limit: int,
    min_visible: int,
) -> list[dict[str, Any]]:
    """Same selection as _select, but builds dicts only for the chosen pairs."""
    from .face_engine import closest_merge_candidates as _closest_merge_candidates

    if min_visible > 1:
        pairs = [p for p in pairs if p[5] >= min_visible and p[6] >= min_visible]
    if not pairs:
        return []
    distances = np.fromiter((p[2] for p in pairs), dtype=np.float64, count=len(pairs))
    picked = [pairs[h] for h in _closest_merge_candidates(distances, limit)]
    out = []
    for left, right, dist, lc, rc, lv, rv in picked:
        na = info[left]["name"] if left in info else ""
        nb = info[right]["name"] if right in info else ""
        if nb and not na:
            t, sid, tn, sn, tc, sc = right, left, nb, na, rc, lc
        else:
            t, sid, tn, sn, tc, sc = left, right, na, nb, lc, rc
        out.append({
            "target_id": t, "target_name": tn, "target_count": int(tc),
            "source_id": sid, "source_name": sn, "source_count": int(sc),
            "distance": round(float(dist), 4),
            "similarity": round(max(0.0, 1.0 - float(dist)), 4),
        })
    out.sort(key=lambda s: s["distance"])
    return out[:limit]




def _select_map(
    pairs: dict[tuple[str, str], tuple[Any, ...]],
    info: dict[str, dict[str, Any]],
    order: list[str],
    limit: int,
    min_visible: int,
) -> list[dict[str, Any]]:
    """Select suggestions from unordered stored pairs, preserving triu tie order."""
    from .face_engine import closest_merge_candidates as _closest_merge_candidates

    items = list(pairs.values())
    if min_visible > 1:
        items = [p for p in items if p[5] >= min_visible and p[6] >= min_visible]
    if not items:
        return []
    pos = {pid: i for i, pid in enumerate(order)}
    items.sort(key=lambda p: (pos.get(p[0], 1 << 30), pos.get(p[1], 1 << 30)))
    distances = np.fromiter((p[2] for p in items), dtype=np.float64, count=len(items))
    idxs = list(_closest_merge_candidates(distances, limit))
    picked = [items[h] for h in idxs]
    out = []
    for left, right, dist, lc, rc, lv, rv in picked:
        na = info[left]["name"] if left in info else ""
        nb = info[right]["name"] if right in info else ""
        if nb and not na:
            t, sid, tn, sn, tc, sc = right, left, nb, na, rc, lc
        else:
            t, sid, tn, sn, tc, sc = left, right, na, nb, lc, rc
        out.append({
            "target_id": t, "target_name": tn, "target_count": int(tc),
            "source_id": sid, "source_name": sn, "source_count": int(sc),
            "distance": round(float(dist), 4),
            "similarity": round(max(0.0, 1.0 - float(dist)), 4),
        })
    out.sort(key=lambda s: s["distance"])
    return out[:limit]


def schedule_pair_persist(
    db_path: Path,
    owner_id: int,
    version: int,
    affected: set[str],
    rows: list[tuple[Any, ...]],
) -> None:
    """Persist incremental pair changes off the request path."""
    import threading

    def run() -> None:
        oid = int(owner_id)
        try:
            with db_write_conn(db_path) as con:
                current = int(con.execute(
                    "SELECT data_version FROM people_suggestion_state WHERE owner_id = ?", (oid,)
                ).fetchone()["data_version"])
                if current != int(version):
                    return
                for pid in affected:
                    con.execute(
                        "DELETE FROM people_suggestion_pairs WHERE owner_id = ? AND (left_id = ? OR right_id = ?)",
                        (oid, pid, pid),
                    )
                if rows:
                    con.executemany(
                        "INSERT OR REPLACE INTO people_suggestion_pairs"
                        "(owner_id, left_id, right_id, distance, left_count, right_count, left_visible, right_visible) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        [(oid,) + tuple(r) for r in rows],
                    )
                con.execute("DELETE FROM people_suggestion_changed WHERE owner_id = ?", (oid,))
                con.execute(
                    "UPDATE people_suggestion_state SET built_version = ?, build_seq = build_seq + 1 WHERE owner_id = ?",
                    (int(version), oid),
                )
        except Exception:
            return

    timer = threading.Timer(1.0, run)
    timer.daemon = True
    timer.start()


def get_stored_merge_suggestions(
    db_path: Path,
    owner_id: int,
    *,
    max_distance: float = 0.5,
    limit: int = 10,
    min_visible_faces: int = 0,
) -> list[dict[str, Any]]:
    """Read stored suggestions. Never runs the full build; updates incrementally when dirty."""
    oid = int(owner_id)
    key = (str(db_path), oid)
    with db_conn(db_path) as con:
        state = con.execute(
            "SELECT data_version, built_version, built_max_distance, built_format, build_seq "
            "FROM people_suggestion_state WHERE owner_id = ?",
            (oid,),
        ).fetchone()
        built = state is not None and int(state["built_format"]) == CACHE_FORMAT
        distance_changed = built and (
            state["built_max_distance"] is None
            or float(state["built_max_distance"]) != float(max_distance)
        )
        if built:
            dirty = con.execute(
                "SELECT 1 FROM people_centroids WHERE owner_id = ? AND dirty = 1 LIMIT 1", (oid,)
            ).fetchone()
            changed = con.execute(
                "SELECT 1 FROM people_suggestion_changed WHERE owner_id = ? LIMIT 1", (oid,)
            ).fetchone()
            stale = (
                int(state["built_version"]) != int(state["data_version"])
                or dirty is not None
                or changed is not None
            )
            seq = int(state["build_seq"])
    if not built or distance_changed:
        schedule_full_build(db_path, oid, max_distance)
        if not built:
            return []

    cached = _STATE.get(key)
    if built and not distance_changed and cached is not None:
        if not stale and cached["seq"] == seq:
            return _select_map(cached["pairs"], cached["info"], cached["order"], limit, min_visible_faces)
        if stale and cached.get("applied_version") == int(state["data_version"]):
            return _select_map(cached["pairs"], cached["info"], cached["order"], limit, min_visible_faces)

    with db_write_conn(db_path) as con:
        delta = None
        if stale and not distance_changed:
            affected_n = len(_affected_people(con, oid))
            # Bulk changes (every person dirty) must not rebuild pairs on the request.
            if affected_n > 64:
                schedule_full_build(db_path, oid, max_distance)
            else:
                delta = incremental_update(con, oid, max_distance, cached)
                version = int(con.execute(
                    "SELECT data_version FROM people_suggestion_state WHERE owner_id = ?", (oid,)
                ).fetchone()["data_version"])
                schedule_pair_persist(db_path, oid, version, delta[0], delta[1])
        seq = int(con.execute(
            "SELECT build_seq FROM people_suggestion_state WHERE owner_id = ?", (oid,)
        ).fetchone()["build_seq"])
        if delta is not None and cached is not None and not distance_changed and isinstance(cached["pairs"], dict):
            affected, rows, order, info = delta
            pairs = cached["pairs"]
            for k in [
                k for k in pairs
                if k[0] in affected or k[1] in affected or k[0] not in info or k[1] not in info
            ]:
                del pairs[k]
            pos = {pid: i for i, pid in enumerate(order)}
            for row in rows:
                left, right = row[0], row[1]
                if left not in pos or right not in pos:
                    continue
                if pos[left] > pos[right]:
                    row = (right, left, row[2], row[4], row[3], row[6], row[5])
                pairs[(row[0], row[1])] = tuple(row)
        elif delta is not None and not distance_changed:
            affected, rows, order, info = delta
            pairs = {}
            pos = {pid: i for i, pid in enumerate(order)}
            for row in _load_pair_tuples(con, oid):
                left, right = row[0], row[1]
                if left not in pos or right not in pos:
                    continue
                if pos[left] > pos[right]:
                    row = (right, left, row[2], row[4], row[3], row[6], row[5])
                pairs[(row[0], row[1])] = tuple(row)
            for k in [
                k for k in pairs
                if k[0] in affected or k[1] in affected or k[0] not in info or k[1] not in info
            ]:
                del pairs[k]
            for row in rows:
                left, right = row[0], row[1]
                if left not in pos or right not in pos:
                    continue
                if pos[left] > pos[right]:
                    row = (right, left, row[2], row[4], row[3], row[6], row[5])
                pairs[(row[0], row[1])] = tuple(row)
        else:
            order, info = _load_people(con, oid)
            pairs = {}
            pos = {pid: i for i, pid in enumerate(order)}
            for row in _load_pair_tuples(con, oid):
                left, right = row[0], row[1]
                if left not in pos or right not in pos:
                    continue
                if pos[left] > pos[right]:
                    row = (right, left, row[2], row[4], row[3], row[6], row[5])
                pairs[(row[0], row[1])] = tuple(row)
        if not distance_changed:
            _STATE[key] = {
                "seq": seq, "pairs": pairs, "info": info, "order": order,
                "applied_version": version if delta is not None else None,
            }
    return _select_map(pairs, info, order, limit, min_visible_faces)


from .hooks import register_hook as _register_hook
_register_hook("get_stored_merge_suggestions", lambda: get_stored_merge_suggestions)
