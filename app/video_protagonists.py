"""Video protagonist rule (v1.7.1, owner rule).

A video is sampled at exactly 4 points: 5%, 30%, 55%, 80% of its duration.
- If any sampled frame has VIDEO_CROWDED_FRAME_FACES (4) or more faces, only the
  biggest face of each frame counts.
- Otherwise every identity is matched across frames by embedding distance, not
  by size order.
- An identity is kept if it appears in at least VIDEO_FACE_MIN_AGREE sampled
  frames (default 4 = all; 3 = three of four). At most
  VIDEO_MAX_CO_PROTAGONISTS identities are kept.
- A sampled frame with no face counts as "not agreeing". With the default of 4
  this means the video contributes no face.
- VIDEO_FACE_NEIGHBOR_RETRY (default off): a sample point with no face is retried
  once at +2% of duration, or at -2% if +2% is past the end.
One representative face per kept identity is stored and linked to the video.
Photos do not use this rule.
"""

from __future__ import annotations

from typing import Any

import numpy as np

# Sample points as fractions of the video duration.
VIDEO_SAMPLE_RATIOS = (0.05, 0.30, 0.55, 0.80)
# A frame with this many faces or more falls back to the biggest-face-only rule.
VIDEO_CROWDED_FRAME_FACES = 4
# Maximum number of co-protagonists kept from one video (provisional default).
VIDEO_MAX_CO_PROTAGONISTS = 3
# Named settings and defaults.
VIDEO_FACE_MIN_AGREE = 4
VIDEO_FACE_NEIGHBOR_RETRY = False
# Retry offset as a fraction of duration.
VIDEO_NEIGHBOR_RETRY_OFFSET = 0.02

SETTING_MIN_AGREE = "VIDEO_FACE_MIN_AGREE"
SETTING_NEIGHBOR_RETRY = "VIDEO_FACE_NEIGHBOR_RETRY"


def read_video_face_settings(con: Any) -> tuple[int, bool]:
    """Read the two named settings from app_settings; defaults when unset."""
    rows = {
        str(r["key"]): str(r["value"])
        for r in con.execute(
            "SELECT key, value FROM app_settings WHERE key IN (?, ?)",
            (SETTING_MIN_AGREE, SETTING_NEIGHBOR_RETRY),
        )
    }
    try:
        min_agree = int(rows.get(SETTING_MIN_AGREE, VIDEO_FACE_MIN_AGREE))
    except ValueError:
        min_agree = VIDEO_FACE_MIN_AGREE
    if min_agree not in (3, 4):
        min_agree = VIDEO_FACE_MIN_AGREE
    retry = rows.get(SETTING_NEIGHBOR_RETRY, "0").strip().lower() in ("1", "true", "on", "yes")
    return min_agree, retry


def retry_ratio(ratio: float) -> float:
    """Neighbour point for one retry: +2%, or -2% when +2% is past the end."""
    later = ratio + VIDEO_NEIGHBOR_RETRY_OFFSET
    if later <= 1.0:
        return later
    return max(0.0, ratio - VIDEO_NEIGHBOR_RETRY_OFFSET)


def _distance(a: np.ndarray, b: np.ndarray) -> float:
    if a.shape != b.shape:
        return 2.0
    return max(0.0, 1.0 - float(np.dot(a, b)))


def _area(face: dict[str, Any]) -> float:
    return float(face["bbox_w"]) * float(face["bbox_h"])


def _representative(group: list[dict[str, Any]]) -> dict[str, Any]:
    return max(group, key=lambda f: (float(f["quality_score"]), float(f["score"])))


def _matches_in_frame(faces: list[dict[str, Any]], seed: dict[str, Any], max_distance: float) -> dict[str, Any] | None:
    matches = [f for f in faces if _distance(f["vec"], seed["vec"]) <= max_distance]
    if not matches:
        return None
    return min(matches, key=lambda f: _distance(f["vec"], seed["vec"]))


def select_video_protagonists(
    frames: list[list[dict[str, Any]] | None],
    *,
    max_distance: float,
    min_agree: int = VIDEO_FACE_MIN_AGREE,
) -> list[dict[str, Any]]:
    """Choose the video's People faces from per-frame detected faces (None or [] = no face)."""
    if len(frames) != len(VIDEO_SAMPLE_RATIOS):
        return []
    per_frame: list[list[dict[str, Any]]] = [list(f) if f else [] for f in frames]
    if sum(1 for f in per_frame if f) < min_agree:
        return []

    if any(len(f) >= VIDEO_CROWDED_FRAME_FACES for f in per_frame):
        per_frame = [[max(f, key=_area)] if f else [] for f in per_frame]

    kept: list[dict[str, Any]] = []
    kept_seeds: list[dict[str, Any]] = []
    for faces in per_frame:
        for seed in faces:
            if any(_distance(seed["vec"], s["vec"]) <= max_distance for s in kept_seeds):
                continue
            group = [m for m in (_matches_in_frame(f, seed, max_distance) for f in per_frame) if m is not None]
            if len(group) < min_agree:
                continue
            # Members must agree pairwise, not only with the seed.
            if any(
                _distance(group[i]["vec"], group[j]["vec"]) > max_distance
                for i in range(len(group))
                for j in range(i + 1, len(group))
            ):
                continue
            kept_seeds.append(seed)
            kept.append(_representative(group))
    if len(kept) > VIDEO_MAX_CO_PROTAGONISTS:
        return []
    return kept
