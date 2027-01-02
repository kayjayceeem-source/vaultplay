"""Tests for Feature 7: Timed transitions (duration clamping, xfade mapping, real FFmpeg render)."""
from __future__ import annotations

import subprocess
from pathlib import Path

from app.ffmpeg_bin import ffmpeg_bin
from app.studio import StudioVideoClip
from app.studio_render import render_studio_project
from app.studio_v19_filters import clamp_transition_duration, resolve_xfade_name


def _make_vid(path: Path, color: str, dur: float = 1.2) -> Path:
    subprocess.run(
        [
            ffmpeg_bin(), "-hide_banner", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"color=c={color}:s=320x180:r=24:d={dur}",
            "-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={dur}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )
    return path


def test_timed_transition_mapping_and_clamping():
    assert resolve_xfade_name("wipe_left") == "wipeleft"
    assert resolve_xfade_name("fade_white") == "fadewhite"
    assert resolve_xfade_name("dissolve") == "dissolve"
    assert clamp_transition_duration(2.0, 1.0, 1.0) == 0.49
    assert clamp_transition_duration(0.45, 2.0, 2.0) == 0.45
    clip = StudioVideoClip(media_id="m1", in_sec=0.0, out_sec=2.0, transition="wipe_left", transition_duration=0.45)
    assert clip.transition == "wipe_left" and clip.transition_duration == 0.45


def test_timed_wipe_transition_renders_real_mp4(tmp_path: Path):
    c1 = _make_vid(tmp_path / "c1.mp4", "red", dur=1.2)
    c2 = _make_vid(tmp_path / "c2.mp4", "blue", dur=1.2)
    out = tmp_path / "trans_out.mp4"
    wd = tmp_path / "work"
    wd.mkdir()
    ver = render_studio_project(
        clips=[
            {"path": str(c1), "in_sec": 0.0, "out_sec": 1.0, "transition": "wipe_left", "transition_duration": 0.4},
            {"path": str(c2), "in_sec": 0.0, "out_sec": 1.0, "transition": "cut", "transition_duration": 0.0},
        ],
        audio_clips=[],
        overlays=[],
        aspect_ratio="16:9",
        fill_mode="blur",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.0,
        quality="standard",
        work_dir=wd,
        out_path=out,
    )
    # 1.0 + 1.0 - 0.4 = 1.6s
    assert out.is_file() and ver.size_bytes > 0 and 1.3 <= ver.duration_sec <= 1.8
