"""Injectable time sources for the durable service (DESIGN.md).

Rule evaluation never reads a clock: the engine takes an explicit
timezone-aware ``now`` per decision. The service samples one shared clock per
request and scheduler wake, so a single logical time drives deadlines, settle
decisions and persisted timestamps.

``SystemClock`` reads the machine clock (UTC). ``FakeClock`` is the
deterministic test clock: time changes only through ``advance``/``set`` and it
notifies registered listeners, so long polls and the scheduler observe fake
time passing without real sleeps. ``SystemClock`` accepts listeners for
interface parity but never fires them (its waits use real timeouts).
"""

from __future__ import annotations

import datetime as dt
import threading
from collections.abc import Callable
from typing import Protocol

from .engine import as_utc


class Clock(Protocol):
    """Service time source: one shared logical clock."""

    def now(self) -> dt.datetime: ...

    def add_listener(self, listener: Callable[[], None]) -> None: ...


class SystemClock:
    """Machine clock (UTC); waits are bounded by real timeouts."""

    def now(self) -> dt.datetime:
        return dt.datetime.now(dt.UTC)

    def add_listener(self, listener: Callable[[], None]) -> None:
        """Accepted for interface parity; real time needs no listener."""


class FakeClock:
    """Deterministic clock advanced only by the test.

    Listeners fire after every time change so the service's commit notifier
    wakes blocked waits and the scheduler when fake time moves past a
    deadline; they must not call back into the clock.
    """

    def __init__(self, start: dt.datetime) -> None:
        self._now = as_utc(start)
        self._listeners: list[Callable[[], None]] = []
        self._lock = threading.Lock()

    def now(self) -> dt.datetime:
        with self._lock:
            return self._now

    def set(self, when: dt.datetime) -> None:
        """Move time to an absolute instant."""
        with self._lock:
            self._now = as_utc(when)
            self._notify()

    def advance(self, delta: dt.timedelta | float) -> None:
        """Move time forward by a timedelta (or a number of seconds)."""
        with self._lock:
            if isinstance(delta, (int, float)) and not isinstance(delta, bool):
                delta = dt.timedelta(seconds=delta)
            self._now += delta
            self._notify()

    def add_listener(self, listener: Callable[[], None]) -> None:
        with self._lock:
            self._listeners.append(listener)

    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            listener()
