"""Voltage-samples to logic-level conversion (plan3 §6.2).

The threshold is derived from the captured signal itself: plan2's real UART
signal on CH3 was only ~30 mV, so a hard-coded 1.65 V would decode nothing.
Hysteresis keeps noise near the threshold from producing extra transitions.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .waveform import Waveform


@dataclass(frozen=True)
class LogicParams:
    low_v: float
    high_v: float
    threshold_v: float
    hysteresis_v: float
    invert: bool = False

    def as_dict(self) -> dict[str, float | bool]:
        return {
            "low_v": self.low_v,
            "high_v": self.high_v,
            "threshold_v": self.threshold_v,
            "hysteresis_v": self.hysteresis_v,
            "invert": self.invert,
        }


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    pos = (len(ordered) - 1) * fraction
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def infer_logic_params(samples: list[float], *, invert: bool = False,
                       hysteresis_fraction: float = 0.1) -> LogicParams:
    """Derive threshold and hysteresis from the 5th/95th percentiles."""
    finite = [v for v in samples if v == v and abs(v) != float("inf")]
    if not finite:
        return LogicParams(0.0, 0.0, 0.0, 0.0, invert)
    low = _percentile(finite, 0.05)
    high = _percentile(finite, 0.95)
    threshold = (high + low) / 2.0
    hysteresis = max(abs(high - low) * max(0.0, hysteresis_fraction), 1e-12)
    return LogicParams(low, high, threshold, hysteresis, invert)


def samples_to_logic(samples: list[float], params: LogicParams) -> list[int]:
    """Apply the hysteresis rule; outside the band, hold the previous level."""
    levels: list[int] = []
    current = 1 if (samples[0] if samples else 0.0) >= params.threshold_v else 0
    upper = params.threshold_v + params.hysteresis_v
    lower = params.threshold_v - params.hysteresis_v
    for value in samples:
        if value >= upper:
            current = 1
        elif value <= lower:
            current = 0
        levels.append(current ^ int(params.invert))
    return levels


def export_logic_csv(wf: Waveform, levels: list[int]) -> str:
    lines = ["# t_s,logic", "index,time_s,logic"]
    for i, (t, level) in enumerate(zip(wf.times_s, levels)):
        lines.append(f"{i},{t:.12g},{level}")
    return "\n".join(lines) + "\n"


def write_logic_csv(wf: Waveform, levels: list[int], path: str | Path) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(export_logic_csv(wf, levels), encoding="utf-8")
    return target
