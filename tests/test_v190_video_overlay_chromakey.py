"""Tests for Feature 2: Video overlays plus chroma key (registry, filter, real FFmpeg render)."""
from __future__ import annotations

import subprocess
from pathlib import Path

from app.ffmpeg_bin import ffmpeg_bin
from app.registries.studio_overlays import get_overlay_spec, validate_overlay_item
from app.studio import StudioOverlay
from app.studio_render import render_studio_project
from app.studio_v19_filters import build_chroma_key_filter, normalize_chroma_key


def _make_color_video(path: Path, color: str, dur: float = 1.2) -> Path:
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


def test_video_overlay_registered_and_chroma_key_validated():
    spec = get_overlay_spec("video")
    assert spec is not None
    v = validate_overlay_item({
        "kind": "video",
        "media_id": "m1",
        "chroma_key": {"enabled": True, "color": "#00FF00", "similarity": 0.3, "blend": 0.1},
    })
    assert v["chroma_key"]["color"] == "#00ff00"
    assert build_chroma_key_filter(v["chroma_key"]) == ",colorkey=0x00ff00:0.300:0.100"
    assert build_chroma_key_filter({"enabled": False}) == ""
    assert normalize_chroma_key({"enabled": True, "color": "bad"})["color"] == "#00ff00"
    ov = StudioOverlay(kind="video", media_id="m1", start_sec=0.0, end_sec=2.0, chroma_key={"enabled": True, "color": "#00ff00"})
    assert ov.kind == "video"


def test_video_overlay_with_chroma_key_renders_real_mp4(tmp_path: Path):
    base_vid = _make_color_video(tmp_path / "base.mp4", "blue", dur=1.2)
    green_vid = _make_color_video(tmp_path / "green.mp4", "0x00ff00", dur=1.2)
    out_mp4 = tmp_path / "out.mp4"
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    ver = render_studio_project(
        clips=[{"path": str(base_vid), "in_sec": 0.0, "out_sec": 1.0}],
        audio_clips=[],
        overlays=[{
            "kind": "video",
            "path": str(green_vid),
            "start_sec": 0.0,
            "end_sec": 1.0,
            "x": 0.5,
            "y": 0.5,
            "w": 0.4,
            "h": 0.4,
            "opacity": 1.0,
            "chroma_key": {"enabled": True, "color": "#00ff00", "similarity": 0.3, "blend": 0.05},
        }],
        aspect_ratio="16:9",
        fill_mode="blur",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.0,
        quality="standard",
        work_dir=work_dir,
        out_path=out_mp4,
    )
    assert out_mp4.is_file() and ver.size_bytes > 0 and ver.duration_sec >= 0.8
