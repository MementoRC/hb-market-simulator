"""Deterministic simulated clock for market simulation."""

from __future__ import annotations

_NS_PER_S = 1_000_000_000


def _seconds_to_ns(seconds: float) -> int:
    return round(seconds * _NS_PER_S)


class SimulatedClock:
    """A clock that advances only when explicitly told to.

    Used to drive the simulation loop with deterministic timestamps. Time is stored
    internally as integer nanoseconds (exact for tape replay); the float-seconds API
    (``current_time``, ``advance``, ``set_time``, ``reset``) is preserved. ``time_ns()``
    and ``time()`` satisfy the strategy-framework ``ClockProtocol`` structurally.
    """

    def __init__(self, start_time: float = 0.0, tick_size: float = 1.0):
        self._time_ns = _seconds_to_ns(start_time)
        self._tick_size = tick_size
        self._tick_count = 0

    @property
    def current_time(self) -> float:
        return self._time_ns / _NS_PER_S

    def time(self) -> float:
        """Current time in float seconds."""
        return self._time_ns / _NS_PER_S

    def time_ns(self) -> int:
        """Current time in integer nanoseconds."""
        return self._time_ns

    @property
    def tick_size(self) -> float:
        return self._tick_size

    @property
    def tick_count(self) -> int:
        return self._tick_count

    def advance(self, seconds: float | None = None) -> float:
        """Advance the clock by the given number of seconds (default: tick_size).

        Returns the new current time.
        """
        delta = seconds if seconds is not None else self._tick_size
        if delta < 0:
            raise ValueError(f"Cannot advance clock by negative amount: {delta}")
        self._time_ns += _seconds_to_ns(delta)
        self._tick_count += 1
        return self.current_time

    def set_time(self, timestamp: float) -> None:
        """Jump to a specific timestamp (must be >= current).

        Re-setting the float view of the current time is a no-op that keeps the exact stored
        nanoseconds (the float round-trip is lossy).
        """
        if timestamp == self.current_time:
            return
        self.set_time_ns(_seconds_to_ns(timestamp))

    def set_time_ns(self, ns: int) -> None:
        """Jump to a specific nanosecond timestamp (must be >= current; equal is allowed)."""
        if ns < self._time_ns:
            raise ValueError(f"Cannot set clock backwards: {ns} ns < {self._time_ns} ns")
        self._time_ns = ns

    def reset(self, start_time: float = 0.0, start_ns: int | None = None) -> None:
        """Reset the clock to initial state (``start_ns``, if given, wins over ``start_time``)."""
        self._time_ns = _seconds_to_ns(start_time) if start_ns is None else start_ns
        self._tick_count = 0
