"""RAW waveform capture with plan3 §5 step-1 preconditions."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .logic import LogicParams, infer_logic_params, samples_to_logic, write_logic_csv
from .uart_replay import sample_rate_ok
from .waveform import Waveform, read_waveform, write_waveform


@dataclass
class RawCapture:
    waveform: Waveform
    srate_hz: float
    mdepth: int
    acq_type: str
    points: int
    logic_params: LogicParams
    levels: list[int]
    ok: bool
    reasons: list[str] = field(default_factory=list)
    waveform_path: Path | None = None
    logic_path: Path | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reasons": list(self.reasons),
            "channel": self.waveform.channel,
            "mode": self.waveform.mode,
            "srate_hz": self.srate_hz,
            "mdepth": self.mdepth,
            "acq_type": self.acq_type,
            "points": self.points,
            "threshold": self.logic_params.as_dict(),
            "waveform": str(self.waveform_path or ""),
            "logic_csv": str(self.logic_path or ""),
        }


def _float_query(transport: Any, cmd: str) -> float:
    try:
        return float(transport.query(cmd))
    except (TypeError, ValueError):
        return 0.0


def capture_raw(transport: Any, *, channel: str = "CHANnel1", baudrate: int,
                points: int | None = None, fmt: str = "WORD",
                output_dir: str | Path | None = None, invert_logic: bool = False,
                restore_run: bool = True) -> RawCapture:
    """Freeze the scope, read RAW samples, infer logic levels, then resume RUN.

    ``:RUN`` is restored in a ``finally`` block so a failed check never leaves
    the instrument stopped.  When preconditions fail the returned object has
    ``ok=False`` with human-readable reasons; callers must treat that as
    ``INCONCLUSIVE`` rather than decoding the samples.
    """
    reasons: list[str] = []
    waveform: Waveform | None = None
    try:
        transport.write(":STOP")
        transport.write(":WAVeform:MODE RAW")
        waveform = read_waveform(transport, channel=channel, mode="RAW",
                                 fmt=fmt, points=points)
    finally:
        if restore_run:
            transport.write(":RUN")

    assert waveform is not None
    srate = _float_query(transport, ":ACQuire:SRATe?")
    mdepth = int(_float_query(transport, ":ACQuire:MDEPth?"))
    acq_type = str(transport.query(":ACQuire:TYPE?")).strip() or "NORM"
    n = len(waveform)

    if not sample_rate_ok(srate, baudrate):
        reasons.append(
            f"采样率 {srate:g} Hz 低于 16×波特率 ({16 * baudrate} Hz)"
        )
    if not acq_type.upper().startswith("NORM"):
        reasons.append(f"采集类型 {acq_type!r} 不适合解码（需要 NORMal）")
    if waveform.preamble.type != 2:
        reasons.append(f"波形前导码 type={waveform.preamble.type}，不是 RAW")
    if points is not None and n < points:
        reasons.append(f"只读到 {n} 点，少于请求的 {points} 点")
    if n == 0:
        reasons.append("波形为空")

    params = infer_logic_params(waveform.voltages_v, invert=invert_logic)
    levels = samples_to_logic(waveform.voltages_v, params)

    waveform_path = logic_path = None
    if output_dir is not None:
        root = Path(output_dir)
        waveform_path = write_waveform(waveform, root / "waveform_raw.csv")
        logic_path = write_logic_csv(waveform, levels, root / "logic.csv")

    return RawCapture(
        waveform=waveform, srate_hz=srate, mdepth=mdepth, acq_type=acq_type,
        points=n, logic_params=params, levels=levels, ok=not reasons,
        reasons=reasons, waveform_path=waveform_path, logic_path=logic_path,
    )
