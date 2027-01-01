"""One global YouTube rate-limit clock and a sustained YouTube pace (v1.7.3).

Why: before this module every sleeping job kept its own timer, and the next
probe was "any job whose timer passed". With hundreds of sleeping jobs some
timer had always passed, so YouTube was probed about every 6 s and stayed
blocked all day (3,751 limits, 0 successes on 2026-12-31).

Now one clock decides for all YouTube jobs:
- a 429 or bot-check blocks every YouTube job together;
- after the global wait exactly one probe job may run;
- waits grow 60 -> 180 -> 420 -> 900 s, then double up to 1 h;
- a bot-check waits longer than a 429 at the same step;
- a successful YouTube download resets the clock.

The pace limiter has no hourly cap until YouTube actually limits downloads.
Then it learns a budget from the rate achieved in the previous hour, persists it,
and slowly raises it back to uncapped. YouTube concurrency stays at 2.
"""
from __future__ import annotations

import json
import logging
import math
import os
import random
import threading
import time
from collections import deque
from typing import Any, Callable

BACKOFF_429_SEC = (60.0, 180.0, 420.0, 900.0)
BACKOFF_BOT_SEC = (180.0, 420.0, 900.0, 1800.0)
BACKOFF_CAP_SEC = 3600.0

KIND_429 = "http_429"
KIND_BOT = "bot_check"
KIND_OTHER = "rate_limit_other"

_BOT_MARKERS = ("not a bot",)


def classify_youtube_limit(message: str) -> str:
    """Classify a YouTube limit error without keeping URLs, titles or cookies."""
    low = (message or "").lower()
    if any(marker in low for marker in _BOT_MARKERS):
        return KIND_BOT
    if "429" in low or "too many requests" in low:
        return KIND_429
    return KIND_OTHER


def backoff_seconds(step: int, kind: str) -> float:
    """Wait before the next probe. step starts at 1 for the first limit."""
    schedule = BACKOFF_BOT_SEC if kind == KIND_BOT else BACKOFF_429_SEC
    index = max(0, step - 1)
    if index < len(schedule):
        return schedule[index]
    grown = schedule[-1] * (2 ** (index - len(schedule) + 1))
    return min(BACKOFF_CAP_SEC, grown)


def status_message(kind: str, remaining_sec: float) -> str:
    minutes = max(1, math.ceil(max(0.0, remaining_sec) / 60.0))
    if kind == KIND_BOT:
        return f"YouTube가 봇 확인을 요구해 잠시 막았어요, 약 {minutes}분 뒤 다시 시도"
    return f"YouTube가 잠시 막았어요, 약 {minutes}분 뒤 다시 시도"


class YoutubeLimitClock:
    """Global limit state shared by every YouTube download job."""

    def __init__(self, clock: Callable[[], float], time_scale: float = 1.0) -> None:
        self._clock = clock
        self._scale = time_scale
        self._lock = threading.Lock()
        self.limited = False
        self.step = 0
        self.kind = ""
        self.probe_at = 0.0
        self.probe_job: str | None = None

    def is_limited(self) -> bool:
        with self._lock:
            return self.limited

    def remaining(self) -> float:
        with self._lock:
            if not self.limited:
                return 0.0
            return max(0.0, self.probe_at - self._clock())

    def note_limit(self, kind: str, retry_after: float | None = None) -> float:
        """Record a limit. Returns the wait in seconds until the next probe."""
        with self._lock:
            now = self._clock()
            failed_probe = self.probe_job is not None
            if self.limited and not failed_probe and self.probe_at > now:
                # Another job that was already running hit the same limit.
                # Do not escalate the wait twice for one blocking episode.
                if kind == KIND_BOT and self.kind != KIND_BOT:
                    self.kind = KIND_BOT
                    wait = backoff_seconds(self.step, KIND_BOT) * self._scale
                    self.probe_at = max(self.probe_at, now + wait)
                return max(0.0, self.probe_at - now)
            self.step += 1
            self.kind = kind
            self.limited = True
            wait = backoff_seconds(self.step, kind) * self._scale
            if retry_after and retry_after > 0:
                wait = max(wait, min(float(retry_after), BACKOFF_CAP_SEC) * self._scale)
            self.probe_at = now + wait
            self.probe_job = None
            return wait

    def claim_probe(self, job_id: str) -> bool:
        """Allow this job to be the single probe if the global wait has passed."""
        with self._lock:
            if not self.limited or self.probe_job is not None:
                return False
            if self._clock() < self.probe_at:
                return False
            self.probe_job = job_id
            return True

    def is_probe(self, job_id: str) -> bool:
        with self._lock:
            return self.probe_job == job_id

    def probe_running(self) -> bool:
        with self._lock:
            return self.probe_job is not None

    def release_probe(self, job_id: str) -> None:
        """Probe ended without success or limit (canceled): allow another probe."""
        with self._lock:
            if self.probe_job == job_id:
                self.probe_job = None
                self.probe_at = self._clock()

    def note_success(self) -> bool:
        """A YouTube download worked. Returns True if a limit was cleared."""
        with self._lock:
            was_limited = self.limited
            self.limited = False
            self.step = 0
            self.kind = ""
            self.probe_at = 0.0
            self.probe_job = None
            return was_limited

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "limited": self.limited,
                "step": self.step,
                "kind": self.kind,
                "remaining_sec": round(max(0.0, self.probe_at - self._clock()), 1) if self.limited else 0.0,
                "probe_running": self.probe_job is not None,
            }


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


logger = logging.getLogger("vaultplay.downloader")

PACE_GAP_SEC = (_env_float("KEEPPLAY_YT_GAP_MIN", 5.0), _env_float("KEEPPLAY_YT_GAP_MAX", 10.0))
HOUR_SEC = 3600.0
MINUTE_SEC = 60.0
LEARN_RATIO = 0.8
BUDGET_FLOOR = 200
HOURLY_LIMIT_THRESHOLD = 250
RAISE_RATIO = 0.25
RAISE_EVERY_SEC = 3600.0
UNCAP_RATIO = 2.0
YOUTUBE_CONCURRENCY = 2
SETTING_LEARNED_PACE = "youtube_learned_pace"


class YoutubePace:
    """Two YouTube downloads at a time. Limits are learned separately per minute and per hour."""

    def __init__(
        self,
        clock: Callable[[], float],
        time_scale: float = 1.0,
        rng: Callable[[float, float], float] = random.uniform,
        *,
        settings: Any = None,
        bulk_gap: Callable[[], tuple[float, float]] | None = None,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._clock = clock
        self._scale = time_scale
        self._rng = rng
        self._cond = threading.Condition()
        self._active = 0
        self._last_start = 0.0
        self._next_gap = 0.0
        self._starts: deque[float] = deque()
        self._completions: deque[float] = deque()
        self._settings = settings
        self._bulk_gap = bulk_gap or (lambda: (1.0, 3.0))
        self._wall = wall_clock
        self._base_budget: float | None = None
        self._base_burst: float | None = None  # downloads per minute
        self._limited_wall = 0.0
        self._load()

    def _load(self) -> None:
        if self._settings is None:
            return
        from .db import db_conn
        from .quotas import get_app_setting

        try:
            with db_conn(self._settings.db_path) as con:
                raw = get_app_setting(con, SETTING_LEARNED_PACE, "")
                data = json.loads(raw) if raw else {}
                base = float(data.get("budget") or 0)
                burst = float(data.get("burst") or 0)
                limited_at = float(data.get("limited_at") or 0)
                if not all(math.isfinite(v) for v in (base, burst, limited_at)):
                    return
                if base >= 1:
                    self._base_budget = max(float(BUDGET_FLOOR), base)
                if burst >= 1:
                    self._base_burst = burst
                self._limited_wall = limited_at
        except Exception:
            logger.warning("could not load learned YouTube pace", exc_info=True)

    def _save_locked(self) -> None:
        if self._settings is None:
            return
        from .db import db_write_conn
        from .quotas import set_app_setting

        data = {
            "budget": self._base_budget,
            "burst": self._base_burst,
            "limited_at": self._limited_wall,
        }
        try:
            with db_write_conn(self._settings.db_path) as con:
                set_app_setting(con, SETTING_LEARNED_PACE, json.dumps(data))
        except Exception:
            logger.warning("could not save learned YouTube pace", exc_info=True)

    def _factor_locked(self) -> float:
        elapsed = max(0.0, self._wall() - self._limited_wall)
        steps = int(elapsed / max(RAISE_EVERY_SEC * self._scale, 1e-9))
        factor = 1.0 + RAISE_RATIO * steps
        if factor >= UNCAP_RATIO and (self._base_budget is not None or self._base_burst is not None):
            self._base_budget = None
            self._base_burst = None
            self._save_locked()
        return factor

    def _budget_locked(self) -> int | None:
        factor = self._factor_locked()
        if self._base_budget is None:
            return None
        return max(BUDGET_FLOOR, int(self._base_budget * factor))

    def _burst_locked(self) -> int | None:
        factor = self._factor_locked()
        if self._base_burst is None:
            return None
        return max(1, int(self._base_burst * factor))

    @property
    def budget(self) -> int | None:
        with self._cond:
            return self._budget_locked()

    @property
    def burst_per_minute(self) -> int | None:
        with self._cond:
            return self._burst_locked()

    def concurrency(self) -> int:
        return YOUTUBE_CONCURRENCY

    def _prune(self, items: deque[float], now: float) -> None:
        window = HOUR_SEC * self._scale
        while items and now - items[0] >= window:
            items.popleft()

    def _wait_locked(self, now: float) -> float:
        self._prune(self._starts, now)
        budget = self._budget_locked()
        burst = self._burst_locked()
        wait = 0.0
        if self._active >= self.concurrency():
            wait = max(wait, 0.5)
        if self._last_start > 0:
            wait = max(wait, self._last_start + self._next_gap - now)
        if burst is not None and len(self._starts) >= burst:
            start = self._starts[-burst]
            wait = max(wait, start + MINUTE_SEC * self._scale - now)
        # The gap between starts spreads the hourly budget evenly. Downloads
        # before the limit do not freeze the queue for the rest of that hour.
        return wait

    def acquire(
        self,
        cancelled: Callable[[], bool],
        stop: threading.Event,
        *,
        bulk: bool = False,
    ) -> bool:
        """Block until this YouTube job may start. False if cancelled or stopping."""
        with self._cond:
            while True:
                if stop.is_set() or cancelled():
                    return False
                wait = self._wait_locked(self._clock())
                if wait <= 0:
                    now = self._clock()
                    self._active += 1
                    self._last_start = now
                    budget = self._budget_locked()
                    burst = self._burst_locked()
                    if budget is not None:
                        self._next_gap = max(
                            self._rng(*PACE_GAP_SEC),
                            HOUR_SEC / budget,
                        ) * self._scale
                    elif burst is not None:
                        self._next_gap = MINUTE_SEC / burst * self._scale
                    elif bulk:
                        # Existing bulk gap; its configured value is used as-is.
                        self._next_gap = self._rng(*self._bulk_gap())
                    else:
                        self._next_gap = 0.0
                    if budget is not None and burst is not None:
                        self._next_gap = max(self._next_gap, MINUTE_SEC / burst * self._scale)
                    self._starts.append(now)
                    return True
                self._cond.wait(timeout=min(wait, 0.5))

    def release(self) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify_all()

    def note_completion(self) -> None:
        with self._cond:
            now = self._clock()
            self._prune(self._completions, now)
            self._completions.append(now)

    def note_limit(self) -> None:
        """A short burst lowers the per-minute rate; a full hour lowers the hourly budget."""
        with self._cond:
            now = self._clock()
            self._prune(self._completions, now)
            achieved = len(self._completions)
            last_minute = sum(1 for t in self._completions if now - t < MINUTE_SEC * self._scale)
            last_five = sum(1 for t in self._completions if now - t < 5 * MINUTE_SEC * self._scale)
            budget = self._budget_locked()
            burst = self._burst_locked()

            is_burst = (
                achieved > 0
                and achieved < HOURLY_LIMIT_THRESHOLD
                and (last_minute >= 5 or (last_five >= 10 and last_five >= achieved * 0.6))
            )
            if is_burst:
                observed = max(last_minute, math.ceil(last_five / 5))
                learned = max(1.0, observed * LEARN_RATIO)
                if burst is not None:
                    learned = min(learned, max(1.0, burst * LEARN_RATIO))
                self._base_burst = learned
                if budget is not None:
                    self._base_budget = float(budget)
            elif achieved > 0:
                learned = achieved * LEARN_RATIO
                if budget is not None:
                    learned = min(learned, budget * LEARN_RATIO)
                self._base_budget = float(max(BUDGET_FLOOR, int(learned)))
                if burst is not None:
                    self._base_burst = float(burst)
            else:
                if budget is not None:
                    self._base_budget = float(budget)
                if burst is not None:
                    self._base_burst = float(burst)

            self._limited_wall = self._wall()
            self._next_gap = 0.0
            self._save_locked()
            self._cond.notify_all()

    def note_recovered(self) -> None:
        """Probe succeeded. Keep the learned limits and start counting clean time."""
        with self._cond:
            if self._base_budget is not None or self._base_burst is not None:
                self._limited_wall = self._wall()
                self._save_locked()
            self._cond.notify_all()

    def starts_last_hour(self) -> int:
        with self._cond:
            self._prune(self._starts, self._clock())
            return len(self._starts)
