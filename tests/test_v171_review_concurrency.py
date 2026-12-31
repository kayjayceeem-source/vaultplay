"""Review H1: global concurrency cap, hill-climb ceiling, RAM reservation, ffmpeg admission."""

from __future__ import annotations

import os
import subprocess
import threading
import time

import pytest

from app import adaptive_controller as ac
from app import ffmpeg_admission as fa
from app.adaptive_controller import AdaptiveController, Signals
from app.ffmpeg_bin import ffmpeg_bin


def healthy() -> Signals:
    return Signals(busy=True, ui_p95_ms=20.0, cpu_percent=100.0, ram_available_ratio=0.7, vram_free_ratio=0.8)


def test_default_cap_is_cpu_thread_count(monkeypatch):
    monkeypatch.delenv("VAULTPLAY_MAX_CONCURRENCY", raising=False)
    monkeypatch.delenv("KEEPPLAY_BG_CONCURRENCY_CAP", raising=False)
    ctl = AdaptiveController()
    assert ctl.cap == (os.cpu_count() or 4)


def test_env_and_admin_setting_can_raise_cap(monkeypatch):
    monkeypatch.setenv("VAULTPLAY_MAX_CONCURRENCY", "50")
    ctl = AdaptiveController()
    assert ctl.cap == 50
    ctl.apply_ceilings(None, {})
    assert ctl.cap == 50  # empty admin setting falls back to env
    ctl.apply_ceilings(12, {})
    assert ctl.cap == 12
    monkeypatch.delenv("VAULTPLAY_MAX_CONCURRENCY")
    ctl.apply_ceilings(None, {})
    assert ctl.cap == ctl.default_cap


def test_thousand_item_queue_keeps_slots_and_running_jobs_within_cap(monkeypatch):
    monkeypatch.setattr(ac, "UI_LATENCY", ac.UiLatencyWindow())
    ctl = AdaptiveController()
    cap = ctl.cap
    jobs = list(ctl.gates)
    for gate in ctl.gates.values():
        gate._waiting = 1000 // len(jobs)
    peak_running = 0
    stop = threading.Event()

    def worker(job: str) -> None:
        nonlocal peak_running
        gate = ctl.gates[job]
        while not stop.is_set():
            gate.acquire()
            peak_running = max(peak_running, ctl.global_budget.in_use)
            time.sleep(0.001)
            gate.release()

    threads = [threading.Thread(target=worker, args=(jobs[i % len(jobs)],), daemon=True) for i in range(cap * 3)]
    for t in threads:
        t.start()
    try:
        for _ in range(60):
            ctl.step(healthy())
            for job, gate in ctl.gates.items():
                assert gate.limit <= ctl.ceilings[job], (job, gate.limit, ctl.ceilings[job])
            assert ctl.global_budget.in_use <= cap
    finally:
        stop.set()
        for t in threads:
            t.join(5)
    assert peak_running <= cap, peak_running
    assert peak_running >= 1


def test_hill_climb_never_exceeds_hardware_start(monkeypatch):
    monkeypatch.setattr(ac, "UI_LATENCY", ac.UiLatencyWindow())
    ctl = AdaptiveController()
    ctl.apply_ceilings(10_000, {})  # admin raised the global cap far above hardware
    gate = ctl.gates["proxy"]
    gate._waiting = 1000
    gate.completed = 0
    for i in range(80):
        gate.completed += 10 * (i + 1)  # throughput keeps rising
        ctl.step(healthy())
        assert gate.limit <= ctl.ceilings["proxy"]


def test_severe_ram_shortage_blocks_admission(monkeypatch):
    ctl = AdaptiveController()
    gb = 1024 ** 3
    monkeypatch.setattr(ac, "read_mem_bytes", lambda: (int(0.03 * 32 * gb), 32 * gb))
    assert ctl.admit("proxy") == "ram"
    s = Signals(busy=True, ui_p95_ms=20.0, cpu_percent=10.0, ram_available_ratio=0.03, vram_free_ratio=0.8)
    assert ac.severe_reason(s, ac.Limits(ceiling=8)) == "ram"


def test_ram_is_reserved_per_admission(monkeypatch):
    ctl = AdaptiveController()
    gb = 1024 ** 3
    # 4.0 GB available of 32 GB: each studio job reserves 512 MB, margin is 3.2 GB.
    monkeypatch.setattr(ac, "read_mem_bytes", lambda: (int(4.0 * gb), 32 * gb))
    assert ctl.admit("studio") is None
    assert ctl.admit("studio") == "ram"


def test_nvenc_command_rewrites_to_cpu_encoder():
    cmd = ["ffmpeg", "-i", "a.mp4", "-c:v", "h264_nvenc", "-gpu", "1", "-preset", "p4", "-rc", "vbr",
           "-cq", "21", "-b:v", "0", "-maxrate", "1000", "o.mp4"]
    out = fa.nvenc_to_cpu(cmd)
    assert "h264_nvenc" not in out and "-gpu" not in out and "-cq" not in out
    assert out[out.index("-c:v") + 1] == "libx264"
    assert out[out.index("-crf") + 1] == "21"
    assert "-maxrate" in out


def test_concurrent_ffmpeg_never_exceeds_cap(monkeypatch):
    ctl_cap = 3
    monkeypatch.setattr(fa.FFMPEG_PERMITS, "_limit_fn", lambda: ctl_cap)
    fa.FFMPEG_PERMITS.peak = 0
    procs = []
    peak = 0
    lock = threading.Lock()

    def launch() -> None:
        nonlocal peak
        p = subprocess.Popen(
            [ffmpeg_bin(), "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30",
             "-t", "1.5", "-f", "null", "-"],
        )
        with lock:
            procs.append(p)
            peak = max(peak, fa.FFMPEG_PERMITS.in_use)
        p.wait()

    threads = [threading.Thread(target=launch) for _ in range(9)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert len(procs) == 9
    assert all(p.returncode == 0 for p in procs)
    assert peak <= ctl_cap, peak
    assert fa.FFMPEG_PERMITS.in_use == 0


def test_nvenc_falls_back_to_cpu_when_sessions_are_full(monkeypatch, tmp_path):
    monkeypatch.setattr(fa.NVENC_PERMITS, "_limit_fn", lambda: 0)
    seen = []
    real_init = fa._ORIGINAL_POPEN.__init__

    def spy(self, args, *a, **kw):
        seen.append(list(args) if not isinstance(args, str) else args)
        return real_init(self, args, *a, **kw)

    monkeypatch.setattr(fa._ORIGINAL_POPEN, "__init__", spy)
    out = tmp_path / "o.mp4"
    subprocess.run([ffmpeg_bin(), "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30",
                    "-t", "0.5", "-c:v", "h264_nvenc", str(out)], check=True)
    launched = [a for a in seen if isinstance(a, list) and "-c:v" in a]
    assert launched and "h264_nvenc" not in launched[-1]
    assert out.stat().st_size > 0


def test_video_face_extraction_runs_inside_face_slot():
    import inspect
    from app import ai_search

    src = inspect.getsource(ai_search.AiSearchEngine._detect_faces_with_frames) if hasattr(ai_search, "AiSearchEngine") else ""
    if not src:
        src = inspect.getsource(ai_search)
    assert "_GPU_SEMAPHORE.acquire()" in src
    gate = ac.CONTROLLER.gates["face"]
    gate.acquire()
    gate.acquire()  # re-entrant for the same thread
    gate.release()
    gate.release()


def _fresh_controller_gates(monkeypatch, cap: int):
    ctl = AdaptiveController()
    ctl.cap = cap
    monkeypatch.setattr(ac, "CONTROLLER", ctl)
    # Admission (RAM/VRAM/fd) is not under test here.
    monkeypatch.setattr(ctl, "admit", lambda job: None)
    return ctl


def test_interactive_thumbnail_is_not_blocked_by_background_filling_global_cap(monkeypatch):
    ctl = _fresh_controller_gates(monkeypatch, 2)
    # Two background jobs on two worker threads fill a cap of 2.
    release_bg = threading.Event()
    bg_ready = threading.Semaphore(0)

    def background(job: str) -> None:
        gate = ctl.gates[job]
        gate.acquire()
        bg_ready.release()
        release_bg.wait(10)
        gate.release()

    bg = [threading.Thread(target=background, args=(job,), daemon=True) for job in ("proxy", "download")]
    for t in bg:
        t.start()
    for _ in bg:
        assert bg_ready.acquire(timeout=5)
    assert ctl.global_budget.in_use == 2
    entered = threading.Event()

    def thumbnail() -> None:
        with ac.slot("thumbnail", interactive=True):
            entered.set()

    t = threading.Thread(target=thumbnail, daemon=True)
    t.start()
    try:
        assert entered.wait(3), "interactive thumbnail waited for the global cap held by background"
    finally:
        release_bg.set()
        for b in bg:
            b.join(5)
        t.join(5)
    assert ctl.global_budget.in_use == 0


def test_background_global_unit_is_still_bounded_after_release(monkeypatch):
    ctl = _fresh_controller_gates(monkeypatch, 1)
    gate = ctl.gates["proxy"]
    # Same worker thread runs several jobs in a row, as pool threads do.
    for _ in range(3):
        gate.acquire()
        assert ctl.thread_holds_global()
        gate.release()
        assert not ctl.thread_holds_global()
    gate.acquire()
    second_entered = threading.Event()

    def other() -> None:
        ctl.gates["download"].acquire()
        second_entered.set()
        ctl.gates["download"].release()

    t = threading.Thread(target=other, daemon=True)
    t.start()
    try:
        assert not second_entered.wait(1.0), "background job skipped the full global cap"
    finally:
        gate.release()
        t.join(5)
    assert second_entered.is_set()
    assert ctl.global_budget.in_use == 0


def test_ram_reservation_expires_and_never_blocks_forever(monkeypatch):
    gb = 1024 ** 3
    monkeypatch.setattr(ac, "read_mem_bytes", lambda: (int(0.6 * 16 * gb), 16 * gb))
    ctl = AdaptiveController()
    # Admit far more jobs than RAM/need over several sample windows.
    for i in range(400):
        assert ctl.admit("preview") is None, f"admission {i} blocked by stale RAM reservation"
        if i % 20 == 19:
            time.sleep(ac.ADMISSION_SAMPLE_TTL_SEC + 0.05)
