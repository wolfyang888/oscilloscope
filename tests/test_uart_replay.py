from dho_capture.bus_decode import BusEvent
from dho_capture.uart_replay import (
    DecodedByte, bus_events_to_records, cross_check_three_way, decode_uart_records,
    decode_uart_stream, sample_rate_ok,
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


def test_uart_records_include_status_bits_and_timing():
    samples, t0, dt = synth_uart("AB", 115200, 2_000_000)
    records = decode_uart_records(samples, t0, dt, 115200, 1.65)
    assert [r.value for r in records] == [ord("A"), ord("B")]
    assert all(r.status == "ok" for r in records)
    assert len(records[0].bits) == 8
    assert records[0].bits[0].bit == 0
    assert records[0].t_end_s > records[0].t_start_s


def test_framing_error_is_kept_as_decode_error():
    samples, t0, dt = synth_uart("A", 115200, 2_000_000)
    spb = round(2_000_000 / 115200)
    for i in range(9 * spb, 10 * spb):
        if i < len(samples):
            samples[i] = 0.0
    records = decode_uart_records(samples, t0, dt, 115200, 1.65)
    assert len(records) == 1
    assert records[0].status == "framing_error"
    assert records[0].value == ord("A")


def _synth_even_parity(byte: int, srate: int = 1_843_200) -> tuple[list[float], float, float]:
    spb = srate // 115200
    ones = bin(byte).count("1")
    parity = ones & 1
    bits = [0] + [(byte >> b) & 1 for b in range(8)] + [parity, 1, 1]
    samples = [3.3 if bit else 0.0 for bit in bits for _ in range(spb)]
    return samples, 0.0, 1.0 / srate


def test_parity_error_is_reported():
    samples, t0, dt = _synth_even_parity(ord("A"))
    spb = 16
    parity_start = 9 * spb  # start + 8 data bits
    for i in range(parity_start, parity_start + spb):
        samples[i] = 3.3  # flip the even-parity bit from 0 to 1
    records = decode_uart_records(samples, t0, dt, 115200, 1.65, parity="EVEN")
    assert records[0].status == "parity_error"
    assert records[0].value == ord("A")


def test_bus_events_convert_to_byte_records():
    records = bus_events_to_records([BusEvent(0.0, 65), BusEvent(1e-5, 66)],
                                    baudrate=115200)
    assert [r.value for r in records] == [65, 66]
    assert all(r.status == "ok" for r in records)
    assert records[1].t_start_s > records[0].t_start_s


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
