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
    assert next_slots(8, sig(cpu_percent=95.0), L, floor=5) == 5
    assert next_slots(5, sig(cpu_percent=95.0), L, floor=5) == 5


def test_ceiling_is_respected():
    assert next_slots(6, sig(), L) == 6


def test_halve_on_each_pressure_signal_floor_one():
    assert next_slots(8, sig(ui_p95_ms=900.0), L) == 4
    assert next_slots(8, sig(cpu_percent=95.0), L) == 4
    assert next_slots(8, sig(ram_available_ratio=0.05), L) == 4
    assert next_slots(8, sig(vram_free_ratio=0.05), L) == 4
    assert next_slots(1, sig(vram_free_ratio=0.05), L) == 1
    assert pressure_reason(sig(vram_free_ratio=0.05), L) == "vram"


def test_idle_does_not_change_slots():
    assert next_slots(4, sig(busy=False, cpu_percent=99.0), L) == 4


def test_per_job_scaling_from_immich_defaults():
    # Home server baseline: 8 threads -> Immich defaults.
    assert job_start("ingest") == 5 and job_ceiling("ingest", 8, None) == 5
    assert job_ceiling("filmstrip", 8, None) == 3
    # accel-agi: 24 threads -> x3.
    assert job_ceiling("ingest", 24, None) == 15
    assert job_ceiling("filmstrip", 24, None) == 9
    assert job_ceiling("face", 24, 36.0) == 9
    assert job_ceiling("ocr", 24, 36.0) == 4  # round(4.5) rounds to even
    assert overall_cap(24) == 24
    # Small machine scales down to the Immich default, not below.
    assert job_ceiling("ingest", 4, None) == 5
