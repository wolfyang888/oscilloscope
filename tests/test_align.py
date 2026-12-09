from dho_capture.bus_decode import BusEvent, locate_in_table


def _stream(text: str, t0: float = 0.0, dt: float = 1e-5) -> list[BusEvent]:
    return [BusEvent(t0 + i * dt, ord(c)) for i, c in enumerate(text)]


def test_locate_single_line():
    # "ERROR: timeout" starts at stream index 5 -> t = 5 * 1e-5 = 50 us.
    events = _stream("boot\nERROR: timeout\n", t0=0.0)
    target_t = 5e-5
    m = locate_in_table(["ERROR: timeout"], events,
                        line_mono_ns=int(5e6 + target_t * 1e9),
                        trigger_mono_ns=5_000_000, tolerance_s=0.001)
    assert m is not None
    assert abs(m.t_s - target_t) < 1e-9
    assert m.confidence > 0


def test_locate_duplicate_lines_uses_time_window():
    # ERROR appears twice far apart; only the second fits the PC stamp.
    events = _stream("ERROR\n" + "x" * 100 + "ERROR\n", t0=0.0, dt=1e-6)
    # second ERROR starts at index 106 -> t = 106 us
    target_t = 106e-6
    m = locate_in_table(["ERROR"], events,
                        line_mono_ns=int(10_000_000_000 + target_t * 1e9),
                        trigger_mono_ns=10_000_000_000, tolerance_s=0.0001)
    assert m is not None
    assert abs(m.t_s - target_t) < 1e-9
    assert m.candidates_rejected >= 1


def test_locate_all_candidates_out_of_window_returns_none():
    events = _stream("ERROR\n", t0=0.0)
    m = locate_in_table(["ERROR"], events,
                        line_mono_ns=int(99e9),  # 99 s later
                        trigger_mono_ns=0, tolerance_s=0.001)
    assert m is None


def test_locate_garbage_returns_none():
    events = [BusEvent(0, 0), BusEvent(1e-6, 255), BusEvent(2e-6, 1)]
    assert locate_in_table(["x"], events, tolerance_s=1) is None


def test_locate_no_match_returns_none():
    events = _stream("boot ok\n")
    assert locate_in_table(["ERROR"], events, tolerance_s=1) is None


def test_anchor_multiple_lines():
    events = _stream("a\nb\nc\n")
    m = locate_in_table(["a", "b", "c"], events,
                        line_mono_ns=int(2e-6 * 1e9), trigger_mono_ns=0,
                        tolerance_s=0.001)
    assert m is not None
    assert m.anchor_lines == 3
    assert m.t_s == 0.0
