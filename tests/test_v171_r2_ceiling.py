import pytest

from app import adaptive_controller as ac


@pytest.mark.parametrize("load", ["rising", "steady"])
def test_sustained_load_holds_ceiling_and_recovers_after_pressure(monkeypatch, load):
    monkeypatch.setattr(ac.os, "cpu_count", lambda: 8)
    monkeypatch.delenv("VAULTPLAY_MAX_CONCURRENCY", raising=False)
    monkeypatch.delenv("KEEPPLAY_BG_CONCURRENCY_CAP", raising=False)
    monkeypatch.setattr(ac, "UI_LATENCY", ac.UiLatencyWindow())
    clock = [100.0]
    monkeypatch.setattr(ac.time, "monotonic", lambda: clock[0])

    ctl = ac.AdaptiveController()
    gate = ctl.gates["proxy"]
    ceiling = ctl.ceilings["proxy"]
    assert gate.limit == ceiling == 8
    healthy = ac.Signals(busy=True, ui_p95_ms=50.0, cpu_percent=50.0,
                         ram_available_ratio=0.6, vram_free_ratio=0.7)

    tick = 0

    def step(signals=healthy):
        nonlocal tick
        tick += 1
        clock[0] += 1.0
        gate.completed += 10 + tick if load == "rising" else 10
        ctl.step(signals)
        return gate.limit

    gate._in_use = 1
    gate._waiting = 20
    try:
        step()
        history = [step() for _ in range(15)]
        assert history == [ceiling] * 15

        pressured = ac.Signals(busy=True, ui_p95_ms=50.0, cpu_percent=50.0,
                               ram_available_ratio=0.08, vram_free_ratio=0.7)
        assert step(pressured) < ceiling

        for _ in range(15):
            step()
            if gate.limit == ceiling:
                break
        assert gate.limit == ceiling
        assert [step() for _ in range(5)] == [ceiling] * 5
    finally:
        gate._in_use = 0
        gate._waiting = 0


def test_measured_throughput_drop_still_reduces_then_stabilizes():
    slots, direction, plateau = ac.hill_climb_next(8, 1, 10.0, 12.0, 8)
    assert slots == 8

    slots, direction, plateau = ac.hill_climb_next(slots, direction, 12.0, 8.0, 8, plateaued=plateau)
    assert slots < 8

    reduced = slots
    slots, direction, plateau = ac.hill_climb_next(slots, direction, 8.0, 8.0, 8, plateaued=plateau)
    assert slots == reduced

    slots, direction, plateau = ac.hill_climb_next(slots, direction, 8.0, 11.0, 8, plateaued=plateau)
    assert reduced < slots <= 8
