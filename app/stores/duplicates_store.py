"""Duplicate media detection (Tier 1 exact/video-ID, Tier 2 metadata+embedding) & pre-download [video_id] dedup (KeepPlay v1.5.1)."""

from __future__ import annotations

import re
import urllib.parse
from pathlib import Path
from typing import Any

import numpy as np

from ..thumb_urls import media_thumb_url

# Matches trailing bracketed video ID in filename stem, e.g. "My Video [dQw4w9WgXcQ].mp4" or "clip [7312345678901234567].mp4"
_BRACKET_ID_RE = re.compile(r"\[([A-Za-z0-9_-]{8,20})\]\s*$")
_NORM_SPACE_RE = re.compile(r"\s+")
_NORM_PUNCT_RE = re.compile(r"[^\w\s가-힣]+", re.UNICODE)


def extract_bracket_video_id(source_name: str | None) -> str | None:
    """Extract canonical [video_id] (8-20 alnum/-/_) from the end of a filename stem."""
    if not source_name:
        return None
    stem = Path(str(source_name).strip()).stem
    m = _BRACKET_ID_RE.search(stem)
    if not m:
        return None
    return m.group(1)


def extract_url_video_id(url: str | None) -> str | None:
    """Extract canonical video ID from common single-video URLs (YouTube, TikTok)."""
    if not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(str(url).strip())
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").strip("/")
    qs = urllib.parse.parse_qs(parsed.query or "")

    # YouTube: watch?v=..., youtu.be/<id>, /shorts/<id>
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
        v = (qs.get("v") or [""])[0].strip()
        if 8 <= len(v) <= 20 and all(c.isalnum() or c in "-_" for c in v):
            return v
        segs = path.split("/")
        if len(segs) >= 2 and segs[0] in ("shorts", "embed", "live"):
            cand = segs[1].strip()
            if 8 <= len(cand) <= 20 and all(c.isalnum() or c in "-_" for c in cand):
                return cand
    if host in ("youtu.be", "www.youtu.be"):
        cand = path.split("/")[0].strip()
        if 8 <= len(cand) <= 20 and all(c.isalnum() or c in "-_" for c in cand):
            return cand

    # TikTok: /@user/video/<digits> or /@user/photo/<digits>
    if host in ("tiktok.com", "www.tiktok.com", "m.tiktok.com"):
        segs = path.split("/")
        for i, seg in enumerate(segs):
            if seg in ("video", "photo") and i + 1 < len(segs):
                cand = segs[i + 1].strip()
                if 8 <= len(cand) <= 20 and cand.isdigit():
                    return cand
    return None


def get_owner_library_video_ids(con: Any, owner_id: int) -> set[str]:
    """Return all canonical [video_id] values present in owner_id's non-deleted library.

    Uses the indexed source_video_id column (F141) to avoid scanning and regex-parsing
    every row's source_name on each check, with a narrow fallback for unbackfilled rows.
    """
    oid = int(owner_id)
    out: set[str] = set()
    try:
        rows = con.execute(
            "SELECT source_video_id FROM media_items "
            "WHERE owner_id = ? AND deleted_at IS NULL AND source_video_id != ''",
            (oid,),
        ).fetchall()
        for r in rows:
            out.add(str(r["source_video_id"]))
        fallback_rows = con.execute(
            "SELECT source_name FROM media_items "
            "WHERE owner_id = ? AND deleted_at IS NULL "
            "  AND source_video_id = '' AND source_name LIKE '%[%]%'",
            (oid,),
        ).fetchall()
        for r in fallback_rows:
            vid = extract_bracket_video_id(r["source_name"])
            if vid:
                out.add(vid)
        return out
    except Exception:
        rows = con.execute(
            "SELECT source_name FROM media_items WHERE owner_id = ? AND deleted_at IS NULL AND source_name != ''",
            (oid,),
        ).fetchall()
        for r in rows:
            vid = extract_bracket_video_id(r["source_name"])
            if vid:
                out.add(vid)
        return out


def _normalize_title(title: str | None, source_name: str | None) -> str:
    raw = (title or "").strip()
    if not raw and source_name:
        raw = Path(str(source_name)).stem
    # Strip trailing [video_id] before comparing normalized titles
    raw = _BRACKET_ID_RE.sub("", raw).strip().lower()
    raw = _NORM_PUNCT_RE.sub(" ", raw)
    raw = _NORM_SPACE_RE.sub(" ", raw).strip()
    return raw


def _unpack_vec(blob: bytes | None) -> np.ndarray | None:
    if not blob or len(blob) < 4 or len(blob) % 4 != 0:
        return None
    arr = np.frombuffer(blob, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    if not np.isfinite(norm) or norm <= 0:
        return None
    return arr / norm


def _recommend_keep(items: list[dict[str, Any]]) -> str:
    """Pick best item to keep: highest resolution -> largest file_size -> earliest created_at."""
    def _rank(it: dict[str, Any]) -> tuple[int, int, str]:
        pixels = int(it["width"] or 0) * int(it["height"] or 0)
        size = int(it["file_size"] or 0)
        # Earliest created_at wins ties, so negate by sorting separately or invert key
        return (pixels, size, "")

    best = sorted(
        items,
        key=lambda it: (
            -(int(it["width"] or 0) * int(it["height"] or 0)),
            -int(it["file_size"] or 0),
            str(it["created_at"] or ""),
            str(it["id"]),
        ),
    )[0]
    return str(best["id"])


def find_owner_duplicates(con: Any, owner_id: int) -> dict[str, Any]:
    """Find duplicate media groups for owner_id (deleted_at IS NULL) across Tier 1 & Tier 2."""
    oid = int(owner_id)
    rows = con.execute(
        "SELECT id, title, source_name, source_sha256, mime_type, width, height, duration_sec, "
        "       plain_size, codec, created_at, thumb_asset_id "
        "FROM media_items "
        "WHERE owner_id = ? AND deleted_at IS NULL "
        "ORDER BY created_at ASC",
        (oid,),
    ).fetchall()

    if len(rows) < 2:
        return {"groups": [], "total_groups": 0, "total_duplicate_items": 0, "total_reclaimable_bytes": 0}

    # Load optional embeddings for Tier 2 cosine verification
    emb_rows = con.execute(
        "SELECT media_id, vector FROM media_embeddings WHERE owner_user_id = ?",
        (oid,),
    ).fetchall()
    embeddings: dict[str, np.ndarray] = {}
    for er in emb_rows:
        vec = _unpack_vec(er["vector"])
        if vec is not None:
            embeddings[str(er["media_id"])] = vec

    items_by_id: dict[str, dict[str, Any]] = {}
    for r in rows:
        mid = str(r["id"])
        items_by_id[mid] = {
            "id": mid,
            "title": str(r["title"] or ""),
            "source_name": str(r["source_name"] or ""),
            "source_sha256": str(r["source_sha256"] or "").strip(),
            "mime_type": str(r["mime_type"] or ""),
            "width": int(r["width"] or 0),
            "height": int(r["height"] or 0),
            "duration_sec": float(r["duration_sec"] or 0.0),
            "file_size": int(r["plain_size"] or 0),
            "codec": str(r["codec"] or ""),
            "created_at": str(r["created_at"] or ""),
            "thumb_asset_id": r["thumb_asset_id"],
            "video_id": extract_bracket_video_id(r["source_name"]),
            "norm_title": _normalize_title(r["title"], r["source_name"]),
        }

    # Union-Find to merge overlapping Tier 1 / Tier 2 duplicate pairs cleanly into groups
    parent: dict[str, str] = {mid: mid for mid in items_by_id}
    reason_by_pair: dict[str, tuple[int, str]] = {}  # id -> (tier, reason_label)

    def _find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: str, b: str, tier: int, reason: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra
        for k in (a, b):
            prev = reason_by_pair.get(k)
            if prev is None or tier < prev[0]:
                reason_by_pair[k] = (tier, reason)

    # Tier 1a: Exact source_sha256 match
    by_sha: dict[str, list[str]] = {}
    for mid, it in items_by_id.items():
        if it["source_sha256"]:
            by_sha.setdefault(it["source_sha256"], []).append(mid)
    for sha, mids in by_sha.items():
        if len(mids) >= 2:
            for other in mids[1:]:
                _union(mids[0], other, 1, "완전 동일 파일")

    # Tier 1b: Matching [video_id] with duration within +-1.5s
    by_vid: dict[str, list[str]] = {}
    for mid, it in items_by_id.items():
        if it["video_id"]:
            by_vid.setdefault(it["video_id"], []).append(mid)
    for vid, mids in by_vid.items():
        if len(mids) >= 2:
            for i in range(len(mids)):
                ia = items_by_id[mids[i]]
                for j in range(i + 1, len(mids)):
                    ib = items_by_id[mids[j]]
                    if abs(ia["duration_sec"] - ib["duration_sec"]) <= 1.5:
                        _union(mids[i], mids[j], 1, "동일 영상 ID")

    # Tier 2: Normalized title + width x height + duration within +-0.5s (+ embedding cosine >= 0.85 if both present)
    by_meta: dict[tuple[str, int, int], list[str]] = {}
    for mid, it in items_by_id.items():
        if it["norm_title"] and len(it["norm_title"]) >= 2 and it["width"] > 0 and it["height"] > 0:
            by_meta.setdefault((it["norm_title"], it["width"], it["height"]), []).append(mid)
    for _key, mids in by_meta.items():
        if len(mids) < 2:
            continue
        for i in range(len(mids)):
            ia = items_by_id[mids[i]]
            is_vid_a = ia["mime_type"].startswith("video/")
            for j in range(i + 1, len(mids)):
                ib = items_by_id[mids[j]]
                if _find(mids[i]) == _find(mids[j]):
                    continue
                is_vid_b = ib["mime_type"].startswith("video/")
                if is_vid_a != is_vid_b:
                    continue
                if is_vid_a and abs(ia["duration_sec"] - ib["duration_sec"]) > 0.5:
                    continue
                va = embeddings.get(mids[i])
                vb = embeddings.get(mids[j])
                if va is not None and vb is not None and va.shape == vb.shape:
                    sim = float(np.dot(va, vb))
                    if sim < 0.85:
                        continue
                _union(mids[i], mids[j], 2, "제목·길이·해상도 일치")

    # Collect connected components of size >= 2
    comps: dict[str, list[str]] = {}
    for mid in items_by_id:
        root = _find(mid)
        comps.setdefault(root, []).append(mid)

    groups: list[dict[str, Any]] = []
    total_dup_items = 0
    total_reclaimable = 0

    for root, mids in comps.items():
        if len(mids) < 2:
            continue
        group_items: list[dict[str, Any]] = []
        best_tier = 2
        best_reason = "제목·길이·해상도 일치"
        for mid in mids:
            it = items_by_id[mid]
            tier, reason = reason_by_pair.get(mid, (2, "제목·길이·해상도 일치"))
            if tier < best_tier:
                best_tier = tier
                best_reason = reason
            group_items.append({
                "id": it["id"],
                "title": it["title"],
                "source_name": it["source_name"],
                "mime_type": it["mime_type"],
                "width": it["width"],
                "height": it["height"],
                "duration_sec": round(it["duration_sec"], 2),
                "file_size": it["file_size"],
                "codec": it["codec"],
                "created_at": it["created_at"],
                "match_reason": reason,
                "thumbnail_url": media_thumb_url(oid, it["id"], it["thumb_asset_id"]),
            })

        keep_id = _recommend_keep(group_items)
        # Put recommended keep first, then descending size
        group_items.sort(key=lambda x: (0 if x["id"] == keep_id else 1, -x["file_size"], x["created_at"]))
        reclaimable = sum(x["file_size"] for x in group_items if x["id"] != keep_id)
        total_dup_items += len(group_items) - 1
        total_reclaimable += reclaimable
        groups.append({
            "group_id": f"dup_{root[:12]}",
            "tier": best_tier,
            "match_reason": best_reason,
            "recommended_keep_id": keep_id,
            "reclaimable_bytes": reclaimable,
            "items": group_items,
        })

    groups.sort(key=lambda g: (-g["reclaimable_bytes"], g["tier"], -len(g["items"])))
    return {
        "groups": groups,
        "total_groups": len(groups),
        "total_duplicate_items": total_dup_items,
        "total_reclaimable_bytes": total_reclaimable,
    }
