import threading

import pytest
"""v1.7.1: pure tests for the adaptive concurrency controller (no sleeps)."""

from app.adaptive_controller import (
    Limits,
    Signals,
    job_ceiling,
    job_start,
    next_slots,
    overall_cap,
    pressure_reason,
)


def sig(**kw):
    base = dict(busy=True, ui_p95_ms=50.0, cpu_percent=30.0, ram_available_ratio=0.6, vram_free_ratio=0.7)
    base.update(kw)
    return Signals(**base)


L = Limits(ceiling=6)


def test_multiplicative_increase_when_healthy():
    assert next_slots(2, sig(), L) == 3
    assert next_slots(4, sig(), L) == 6


def test_immich_value_is_floor_under_pressure():
    assert next_slots(8, sig(ram_available_ratio=0.05), L, floor=5) == 5
    assert next_slots(5, sig(ram_available_ratio=0.05), L, floor=5) == 5


def test_full_cpu_utilization_is_not_pressure():
    assert pressure_reason(sig(cpu_percent=100.0), L) is None
    assert next_slots(4, sig(cpu_percent=100.0), L) == 6


def test_ceiling_is_respected():
    assert next_slots(6, sig(), L) == 6


def test_halve_on_each_pressure_signal_floor_one():
    assert next_slots(8, sig(ui_p95_ms=900.0), L) == 4
    assert next_slots(8, sig(io_pressure=45.0), L) == 4
    assert next_slots(8, sig(ram_available_ratio=0.05), L) == 4
    assert next_slots(8, sig(vram_free_ratio=0.05), L) == 4
    assert next_slots(1, sig(vram_free_ratio=0.05), L) == 1
    assert pressure_reason(sig(vram_free_ratio=0.05), L) == "vram"


def test_idle_does_not_change_slots():
    assert next_slots(4, sig(busy=False, cpu_percent=99.0), L) == 4


def test_jobs_start_at_hardware_ceiling_and_immich_defaults_are_the_floor():
    # Owner rule: start at the hardware ceiling (one slot per CPU thread).
    for job in ("ingest", "filmstrip", "face", "ocr", "proxy", "preview"):
        assert job_ceiling(job, 8, None) == 8
        assert job_ceiling(job, 24, None) == 24
    # Immich defaults remain the floor used when backing off under pressure.
    assert job_start("ingest") == 5 and job_start("filmstrip") == 3
    assert job_ceiling("ingest", 4, None) == 5
    assert overall_cap(24) == 24

def test_pause_on_severe_pressure_and_resume_after_clear_steps():
    from app.adaptive_controller import next_pause

    paused, clear = next_pause(False, sig(vram_free_ratio=0.03), L, 0)
    assert paused and clear == 0
    # Still some pressure: stay paused.
    paused, clear = next_pause(True, sig(io_pressure=45.0), L, clear)
    assert paused
    paused, clear = next_pause(True, sig(), L, clear)
    assert paused and clear == 1
    paused, clear = next_pause(True, sig(), L, clear)
    assert not paused


def test_io_and_thermal_are_pressure_and_pause_signals():
    from app.adaptive_controller import next_pause, pressure_reason

    assert pressure_reason(sig(io_pressure=45.0), L) == "io"
    assert pressure_reason(sig(cpu_throttled=True), L) == "thermal"
    assert next_pause(False, sig(io_pressure=70.0), L, 0)[0]
    assert next_pause(False, sig(cpu_throttled=True), L, 0)[0]
    assert not next_pause(False, sig(io_pressure=5.0), L, 0)[0]


def test_user_ceiling_validation_allows_50_and_empty_means_unlimited():
    import pytest
    from app.adaptive_controller import validate_ceiling

    assert validate_ceiling(50) == 50
    assert validate_ceiling(200) == 200
    assert validate_ceiling(None) is None
    assert validate_ceiling("") is None
    for bad in (-1, "10", True):
        with pytest.raises(ValueError):
            validate_ceiling(bad)


def test_paused_gate_holds_new_jobs_until_resume():
    import threading
    from app.adaptive_controller import AdjustableSlots

    gate = AdjustableSlots(2)
    gate.set_paused(True)
    entered = threading.Event()

    def worker():
        with gate:
            entered.set()

    t = threading.Thread(target=worker)
    t.start()
    assert not entered.wait(0.2)
    gate.set_paused(False)
    assert entered.wait(2.0)
    t.join(2.0)


def test_integration_synthetic_hog_pauses_and_resumes_background_job():
    """A synthetic VRAM hog signal pauses new background jobs; clearing it resumes them."""
    from app.adaptive_controller import AdaptiveController, Signals

    ctl = AdaptiveController(interval=0.05)
    gate = ctl.gates["ingest"]
    started = threading.Event()

    def job():
        with gate:
            started.set()

    def hog(free):
        return Signals(busy=True, ui_p95_ms=20.0, cpu_percent=20.0, ram_available_ratio=0.7, vram_free_ratio=free)

    ctl.step(hog(0.02))  # hog appears
    assert ctl.status()["paused"] is True
    assert ctl.status()["pause_reason"] == "vram"
    t = threading.Thread(target=job)
    t.start()
    assert not started.wait(0.2), "job started while paused"
    for _ in range(3):
        ctl.step(hog(0.8))  # hog gone
    assert ctl.status()["paused"] is False
    assert started.wait(2.0), "job did not resume"
    t.join(2.0)


def test_hill_climb_keeps_direction_when_throughput_rises_and_reverses_when_it_falls():
    from app.adaptive_controller import hill_climb_next

    n, d, _p = hill_climb_next(8, 1, 10.0, 12.0, 16)
    assert n == 10 and d == 1
    n, d, _p = hill_climb_next(10, 1, 12.0, 9.0, 16)
    assert n < 10 and d == -1
    n, d, _p = hill_climb_next(16, 1, 10.0, 11.0, 16)
    assert n == 16


def test_gradient2_clamps_and_shrinks_when_ui_latency_rises():
    from app.adaptive_controller import gradient2, gradient_limit

    assert gradient2(50.0, 50.0) == 1.0
    assert gradient2(50.0, 80.0) == 0.625
    assert gradient2(10.0, 100.0) == 0.5
    assert gradient2(None, None) == 1.0
    assert gradient_limit(10, 0.5) == 6


def test_split_by_queue_depth_gives_more_to_bigger_backlog_and_min_one():
    from app.adaptive_controller import split_by_queue_depth

    out = split_by_queue_depth(10, {"face": 30, "filmstrip": 10, "ingest": 0})
    assert out["ingest"] == 0
    assert out["face"] > out["filmstrip"] >= 1
    assert sum(out.values()) == 10
    tiny = split_by_queue_depth(1, {"face": 5, "ocr": 1})
    assert tiny["face"] >= 1 and tiny["ocr"] >= 1


def test_hill_climb_grows_without_fixed_cap_until_throughput_plateaus():
    from app.adaptive_controller import hill_climb_next

    slots = 4
    direction = 1
    last = None
    plateaued = False
    history = []
    # Throughput rises with slots until 20, then stays flat.
    def tp(n):
        return float(min(n, 20))

    for _ in range(30):
        throughput = tp(slots)
        slots, direction, plateaued = hill_climb_next(
            slots, direction, last, throughput, None, 1, plateaued,
        )
        last = throughput
        history.append(slots)
    assert max(history) >= 20
    assert plateaued or history[-1] <= 28
    assert history[-1] < 80, history


def test_admission_blocks_when_ram_or_vram_would_be_exceeded():
    from app.adaptive_controller import AdmissionSample, admission_reason

    gb = 1024 ** 3
    ok = AdmissionSample(ram_available=8 * gb, ram_total=32 * gb, vram_free=8 * gb, fd_open=40, fd_limit=1024)
    assert admission_reason("ingest", ok, 64 * 1024 * 1024, 0, 8) is None
    low_ram = AdmissionSample(ram_available=1 * gb, ram_total=32 * gb, vram_free=8 * gb, fd_open=40, fd_limit=1024)
    assert admission_reason("ingest", low_ram, 512 * 1024 * 1024, 0, 8) == "ram"
    low_vram = AdmissionSample(ram_available=8 * gb, ram_total=32 * gb, vram_free=200 * 1024 * 1024, fd_open=40, fd_limit=1024)
    assert admission_reason("face", low_vram, 64 * 1024 * 1024, 1024 * 1024 * 1024, 8) == "vram"
    low_fd = AdmissionSample(ram_available=8 * gb, ram_total=32 * gb, vram_free=8 * gb, fd_open=1000, fd_limit=1024)
    assert admission_reason("filmstrip", low_fd, 64 * 1024 * 1024, 0, 12) == "fd"


def test_admission_reuses_expensive_samples_and_accounts_for_new_jobs(monkeypatch):
    from app import adaptive_controller as ac

    ctl = ac.AdaptiveController()
    calls = {"ffmpeg": 0, "vram": 0}

    def ffmpeg():
        calls["ffmpeg"] += 1
        return 3

    def vram():
        calls["vram"] += 1
        return 2300 * 1024 * 1024

    monkeypatch.setattr(ac, "read_ffmpeg_count", ffmpeg)
    monkeypatch.setattr(ac, "read_vram_free_bytes", vram)
    assert ctl.admit("face") is None
    assert ctl.admit("face") is None
    # Only 2.3 GB were measured; a third 1 GB face job would exceed it.
    assert ctl.admit("face") == "vram"
    assert calls == {"ffmpeg": 1, "vram": 1}
    for _ in range(5):
        assert ctl.admit("proxy") is None
    assert calls["ffmpeg"] == 1


def test_controller_recovers_hardware_slots_after_real_pressure(monkeypatch):
    from app import adaptive_controller as ac
    from app.adaptive_controller import AdaptiveController

    # This test supplies its own signals; ignore latency left by earlier tests.
    monkeypatch.setattr(ac, "UI_LATENCY", ac.UiLatencyWindow())
    ctl = AdaptiveController()
    gate = ctl.gates["proxy"]
    start = gate.limit
    gate._in_use = 1
    try:
        ctl.step(sig(ram_available_ratio=0.05))
        assert gate.limit < start
        for _ in range(10):
            ctl.step(sig(cpu_percent=100.0))
        assert gate.limit == start
    finally:
        gate._in_use = 0


@pytest.mark.parametrize("preceding_pressure", [False, True])
def test_controller_recovers_hardware_slots_after_ui_slowdown(monkeypatch, preceding_pressure):
    from app import adaptive_controller as ac

    monkeypatch.setattr(ac, "UI_LATENCY", ac.UiLatencyWindow())
    ctl = ac.AdaptiveController()
    gate = ctl.gates["proxy"]
    start = gate.limit
    gate._in_use = 1

    if preceding_pressure:
        ctl.step(sig(ram_available_ratio=0.05))
    ac.UI_LATENCY.record(50)
    ac.UI_LATENCY.record(280)
    ctl.step(sig())
    assert gate.limit < start
    assert ctl.last_gradient < 1

    monkeypatch.setattr(ac, "UI_LATENCY", ac.UiLatencyWindow())
    for _ in range(10):
        ctl.step(sig())
    assert gate.limit == start
