"""Behavior tests for Studio Smart Rendering (Premiere/Resolve/LosslessCut style)."""

from __future__ import annotations

import subprocess
from pathlib import Path
import numpy as np
from PIL import Image

from app.ffmpeg_bin import ffmpeg_bin
from app.studio_render import render_studio_project
from app.studio_render_filters import probe_media
from app.studio_smart_render import try_studio_smart_render


def _make_h264_clip(path: Path, dur: float = 10.0) -> None:
    subprocess.run(
        [
            ffmpeg_bin(), "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=30:duration={dur}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={dur}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-g", "60",
            "-c:a", "aac", "-b:a", "128k",
            "-pix_fmt", "yuv420p",
            str(path),
        ],
        check=True,
    )


def _grab_frame(video: Path, ts: float, out_png: Path) -> np.ndarray:
    subprocess.run(
        [
            ffmpeg_bin(), "-y", "-v", "error",
            "-ss", f"{ts:.3f}", "-i", str(video),
            "-frames:v", "1", str(out_png),
        ],
        check=True,
    )
    with Image.open(out_png) as im:
        return np.asarray(im.convert("RGB"), dtype=np.float32)


def test_studio_smart_render_matches_full_render_at_cut_points(tmp_path: Path):
    src = tmp_path / "src.mp4"
    _make_h264_clip(src, dur=10.0)
    probe = probe_media(src)

    # Non-keyframe cut points (keyframes are at 0, 2, 4, 6, 8s)
    clips = [{"path": str(src), "in_sec": 1.3, "out_sec": 8.7}]

    smart_out = tmp_path / "smart.mp4"
    smart_ver = try_studio_smart_render(
        clips=clips,
        probes=[probe],
        audio_clips=[],
        overlays=[],
        aspect_ratio="source",
        bgm_ducking=False,
        original_volume=1.0,
        quality="standard",
        resolution="original",
        fps="original",
        codec="h264",
        work_dir=tmp_path / "w_smart",
        out_path=smart_out,
        threads=2,
    )
    assert smart_ver is not None, "Expected smart render to handle non-keyframe H.264 trim"
    assert smart_ver.width == 640 and smart_ver.height == 360
    assert abs(smart_ver.duration_sec - 7.4) < 0.15

    # Compare against full render (force fallback via resolution="360p" + tiny color diff? No, call with fps="30")
    full_out = tmp_path / "full.mp4"
    full_ver = render_studio_project(
        clips=clips,
        audio_clips=[],
        overlays=[],
        aspect_ratio="source",
        fill_mode="fit",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.5,
        quality="standard",
        resolution="original",
        fps=30,
        codec="h264",
        work_dir=tmp_path / "w_full",
        out_path=full_out,
        threads=2,
    )
    assert full_ver.width == smart_ver.width and full_ver.height == smart_ver.height
    assert abs(full_ver.duration_sec - smart_ver.duration_sec) < 0.15

    # Frames at cut start (0.15s), middle (3.7s), and cut end (7.1s) must visually match
    for idx, ts in enumerate((0.15, 3.7, 7.1)):
        f_smart = _grab_frame(smart_out, ts, tmp_path / f"s_{idx}.png")
        f_full = _grab_frame(full_out, ts, tmp_path / f"f_{idx}.png")
        mae = float(np.mean(np.abs(f_smart - f_full)))
        assert mae < 18.0, f"Frame mismatch at ts={ts}s: MAE={mae:.2f}"

    # Edited-copy size rule: output <= source * 1.3
    assert smart_out.stat().st_size <= src.stat().st_size * 1.3


def test_studio_smart_render_partial_effects_clip_matches_full(tmp_path: Path):
    src = tmp_path / "src.mp4"
    _make_h264_clip(src, dur=10.0)
    probe = probe_media(src)

    # Clip 1 untouched (stream-copied middle GOPs), Clip 2 has color brightness effect (re-encoded)
    clips = [
        {"path": str(src), "in_sec": 0.5, "out_sec": 7.5},
        {"path": str(src), "in_sec": 2.0, "out_sec": 5.0, "color": {"brightness": 0.15}},
    ]
    smart_out = tmp_path / "smart_fx.mp4"
    smart_ver = try_studio_smart_render(
        clips=clips,
        probes=[probe, probe],
        audio_clips=[],
        overlays=[],
        aspect_ratio="source",
        bgm_ducking=False,
        original_volume=1.0,
        quality="standard",
        resolution="original",
        fps="original",
        codec="h264",
        work_dir=tmp_path / "w_sfx",
        out_path=smart_out,
        threads=2,
    )
    assert smart_ver is not None
    assert smart_ver.width == 640 and smart_ver.height == 360
    assert abs(smart_ver.duration_sec - 10.0) < 0.2

    full_out = tmp_path / "full_fx.mp4"
    full_ver = render_studio_project(
        clips=clips,
        audio_clips=[],
        overlays=[],
        aspect_ratio="source",
        fill_mode="fit",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.5,
        quality="standard",
        resolution="original",
        fps=30,
        codec="h264",
        work_dir=tmp_path / "w_ffx",
        out_path=full_out,
        threads=2,
    )
    # Check effects span (ts=8.5s is inside Clip 2 with brightness +0.15)
    f_smart = _grab_frame(smart_out, 8.5, tmp_path / "sfx_85.png")
    f_full = _grab_frame(full_out, 8.5, tmp_path / "ffx_85.png")
    mae = float(np.mean(np.abs(f_smart - f_full)))
    assert mae < 18.0, f"Effects span mismatch at ts=8.5s: MAE={mae:.2f}"


def test_studio_smart_render_falls_back_when_ineligible(tmp_path: Path):
    src = tmp_path / "src.mp4"
    _make_h264_clip(src, dur=4.0)
    probe = probe_media(src)
    # Requesting HEVC output must return None so full render handles it
    res = try_studio_smart_render(
        clips=[{"path": str(src), "in_sec": 0.5, "out_sec": 3.5}],
        probes=[probe],
        audio_clips=[],
        overlays=[],
        aspect_ratio="source",
        bgm_ducking=False,
        original_volume=1.0,
        quality="standard",
        resolution="original",
        fps="original",
        codec="hevc",
        work_dir=tmp_path / "w_hevc",
        out_path=tmp_path / "hevc.mp4",
        threads=2,
    )
    assert res is None
