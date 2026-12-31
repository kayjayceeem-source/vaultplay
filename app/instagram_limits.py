"""Server-wide Instagram request pacing.

One Instagram network operation runs at a time across listing and downloads.
The next operation waits a random 6-12 seconds after the previous one ends.
A 429 or login failure pauses only Instagram work.
"""
from __future__ import annotations

import random
import threading
import time
from typing import Any, Callable

PACE_MIN_SEC = 6.0
PACE_MAX_SEC = 12.0
COOLDOWN_SEC = 30 * 60  # legacy name; rate limits now back off from 60 s
# v1.7.3: rate-limit backoff starts at 60 s and grows, capped at 30 min.
RATE_BACKOFF_SEC = (60.0, 180.0, 420.0, 900.0, 1800.0)
SETTING_BACKOFF_STEP = "instagram_backoff_step"
SETTING_COOLDOWN_UNTIL = "instagram_cooldown_until"
SETTING_COOLDOWN_REASON = "instagram_cooldown_reason"


class InstagramGate:
    def __init__(
        self,
        *,
        pace: tuple[float, float] = (PACE_MIN_SEC, PACE_MAX_SEC),
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._pace = pace
        self._clock = clock
        self._sleep = sleeper
        self._wall = wall_clock
        self._cond = threading.Condition()
        self._busy = False
        self._last_end = 0.0
        self._cooldown_until = 0.0
        self._cooldown_reason = ""
        self._backoff_step = 0

    def cooldown_remaining(self) -> float:
        return max(0.0, self._cooldown_until - self._wall())

    def cooldown_reason(self) -> str:
        if self.cooldown_remaining() <= 0:
            return ""
        return self._cooldown_reason

    def note_block(self, reason: str, seconds: float | None = None) -> float:
        """Pause Instagram. Rate limits back off from 60 s; login/challenge keep 30 min
        because only a new cookie or a check in the browser can clear them.
        """
        with self._cond:
            if seconds is None:
                if reason == "rate_limit":
                    idx = min(self._backoff_step, len(RATE_BACKOFF_SEC) - 1)
                    seconds = RATE_BACKOFF_SEC[idx]
                    self._backoff_step += 1
                else:
                    seconds = COOLDOWN_SEC
            self._cooldown_until = max(self._cooldown_until, self._wall() + max(0.0, seconds))
            self._cooldown_reason = reason
            self._cond.notify_all()
            return float(seconds)

    def note_success(self) -> None:
        with self._cond:
            self._backoff_step = 0

    def load_persisted(self, settings: Any) -> None:
        from .db import db_conn

        try:
            with db_conn(settings.db_path) as con:
                rows = {
                    str(r["key"]): str(r["value"])
                    for r in con.execute(
                        "SELECT key, value FROM app_settings WHERE key IN (?, ?)",
                        (SETTING_COOLDOWN_UNTIL, SETTING_COOLDOWN_REASON),
                    ).fetchall()
                }
        except Exception:
            return
        try:
            until = float(rows.get(SETTING_COOLDOWN_UNTIL) or 0)
        except ValueError:
            until = 0.0
        if until > self._wall():
            self._cooldown_until = until
            self._cooldown_reason = rows.get(SETTING_COOLDOWN_REASON) or "rate_limit"

    def persist(self, settings: Any) -> None:
        from .db import db_conn

        with db_conn(settings.db_path) as con:
            con.execute(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (SETTING_COOLDOWN_UNTIL, str(self._cooldown_until)),
            )
            con.execute(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (SETTING_COOLDOWN_REASON, self._cooldown_reason),
            )

    def acquire(self, cancelled: Callable[[], bool] | None = None) -> bool:
        """Wait for the single Instagram slot and the pacing gap. False if cancelled or cooling down."""
        with self._cond:
            while True:
                if cancelled is not None and cancelled():
                    return False
                if self.cooldown_remaining() > 0:
                    return False
                if not self._busy:
                    gap = 0.0
                    if self._last_end > 0:
                        gap = random.uniform(*self._pace)
                    wait = self._last_end + gap - self._clock()
                    if wait <= 0:
                        self._busy = True
                        return True
                    self._cond.wait(timeout=min(wait, 0.5))
                    continue
                self._cond.wait(timeout=0.5)

    def release(self) -> None:
        with self._cond:
            self._busy = False
            self._last_end = self._clock()
            self._cond.notify_all()


GATE = InstagramGate()
