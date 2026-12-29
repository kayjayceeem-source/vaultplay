"""Black-border detection shared by pytest and live_check (scope addition 4)."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

_CROP_RE = re.compile(r"crop=(\d+):(\d+):(\d+):(\d+)")


def probe_size(path: Path) -> tuple[int, int]:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)],
        text=True,
    ).strip()
    w, h = out.split(",")[:2]
    return int(w), int(h)


def black_border_thickness(path: Path) -> int:
    """Largest black border (px) on any side, from ffmpeg cropdetect. 0 means no border."""
    proc = subprocess.run(
        ["ffmpeg", "-v", "info", "-i", str(path), "-vf", "cropdetect=limit=24:round=2:reset=0", "-frames:v", "24", "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    found = _CROP_RE.findall(proc.stderr)
    if not found:
        return 0
    cw, ch, cx, cy = (int(v) for v in found[-1])
    # cropdetect sees autorotated frames; compare against the displayed size.
    w, h = cw + cx, ch + cy
    disp = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"],
        capture_output=True,
    )
    if disp.stdout:
        import io
        from PIL import Image
        w, h = Image.open(io.BytesIO(disp.stdout)).size
    right = max(0, w - (cx + cw))
    bottom = max(0, h - (cy + ch))
    return max(cx, cy, right, bottom)


def new_black_border(source: Path, output: Path, tolerance: int = 4) -> int:
    """Border added by an edit. Borders already baked into the source are not counted."""
    return black_border_thickness(output) - black_border_thickness(source) - tolerance
