"""Tests for Feature 9: x264 as the default encoder for short Studio renders."""
from __future__ import annotations

from app.studio_render import SHORT_RENDER_X264_MAX_SEC, select_studio_encoders


def test_short_h264_render_prefers_libx264_even_with_nvenc():
    assert SHORT_RENDER_X264_MAX_SEC == 30.0
    assert select_studio_encoders("h264", 10.0, has_nvenc=True) == ["libx264", "h264_nvenc"]
    assert select_studio_encoders("h264", 30.0, has_nvenc=True) == ["libx264", "h264_nvenc"]
    assert select_studio_encoders("h264", 10.0, has_nvenc=False) == ["libx264"]


def test_long_h264_render_prefers_nvenc_when_available():
    assert select_studio_encoders("h264", 31.0, has_nvenc=True) == ["h264_nvenc", "libx264"]
    assert select_studio_encoders("h264", 120.0, has_nvenc=False) == ["libx264"]


def test_hevc_selection_preserved():
    assert select_studio_encoders("hevc", 10.0, has_nvenc=True, has_hevc_nvenc=True) == ["hevc_nvenc", "libx265"]
    assert select_studio_encoders("hevc", 10.0, has_nvenc=True, has_hevc_nvenc=False) == ["libx265"]
