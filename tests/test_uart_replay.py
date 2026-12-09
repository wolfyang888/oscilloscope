from dho_capture.bus_decode import BusEvent
from dho_capture.uart_replay import (
    DecodedByte, cross_check_three_way, decode_uart_stream, sample_rate_ok,
)


def synth_uart(text: str, baud: int, srate: int, v_hi: float = 3.3,
               v_lo: float = 0.0, threshold: float = 1.65) -> tuple[list[float], float, float]:
    """Generate an idle-high UART waveform for the given text."""
    dt = 1.0 / srate
    spb = srate / baud  # exact fractional samples per bit
    samples = []
    # Track absolute sample position with a float so bit boundaries do not
    # accumulate rounding drift across a long frame (mirrors a real scope).
    pos = 0.0

    def emit(v, count):
        samples.extend([v] * count)

    for ch in text:
        bits = [0] + [(ord(ch) >> b) & 1 for b in range(8)] + [1]
        for bit in bits:
            v = v_hi if bit else v_lo
            end = pos + spb
            emit(v, max(1, round(end) - round(pos)))
            pos = end
    emit(v_hi, max(1, round(spb)))  # idle tail
    return samples, 0.0, dt


def test_decode_roundtrip():
    text = "HELLO"
    samples, t0, dt = synth_uart(text, 115200, 2_000_000)
    out = decode_uart_stream(samples, t0, dt, 115200, 1.65)
    assert "".join(chr(b.value) for b in out) == text
    assert all(b.t_s >= 0 for b in out)


def test_stop_bit_glitch_rejected():
    samples, t0, dt = synth_uart("A", 115200, 2_000_000)
    # Corrupt the stop bit of the first frame (force it low).
    spb = round(2_000_000 / 115200)
    stop_start = 9 * spb
    for i in range(stop_start, stop_start + spb):
        if i < len(samples):
            samples[i] = 0.0
    out = decode_uart_stream(samples, t0, dt, 115200, 1.65)
    assert out == []


def test_sample_rate_gate():
    assert sample_rate_ok(2_000_000, 115200) is True
    assert sample_rate_ok(1_000_000, 115200) is False
    assert sample_rate_ok(None, 115200) is False


def test_three_way_all_agree():
    bus = [BusEvent(0, ord(c)) for c in "OK"]
    replay = [DecodedByte(1e-6, ord(c))
              for c in "OK"]
    assert cross_check_three_way("OK", bus, replay, 0, 1e-6, 8.7e-6) == "ok"


def test_three_way_replay_mismatch_voids():
    bus = [BusEvent(0, ord(c)) for c in "OK"]
    replay = [BusEvent(0, ord(c)) for c in "BAD"]
    assert cross_check_three_way("OK", bus, [DecodedByte(0, c.value) for c in replay]) == "mismatch"


def test_three_way_bus_missing_warns():
    replay = [DecodedByte(0, ord(c))
              for c in "OK"]
    assert cross_check_three_way("OK", [], replay) == "ok_with_warning"
    assert cross_check_three_way("OK", [], []) == "skipped"
