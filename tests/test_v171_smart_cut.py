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


def _resolution(path: Path) -> tuple[int, int]:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path),
        ],
        text=True,
    ).strip()
    w, h = out.split(",")[:2]
    return int(w), int(h)


def _frame_png(path: Path, dest: Path, *, start: bool) -> None:
    index = 0 if start else len(_decoded_gray(path)) - 1
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(path),
            "-vf", f"select=eq(n\,{index})", "-vsync", "0", "-frames:v", "1", str(dest),
        ],
        check=True,
    )


def _ssim(a: Path, b: Path) -> float:
    proc = subprocess.run(
        ["ffmpeg", "-nostdin", "-i", str(a), "-i", str(b), "-lavfi", "ssim", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    for token in proc.stderr.split():
        if token.startswith("All:"):
            return float(token.split(":", 1)[1])
    raise AssertionError(proc.stderr[-300:])


def _decoded_gray(path: Path) -> list[bytes]:
    proc = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path),
            "-map", "0:v:0", "-vf", "scale=64:36,format=gray", "-f", "rawvideo", "-",
        ],
        capture_output=True, check=True,
    )
    size = 64 * 36
    data = proc.stdout
    return [data[i:i + size] for i in range(0, len(data) - size + 1, size)]


def _distance(a: bytes, b: bytes) -> float:
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def _closest_source_index(frame: bytes, source: list[bytes]) -> int:
    return min(range(len(source)), key=lambda i: _distance(frame, source[i]))


def test_smart_cut_matches_old_path_at_cut_points(tmp_path: Path) -> None:
    src = tmp_path / "src.mp4"
    _make_source(src)
    params = EditParams(trim_start=1.4, trim_end=9.2, trim_mode="accurate")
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
    assert _resolution(smart) == _resolution(full) == (640, 360)
    smart_dur, smart_frames = _probe(smart)
    full_dur, full_frames = _probe(full)
    assert smart_frames == full_frames
    assert abs(smart_dur - full_dur) < 0.08

    source_frames = _decoded_gray(src)
    smart_decoded = _decoded_gray(smart)
    full_decoded = _decoded_gray(full)
    assert len(smart_decoded) == len(full_decoded)
    # Cut points: first and last decoded frames must be the same source frames
    # the previous full re-encode produced.
    assert _closest_source_index(smart_decoded[0], source_frames) == _closest_source_index(full_decoded[0], source_frames)
    assert _closest_source_index(smart_decoded[-1], source_frames) == _closest_source_index(full_decoded[-1], source_frames)

    for start in (True, False):
        smart_png = tmp_path / ("smart_start.png" if start else "smart_end.png")
        full_png = tmp_path / ("full_start.png" if start else "full_end.png")
        index = 0 if start else -1
        src_index = _closest_source_index(smart_decoded[index], source_frames)
        src_png = tmp_path / f"src_{src_index}.png"
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(src),
                "-vf", f"select=eq(n\\,{src_index})", "-vsync", "0", "-frames:v", "1", str(src_png),
            ],
            check=True,
        )
        _frame_png(smart, smart_png, start=start)
        _frame_png(full, full_png, start=start)
        assert _ssim(smart_png, src_png) >= 0.95
        assert _ssim(full_png, src_png) >= 0.95
