"""Monotonic clock — the single allowed time source for correlation.

Wall-clock time can step (NTP, manual adjustment) and must never be used as a
sorting key.  ``mono_ns`` is the primary key everywhere in the sync pipeline;
the wall clock is derived from a fixed anchor so it stays monotonic too.

See doc/plan2.md §4.1.
"""

from __future__ import annotations

import time


def mono_ns() -> int:
    """Monotonic timestamp in nanoseconds (process-wide)."""
    return time.perf_counter_ns()


class Clock:
    """Monotonic clock with a stable wall-clock projection.

    ``t0_*`` is captured once at construction.  Converting a monotonic stamp
    to a wall string therefore uses *elapsed* time, not ``time.time()``, so an
    NTP step cannot reorder events or produce a backwards timestamp.
    """

    def __init__(self) -> None:
        self.t0_mono = mono_ns()
        self.t0_epoch_ns = time.time_ns()

    def mono(self) -> int:
        return mono_ns()

    def wall_iso(self, mono: int | None = None) -> str:
        """Return ``YYYY-MM-DDTHH:MM:SS.ffffff`` for a monotonic stamp."""
        m = self.mono() if mono is None else mono
        epoch_ns = self.t0_epoch_ns + (m - self.t0_mono)
        seconds, micros = divmod(epoch_ns, 1_000_000_000)
        micros //= 1_000
        return (
            time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(seconds))
            + f".{micros:06d}"
        )

    def epoch_ns(self, mono: int | None = None) -> int:
        """Projected Unix epoch nanoseconds for a monotonic stamp."""
        m = self.mono() if mono is None else mono
        return self.t0_epoch_ns + (m - self.t0_mono)
