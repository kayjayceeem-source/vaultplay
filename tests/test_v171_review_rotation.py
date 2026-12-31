"""Review M1: rotated sources (phone portrait video) never use smart cut / smart render."""

from __future__ import annotations

import subprocess
from pathlib import Path

from app.editor_ffmpeg import EditParams
from app.ffmpeg_bin import ffmpeg_bin, ffprobe_bin
from app.smart_cut import source_rotation, try_smart_cut
from app.studio_render import render_studio_project
from app.studio_render_filters import probe_media
from app.studio_smart_render import try_studio_smart_render


def _make_source(path: Path) -> None:
    subprocess.run(
        [
            ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "12", "-c:v", "libx264", "-preset", "veryfast", "-g", "30",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )


def _make_rotated(src: Path, dst: Path) -> None:
    subprocess.run(
        [ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error", "-display_rotation", "90",
         "-i", str(src), "-c", "copy", str(dst)],
        check=True,
    )
    assert source_rotation(dst) % 360 != 0


def _frame_sizes(path: Path) -> set[tuple[int, int]]:
    """Decoded (display) size of every video frame."""
    out = subprocess.check_output(
        [ffprobe_bin(), "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=width,height",
         "-of", "csv=p=0", str(path)],
        text=True,
    )
    sizes = set()
    for line in out.splitlines():
        parts = [p for p in line.strip().split(",") if p]
        if len(parts) >= 2:
            sizes.add((int(parts[0]), int(parts[1])))
    return sizes


def test_rotated_source_is_not_smart_cut(tmp_path: Path) -> None:
    src = tmp_path / "src.mp4"
    rot = tmp_path / "rot.mp4"
    _make_source(src)
    _make_rotated(src, rot)
    params = EditParams(trim_start=1.5, trim_end=9.5, trim_mode="accurate")
    out = tmp_path / "smart.mp4"
    assert try_smart_cut(rot, out, params, ffmpeg_threads=2, timeout=120) is False
    # The unrotated source still takes the smart cut path.
    assert try_smart_cut(src, tmp_path / "plain.mp4", params, ffmpeg_threads=2, timeout=120) is True


def test_rotated_trim_fallback_keeps_one_portrait_size(tmp_path: Path) -> None:
    src = tmp_path / "src.mp4"
    rot = tmp_path / "rot.mp4"
    _make_source(src)
    _make_rotated(src, rot)
    # Full render path (what the editor uses when smart cut declines).
    full = tmp_path / "full.mp4"
    subprocess.run(
        [ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error", "-ss", "1.5", "-to", "9.5", "-i", str(rot),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", str(full)],
        check=True,
    )
    assert _frame_sizes(full) == {(360, 640)}


def test_rotated_source_studio_falls_back_and_full_render_is_portrait(tmp_path: Path) -> None:
    src = tmp_path / "src.mp4"
    rot = tmp_path / "rot.mp4"
    _make_source(src)
    _make_rotated(src, rot)
    clips = [{"path": str(rot), "in_sec": 1.5, "out_sec": 9.5}]
    probe = probe_media(rot)
    smart = try_studio_smart_render(
        clips=clips, probes=[probe], audio_clips=[], overlays=[], aspect_ratio="source",
        bgm_ducking=False, original_volume=1.0, quality="standard", resolution="original",
        fps="original", codec="h264", work_dir=tmp_path / "w_smart", out_path=tmp_path / "smart.mp4",
        threads=2,
    )
    assert smart is None
    full_out = tmp_path / "full.mp4"
    render_studio_project(
        clips=clips, audio_clips=[], overlays=[], aspect_ratio="source", fill_mode="fit",
        bgm_ducking=False, original_volume=1.0, bgm_volume=0.5, quality="standard",
        resolution="original", fps=30, codec="h264", work_dir=tmp_path / "w_full",
        out_path=full_out, threads=2,
    )
    sizes = _frame_sizes(full_out)
    assert len(sizes) == 1, sizes
    (w, h), = sizes
    assert h > w, sizes
