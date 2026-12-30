"""v1.7.1 behavior tests: video protagonist rule and sampling plan (mock only)."""

import math

import numpy as np

from app.video_protagonists import (
    VIDEO_MAX_PROTAGONISTS,
    presence_threshold,
    retry_ratio,
    sample_count,
    sample_ratios,
    select_video_protagonists,
)


def _vec(seed: int, noise: float = 0.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.normal(size=64)
    if noise:
        v = v + np.random.default_rng(seed + 1000).normal(size=64) * noise
    return v / np.linalg.norm(v)


def _face(seed: int, size: float = 0.3) -> dict:
    return {"vec": _vec(seed), "bbox_w": size, "bbox_h": size, "quality_score": 1.0, "score": 0.9}


A, B, C, D, E = 1, 2, 3, 4, 5


def _ids(faces):
    return len(faces)


def test_sample_count_scales_with_length():
    assert sample_count(10) == 4
    assert sample_count(60) == 4
    assert sample_count(61) == 5
    assert sample_count(180) == 12
    assert sample_count(360) == 24
    assert sample_count(3600) == 24
    assert sample_ratios(45) == (0.05, 0.30, 0.55, 0.80)
    r = sample_ratios(180)
    assert len(r) == 12 and math.isclose(r[0], 0.05) and math.isclose(r[-1], 0.95)
    assert presence_threshold(6) == 0.75
    assert presence_threshold(7) == 0.60
    assert math.isclose(retry_ratio(0.5), 0.52)
    assert math.isclose(retry_ratio(0.95), 0.97)
    assert math.isclose(retry_ratio(0.99), 0.97)


def test_protagonist_present_all_points_kept_once():
    frames = [[_face(A)] for _ in range(4)]
    assert _ids(select_video_protagonists(frames, max_distance=0.5)) == 1


def test_protagonist_present_three_of_four_kept_by_default_not_by_strict_rule():
    frames = [[_face(A)], [_face(A)], [_face(B)], [_face(A)]]
    assert _ids(select_video_protagonists(frames, max_distance=0.5)) == 1
    assert _ids(select_video_protagonists(frames, max_distance=0.5, strict_all=True)) == 0


def test_protagonist_present_half_points_not_kept():
    frames = [[_face(A)], [_face(B)], [_face(A)], [_face(C)]]
    assert select_video_protagonists(frames, max_distance=0.5) == []


def test_missing_face_at_one_point_still_keeps_protagonist_three_of_four():
    frames = [[_face(A)], [], [_face(A)], [_face(A)]]
    assert _ids(select_video_protagonists(frames, max_distance=0.5)) == 1
    frames = [[_face(A)], [], [], [_face(A)]]
    assert select_video_protagonists(frames, max_distance=0.5) == []


def test_two_and_three_co_protagonists():
    two = [[_face(A), _face(B, 0.25)] for _ in range(4)]
    assert _ids(select_video_protagonists(two, max_distance=0.5)) == 2
    three = [[_face(A), _face(B, 0.25), _face(C, 0.2)] for _ in range(4)]
    assert _ids(select_video_protagonists(three, max_distance=0.5)) == 3


def test_costar_missing_from_some_points_excluded():
    frames = [[_face(A), _face(B, 0.25)], [_face(A)], [_face(A), _face(B, 0.25)], [_face(A)]]
    kept = select_video_protagonists(frames, max_distance=0.5)
    assert _ids(kept) == 1


def test_more_than_three_persistent_identities_capped_at_three():
    frames = [[_face(A), _face(B, 0.28), _face(C, 0.25), _face(D, 0.2)] for _ in range(4)]
    assert _ids(select_video_protagonists(frames, max_distance=0.5)) == VIDEO_MAX_PROTAGONISTS


def test_background_stranger_and_tiny_faces_never_kept():
    stranger = [[_face(A), _face(E, 0.16)], [_face(A)], [_face(A)], [_face(A)]]
    assert _ids(select_video_protagonists(stranger, max_distance=0.5)) == 1
    tiny = [[_face(A), _face(E, 0.1)] for _ in range(4)]  # 1% of frame area
    assert _ids(select_video_protagonists(tiny, max_distance=0.5)) == 1


def test_long_video_uses_sixty_percent_presence():
    frames = [[_face(A)] if i < 8 else [_face(B)] for i in range(12)]  # 8/12 = 67%
    assert _ids(select_video_protagonists(frames, max_distance=0.5)) == 1
    frames6 = [[_face(A)] if i < 4 else [_face(B)] for i in range(6)]  # 4/6 = 67% < 75%
    assert select_video_protagonists(frames6, max_distance=0.5) == []
