"""Adaptive background concurrency controller (v1.7.1).

AIMD: while background queues have work, every ADJUST_INTERVAL_SEC the controller
adds one slot when the UI is fast, CPU/RAM/VRAM have headroom, and halves slots on
any pressure signal. When no queue has work the controller thread blocks and does
nothing (idle = zero work).
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

ADJUST_INTERVAL_SEC = 3.0
CPU_PRESSURE_PERCENT = 80.0
RAM_MIN_AVAILABLE_RATIO = 0.10
VRAM_MIN_FREE_RATIO = 0.15
UI_P95_BUDGET_MS = 300.0
FLOOR_SLOTS = 1
# Baseline: Immich defaults ran on the home server (Ryzen 5 3400GE, 8 threads).
BASELINE_THREADS = 8

# Immich default job concurrency (server/src/dtos/config.dto.ts) mapped to KeepPlay jobs.
# kind: "cpu" scales ceiling by threads / 8; "gpu" scales by total VRAM / baseline.
IMMICH_JOB_DEFAULTS: dict[str, tuple[int, str]] = {
    "ingest": (5, "cpu"),        # metadataExtraction
    "filmstrip": (3, "cpu"),     # thumbnailGeneration
    "face": (2, "gpu"),          # faceDetection
    "ocr": (1, "gpu"),           # ocr
    "video": (1, "cpu"),         # videoConversion (proxy/preview)
    "edit": (2, "cpu"),          # editor
}
BASELINE_VRAM_GB = 8.0


@dataclass(frozen=True)
class Signals:
    busy: bool
    ui_p95_ms: float | None
    cpu_percent: float | None
    ram_available_ratio: float | None
    vram_free_ratio: float | None  # None when no GPU is visible


@dataclass(frozen=True)
class Limits:
    ceiling: int
    ui_budget_ms: float = UI_P95_BUDGET_MS


def overall_cap(cpu_threads: int) -> int:
    """Total background slots across job types: one per CPU thread."""
    return max(FLOOR_SLOTS, int(cpu_threads))


def job_start(job: str) -> int:
    return IMMICH_JOB_DEFAULTS[job][0]


def job_ceiling(job: str, cpu_threads: int, vram_total_gb: float | None) -> int:
    """Per-job ceiling scaled from the Immich default by hardware vs the baseline."""
    base, kind = IMMICH_JOB_DEFAULTS[job]
    if kind == "gpu" and vram_total_gb:
        factor = max(1.0, float(vram_total_gb) / BASELINE_VRAM_GB)
    else:
        factor = max(1.0, float(cpu_threads) / BASELINE_THREADS)
    scaled = int(round(base * factor))
    return max(base, min(overall_cap(cpu_threads), scaled))


def pressure_reason(s: Signals, limits: Limits) -> str | None:
    """Return why the system is under pressure, or None."""
    if s.ui_p95_ms is not None and s.ui_p95_ms > limits.ui_budget_ms:
        return "ui_latency"
    if s.cpu_percent is not None and s.cpu_percent >= CPU_PRESSURE_PERCENT:
        return "cpu"
    if s.ram_available_ratio is not None and s.ram_available_ratio < RAM_MIN_AVAILABLE_RATIO:
        return "ram"
    if s.vram_free_ratio is not None and s.vram_free_ratio < VRAM_MIN_FREE_RATIO:
        return "vram"
    return None


def next_slots(current: int, s: Signals, limits: Limits, floor: int = FLOOR_SLOTS) -> int:
    """Pure step: halve on pressure (never below the Immich reference floor),
    otherwise grow multiplicatively (at least +1) up to the ceiling."""
    current = max(FLOOR_SLOTS, int(current))
    if not s.busy:
        return current
    if pressure_reason(s, limits) is not None:
        return max(FLOOR_SLOTS, min(current, max(int(floor), current // 2)))
    grown = max(current + 1, int(current * 1.5))
    return min(max(FLOOR_SLOTS, limits.ceiling), grown)


class AdjustableSlots:
    """Counting gate whose limit can change while slots are held."""

    def __init__(self, limit: int) -> None:
        self._limit = max(FLOOR_SLOTS, int(limit))
        self._in_use = 0
        self._cond = threading.Condition()

    @property
    def limit(self) -> int:
        return self._limit

    def set_limit(self, limit: int) -> None:
        with self._cond:
            self._limit = max(FLOOR_SLOTS, int(limit))
            self._cond.notify_all()

    def acquire(self) -> None:
        with self._cond:
            while self._in_use >= self._limit:
                self._cond.wait()
            self._in_use += 1

    def release(self) -> None:
        with self._cond:
            self._in_use = max(0, self._in_use - 1)
            self._cond.notify()

    def __enter__(self) -> "AdjustableSlots":
        CONTROLLER.notify_work()
        self.acquire()
        return self

    @property
    def in_use(self) -> int:
        return self._in_use

    def __exit__(self, *exc: object) -> None:
        self.release()


class UiLatencyWindow:
    """Recent UI request durations; p95 over the last window."""

    def __init__(self, maxlen: int = 200) -> None:
        self._samples: deque[tuple[float, float]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def record(self, duration_ms: float) -> None:
        with self._lock:
            self._samples.append((time.monotonic(), float(duration_ms)))

    def p95(self, window_sec: float = 10.0) -> float | None:
        cutoff = time.monotonic() - window_sec
        with self._lock:
            vals = sorted(ms for ts, ms in self._samples if ts >= cutoff)
        if not vals:
            return None
        idx = min(len(vals) - 1, int(round(0.95 * (len(vals) - 1))))
        return vals[idx]


UI_LATENCY = UiLatencyWindow()


def read_cpu_percent(prev: list[tuple[int, int]]) -> float | None:
    """CPU busy percent since the previous call, from /proc/stat. prev holds one sample."""
    try:
        with open("/proc/stat", encoding="ascii") as fh:
            parts = [int(x) for x in fh.readline().split()[1:]]
    except (OSError, ValueError):
        return None
    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
    total = sum(parts)
    if not prev:
        prev.append((idle, total))
        return None
    pidle, ptotal = prev[0]
    prev[0] = (idle, total)
    dt = total - ptotal
    if dt <= 0:
        return None
    return 100.0 * (1.0 - (idle - pidle) / dt)


def read_ram_available_ratio() -> float | None:
    try:
        info = {}
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                k, v = line.split(":", 1)
                info[k] = int(v.split()[0])
        return info["MemAvailable"] / info["MemTotal"]
    except (OSError, KeyError, ValueError, ZeroDivisionError):
        return None


def read_vram_free_ratio() -> float | None:
    """Smallest free/total VRAM ratio across visible NVIDIA GPUs, or None."""
    import shutil
    import subprocess

    if shutil.which("nvidia-smi") is None:
        return None
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    ratios = []
    for line in out.strip().splitlines():
        try:
            free, total = [float(x) for x in line.split(",")]
        except ValueError:
            continue
        if total > 0:
            ratios.append(free / total)
    return min(ratios) if ratios else None


def machine_ram_gb() -> float:
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / (1024 ** 3)
    except (ValueError, OSError, AttributeError):
        return 8.0


def read_vram_total_gb() -> float | None:
    import shutil
    import subprocess

    if shutil.which("nvidia-smi") is None:
        return None
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    total = 0.0
    for line in out.strip().splitlines():
        try:
            total += float(line) / 1024.0
        except ValueError:
            pass
    return total or None


class AdaptiveController:
    """One AIMD slot gate per job type, with an overall cap across job types."""

    def __init__(self, interval: float = ADJUST_INTERVAL_SEC) -> None:
        self.threads = os.cpu_count() or 4
        self.vram_total_gb = read_vram_total_gb()
        env = os.environ.get("KEEPPLAY_BG_CONCURRENCY_CAP", "").strip()
        self.cap = int(env) if env.isdigit() and int(env) > 0 else overall_cap(self.threads)
        self.interval = interval
        self.gates: dict[str, AdjustableSlots] = {}
        self.ceilings: dict[str, int] = {}
        self.starts: dict[str, int] = {}
        for job in IMMICH_JOB_DEFAULTS:
            self.starts[job] = job_start(job)
            self.ceilings[job] = job_ceiling(job, self.threads, self.vram_total_gb)
            # Start at the hardware ceiling; back off only on real pressure.
            self.gates[job] = AdjustableSlots(self.ceilings[job])
        self.last_reason: str | None = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._cpu_prev: list[tuple[int, int]] = []

    # Backwards-compatible accessors for the wired call sites.
    @property
    def gpu(self) -> AdjustableSlots:
        return self.gates["face"]

    @property
    def filmstrip(self) -> AdjustableSlots:
        return self.gates["filmstrip"]

    @property
    def ingest(self) -> AdjustableSlots:
        return self.gates["ingest"]

    def notify_work(self) -> None:
        """Called when background work starts; wakes the sleeping controller."""
        self._wake.set()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="kp-adaptive", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def busy(self) -> bool:
        return any(g.in_use > 0 for g in self.gates.values())

    def sample(self, busy: bool) -> Signals:
        return Signals(
            busy=busy,
            ui_p95_ms=UI_LATENCY.p95(),
            cpu_percent=read_cpu_percent(self._cpu_prev),
            ram_available_ratio=read_ram_available_ratio(),
            vram_free_ratio=read_vram_free_ratio(),
        )

    def step(self, signals: Signals) -> dict[str, int]:
        """Adjust only job types that currently have work."""
        self.last_reason = pressure_reason(signals, Limits(ceiling=self.cap)) if signals.busy else None
        for job, gate in self.gates.items():
            if gate.in_use <= 0:
                continue
            current = gate.limit
            new = next_slots(current, signals, Limits(ceiling=self.ceilings[job]), floor=self.starts[job])
            if new > current:
                others = sum(g.limit for j, g in self.gates.items() if j != job)
                new = max(current, min(new, self.cap - others))
            if new != current:
                gate.set_limit(new)
        return {job: g.limit for job, g in self.gates.items()}

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self.busy():
                # Idle: block until background work starts.
                self._wake.wait()
                self._wake.clear()
                continue
            if self._stop.wait(self.interval):
                break
            try:
                self.step(self.sample(self.busy()))
            except Exception:
                continue

    def status(self) -> dict[str, object]:
        return {
            "overall_cap": self.cap,
            "last_pressure": self.last_reason,
            "jobs": {
                job: {
                    "slots": g.limit,
                    "floor": self.starts[job],
                    "ceiling": self.ceilings[job],
                    "in_use": g.in_use,
                }
                for job, g in self.gates.items()
            },
        }


CONTROLLER = AdaptiveController()
