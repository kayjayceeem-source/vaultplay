"""Tests for Feature 6: Overlay fades & animations (filter generation + real FFmpeg render)."""
from __future__ import annotations

import subprocess
from pathlib import Path

from app.ffmpeg_bin import ffmpeg_bin
from app.studio import StudioOverlay
from app.studio_render import render_studio_project
from app.studio_v19_filters import build_overlay_anim_xy, build_overlay_fade_filter


def test_overlay_fade_and_slide_filter_expressions():
    flt = build_overlay_fade_filter(0.5, 3.0, fade_in=0.4, fade_out=0.3, animation="slide_up")
    assert "fade=t=in:st=0.500:d=0.400:alpha=1" in flt
    assert "fade=t=out:st=2.700:d=0.300:alpha=1" in flt
    x_e, y_e = build_overlay_anim_xy("0", "0", 0.5, "slide_up", 1280, 720)
    assert x_e == "'0'" and "+" in y_e
    ov = StudioOverlay(kind="text", text="Anim", start_sec=0.0, end_sec=2.0, fade_in=0.3, fade_out=0.3, animation="slide_up")
    assert ov.animation == "slide_up"


def test_animated_text_overlay_renders_real_mp4(tmp_path: Path):
    base_vid = tmp_path / "base.mp4"
    subprocess.run(
        [
            ffmpeg_bin(), "-hide_banner", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=320x180:r=24:d=1.2",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=1.2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(base_vid),
        ],
        check=True,
    )
    out = tmp_path / "anim_out.mp4"
    wd = tmp_path / "work"
    wd.mkdir()
    ver = render_studio_project(
        clips=[{"path": str(base_vid), "in_sec": 0.0, "out_sec": 1.0}],
        audio_clips=[],
        overlays=[{
            "kind": "text",
            "text": "Hello v1.9",
            "start_sec": 0.1,
            "end_sec": 0.9,
            "x": 0.5,
            "y": 0.5,
            "fade_in": 0.2,
            "fade_out": 0.2,
            "animation": "slide_up",
        }],
        aspect_ratio="16:9",
        fill_mode="blur",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.0,
        quality="standard",
        work_dir=wd,
        out_path=out,
    )
    assert out.is_file() and ver.size_bytes > 0 and ver.duration_sec >= 0.8
