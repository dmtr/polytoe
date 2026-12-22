"""Injectable time sources for the durable service (DESIGN.md).

Rule evaluation never reads a clock: the engine takes an explicit
timezone-aware ``now`` per decision. The service samples one shared clock per
request and scheduler wake, so a single logical time drives deadlines, settle
decisions and persisted timestamps.

UTC drives game deadlines; monotonic seconds drive poll budgets. ``FakeClock``
changes UTC only through ``advance``/``set`` and notifies registered listeners
so polls and the scheduler observe changes without real sleeps. ``SystemClock``
accepts listeners for interface parity but never fires them.
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from collections.abc import Callable
from typing import Protocol

from .engine import as_utc


class Clock(Protocol):
    """Service time source: one shared logical clock."""

    def now(self) -> dt.datetime: ...

    def monotonic(self) -> float: ...

    def add_listener(self, listener: Callable[[], None]) -> None: ...


class SystemClock:
    """Machine clock (UTC); waits are bounded by real timeouts."""

    def now(self) -> dt.datetime:
        return dt.datetime.now(dt.UTC)

    def monotonic(self) -> float:
        return time.monotonic()

    def add_listener(self, listener: Callable[[], None]) -> None:
        """Accepted for interface parity; real time needs no listener."""


class FakeClock:
    """Test clock with independent UTC adjustments and elapsed time.

    Poll budgets still run in real time by default, even with frozen UTC.
    Pass a constant monotonic source to drive elapsed time only via advance.
    Listeners fire after every time change so the service's commit notifier
    wakes blocked waits and the scheduler when fake time moves past a
    deadline; they must not call back into the clock.
    """

    def __init__(
        self, start: dt.datetime, *, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        self._now = as_utc(start)
        self._monotonic = monotonic
        self._elapsed = 0.0
        self._listeners: list[Callable[[], None]] = []
        self._lock = threading.Lock()

    def now(self) -> dt.datetime:
        with self._lock:
            return self._now

    def monotonic(self) -> float:
        with self._lock:
            return self._monotonic() + self._elapsed

    def set(self, when: dt.datetime) -> None:
        """Adjust UTC without consuming any poll budget."""
        with self._lock:
            self._now = as_utc(when)
            self._notify()

    def advance(self, delta: dt.timedelta | float) -> None:
        """Move time forward by a timedelta (or a number of seconds)."""
        with self._lock:
            if isinstance(delta, (int, float)) and not isinstance(delta, bool):
                delta = dt.timedelta(seconds=delta)
            self._now += delta
            self._elapsed += max(0.0, delta.total_seconds())
            self._notify()

    def add_listener(self, listener: Callable[[], None]) -> None:
        with self._lock:
            self._listeners.append(listener)

    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            listener()
