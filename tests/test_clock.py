import time

from dho_capture.clock import Clock, mono_ns


def test_monotonic_increasing():
    a = mono_ns()
    b = mono_ns()
    assert b >= a


def test_clock_stable_wall_when_wall_clock_jumps(monkeypatch):
    """NTP step must not disturb a Clock's projected wall clock ordering."""
    real_time_ns = time.time_ns
    c = Clock()  # anchor captured before the "NTP jump"
    wall1 = c.wall_iso()
    mono1 = c.mono()

    # Simulate a wall-clock jump after the clock has been anchored.
    monkeypatch.setattr(time, "time_ns", lambda: real_time_ns() + 10**12)
    wall2 = c.wall_iso()

    assert len(wall1) == len(wall2) == 26  # YYYY-MM-DDTHH:MM:SS.ffffff
    # wall_iso is derived from mono elapsed time, so a wall jump cannot
    # push it backwards even by an hour.
    assert wall2 >= wall1
    assert c.epoch_ns(mono1) >= c.t0_epoch_ns
