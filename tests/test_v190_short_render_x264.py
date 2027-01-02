"""Short Studio renders keep the v1.8 encoder order: NVENC first when the GPU encoder works.

The v1.9 x264-for-short-renders default was reverted: on this host NVENC is absent, so both
orders run libx264, and where NVENC exists it is the faster path. Both H.264 encoders
produce the same compatible H.264 output, so x264 had no compatibility advantage.
"""
from __future__ import annotations

import inspect

from app import studio_render


def test_short_render_encoder_choice_matches_v18():
    src = inspect.getsource(studio_render._run_studio_ffmpeg_and_verify)
    assert 'encoders_to_try = ["h264_nvenc", "libx264"] if use_nvenc else ["libx264"]' in src
    assert not hasattr(studio_render, "select_studio_encoders")
    assert not hasattr(studio_render, "SHORT_RENDER_X264_MAX_SEC")
