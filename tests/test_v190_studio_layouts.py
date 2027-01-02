"""Tests for Feature 3: Studio Layouts (PiP & Split-Screen)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.ffmpeg_bin import ffmpeg_bin
from app.registries.studio_overlays import get_overlay_spec
from app.studio_render import render_studio_project
from app.studio_v19_filters import LAYOUT_PRESETS, build_layout_overlay


def _make_vid(path: Path, color: str) -> Path:
    subprocess.run(
        [
            ffmpeg_bin(), "-hide_banner", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"color=c={color}:s=320x180:r=24:d=1.0",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=1.0",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )
    return path


def test_layout_presets_and_validation():
    assert get_overlay_spec("layout") is not None
    assert {"pip_tr", "pip_br", "pip_tl", "pip_bl", "split_lr", "split_tb"}.issubset(LAYOUT_PRESETS)
    spec = build_layout_overlay("split_lr", media_id="m2", start_sec=0.0, end_sec=2.0)
    assert spec["kind"] == "video" and spec["w"] == 0.5 and spec["h"] == 1.0
    with pytest.raises(ValueError):
        build_layout_overlay("nonexistent", media_id="m2")


def test_split_and_pip_layout_renders_real_mp4(tmp_path: Path):
    v1 = _make_vid(tmp_path / "v1.mp4", "navy")
    v2 = _make_vid(tmp_path / "v2.mp4", "orange")
    ov = build_layout_overlay("pip_br", media_id="m2", start_sec=0.0, end_sec=0.9)
    ov["path"] = str(v2)
    out = tmp_path / "pip.mp4"
    wd = tmp_path / "work"
    wd.mkdir()
    ver = render_studio_project(
        clips=[{"path": str(v1), "in_sec": 0.0, "out_sec": 0.9}],
        audio_clips=[],
        overlays=[ov],
        aspect_ratio="16:9",
        fill_mode="blur",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.0,
        quality="standard",
        work_dir=wd,
        out_path=out,
    )
    assert out.is_file() and ver.size_bytes > 0 and ver.duration_sec >= 0.7
