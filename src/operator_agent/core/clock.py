"""Deterministic simulated clock and wall-clock helper for control checks."""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

from ..contracts.common import ensure_utc


class DeterministicClock:
    """A fake market clock advanced explicitly by tests and the simulator."""

    def __init__(self, start: datetime | str = "2026-01-05T08:00:00+00:00") -> None:
        if isinstance(start, str):
            start = datetime.fromisoformat(start)
        self._now = ensure_utc(start)
        self._lock = threading.Lock()
        self.advances = 0

    def now(self) -> datetime:
        with self._lock:
            return self._now

    def wall_now(self) -> float:
        return time.monotonic()

    def advance(self, *, seconds: float = 0.0, minutes: float = 0.0, hours: float = 0.0, days: float = 0.0) -> datetime:
        delta = timedelta(seconds=seconds, minutes=minutes, hours=hours, days=days)
        with self._lock:
            self._now = self._now + delta
            self.advances += 1
            return self._now

    def set(self, value: datetime | str) -> datetime:
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        with self._lock:
            self._now = ensure_utc(value)
            return self._now

    def restore(self, value: datetime | str) -> datetime:
        """Restore a persisted market clock without moving it backwards."""
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        value = ensure_utc(value)
        with self._lock:
            if value > self._now:
                self._now = value
            return self._now


def stop_to_block_elapsed_seconds(started_monotonic: float) -> float:
    return max(0.0, time.monotonic() - started_monotonic)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
