"""Studio H.264 renders use NVENC when the encoder probe says it works, else libx264."""
from __future__ import annotations

from types import SimpleNamespace

from app import studio_render


def _encoders_used(monkeypatch, *, nvenc: bool, nvenc_ok: bool = True) -> list[str]:
    used: list[str] = []

    def fake_run(cmd, timeout=None, should_cancel=None, on_process=None):
        enc = cmd[cmd.index("-c:v") + 1]
        used.append(enc)
        ok = nvenc_ok or enc != "h264_nvenc"
        return SimpleNamespace(returncode=0 if ok else 1, stderr="" if ok else "nvenc failed")

    monkeypatch.setattr(studio_render, "detect_nvenc_available", lambda: nvenc)
    monkeypatch.setattr(studio_render, "run_cancellable", fake_run)
    monkeypatch.setattr(studio_render, "verify_export_ffprobe", lambda *a, **k: None)
    monkeypatch.setattr(studio_render, "nvenc_gpu_args", lambda: [])
    studio_render._run_studio_ffmpeg_and_verify(
        inputs=["-f", "lavfi", "-i", "testsrc2=s=64x64:d=1"],
        filter_complex="[0:v]null[v]",
        cur_v="[v]",
        out_a="0:a?",
        W=64,
        H=64,
        fps=30,
        total_dur=3.0,
        codec="h264",
        quality="standard",
        threads=1,
        out_path="/tmp/kp-encoder-choice.mp4",
        on_progress=None,
        should_cancel=None,
        on_process=None,
    )
    return used


def test_renderer_picks_nvenc_when_probe_says_available(monkeypatch):
    assert _encoders_used(monkeypatch, nvenc=True) == ["h264_nvenc"]


def test_renderer_uses_libx264_when_nvenc_is_unavailable(monkeypatch):
    assert _encoders_used(monkeypatch, nvenc=False) == ["libx264"]


def test_renderer_falls_back_to_libx264_when_nvenc_fails(monkeypatch):
    assert _encoders_used(monkeypatch, nvenc=True, nvenc_ok=False) == ["h264_nvenc", "libx264"]
