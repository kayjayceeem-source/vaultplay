"""Proxy audio should be stream-copied when the source audio is already AAC."""

import shutil
import subprocess
from pathlib import Path

import pytest

from app.ingest import probe_video
from app.proxy import build_proxy_command


def _make(path: Path, audio_codec: str) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", audio_codec, "-shortest", str(path),
        ],
        check=True,
        capture_output=True,
    )


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")
def test_probe_video_reports_aac_audio_codec(tmp_path: Path) -> None:
    src = tmp_path / "aac.mp4"
    _make(src, "aac")
    probe = probe_video(src)
    assert probe.has_audio
    assert probe.audio_codec == "aac"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")
def test_probe_video_reports_non_aac_audio_codec(tmp_path: Path) -> None:
    src = tmp_path / "mp3.mp4"
    _make(src, "libmp3lame")
    probe = probe_video(src)
    assert probe.has_audio
    assert probe.audio_codec == "mp3"


def test_proxy_command_copies_aac_audio_and_reencodes_otherwise(tmp_path: Path) -> None:
    src = tmp_path / "in.mp4"
    out = tmp_path / "proxy.mp4"
    copied = build_proxy_command(src, out, "h264", 2, "libx264", copy_audio=True)
    encoded = build_proxy_command(src, out, "h264", 2, "libx264", copy_audio=False)
    assert copied[copied.index("-c:a") + 1] == "copy"
    assert encoded[encoded.index("-c:a") + 1] == "aac"
