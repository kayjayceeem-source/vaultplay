"""Regression tests pinning editor and studio_render outputs before Pass 2B decomposition."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from app.editor_ffmpeg import build_ffmpeg_command, validate_edit_params
from app.ffmpeg_bin import ffmpeg_bin
from app.studio_render import render_studio_project


def _make_synthetic_clip(dst: Path, *, color: str = "blue", duration: float = 1.5, size: str = "320x240") -> Path:
    cmd = [
        ffmpeg_bin(), "-y",
        "-f", "lavfi", "-i", f"color=c={color}:s={size}:d={duration}:r=24",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}:sample_rate=44100",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        "-c:a", "aac", "-shortest",
        str(dst),
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return dst


def _first_frame_sha256(video: Path) -> str:
    cmd = [
        ffmpeg_bin(), "-v", "error", "-i", str(video),
        "-vframes", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]
    proc = subprocess.run(cmd, check=True, capture_output=True)
    assert len(proc.stdout) > 0
    return hashlib.sha256(proc.stdout).hexdigest()


def test_build_ffmpeg_command_invariants_for_edit_modes(tmp_path: Path):
    src = tmp_path / "in.mp4"
    dst = tmp_path / "out.mp4"

    # 1. Accurate trim + rotate 90 + flip_h + mute + crop
    params = validate_edit_params(
        {
            "trim_start": 0.25,
            "trim_end": 1.25,
            "accurate_trim": True,
            "rotate": 90,
            "flip_h": True,
            "mute": True,
            "crop": {"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8},
            "save_mode": "copy",
        },
        duration_sec=2.0,
    )
    cmd, is_stream_copy = build_ffmpeg_command(
        src, dst, params, existing_rotation_ccw=0, ffmpeg_threads=2, encoder="libx264"
    )
    assert '-vf' in cmd
    assert "-ss" in cmd and "-an" in cmd
    vf_idx = cmd.index("-vf")
    vf = cmd[vf_idx + 1]
    assert "crop=" in vf and "transpose=" in vf and "hflip" in vf

    # 2. Lossless trim-only uses stream copy
    params_copy = validate_edit_params(
        {"trim_start": 0.2, "trim_end": 1.0, "accurate_trim": False, "save_mode": "copy"},
        duration_sec=2.0,
    )
    cmd_copy, is_stream_copy_2 = build_ffmpeg_command(
        src, dst, params_copy, existing_rotation_ccw=0, ffmpeg_threads=2, encoder="libx264"
    )
    assert 'copy' in cmd_copy
    assert ("-c" in cmd_copy or "-c:v" in cmd_copy) and "copy" in cmd_copy


def test_render_studio_project_synthetic_two_clip_frame_hash(tmp_path: Path):
    clip1 = _make_synthetic_clip(tmp_path / "c1.mp4", color="red", duration=1.0, size="320x240")
    clip2 = _make_synthetic_clip(tmp_path / "c2.mp4", color="green", duration=1.0, size="320x240")
    out1 = tmp_path / "render1.mp4"
    out2 = tmp_path / "render2.mp4"

    clips = [
        {"path": clip1, "media_id": "m1", "trim_start": 0.0, "trim_end": 0.8, "speed": 1.0, "volume": 1.0, "has_audio": True, "duration_sec": 1.0, "width": 320, "height": 240},
        {"path": clip2, "media_id": "m2", "trim_start": 0.0, "trim_end": 0.8, "speed": 1.0, "volume": 1.0, "has_audio": True, "duration_sec": 1.0, "width": 320, "height": 240},
    ]

    v1 = render_studio_project(
        clips=clips,
        audio_clips=[],
        overlays=[],
        aspect_ratio="4:3",
        fill_mode="fit",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.0,
        quality="fast",
        resolution="240p",
        fps=24,
        codec="h264",
        work_dir=tmp_path / "work1",
        out_path=out1,
        threads=2,
    )
    v2 = render_studio_project(
        clips=clips,
        audio_clips=[],
        overlays=[],
        aspect_ratio="4:3",
        fill_mode="fit",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.0,
        quality="fast",
        resolution="240p",
        fps=24,
        codec="h264",
        work_dir=tmp_path / "work2",
        out_path=out2,
        threads=2,
    )
    assert out1.exists() and out1.stat().st_size > 1000
    assert v1.duration_sec > 1.0
    assert _first_frame_sha256(out1) == _first_frame_sha256(out2)
