"""Waveform acquisition and candlestick-style time-series conversion.

Device interface (confirmed from DHO800/DHO900 Programming Guide, ch. 3.28):
    :WAVeform:SOURce <source>       CHANnel1-4 / MATH1-4 / D0-D15 (DHO900 only)
    :WAVeform:MODE  <mode>          NORMal | MAXimum | RAW
    :WAVeform:FORMat <format>       WORD | BYTE | ASCii
    :WAVeform:POINts <n>            NORMal: 1-1000; RAW: up to memory depth
    :WAVeform:STARt / :STOP         window for RAW reads
    :WAVeform:DATA?                 returns IEEE 488.2 block (WORD/BYTE) or CSV (ASCii)
    :WAVeform:PREamble?             10 comma-separated parameters

Important: RAW reads require the scope in STOP state.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol, Sequence

from .utils.ieee488 import parse_binary_block

VALID_MODES = ("NORMal", "MAXimum", "RAW")
VALID_FORMATS = ("WORD", "BYTE", "ASCii")
VALID_CHANNELS = (
    "CHANnel1", "CHANnel2", "CHANnel3", "CHANnel4",
    "MATH1", "MATH2", "MATH3", "MATH4",
    *(f"D{i}" for i in range(16)),
)


class WaveformTransport(Protocol):
    def query_binary(self, cmd: str) -> bytes: ...
    def query(self, cmd: str) -> str: ...
    def write(self, cmd: str) -> None: ...


@dataclass(frozen=True)
class Preamble:
    """10 parameters from :WAVeform:PREamble?."""

    format: int          # 0=BYTE, 1=WORD, 2=ASC
    type: int            # 0=NORMal, 1=MAXimum, 2=RAW
    points: int
    count: int
    xincrement: float    # seconds per sample
    xorigin: float
    xreference: float
    yincrement: float    # volts per LSB
    yorigin: float
    yreference: float

    @classmethod
    def parse(cls, text: str) -> "Preamble":
        parts = [p.strip() for p in text.strip().split(",")]
        if len(parts) != 10:
            raise ValueError(f"Preamble needs 10 fields, got {len(parts)}: {text!r}")
        vals = [int(float(p)) for p in parts[:4]]
        floats = [float(p) for p in parts[4:]]
        return cls(*vals, *floats)


@dataclass
class Waveform:
    """Sampled waveform with time and voltage axes."""

    channel: str
    mode: str
    fmt: str
    times_s: list[float]
    voltages_v: list[float]
    preamble: Preamble

    def __len__(self) -> int:
        return len(self.voltages_v)


def read_waveform(
    transport: WaveformTransport,
    channel: str = "CHANnel1",
    mode: str = "NORMal",
    fmt: str = "BYTE",
    points: int | None = None,
    start: int | None = None,
    stop: int | None = None,
) -> Waveform:
    """Read waveform samples from the oscilloscope.

    Args:
        transport: Any transport with write/query/query_binary.
        channel: CHANnel1-4, MATH1-4, or D0-D15 (DHO900 with logic probe).
        mode: NORMal (screen), MAXimum, or RAW (memory, requires STOP).
        fmt: BYTE (8-bit), WORD (16-bit), or ASCii (actual volts).
        points: Number of points (NORMal 1-1000; RAW up to memory depth).
        start/stop: Window for RAW reads (1-based).

    Returns:
        Waveform with time and voltage lists.
    """
    if mode not in VALID_MODES:
        raise ValueError(f"mode must be one of {VALID_MODES}")
    if fmt not in VALID_FORMATS:
        raise ValueError(f"fmt must be one of {VALID_FORMATS}")

    transport.write(f":WAVeform:SOURce {channel}")
    transport.write(f":WAVeform:MODE {mode}")
    transport.write(f":WAVeform:FORMat {fmt}")
    if start is not None:
        transport.write(f":WAVeform:STARt {start}")
    if stop is not None:
        transport.write(f":WAVeform:STOP {stop}")
    if points is not None:
        transport.write(f":WAVeform:POINts {points}")

    pre = Preamble.parse(transport.query(":WAVeform:PREamble?"))

    if fmt == "ASCii":
        raw = transport.query(":WAVeform:DATA?").strip()
        volts = [float(x) for x in raw.split(",") if x.strip()]
    else:
        payload = parse_binary_block(transport.query_binary(":WAVeform:DATA?"))
        width = 1 if fmt == "BYTE" else 2
        if len(payload) % width:
            raise ValueError(f"Payload length {len(payload)} not divisible by {width}")
        if fmt == "BYTE":
            codes = list(payload)
        else:
            codes = [int.from_bytes(payload[i:i + 2], "little") for i in range(0, len(payload), 2)]
        volts = [
            (code - pre.yorigin - pre.yreference) * pre.yincrement
            for code in codes
        ]

    n = len(volts)
    times = [
        pre.xorigin + (i - pre.xreference) * pre.xincrement
        for i in range(n)
    ]
    return Waveform(
        channel=channel,
        mode=mode,
        fmt=fmt,
        times_s=times,
        voltages_v=volts,
        preamble=pre,
    )


@dataclass(frozen=True)
class Candle:
    """One OHLC bar derived from a window of waveform samples."""

    index: int
    t_start: float
    t_end: float
    open: float
    high: float
    low: float
    close: float
    zero_crossings: int  # used as volume proxy (frequency indicator)

    @property
    def is_up(self) -> bool:
        return self.close >= self.open

    @property
    def body(self) -> float:
        return abs(self.close - self.open)

    @property
    def range(self) -> float:
        return self.high - self.low


def samples_to_candles(
    samples: Waveform | Sequence[float],
    window: int = 100,
    xincrement: float | None = None,
) -> list[Candle]:
    """Aggregate waveform samples into OHLC candlesticks.

    Mapping (waveform -> stock):
        open   = first sample in window
        close  = last sample in window
        high   = maximum sample in window
        low    = minimum sample in window
        volume = number of zero crossings in window (frequency proxy)

    This compresses millions of samples into a readable envelope+trend chart.
    """
    if window < 2:
        raise ValueError("window must be >= 2")

    if isinstance(samples, Waveform):
        values = samples.voltages_v
        dt = samples.preamble.xincrement
        t0 = samples.preamble.xorigin
    else:
        values = list(samples)
        dt = xincrement if xincrement is not None else 1.0
        t0 = 0.0

    candles: list[Candle] = []
    for idx, start in enumerate(range(0, len(values), window)):
        chunk = values[start:start + window]
        if not chunk:
            continue
        crossings = sum(
            1 for a, b in zip(chunk, chunk[1:])
            if (a < 0 <= b) or (a > 0 >= b)
        )
        candles.append(
            Candle(
                index=idx,
                t_start=t0 + start * dt,
                t_end=t0 + (start + len(chunk) - 1) * dt,
                open=chunk[0],
                high=max(chunk),
                low=min(chunk),
                close=chunk[-1],
                zero_crossings=crossings,
            )
        )
    return candles


def candles_to_csv(candles: Sequence[Candle]) -> str:
    """Export candlesticks as CSV, compatible with common chart libraries."""
    lines = ["index,t_start_s,t_end_s,open,high,low,close,zero_crossings,direction"]
    for c in candles:
        direction = "up" if c.is_up else "down"
        lines.append(
            f"{c.index},{c.t_start:.9g},{c.t_end:.9g},"
            f"{c.open:.6g},{c.high:.6g},{c.low:.6g},{c.close:.6g},"
            f"{c.zero_crossings},{direction}"
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Local storage: waveform snapshots and cursor-selected samples
# ---------------------------------------------------------------------------

SAMPLE_FIELDS = ("index", "time_s", "voltage_v", "channel", "snapshot", "note", "saved_at")
_META_KEYS = ("channel", "mode", "fmt")


def waveform_payload(wf: Waveform, **extra: Any) -> dict[str, Any]:
    """Compact JSON payload for the browser canvas (no local file needed)."""
    return {
        "ok": True,
        "channel": wf.channel,
        "mode": wf.mode,
        "format": wf.fmt,
        "points": len(wf),
        "preamble": asdict(wf.preamble),
        "times": [round(t, 12) for t in wf.times_s],
        "voltages": [round(v, 9) for v in wf.voltages_v],
        **extra,
    }


def _waveform_meta(wf: Waveform) -> dict[str, Any]:
    return {
        "channel": wf.channel,
        "mode": wf.mode,
        "fmt": wf.fmt,
        "preamble": asdict(wf.preamble),
    }


def export_waveform(wf: Waveform, fmt: str = "csv") -> str:
    """Serialise a waveform with its preamble; csv/tsv keep meta as comments."""
    fmt = fmt.lower()
    if fmt not in ("csv", "json", "tsv"):
        raise ValueError(f"Unsupported waveform format: {fmt}")
    if fmt == "json":
        return json.dumps(
            {"meta": _waveform_meta(wf), "samples": list(zip(wf.times_s, wf.voltages_v))},
            ensure_ascii=False,
            indent=2,
        ) + "\n"

    out = io.StringIO()
    for key, value in _waveform_meta(wf).items():
        if key == "preamble":
            for pkey, pvalue in value.items():
                out.write(f"# {pkey}={pvalue}\n")
        else:
            out.write(f"# {key}={value}\n")
    delimiter = "\t" if fmt == "tsv" else ","
    writer = csv.writer(out, delimiter=delimiter, lineterminator="\n")
    writer.writerow(("index", "time_s", "voltage_v"))
    for i, (t, v) in enumerate(zip(wf.times_s, wf.voltages_v)):
        writer.writerow((i, f"{t:.12g}", f"{v:.9g}"))
    return out.getvalue()


def write_waveform(wf: Waveform, path: str | Path, fmt: str | None = None) -> Path:
    """Write a waveform snapshot to a local file, creating parent directories."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fmt = fmt or target.suffix.lstrip(".").lower()
    target.write_text(export_waveform(wf, fmt), encoding="utf-8")
    return target


_RIGOL_CSV_HEADER = re.compile(r"^\s*CH(\d+)V\b", re.IGNORECASE)


def _read_rigol_csv(text: str) -> Waveform | None:
    """Parse a CSV saved directly by a Rigol DHO900 scope.

    The header looks like ``CH1V,t0 =-3.160000e-03, tInc = 6.400000e-09,`` and
    each following row is ``+4.663600e+01,,`` (one column per enabled channel,
    unused columns empty).  Only the first column is read here; time is
    reconstructed from ``t0`` and ``tInc``.
    """
    lines = text.splitlines()
    if not lines:
        return None
    match = _RIGOL_CSV_HEADER.match(lines[0])
    if not match:
        return None
    t0_match = re.search(r"t0\s*=\s*([-+0-9.eE]+)", lines[0], re.IGNORECASE)
    dt_match = re.search(r"tInc\s*=\s*([-+0-9.eE]+)", lines[0], re.IGNORECASE)
    if not (t0_match and dt_match):
        return None
    t0, dt = float(t0_match.group(1)), float(dt_match.group(1))
    voltages: list[float] = []
    for line in lines[1:]:
        if not line.strip():
            continue
        try:
            voltages.append(float(line.split(",", 1)[0].strip()))
        except ValueError:
            continue
    pre = Preamble(
        format=2, type=2, points=len(voltages), count=1,
        xincrement=dt, xorigin=t0, xreference=0.0,
        yincrement=0.0, yorigin=0.0, yreference=0.0,
    )
    return Waveform(
        channel=f"CHANnel{match.group(1)}", mode="RAW", fmt="ASCii",
        times_s=[t0 + i * dt for i in range(len(voltages))],
        voltages_v=voltages, preamble=pre,
    )


def read_waveform_file(path: str | Path) -> Waveform:
    """Load a waveform written by :func:`write_waveform` or saved by the scope."""
    source = Path(path)
    fmt = source.suffix.lstrip(".").lower()
    text = source.read_text(encoding="utf-8")
    if fmt == "json":
        data = json.loads(text)
        meta, samples = data["meta"], data["samples"]
    elif fmt in ("csv", "tsv"):
        rigol = _read_rigol_csv(text)
        if rigol is not None:
            return rigol
        delimiter = "\t" if fmt == "tsv" else ","
        meta: dict[str, Any] = {"preamble": {}}
        body: list[str] = []
        for line in text.splitlines():
            if line.startswith("# "):
                key, _, value = line[2:].partition("=")
                if key in {f.name for f in Preamble.__dataclass_fields__.values()}:
                    meta["preamble"][key] = value
                elif key in _META_KEYS:
                    meta[key] = value
            else:
                body.append(line)
        reader = csv.DictReader(body, delimiter=delimiter)
        samples = [(float(row["time_s"]), float(row["voltage_v"])) for row in reader]
    else:
        raise ValueError(f"Unsupported waveform file: {source.name}")

    int_keys = {"format", "type", "points", "count"}
    pre = Preamble(
        **{
            k: int(float(v)) if k in int_keys else float(v)
            for k, v in meta.get("preamble", {}).items()
        }
    )
    return Waveform(
        channel=meta.get("channel", "CHANnel1"),
        mode=meta.get("mode", "NORMal"),
        fmt=meta.get("fmt", "BYTE"),
        times_s=[t for t, _ in samples],
        voltages_v=[v for _, v in samples],
        preamble=pre,
    )


def append_sample_record(path: str | Path, fmt: str, record: dict[str, Any]) -> Path:
    """Append one cursor-selected sample to a local csv/tsv/json file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fmt = fmt.lower()
    row = {key: record.get(key, "") for key in SAMPLE_FIELDS}

    if fmt == "json":
        rows = json.loads(target.read_text(encoding="utf-8")) if target.exists() else []
        if not isinstance(rows, list):
            rows = []
        rows.append(row)
        target.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return target
    if fmt not in ("csv", "tsv"):
        raise ValueError(f"Unsupported sample format: {fmt}")

    delimiter = "\t" if fmt == "tsv" else ","
    needs_header = not target.exists() or target.stat().st_size == 0
    with target.open("a", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=SAMPLE_FIELDS, delimiter=delimiter, lineterminator="\n")
        if needs_header:
            writer.writeheader()
        writer.writerow(row)
    return target
