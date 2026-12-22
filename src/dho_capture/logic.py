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


def _logic_modes(finite: list[float], bins: int = 256) -> list[tuple[float, float]]:
    """Locate dominant DC levels as (centre_voltage, weight) pairs."""
    low_v, high_v = min(finite), max(finite)
    if high_v <= low_v:
        return [(low_v, float(len(finite)))]
    step = (high_v - low_v) / bins
    hist = [0.0] * bins
    for value in finite:
        hist[min(bins - 1, int((value - low_v) / step))] += 1.0
    smooth = [
        (hist[max(0, i - 1)] + hist[i] + hist[min(bins - 1, i + 1)]) / 3.0
        for i in range(bins)
    ]
    cutoff = max(0.5, 0.01 * len(finite))
    groups: list[list[int]] = []
    current: list[int] = []
    for i, count in enumerate(smooth):
        if count >= cutoff:
            current.append(i)
        elif current:
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    raw: list[tuple[float, float]] = []
    for group in groups:
        weight = sum(smooth[i] for i in group)
        centre = sum((low_v + (i + 0.5) * step) * smooth[i] for i in group) / weight
        raw.append((centre, weight))
    # Merge spurious sub-peaks belonging to the same noisy DC level.
    min_sep = 0.10 * (high_v - low_v)
    merged: list[tuple[float, float]] = []
    for centre, weight in raw:
        if merged and abs(centre - merged[-1][0]) < min_sep:
            prev_c, prev_w = merged[-1]
            merged[-1] = ((prev_c * prev_w + centre * weight) / (prev_w + weight),
                          prev_w + weight)
        else:
            merged.append((centre, weight))
    return merged


def _transition_count(samples: list[float], low_v: float, high_v: float,
                      hysteresis_fraction: float) -> int:
    threshold = (low_v + high_v) / 2.0
    hysteresis = max(abs(high_v - low_v) * max(0.0, hysteresis_fraction), 1e-12)
    current = 1 if samples[0] >= threshold else 0
    upper, lower = threshold + hysteresis, threshold - hysteresis
    count = 0
    for value in samples:
        if value >= upper:
            next_level = 1
        elif value <= lower:
            next_level = 0
        else:
            next_level = current
        if next_level != current:
            count += 1
        current = next_level
    return count


def infer_logic_params(samples: list[float], *, invert: bool = False,
                       hysteresis_fraction: float = 0.1) -> LogicParams:
    """Derive threshold and hysteresis from the captured signal's own levels.

    A 5th/95th percentile split fails when the idle level dominates and the
    data burst sits between two lower levels (real DHO924S LSULC capture:
    ~46.6 V idle, ~21.7 V burst high, ~11.3 V burst low).  Instead, locate
    dominant DC levels from the histogram and pick the adjacent pair whose
    threshold produces the most clean logic transitions; fall back to
    percentiles when the signal has no distinct modes.
    """
    finite = [v for v in samples if v == v and abs(v) != float("inf")]
    if not finite:
        return LogicParams(0.0, 0.0, 0.0, 0.0, invert)
    modes = _logic_modes(finite)
    if len(modes) >= 2:
        scored = [
            (_transition_count(finite, modes[i][0], modes[i + 1][0],
                               hysteresis_fraction), i)
            for i in range(len(modes) - 1)
        ]
        transitions, index = max(scored)
        if transitions > 0:
            low, high = modes[index][0], modes[index + 1][0]
            threshold = (high + low) / 2.0
            hysteresis = max(abs(high - low) * max(0.0, hysteresis_fraction), 1e-12)
            return LogicParams(low, high, threshold, hysteresis, invert)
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
