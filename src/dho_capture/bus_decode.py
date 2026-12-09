"""Oscilloscope BUS (RS232) decoding and log-to-waveform alignment.

Two independent evidence paths meet here:

* E4 — the scope's own decoder, configured with ``:BUS<n>:*`` and exported
  via ``:BUS<n>:DATA?`` (a table of ``time,value`` rows relative to trigger).
* The alignment algorithm locates a PC-side log line *inside* that table by
  string matching, with a monotonic-time window that rejects duplicate text
  candidates (doc/plan2.md step 16.3, v2).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .utils.ieee488 import find_binary_block


class BusTransport(Protocol):
    def write(self, cmd: str) -> None: ...
    def query_binary(self, cmd: str) -> bytes: ...


@dataclass(frozen=True)
class BusEvent:
    t_s: float
    value: int


@dataclass
class BusMatch:
    t_s: float
    anchor_lines: int
    matched_chars: int
    confidence: float
    candidates_rejected: int = 0


_UNIT = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1.0, "": 1.0}


def configure_rs232(
    transport: BusTransport, bus: int = 1, channel: str = "CHANnel2",
    baudrate: int = 115200, threshold_v: float = 1.65,
    data_bits: int = 8, stop_bits: int = 1,
    parity: str = "NONE", polarity: str = "POSitive",
) -> list[str]:
    """Write RS232 decode setup one SCPI command at a time (never compound)."""
    cmds = [
        f":BUS{bus}:MODE RS232",
        f":BUS{bus}:RS232:TX {channel}",
        f":BUS{bus}:RS232:BAUD {baudrate}",
        f":BUS{bus}:RS232:DBITs {data_bits}",
        f":BUS{bus}:RS232:SBITs {stop_bits}",
        f":BUS{bus}:RS232:PARity {parity}",
        f":BUS{bus}:RS232:POLarity {polarity}",
        f":BUS{bus}:RS232:ENDian LSB",
        f":BUS{bus}:THReshold {threshold_v:g},TX",
        f":BUS{bus}:DISPlay ON",
        f":BUS{bus}:EVENt ON",
    ]
    for cmd in cmds:
        transport.write(cmd)
    return cmds


def parse_time(token: str) -> float:
    """Parse ``-2.47us`` / ``1.2ms`` / ``0.5`` into seconds."""
    token = token.strip()
    for unit in ("ns", "us", "ms"):
        if token.endswith(unit):
            return float(token[: -len(unit)]) * _UNIT[unit]
    if token.endswith("s"):
        return float(token[:-1])
    return float(token)


def parse_bus_table(raw: bytes) -> list[BusEvent]:
    """Parse ``:BUS<n>:DATA?`` reply into a time-ordered event list."""
    block = find_binary_block(raw)
    body = block[0] if block is not None else raw
    # Strip IEEE header manually when the transport already removed it but
    # left a leading "#<n><len>" (defensive: some VISA backends do this).
    if body.startswith(b"#"):
        parsed = find_binary_block(body + b"\x00" * 0)
        if parsed is not None:
            body = parsed[0]
    text = body.decode("ascii", errors="replace").replace("\r", "")
    rows = [r.strip().rstrip(",") for r in text.split("\n")]
    out: list[BusEvent] = []
    for row in rows[1:]:  # row 0 is the decoder type name (PARALLEL/RS232)
        if "," not in row:
            continue
        t_raw, _, v_raw = row.partition(",")
        try:
            out.append(BusEvent(parse_time(t_raw), int(v_raw)))
        except ValueError:
            continue
    return out


def printable_ratio(events: list[BusEvent]) -> float:
    """Fraction of decoded bytes that are printable ASCII (garbage detector)."""
    if not events:
        return 0.0
    good = sum(1 for e in events if 32 <= e.value < 127 or e.value in (9, 10, 13))
    return good / len(events)


def query_bus_table(transport: BusTransport, bus: int = 1) -> list[BusEvent]:
    raw = transport.query_binary(f":BUS{bus}:DATA?")
    return parse_bus_table(raw)


def locate_in_table(
    lines: list[str],
    events: list[BusEvent],
    anchor: int = 3,
    line_mono_ns: int = 0,
    trigger_mono_ns: int = 0,
    tolerance_s: float = 0.2,
    check_garbage: bool = True,
) -> BusMatch | None:
    """Locate the most recent log line inside the decoded byte stream.

    ``tolerance_s`` gates candidates: the predicted PC receive time must be
    within this window of the line's actual monotonic stamp.  Duplicate text
    that fails the window is rejected (counted in ``candidates_rejected``).
    If every candidate fails, return ``None`` — never invent a time.
    """
    if check_garbage and printable_ratio(events) <= 0.7:
        return None
    stream = "".join(chr(e.value) if 0 <= e.value < 256 else "" for e in events)
    k_max = min(anchor, len(lines))
    for k in range(k_max, 0, -1):
        # Lines arrive stripped of CR/LF; the decoded UART stream contains
        # the original separators, so rebuild the anchor with them.
        probe = "\n".join(s.rstrip("\r\n") for s in lines[-k:])
        if not probe:
            continue
        starts: list[int] = []
        i = stream.find(probe)
        while i >= 0:
            starts.append(i)
            i = stream.find(probe, i + 1)
        if not starts:
            continue
        ok: list[tuple[int, int]] = []
        rejected = 0
        for idx in starts:
            pred_ns = trigger_mono_ns + int(events[idx].t_s * 1e9)
            delta = abs(pred_ns - line_mono_ns)
            if delta <= tolerance_s * 1e9:
                ok.append((delta, idx))
            else:
                rejected += 1
        if not ok:
            if rejected:
                return None  # matched text but all candidates out of window
            continue
        _, idx = min(ok)
        return BusMatch(
            t_s=events[idx].t_s,
            anchor_lines=k,
            matched_chars=len(probe),
            confidence=1.0 if k == anchor else k / anchor,
            candidates_rejected=rejected,
        )
    return None
