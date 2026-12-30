"""Smart cut keeps the accurate-trim frame range while copying the middle GOPs."""

from __future__ import annotations

import subprocess
from pathlib import Path

from app.editor_ffmpeg import EditParams
from app.smart_cut import smart_cut_eligible, try_smart_cut


def _make_source(path: Path) -> None:
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "12", "-c:v", "libx264", "-preset", "veryfast", "-g", "30",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )


def _probe(path: Path) -> tuple[float, int]:
    duration = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        text=True,
    ).strip()
    frames = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
            "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(path),
        ],
        text=True,
    ).strip()
    return float(duration), int(frames)


def test_smart_cut_matches_accurate_reencode_duration(tmp_path: Path) -> None:
    src = tmp_path / "src.mp4"
    _make_source(src)
    params = EditParams(trim_start=1.4, trim_end=9.2, trim_mode="accurate")
    assert smart_cut_eligible(params, "h264")
    smart = tmp_path / "smart.mp4"
    assert try_smart_cut(src, smart, params, ffmpeg_threads=2, timeout=60)
    full = tmp_path / "full.mp4"
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
            "-ss", "1.4", "-to", "9.2", "-i", str(src),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", str(full),
        ],
        check=True,
    )
    smart_dur, smart_frames = _probe(smart)
    full_dur, full_frames = _probe(full)
    assert smart_frames == full_frames
    assert abs(smart_dur - full_dur) < 0.08
    assert abs(smart_dur - (9.2 - 1.4)) < 0.08


def test_smart_cut_not_used_when_pixels_change() -> None:
    params = EditParams(trim_start=1.0, trim_end=4.0, trim_mode="accurate", flip_h=True)
    assert not smart_cut_eligible(params, "h264")
    lossless = EditParams(trim_start=1.0, trim_end=4.0, trim_mode="lossless")
    assert not smart_cut_eligible(lossless, "h264")
