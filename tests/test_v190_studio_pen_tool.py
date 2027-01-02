"""Tests for Feature 4: Studio Pen Tool overlay (registry + transparent PNG render)."""
from __future__ import annotations

import subprocess
from pathlib import Path

from PIL import Image, ImageDraw

from app.ffmpeg_bin import ffmpeg_bin
from app.registries.studio_overlays import get_overlay_spec
from app.studio import StudioOverlay
from app.studio_render import render_studio_project


def test_pen_overlay_registered_and_renders_real_mp4(tmp_path: Path):
    assert get_overlay_spec("pen") is not None
    ov_model = StudioOverlay(kind="pen", overlay_asset_id="a" * 32, start_sec=0.0, end_sec=1.0)
    assert ov_model.kind == "pen"

    # Create synthetic base video + transparent pen stroke PNG
    base_vid = tmp_path / "base.mp4"
    subprocess.run(
        [
            ffmpeg_bin(), "-hide_banner", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=gray:s=320x180:r=24:d=1.0",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=1.0",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(base_vid),
        ],
        check=True,
    )
    pen_png = tmp_path / "pen.png"
    img = Image.new("RGBA", (320, 180), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.line([(20, 20), (300, 160)], fill=(255, 59, 48, 255), width=6)
    img.save(pen_png, format="PNG")

    out = tmp_path / "pen_out.mp4"
    wd = tmp_path / "work"
    wd.mkdir()
    ver = render_studio_project(
        clips=[{"path": str(base_vid), "in_sec": 0.0, "out_sec": 0.9}],
        audio_clips=[],
        overlays=[{"kind": "pen", "path": str(pen_png), "start_sec": 0.0, "end_sec": 0.9, "x": 0.5, "y": 0.5, "w": 1.0, "h": 1.0}],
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
