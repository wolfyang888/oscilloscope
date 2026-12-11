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


@dataclass(frozen=True)
class BitSample:
    """One sampled data bit and its centre time on the waveform axis."""

    bit: int
    value: int
    t_s: float


@dataclass(frozen=True)
class ByteRecord:
    """A decoded byte with status and timing, per plan3 §4.3."""

    index: int
    value: int
    t_start_s: float
    t_end_s: float
    status: str = "ok"              # ok | framing_error | parity_error
    bits: tuple[BitSample, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "index": self.index, "value": self.value,
            "t_start_s": self.t_start_s, "t_end_s": self.t_end_s,
            "status": self.status,
            "bits": [{"bit": b.bit, "value": b.value, "t_s": b.t_s} for b in self.bits],
        }


def decode_uart_records(
    samples: list[float], t0_s: float, dt_s: float, baud: int, threshold_v: float,
    data_bits: int = 8, stop_bits: int = 1, parity: str = "N",
    invert: bool = False,
) -> list[ByteRecord]:
    """Decode UART frames into detailed byte records.

    ``parity`` accepts N/NONE, EVEN and ODD (case-insensitive).  Unlike the
    legacy ``decode_uart_stream`` this keeps frames with a bad stop bit or a
    parity error, marking their ``status`` so consistency checks can report a
    ``DECODE_ERROR`` instead of silently losing a byte.
    """
    if dt_s <= 0 or baud <= 0:
        return []
    bit_t = 1.0 / baud
    spb = max(1.0, bit_t / dt_s)
    par = str(parity).upper()
    if par in ("NONE", ""):
        par = "N"
    if par not in ("N", "EVEN", "ODD"):
        raise ValueError(f"unsupported parity: {parity!r}")
    data_bits = max(1, int(data_bits))
    stop_bits = max(1, int(stop_bits))
    n = len(samples)
    parity_bits = 0 if par == "N" else 1

    def level(idx: int) -> int:
        value = 1 if (samples[idx] if 0 <= idx < n else 0.0) >= threshold_v else 0
        return value ^ int(invert)

    i = 0
    out: list[ByteRecord] = []
    while i < n:
        if level(i) == 1:
            i += 1
            continue
        byte = 0
        bits: list[BitSample] = []
        for b in range(data_bits):
            idx = i + int(round((1.5 + b) * spb))
            bit_value = level(idx)
            bits.append(BitSample(b, bit_value, t0_s + idx * dt_s))
            byte |= bit_value << b

        parity_ok = True
        if parity_bits:
            p_idx = i + int(round((1.5 + data_bits) * spb))
            ones = sum(b.value for b in bits) & 1
            expected = ones if par == "EVEN" else 1 - ones
            parity_ok = level(p_idx) == expected

        stop_ok = True
        for s in range(stop_bits):
            idx = i + int(round((1.5 + data_bits + parity_bits + s) * spb))
            if idx >= n or level(idx) != 1:
                stop_ok = False

        status = "ok"
        if not stop_ok:
            status = "framing_error"
        elif not parity_ok:
            status = "parity_error"

        frame_samples = (1 + data_bits + parity_bits + stop_bits) * spb
        end_i = i + int(round(frame_samples))
        out.append(ByteRecord(
            index=len(out), value=byte,
            t_start_s=t0_s + i * dt_s,
            t_end_s=t0_s + end_i * dt_s,
            status=status, bits=tuple(bits),
        ))
        i = max(end_i, i + 1)
    return out


def bus_events_to_records(events: list[BusEvent], *, baudrate: int = 115200,
                          start: float = 0.0) -> list[ByteRecord]:
    """Convert the scope's BUS table to the same byte-record structure."""
    frame_s = (1 + 8 + 1) / float(baudrate)
    return [
        ByteRecord(
            index=i, value=int(e.value) & 0xFF,
            t_start_s=start + float(e.t_s),
            t_end_s=start + float(e.t_s) + frame_s,
        )
        for i, e in enumerate(events)
    ]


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
    records = decode_uart_records(
        samples, t0_s, dt_s, baud, threshold_v,
        data_bits=data_bits, stop_bits=stop_bits, parity="N",
    )
    # The legacy helper only returned valid frames and stamped the start-bit
    # centre; keep that contract for plan2 callers.
    half_bit = 0.5 / baud
    return [
        DecodedByte(t_s=r.t_start_s + half_bit, value=r.value)
        for r in records if r.status == "ok"
    ]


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
