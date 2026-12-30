"""Tests for central FFmpeg/FFprobe binary resolution and NVENC GPU selection."""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import patch

from app import ffmpeg_bin as fb


def test_ffmpeg_bin_honors_env(monkeypatch, tmp_path):
    custom_ff = tmp_path / "ffmpeg"
    custom_fp = tmp_path / "ffprobe"
    custom_ff.write_text("#!/bin/sh\n", encoding="utf-8")
    custom_fp.write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setenv("VAULTPLAY_FFMPEG_BIN", str(custom_ff))
    monkeypatch.delenv("VAULTPLAY_FFPROBE_BIN", raising=False)
    assert fb.ffmpeg_bin() == str(custom_ff)
    # Sibling ffprobe next to VAULTPLAY_FFMPEG_BIN is automatically chosen.
    assert fb.ffprobe_bin() == str(custom_fp)

    monkeypatch.setenv("VAULTPLAY_FFPROBE_BIN", "/custom/ffprobe")
    assert fb.ffprobe_bin() == "/custom/ffprobe"

    monkeypatch.delenv("VAULTPLAY_FFMPEG_BIN", raising=False)
    monkeypatch.delenv("VAULTPLAY_FFPROBE_BIN", raising=False)
    assert fb.ffmpeg_bin() == "ffmpeg"
    assert fb.ffprobe_bin() == "ffprobe"


def test_select_nvenc_gpu_prefers_least_used_with_free_vram(monkeypatch):
    monkeypatch.delenv("VAULTPLAY_NVENC_GPU", raising=False)
    fb.reset_nvenc_gpu_cache()
    # GPU 0 (3060): 213 MiB used, 11698 MiB free; GPU 1 (3090): 6898 MiB used, 17204 MiB free
    with patch.object(fb, "_query_nvidia_gpus", return_value=[(0, 213, 11698), (1, 6898, 17204)]):
        assert fb.select_nvenc_gpu() == 0
        assert fb.nvenc_gpu_args() == ["-gpu", "0"]

    fb.reset_nvenc_gpu_cache()
    # If GPU 0 is nearly full (<2048 MiB free), fall back to GPU 1.
    with patch.object(fb, "_query_nvidia_gpus", return_value=[(0, 11500, 788), (1, 6898, 17204)]):
        assert fb.select_nvenc_gpu() == 1

    fb.reset_nvenc_gpu_cache()
    monkeypatch.setenv("VAULTPLAY_NVENC_GPU", "1")
    assert fb.select_nvenc_gpu() == 1


def test_no_bare_ffmpeg_or_ffprobe_subprocess_calls_in_app():
    app_dir = Path(__file__).resolve().parent.parent / "app"
    offenders: list[str] = []
    for path in sorted(app_dir.glob("*.py")):
        if path.name == "ffmpeg_bin.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.List) and node.elts:
                first = node.elts[0]
                if isinstance(first, ast.Constant) and first.value in ("ffmpeg", "ffprobe"):
                    offenders.append(f"{path.name}:{first.lineno}:{first.value}")
    assert offenders == [], f"Bare ffmpeg/ffprobe calls found: {offenders}"
