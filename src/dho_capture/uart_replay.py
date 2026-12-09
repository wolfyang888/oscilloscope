"""Independent UART decoder for offline cross-check (doc/plan2.md step 16.5).

This is deliberately NOT the scope's firmware decoder: it re-derives the byte
stream from raw waveform samples.  Three independent sources must agree
before we declare a match:

    E1 serial text  ==  E4 scope BUS table  ==  waveform replay

If the replay disagrees, the alignment time is void (``mismatch``).
"""

from __future__ import annotations

from dataclasses import dataclass

from .bus_decode import BusEvent


@dataclass(frozen=True)
class DecodedByte:
    t_s: float
    value: int


def decode_uart_stream(
    samples: list[float], t0_s: float, dt_s: float, baud: int, threshold_v: float,
    data_bits: int = 8, stop_bits: int = 1,
) -> list[DecodedByte]:
    """Decode UART bytes by sampling each bit at its centre.

    Args:
        samples: voltage values at a uniform sample interval.
        t0_s: timestamp of ``samples[0]`` on the waveform time axis.
        dt_s: seconds per sample (preamble XINCrement).
        baud: nominal baud rate.
        threshold_v: logic threshold (1.65 V for 3.3 V TTL).

    A frame with a low stop bit is rejected as a glitch (no false bytes).
    """
    if dt_s <= 0 or baud <= 0:
        return []
    bit_t = 1.0 / baud
    spb = max(1.0, bit_t / dt_s)  # samples per bit
    i, out = 0, []
    n = len(samples)
    while i < n:
        if samples[i] >= threshold_v:
            i += 1
            continue
        # Falling edge at i = start of the start bit.  Each subsequent bit
        # centre is offset by (1.5 + b) sample-periods from that edge; use
        # round() on the absolute position rather than incrementally adding
        # int(spb), which accumulates rounding drift on long frames.
        byte = 0
        for b in range(data_bits):
            idx = i + int(round((1.5 + b) * spb))
            if idx < n and samples[idx] >= threshold_v:
                byte |= 1 << b  # LSB first
        sc = i + int(round((1.5 + data_bits) * spb))  # stop-bit centre
        if sc >= n:
            break
        valid = samples[sc] >= threshold_v
        if valid:
            out.append(DecodedByte(t_s=t0_s + (i + 0.5 * spb) * dt_s, value=byte))
        # Advance to the end of this frame, then keep searching for the next
        # falling edge.  On a glitch (low stop bit) still advance a full frame
        # so one long low level cannot cascade into false bytes.
        i = max(i + int(round((1 + data_bits + stop_bits) * spb)), i + 1)
    return out


def sample_rate_ok(srate_hz: float | None, baud: int) -> bool:
    """Replay is only reliable at >= 16 samples per bit."""
    return bool(srate_hz and srate_hz >= 16 * baud)


def cross_check_three_way(
    serial_text: str,
    bus_table: list[BusEvent],
    replay: list[DecodedByte],
    t_bus: float | None = None,
    t_replay: float | None = None,
    bit_time_s: float = 0.0,
) -> str:
    """Return ``ok`` | ``ok_with_warning`` | ``mismatch`` | ``skipped``.

    ``ok`` requires all three byte streams to be identical (ignoring CR/LF
    and whitespace).  If replay matches the log but the BUS table does not,
    warn (the scope's decode window may have dropped frames).  Any replay
    mismatch voids the alignment and returns ``mismatch``.
    """
    if not bus_table and not replay:
        return "skipped"

    def norm(text: str) -> str:
        return "".join(text.split())

    log_stream = norm(serial_text)
    bus_stream = "".join(chr(e.value) for e in bus_table if 32 <= e.value < 127 or e.value in (9, 10, 13))
    replay_stream = "".join(chr(b.value) for b in replay if 32 <= b.value < 127 or b.value in (9, 10, 13))
    bus_stream = norm(bus_stream)
    replay_stream = norm(replay_stream)

    if norm(replay_stream) != norm(log_stream):
        return "mismatch"
    if bus_stream != log_stream:
        return "ok_with_warning"
    if t_bus is not None and t_replay is not None and bit_time_s > 0:
        if abs(t_bus - t_replay) > 2 * bit_time_s:
            return "ok_with_warning"
    return "ok"
