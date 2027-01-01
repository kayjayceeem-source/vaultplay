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
# CPU utilization alone is not pressure: full use is the goal of background work
# (Linux PSI documentation distinguishes utilization from stalling).
# UI latency, RAM, VRAM, I/O stalls and thermal throttling detect real pressure.
ADMISSION_SAMPLE_TTL_SEC = 0.5
RAM_MIN_AVAILABLE_RATIO = 0.10
VRAM_MIN_FREE_RATIO = 0.15
UI_P95_BUDGET_MS = 300.0
IO_PRESSURE_PERCENT = 30.0
RESUME_CLEAR_STEPS = 2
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
    "thumbnail": (3, "cpu"),
    "preview": (1, "cpu"),       # moving thumbnails sm/hd
    "proxy": (1, "cpu"),
    "preview_hd": (1, "cpu"),
    "waveform": (2, "cpu"),
    "keyframe": (2, "cpu"),
    "embedding": (2, "gpu"),     # smart search
    "download": (4, "net"),
    "studio": (1, "cpu"),
}
BASELINE_VRAM_GB = 8.0


@dataclass(frozen=True)
class Signals:
    busy: bool
    ui_p95_ms: float | None
    cpu_percent: float | None
    ram_available_ratio: float | None
    vram_free_ratio: float | None  # None when no GPU is visible
    io_pressure: float | None = None  # /proc/pressure/io "some avg10" percent
    cpu_throttled: bool = False  # thermal/frequency throttle detected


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
    """Starting slots for a job: the hardware ceiling, one slot per CPU thread.

    Owner rule: start high and back off only on real pressure (RAM/VRAM/fd
    admission, UI latency gradient, CPU/IO/thermal pressure). The Immich
    defaults stay as the floor used when backing off (job_start).
    """
    return max(job_start(job), overall_cap(cpu_threads))


def pressure_reason(s: Signals, limits: Limits) -> str | None:
    """Return why the system is under pressure, or None."""
    if s.ui_p95_ms is not None and s.ui_p95_ms > limits.ui_budget_ms:
        return "ui_latency"
    if s.ram_available_ratio is not None and s.ram_available_ratio < RAM_MIN_AVAILABLE_RATIO:
        return "ram"
    if s.vram_free_ratio is not None and s.vram_free_ratio < VRAM_MIN_FREE_RATIO:
        return "vram"
    if s.io_pressure is not None and s.io_pressure >= IO_PRESSURE_PERCENT:
        return "io"
    if s.cpu_throttled:
        return "thermal"
    return None


# Severe pressure pauses background jobs at their next slot boundary.
SEVERE_VRAM_FREE_RATIO = 0.07
SEVERE_IO_PRESSURE_PERCENT = 60.0
SEVERE_UI_BUDGET_FACTOR = 2.0


# Severe RAM shortage (available below 5%) pauses new background admissions.
SEVERE_RAM_AVAILABLE_RATIO = 0.05


def severe_reason(s: Signals, limits: Limits) -> str | None:
    if s.ram_available_ratio is not None and s.ram_available_ratio < SEVERE_RAM_AVAILABLE_RATIO:
        return "ram"
    if s.ui_p95_ms is not None and s.ui_p95_ms > limits.ui_budget_ms * SEVERE_UI_BUDGET_FACTOR:
        return "ui_latency"
    if s.vram_free_ratio is not None and s.vram_free_ratio < SEVERE_VRAM_FREE_RATIO:
        return "vram"
    if s.io_pressure is not None and s.io_pressure >= SEVERE_IO_PRESSURE_PERCENT:
        return "io"
    if s.cpu_throttled:
        return "thermal"
    return None


def next_pause(paused: bool, s: Signals, limits: Limits, clear_steps: int) -> tuple[bool, int]:
    """Pure pause/resume step.

    Pause as soon as pressure is severe. Resume only after RESUME_CLEAR_STEPS
    consecutive samples with no pressure at all, so jobs do not flap.
    Returns (paused, clear_steps).
    """
    if severe_reason(s, limits) is not None:
        return True, 0
    if not paused:
        return False, 0
    if pressure_reason(s, limits) is None:
        clear_steps += 1
        if clear_steps >= RESUME_CLEAR_STEPS:
            return False, 0
        return True, clear_steps
    return True, 0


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


# Resource declared by each job type. Types sharing a resource share its budget.
JOB_RESOURCE: dict[str, str] = {
    "ingest": "io",
    "filmstrip": "io",
    "face": "gpu",
    "ocr": "gpu",
    "video": "cpu",
    "edit": "cpu",
    "thumbnail": "cpu",
    "preview": "cpu",
    "proxy": "io",
    "preview_hd": "cpu",
    "waveform": "cpu",
    "keyframe": "cpu",
    "embedding": "gpu",
    "download": "net",
    "studio": "cpu",
}


PLATEAU_GAIN = 0.02  # throughput gain below 2% after adding slots = plateau


def hill_climb_next(
    current: int,
    direction: int,
    last_throughput: float | None,
    throughput: float,
    ceiling: int | None = None,
    floor: int = FLOOR_SLOTS,
    plateaued: bool = False,
) -> tuple[int, int, bool]:
    """One .NET-ThreadPool-style hill-climbing step on throughput (items/sec).

    Keep moving in the same direction while throughput rises; reverse when it
    falls. Steps are multiplicative (about 25% of current, at least 1).
    If the last move added slots and throughput did not rise by PLATEAU_GAIN,
    hold: more workers would be pointless. ceiling is only an optional user cap.
    Returns (next_slots, next_direction, plateaued).
    """
    direction = 1 if direction >= 0 else -1
    if last_throughput is not None and last_throughput > 0:
        change = (throughput - last_throughput) / last_throughput
        if direction > 0 and change < PLATEAU_GAIN:
            if change < -PLATEAU_GAIN:
                # Adding slots hurt: step back down.
                step = max(1, current // 4)
                return max(floor, current - step), -1, False
            return current, 1, True
        if direction < 0:
            # One reduction already answered a throughput drop. Hold if stable;
            # if throughput keeps falling or starts rising, try more slots again.
            if -PLATEAU_GAIN <= change < PLATEAU_GAIN:
                return current, 1, True
            direction = 1
        plateaued = False
    elif plateaued and direction > 0:
        return current, 1, True
    # A stored downward direction alone is not a reason to remove slots.
    direction = 1
    step = max(1, current // 4)
    nxt = current + step
    if ceiling is not None and nxt >= ceiling:
        # Hold at the ceiling; only pressure or a measured throughput drop lowers it.
        return ceiling, 1, current == ceiling
    if nxt < floor:
        nxt = floor
    return max(FLOOR_SLOTS, nxt), direction, False


def gradient2(long_rtt_ms: float | None, short_rtt_ms: float | None) -> float:
    """Netflix Gradient2 gradient: clamp(longRTT / shortRTT, 0.5, 1.0).

    longRTT is the recent minimum (no-load) UI latency; shortRTT is the current
    UI latency. 1.0 means no queueing; lower means UI requests are waiting.
    """
    if not long_rtt_ms or not short_rtt_ms or short_rtt_ms <= 0:
        return 1.0
    return max(0.5, min(1.0, float(long_rtt_ms) / float(short_rtt_ms)))


def gradient_limit(current_total: int, gradient: float, allowance: float = 1.0) -> int:
    """Gradient2 limit update: new = current * gradient + allowance."""
    return max(FLOOR_SLOTS, int(current_total * gradient + allowance))


def split_by_queue_depth(budget: int, depths: dict[str, int]) -> dict[str, int]:
    """Split a shared resource budget across job types by backlog.

    Every non-empty queue gets at least 1 slot; the rest is proportional to depth.
    Empty queues get 0.
    """
    active = {k: int(v) for k, v in depths.items() if v > 0}
    if not active:
        return {k: 0 for k in depths}
    out = {k: 0 for k in depths}
    budget = max(len(active), int(budget))
    for k in active:
        out[k] = 1
    remaining = budget - len(active)
    total = sum(active.values())
    if remaining > 0 and total > 0:
        shares = {k: remaining * v / total for k, v in active.items()}
        for k, v in shares.items():
            out[k] += int(v)
        left = budget - sum(out.values())
        for k in sorted(shares, key=lambda k: shares[k] - int(shares[k]), reverse=True):
            if left <= 0:
                break
            out[k] += 1
            left -= 1
    return out



# Admission checks are physical safety bounds, not concurrency numbers.
RAM_MARGIN_RATIO = 0.10
VRAM_MARGIN_RATIO = 0.08
FD_MARGIN = 32
# Conservative starting estimates (bytes) until a job type has been measured.
DEFAULT_RAM_NEED = {
    "ingest": 64 * 1024 * 1024,
    "filmstrip": 128 * 1024 * 1024,
    "face": 512 * 1024 * 1024,
    "ocr": 512 * 1024 * 1024,
    "video": 256 * 1024 * 1024,
    "edit": 256 * 1024 * 1024,
    "thumbnail": 64 * 1024 * 1024,
    "preview": 128 * 1024 * 1024,
    "proxy": 256 * 1024 * 1024,
    "preview_hd": 128 * 1024 * 1024,
    "waveform": 64 * 1024 * 1024,
    "keyframe": 64 * 1024 * 1024,
    "embedding": 256 * 1024 * 1024,
    "download": 64 * 1024 * 1024,
    "studio": 512 * 1024 * 1024,
}
DEFAULT_VRAM_NEED = {
    "face": 1024 * 1024 * 1024,
    "ocr": 1024 * 1024 * 1024,
}
DEFAULT_FD_NEED = {
    "ingest": 8,
    "filmstrip": 12,
    "face": 8,
    "ocr": 8,
    "video": 16,
    "edit": 16,
}


@dataclass(frozen=True)
class AdmissionSample:
    ram_available: int | None
    ram_total: int | None
    vram_free: int | None
    fd_open: int | None
    fd_limit: int | None
    ffmpeg_count: int | None = None
    nproc_limit: int | None = None


def admission_reason(
    job: str,
    sample: AdmissionSample,
    ram_need: int,
    vram_need: int,
    fd_need: int,
    running_same_job: int = 0,
) -> str | None:
    """Return why this job must not start, or None if it may start.

    Never start a job if free RAM/VRAM after its measured need would fall below
    the margin, or if open descriptors / ffmpeg processes would exceed ulimit.
    If nothing of this type is running, allow one job so a large estimate cannot
    stall the queue forever when the machine is otherwise idle.
    """
    del running_same_job
    if sample.ram_available is not None and sample.ram_total:
        margin = int(sample.ram_total * RAM_MARGIN_RATIO)
        if sample.ram_available - ram_need < margin:
            return "ram"
    if JOB_RESOURCE.get(job) == "gpu" and sample.vram_free is not None and vram_need > 0:
        margin = int(vram_need * VRAM_MARGIN_RATIO)
        if sample.vram_free - vram_need < margin:
            return "vram"
    if sample.fd_open is not None and sample.fd_limit:
        if sample.fd_open + fd_need > sample.fd_limit - FD_MARGIN:
            return "fd"
    if sample.ffmpeg_count is not None and sample.nproc_limit:
        if sample.ffmpeg_count + 1 > sample.nproc_limit - 8:
            return "ffmpeg"
    return None


def read_rss_bytes() -> int | None:
    try:
        with open("/proc/self/status", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        return None
    return None


def read_mem_bytes() -> tuple[int | None, int | None]:
    try:
        info = {}
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                k, v = line.split(":", 1)
                info[k] = int(v.split()[0]) * 1024
        return info.get("MemAvailable"), info.get("MemTotal")
    except (OSError, ValueError):
        return None, None


def read_fd_usage() -> tuple[int | None, int | None]:
    import resource

    try:
        opened = len(os.listdir("/proc/self/fd"))
    except OSError:
        opened = None
    try:
        soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        limit = None if soft == resource.RLIM_INFINITY else int(soft)
    except (ValueError, OSError):
        limit = None
    return opened, limit


def read_ffmpeg_count() -> int:
    count = 0
    try:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                comm = open(f"/proc/{name}/comm", encoding="ascii").read().strip()
            except OSError:
                continue
            if comm == "ffmpeg":
                count += 1
    except OSError:
        return 0
    return count


def read_nproc_limit() -> int | None:
    import resource

    try:
        soft, _hard = resource.getrlimit(resource.RLIMIT_NPROC)
    except (ValueError, OSError):
        return None
    if soft == resource.RLIM_INFINITY:
        return None
    return int(soft)


def read_vram_free_bytes() -> int | None:
    import shutil
    import subprocess

    if shutil.which("nvidia-smi") is None:
        return None
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    frees = []
    for line in out.strip().splitlines():
        try:
            frees.append(int(float(line) * 1024 * 1024))
        except ValueError:
            continue
    return min(frees) if frees else None


# Timeline derivatives often run inside a proxy job on a helper thread, and that
# proxy waits for them. They never take a global unit, so the parent cannot
# deadlock waiting for a child that waits for the parent's unit. Their ffmpeg
# processes are still bounded by the shared ffmpeg admission.
NESTED_JOBS = {"filmstrip", "waveform", "keyframe"}


class _GlobalBudget:
    """Units of the global concurrency cap held by running background jobs.

    Non-blocking try_acquire keeps the gate's own wait loop in charge, so a job
    that cannot get a global unit rechecks every 0.5 s like other admission waits.
    Interactive waiters are counted so background jobs let them take freed units first.
    """

    def __init__(self, limit_fn) -> None:
        self._limit_fn = limit_fn
        self._in_use = 0
        self._interactive_waiting = 0
        self._lock = threading.Lock()

    @property
    def in_use(self) -> int:
        return self._in_use

    def try_acquire(self, interactive: bool = False) -> bool:
        with self._lock:
            limit = max(FLOOR_SLOTS, int(self._limit_fn()))
            if self._in_use < limit and (interactive or self._interactive_waiting == 0):
                self._in_use += 1
                return True
            return False

    def note_interactive_wait(self, delta: int) -> None:
        with self._lock:
            self._interactive_waiting = max(0, self._interactive_waiting + delta)

    def release(self) -> None:
        with self._lock:
            self._in_use = max(0, self._in_use - 1)


class AdjustableSlots:
    """Counting gate whose limit can change while slots are held."""

    def __init__(self, limit: int) -> None:
        self._limit = max(FLOOR_SLOTS, int(limit))
        self._in_use = 0
        self._paused = False
        self._waiting = 0
        self._interactive_waiting = 0
        self.completed = 0
        self.job = ""
        self.owner = None
        # Per-thread stack: did each acquisition on this gate take a global unit?
        self._global_stack = threading.local()
        # Re-entrancy: a thread that already holds this gate may enter it again
        # (video face frame extraction runs inside the face slot).
        self._reentry = threading.local()
        self._rss_at_start: int | None = None
        self._cond = threading.Condition()

    @property
    def limit(self) -> int:
        return self._limit

    def set_limit(self, limit: int) -> None:
        with self._cond:
            self._limit = max(FLOOR_SLOTS, int(limit))
            self._cond.notify_all()

    def acquire(self, interactive: bool = False) -> None:
        """Wait for a free slot. While paused, new background jobs wait here (job boundary).

        Interactive work (the user is waiting on it) goes before background waiters and
        is not held by a background pause. Admission checks still apply.
        """
        depth = getattr(self._reentry, "d", 0)
        if depth > 0:
            self._reentry.d = depth + 1
            stack = getattr(self._global_stack, "s", None)
            if stack is None:
                stack = self._global_stack.s = []
            stack.append(False)
            return
        counted_interactive_global = False
        with self._cond:
            self._waiting += 1
            if interactive:
                self._interactive_waiting += 1
            try:
                while True:
                    if interactive:
                        blocked = self._in_use >= self._limit
                    else:
                        blocked = (
                            self._paused
                            or self._in_use >= self._limit
                            or self._interactive_waiting > 0
                        )
                    owner = self.owner or CONTROLLER
                    # A slot taken inside another slot of the same thread (proxy ->
                    # filmstrip) is nested work and does not take a second global unit.
                    nested = (not self.job) or self.job in NESTED_JOBS or owner.thread_holds_global()
                    took_global = False
                    if not blocked and not nested:
                        took_global = owner.global_budget.try_acquire(interactive=interactive)
                        # Interactive work (upload thumbnail/preview, edits) is never
                        # held back by background jobs that fill the global cap. It
                        # takes a unit when one is free and otherwise runs without one;
                        # its ffmpeg processes still pass the shared ffmpeg admission.
                        blocked = not took_global and not interactive
                        if blocked and interactive and not counted_interactive_global:
                            owner.global_budget.note_interactive_wait(1)
                            counted_interactive_global = True
                        elif took_global and counted_interactive_global:
                            owner.global_budget.note_interactive_wait(-1)
                            counted_interactive_global = False
                    if not blocked and self.job:
                        reason = owner.admit(self.job)
                        blocked = reason is not None
                        if blocked and took_global:
                            owner.global_budget.release()
                            took_global = False
                    if not blocked:
                        break
                    # Recheck admission periodically; releases also notify.
                    self._cond.wait(timeout=0.5)
            finally:
                self._waiting -= 1
                if interactive:
                    self._interactive_waiting -= 1
                    self._cond.notify_all()
                if counted_interactive_global:
                    (self.owner or CONTROLLER).global_budget.note_interactive_wait(-1)
            stack = getattr(self._global_stack, "s", None)
            if stack is None:
                stack = self._global_stack.s = []
            stack.append(took_global)
            self._reentry.d = 1
            if took_global:
                owner.note_global_acquired()
            self._in_use += 1
            self._rss_at_start = read_rss_bytes()

    def set_paused(self, paused: bool) -> None:
        with self._cond:
            self._paused = bool(paused)
            self._cond.notify_all()

    def release(self) -> None:
        depth = getattr(self._reentry, "d", 0)
        if depth > 1:
            self._reentry.d = depth - 1
            stack = getattr(self._global_stack, "s", None)
            if stack:
                stack.pop()
            return
        self._reentry.d = 0
        release_global = False
        if self.job:
            owner = self.owner or CONTROLLER
            owner.note_usage(self.job, self._rss_at_start)
        stack = getattr(self._global_stack, "s", None)
        if stack:
            release_global = bool(stack.pop())
        with self._cond:
            self._in_use = max(0, self._in_use - 1)
            self.completed += 1
            self._cond.notify_all()
        if release_global:
            owner = self.owner or CONTROLLER
            owner.note_global_released()
            owner.global_budget.release()

    def __enter__(self) -> "AdjustableSlots":
        (self.owner or CONTROLLER).notify_work()
        self.acquire()
        return self

    @property
    def in_use(self) -> int:
        return self._in_use

    @property
    def depth(self) -> int:
        """Backlog: running plus waiting jobs."""
        return self._in_use + self._waiting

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


def ui_rtts() -> tuple[float | None, float | None]:
    """(long RTT = minimum UI latency over 60 s, short RTT = p95 over 10 s)."""
    cutoff = time.monotonic() - 60.0
    with UI_LATENCY._lock:
        vals = [ms for ts, ms in UI_LATENCY._samples if ts >= cutoff]
    if not vals:
        return None, None
    return min(vals), UI_LATENCY.p95()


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


def read_io_pressure() -> float | None:
    """Share of time tasks were stalled on I/O over the last 10 s (percent)."""
    try:
        with open("/proc/pressure/io", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("some"):
                    for part in line.split():
                        if part.startswith("avg10="):
                            return float(part.split("=", 1)[1])
    except (OSError, ValueError):
        return None
    return None


def read_cpu_throttled() -> bool:
    """True when a CPU thermal zone is at or above 95 C.

    Frequency alone is not used: idle cores lower their frequency normally.
    """
    import glob

    for t in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            kind = open(t.replace("/temp", "/type")).read().strip().lower()
            if not any(k in kind for k in ("cpu", "k10", "core", "x86", "pkg", "tctl")):
                continue
            if int(open(t).read()) >= 95000:
                return True
        except (OSError, ValueError):
            continue
    return False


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


class _SampleCache:
    """Reuse expensive OS/GPU readings briefly while admitting a burst of jobs.

    Like the periodic resource monitor in Kubernetes, sampling is independent of
    the number of jobs. Reservations account for jobs admitted since the reading.
    There is no background timer: the next admission refreshes an expired value.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[str, tuple[float, int | None]] = {}
        self._reserved: dict[str, int] = {}

    def get(self, name: str, reader: Callable[[], int | None]) -> int | None:
        with self._lock:
            now = time.monotonic()
            hit = self._values.get(name)
            if hit is None or now - hit[0] >= ADMISSION_SAMPLE_TTL_SEC:
                hit = (time.monotonic(), reader())
                self._values[name] = hit
                self._reserved[name] = 0
            return hit[1]

    def reserved(self, name: str) -> int:
        with self._lock:
            return self._reserved.get(name, 0)

    def reserve(self, name: str, amount: int) -> None:
        with self._lock:
            self._reserved[name] = self._reserved.get(name, 0) + amount


class AdaptiveController:
    """One AIMD slot gate per job type, with an overall cap across job types."""

    def __init__(self, interval: float = ADJUST_INTERVAL_SEC) -> None:
        self.threads = os.cpu_count() or 4
        self.vram_total_gb = read_vram_total_gb()
        # Default global cap = CPU thread count (Kaycee 2026-12-30). Env or the
        # admin setting may raise or lower it; empty means the default.
        self.default_cap = overall_cap(self.threads)
        self.cap: int = self._env_cap() or self.default_cap
        self.global_budget = _GlobalBudget(lambda: self.cap)
        self._global_depth = threading.local()
        self.user_caps: dict[str, int] = {}
        self._plateau: dict[str, bool] = {}
        self._backed_off: set[str] = set()
        self.job_ram_peak: dict[str, int] = {}
        self.job_vram_peak: dict[str, int] = {}
        self.job_fd_peak: dict[str, int] = {}
        self.admission_block: str | None = None
        self._admission_samples = _SampleCache()
        self.interval = interval
        self.gates: dict[str, AdjustableSlots] = {}
        self.ceilings: dict[str, int] = {}
        self.starts: dict[str, int] = {}
        for job in IMMICH_JOB_DEFAULTS:
            self.starts[job] = job_start(job)
            self.ceilings[job] = job_ceiling(job, self.threads, self.vram_total_gb)
            # Start at the hardware ceiling; back off only on real pressure.
            self.gates[job] = AdjustableSlots(self.ceilings[job])
            self.gates[job].job = job
            self.gates[job].owner = self
        self.last_reason: str | None = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._cpu_prev: list[tuple[int, int]] = []
        self.paused = False
        self.pause_reason: str | None = None
        self._clear_steps = 0
        self._last_step_ts = time.monotonic()
        self._last_done: dict[str, int] = {}
        self._last_tp: dict[str, float] = {}
        self._direction: dict[str, int] = {}
        self.last_gradient = 1.0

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

    @staticmethod
    def _env_cap() -> int | None:
        for name in ("VAULTPLAY_MAX_CONCURRENCY", "KEEPPLAY_BG_CONCURRENCY_CAP"):
            raw = os.environ.get(name, "").strip()
            if raw.isdigit() and int(raw) > 0:
                return int(raw)
        return None

    def ffmpeg_limit(self) -> int:
        """Concurrent ffmpeg processes allowed app-wide."""
        return max(FLOOR_SLOTS, int(self.cap))

    def thread_holds_global(self) -> bool:
        return getattr(self._global_depth, "n", 0) > 0

    def note_global_acquired(self) -> None:
        self._global_depth.n = getattr(self._global_depth, "n", 0) + 1

    def note_global_released(self) -> None:
        self._global_depth.n = max(0, getattr(self._global_depth, "n", 0) - 1)

    def apply_ceilings(self, overall: int | None, jobs: dict[str, int]) -> None:
        """Apply admin caps live. None/empty overall restores the env or default cap."""
        self.cap = overall if overall else (self._env_cap() or self.default_cap)
        self.user_caps = {job: n for job, n in jobs.items() if n}
        for job, gate in self.gates.items():
            cap = self.user_caps.get(job)
            if cap is not None and gate.limit > cap:
                gate.set_limit(cap)
            if self.cap is not None and gate.limit > self.cap:
                gate.set_limit(self.cap)
        self.notify_work()

    def admit(self, job: str) -> str | None:
        """Admission check before a background job starts. None means allowed."""
        avail, total = read_mem_bytes()
        opened, fd_limit = read_fd_usage()
        cache = self._admission_samples
        if avail is not None and total:
            # Refresh the RAM sample through the cache so reservations made since
            # the last reading expire after the sample TTL. Without this refresh the
            # RAM reservation only grew and eventually blocked every job forever.
            cache.get("ram", lambda: None)
            # Jobs admitted since the last reading have not shown up in MemAvailable yet.
            avail = max(0, avail - cache.reserved("ram"))
            if avail / total < SEVERE_RAM_AVAILABLE_RATIO:
                self.admission_block = "ram"
                return "ram"
        vram_free = None
        if JOB_RESOURCE.get(job) == "gpu":
            vram_free = cache.get("vram", read_vram_free_bytes)
            if vram_free is not None:
                vram_free = max(0, vram_free - cache.reserved("vram"))
        ffmpeg_count = cache.get("ffmpeg", read_ffmpeg_count)
        if ffmpeg_count is not None:
            ffmpeg_count += cache.reserved("ffmpeg")
        sample = AdmissionSample(
            ram_available=avail,
            ram_total=total,
            vram_free=vram_free,
            fd_open=opened,
            fd_limit=fd_limit,
            ffmpeg_count=ffmpeg_count,
            nproc_limit=read_nproc_limit(),
        )
        reason = admission_reason(
            job,
            sample,
            self.job_ram_peak.get(job, DEFAULT_RAM_NEED.get(job, 64 * 1024 * 1024)),
            self.job_vram_peak.get(job, DEFAULT_VRAM_NEED.get(job, 0)),
            self.job_fd_peak.get(job, DEFAULT_FD_NEED.get(job, 8)),
        )
        if reason is None:
            # The next admitted job runs roughly one ffmpeg or one inference.
            cache.reserve("ffmpeg", 1)
            cache.reserve("ram", self.job_ram_peak.get(job, DEFAULT_RAM_NEED.get(job, 64 * 1024 * 1024)))
            if vram_free is not None:
                cache.reserve("vram", self.job_vram_peak.get(job, DEFAULT_VRAM_NEED.get(job, 0)))
        self.admission_block = reason
        return reason

    def note_usage(self, job: str, rss_at_start: int | None) -> None:
        """Update measured peak RSS for this job type from the process RSS delta."""
        now = read_rss_bytes()
        if rss_at_start is None or now is None:
            return
        delta = max(0, now - rss_at_start)
        if delta > self.job_ram_peak.get(job, 0):
            self.job_ram_peak[job] = delta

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
        # While paused, keep checking so jobs resume when pressure clears.
        return self.paused or any(g.depth > 0 for g in self.gates.values())

    def sample(self, busy: bool) -> Signals:
        return Signals(
            busy=busy,
            ui_p95_ms=UI_LATENCY.p95(),
            cpu_percent=read_cpu_percent(self._cpu_prev),
            ram_available_ratio=read_ram_available_ratio(),
            vram_free_ratio=read_vram_free_ratio(),
            io_pressure=read_io_pressure(),
            cpu_throttled=read_cpu_throttled(),
        )

    def step(self, signals: Signals) -> dict[str, int]:
        """Pause/resume, then hill-climb each job, apply the UI gradient, split by queue depth."""
        limits = Limits(ceiling=self.cap)
        paused, self._clear_steps = next_pause(self.paused, signals, limits, self._clear_steps)
        if paused != self.paused:
            self.paused = paused
            for gate in self.gates.values():
                gate.set_paused(paused)
        self.pause_reason = severe_reason(signals, limits) if paused else None
        if paused:
            self.last_reason = self.pause_reason
            return {job: g.limit for job, g in self.gates.items()}

        pressure = pressure_reason(signals, limits) if signals.busy else None
        self.last_reason = pressure
        now = time.monotonic()
        dt = max(1e-3, now - self._last_step_ts)
        self._last_step_ts = now

        # 1. Per job type: hill-climb on its own throughput.
        targets: dict[str, int] = {}
        for job, gate in self.gates.items():
            if gate.depth <= 0:
                targets[job] = gate.limit
                continue
            done = gate.completed
            tp = (done - self._last_done.get(job, done)) / dt
            self._last_done[job] = done
            if pressure is not None:
                targets[job] = next_slots(gate.limit, signals, Limits(ceiling=self.user_caps.get(job) or max(gate.limit, 1)), floor=self.starts[job])
                self._backed_off.add(job)
                continue
            # Pressure cleared: recover toward the hardware starting point, even if
            # the reduced limit happens to equal the number currently running.
            if job in self._backed_off:
                target = min(self.ceilings[job], max(gate.limit + 1, int(gate.limit * 1.5)))
                if self.user_caps.get(job):
                    target = min(target, self.user_caps[job])
                if self.cap is not None:
                    target = min(target, self.cap)
                targets[job] = max(gate.limit, target)
                if targets[job] >= self.ceilings[job] or targets[job] == gate.limit:
                    self._backed_off.discard(job)
                continue
            # No waiter beyond the current slots: adding workers cannot help.
            if gate.depth <= gate.limit:
                targets[job] = gate.limit
                continue
            hw_ceiling = self.ceilings[job]
            if self.user_caps.get(job):
                hw_ceiling = min(hw_ceiling, self.user_caps[job])
            nxt, direction, plateaued = hill_climb_next(
                gate.limit, self._direction.get(job, 1), self._last_tp.get(job), tp,
                hw_ceiling, FLOOR_SLOTS, self._plateau.get(job, False),
            )
            self._direction[job] = direction
            self._plateau[job] = plateaued
            self._last_tp[job] = tp
            targets[job] = nxt

        # 2. UI latency guard (Gradient2) on the background total.
        long_rtt, short_rtt = ui_rtts()
        gradient = gradient2(long_rtt, short_rtt)
        # A change of a few milliseconds is not a slow UI. Apply the latency
        # gradient only after UI requests use at least half of their time budget.
        if short_rtt is None or short_rtt < UI_P95_BUDGET_MS / 2:
            gradient = 1.0
        total = sum(targets[j] for j, g in self.gates.items() if g.depth > 0)
        budget_total = gradient_limit(total, gradient) if total else 0
        if self.cap is not None and budget_total:
            budget_total = min(self.cap, budget_total)

        # 3. Shared budget per resource, split by queue depth.
        # Only split a shared budget when the UI is actually slower (gradient < 1)
        # or a user cap bounds the total. Without pressure every job keeps the
        # slots hill climbing / the hardware start gave it.
        active_resources = (
            {JOB_RESOURCE[j] for j, g in self.gates.items() if g.depth > 0}
            if (gradient < 1.0 or self.cap is not None)
            else set()
        )
        per_resource = budget_total / max(1, len(active_resources))
        for res in active_resources:
            members = {j: self.gates[j].depth for j in self.gates if JOB_RESOURCE[j] == res}
            res_budget = min(sum(targets[j] for j in members if members[j] > 0), int(round(per_resource)) or 1)
            split = split_by_queue_depth(max(1, res_budget), members)
            for j, n in split.items():
                if members[j] > 0:
                    limited = max(1, min(targets[j], n)) if n else 1
                    # Like TCP AIMD, restore slots after UI congestion clears,
                    # even when the remaining running jobs are below the limit.
                    if gradient < 1.0 and limited < targets[j] and limited < self.ceilings[j]:
                        self._backed_off.add(j)
                    targets[j] = limited

        for job, gate in self.gates.items():
            n = max(FLOOR_SLOTS, targets[job])
            cap = self.user_caps.get(job)
            if cap is not None:
                n = min(n, cap)
            n = min(n, self.cap, self.ceilings[job])
            if n != gate.limit:
                gate.set_limit(n)
        self.last_gradient = gradient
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
            "admission_block": self.admission_block,
            "last_pressure": self.last_reason,
            "paused": self.paused,
            "ui_gradient": round(self.last_gradient, 3),
            "pause_reason": self.pause_reason,
            "jobs": {
                job: {
                    "slots": g.limit,
                    "floor": self.starts[job],
                    "ceiling": self.user_caps.get(job),
                    "plateau": self._plateau.get(job, False),
                    "in_use": g.in_use,
                }
                for job, g in self.gates.items()
            },
        }



class _SlotUse:
    def __init__(self, gate: AdjustableSlots, interactive: bool) -> None:
        self.gate = gate
        self.interactive = interactive

    def __enter__(self) -> AdjustableSlots:
        from .background_priority import is_background

        # Downloads and inbox ingest share the derivative functions with direct
        # uploads. They must not jump ahead of a user who is waiting.
        if self.interactive and is_background():
            self.interactive = False
        (self.gate.owner or CONTROLLER).notify_work()
        self.gate.acquire(interactive=self.interactive)
        if self.interactive:
            from .ffmpeg_admission import mark_interactive

            self._prev_interactive = mark_interactive(True)
        return self.gate

    def __exit__(self, *exc: object) -> None:
        if self.interactive:
            from .ffmpeg_admission import mark_interactive

            mark_interactive(getattr(self, "_prev_interactive", False))
        self.gate.release()


def slot(job: str, interactive: bool = False) -> _SlotUse:
    """Controller slot for a registered background job type."""
    return _SlotUse(CONTROLLER.gates[job], interactive)


CONTROLLER = AdaptiveController()

# Empty admin cap means the default (CPU thread count); admins may raise it.
SETTING_OVERALL = "adaptive_overall_ceiling"
SETTING_JOB_PREFIX = "adaptive_ceiling_"


def validate_ceiling(value: object) -> int | None:
    """None/0/empty means the default cap. Otherwise a positive integer user cap."""
    if value is None or value == "" or value == 0:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("ceiling must be an integer")
    if value < 1:
        raise ValueError("ceiling must be at least 1")
    return value


def load_ceiling_overrides(db_path) -> tuple[int | None, dict[str, int]]:
    from .db import db_conn

    overall = None
    jobs: dict[str, int] = {}
    with db_conn(db_path) as con:
        rows = con.execute(
            "SELECT key, value FROM app_settings WHERE key = ? OR key LIKE ?",
            (SETTING_OVERALL, SETTING_JOB_PREFIX + "%"),
        ).fetchall()
    for r in rows:
        key, raw = str(r["key"]), str(r["value"])
        try:
            val = validate_ceiling(int(raw) if raw else None)
        except ValueError:
            continue
        if key == SETTING_OVERALL:
            overall = val
        else:
            job = key[len(SETTING_JOB_PREFIX):]
            if job in IMMICH_JOB_DEFAULTS and val is not None:
                jobs[job] = val
    return overall, jobs


from .hooks import register_hook as _register_hook
_register_hook("ffmpeg_limit", lambda: CONTROLLER.ffmpeg_limit())
