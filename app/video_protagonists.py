"""Video protagonist rule (v1.7.1, owner-delegated default).

Like a Google face track, faces in one video are grouped by identity over time,
and only identities present for most of the sampled points are used for People.

- N = clamp(4, 24, ceil(duration / 15 s)): about 1 frame per 15 s.
  Points are evenly spaced from 5% to 95%; N = 4 keeps exactly 5/30/55/80%.
- A sample point with no face is retried once at +2% of duration (or -2% if
  +2% is past the end).
- Tiny faces (< VIDEO_MIN_FACE_AREA of the frame area) are background and ignored.
- Identities are grouped by embedding distance <= max distance.
- Presence = fraction of sampled points where the identity appears.
- Protagonists: presence >= 75% when N <= 6, >= 60% when N >= 7 (long videos
  have more cutaways). At most VIDEO_MAX_PROTAGONISTS, ordered by presence,
  then mean face size.
- Nothing qualifies: the video contributes no face to People.
Photos do not use this rule.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

VIDEO_MIN_SAMPLES = 4
VIDEO_MAX_SAMPLES = 24
VIDEO_SECONDS_PER_SAMPLE = 15.0
VIDEO_SAMPLE_START = 0.05
VIDEO_SAMPLE_END = 0.95
# Owner's base points, kept exactly for N = 4.
VIDEO_BASE_RATIOS = (0.05, 0.30, 0.55, 0.80)
# Retry offset as a fraction of duration.
VIDEO_NEIGHBOR_RETRY_OFFSET = 0.02
# Faces smaller than this fraction of the frame area are background.
VIDEO_MIN_FACE_AREA = 0.02
# Minimum presence fraction for a protagonist.
VIDEO_PRESENCE_SHORT = 0.75
VIDEO_PRESENCE_LONG = 0.60
VIDEO_LONG_SAMPLE_COUNT = 7
# Maximum protagonists kept per video.
VIDEO_MAX_PROTAGONISTS = 3


def sample_count(duration_sec: float) -> int:
    n = math.ceil(max(0.0, float(duration_sec)) / VIDEO_SECONDS_PER_SAMPLE)
    return max(VIDEO_MIN_SAMPLES, min(VIDEO_MAX_SAMPLES, n))


def sample_ratios(duration_sec: float) -> tuple[float, ...]:
    """Sample points for a video of this duration, in time order."""
    n = sample_count(duration_sec)
    if n == VIDEO_MIN_SAMPLES:
        return VIDEO_BASE_RATIOS
    step = (VIDEO_SAMPLE_END - VIDEO_SAMPLE_START) / (n - 1)
    return tuple(VIDEO_SAMPLE_START + step * i for i in range(n))


def presence_threshold(n: int) -> float:
    return VIDEO_PRESENCE_SHORT if n <= 6 else VIDEO_PRESENCE_LONG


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


def _usable(faces: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [f for f in (faces or []) if _area(f) >= VIDEO_MIN_FACE_AREA]


def _group_identities(frames: list[list[dict[str, Any]]], max_distance: float) -> list[dict[str, Any]]:
    """Group faces into identities; each identity keeps at most one face per frame."""
    identities: list[dict[str, Any]] = []
    for fi, faces in enumerate(frames):
        for face in sorted(faces, key=_area, reverse=True):
            best = None
            best_d = max_distance
            for ident in identities:
                d = min(_distance(face["vec"], m["vec"]) for m in ident["faces"])
                if d <= best_d:
                    best, best_d = ident, d
            if best is None:
                identities.append({"faces": [face], "frames": {fi}})
            elif fi not in best["frames"]:
                best["faces"].append(face)
                best["frames"].add(fi)
    return identities


def select_video_protagonists(
    frames: list[list[dict[str, Any]] | None],
    *,
    max_distance: float,
    strict_all: bool = False,
) -> list[dict[str, Any]]:
    """Choose the video's People faces from per-frame detected faces.

    strict_all=True is the owner's earlier rule (same biggest face at all 4
    points, frames with 4+ faces use only the biggest) and is kept only for
    the comparison report.
    """
    n = len(frames)
    if n == 0:
        return []
    if strict_all:
        return _select_strict(frames, max_distance)
    per_frame = [_usable(f) for f in frames]
    threshold = presence_threshold(n)
    scored: list[tuple[float, float, dict[str, Any]]] = []
    for ident in _group_identities(per_frame, max_distance):
        presence = len(ident["frames"]) / n
        if presence + 1e-9 < threshold:
            continue
        mean_size = float(np.mean([_area(f) for f in ident["faces"]]))
        scored.append((presence, mean_size, _representative(ident["faces"])))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [t[2] for t in scored[:VIDEO_MAX_PROTAGONISTS]]


def _select_strict(frames: list[list[dict[str, Any]] | None], max_distance: float) -> list[dict[str, Any]]:
    """Owner's earlier rule: 4 points, biggest face each, all 4 the same identity."""
    if len(frames) != 4 or any(not f for f in frames):
        return []
    biggest = [max(f, key=_area) for f in frames if f]
    for i in range(len(biggest)):
        for j in range(i + 1, len(biggest)):
            if _distance(biggest[i]["vec"], biggest[j]["vec"]) > max_distance:
                return []
    return [_representative(biggest)]
