"""Clock offset calibration (doc/plan2.md step 17).

Honest ceiling: without a hardware anchor this is only ±5–30 ms because the
scope has no readable RTC and PC polling/latency dominates.  The RTT number
is NOT an offset — it is an uncertainty budget item.  Only the GPIO electrical
anchor yields a usable ``d_sys`` (log line -> trigger delay).
"""

from __future__ import annotations

import json
import statistics
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from .clock import Clock


class CalTransport(Protocol):
    def query(self, cmd: str, *, strip: bool = True) -> str: ...


@dataclass
class Calibration:
    method: str
    uncertainty_s: float
    samples: int
    fingerprints: dict[str, Any] = field(default_factory=dict)
    d_sys_us_median: float | None = None
    rtt_ns_median: int | None = None
    valid_until: str = ""
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def calibrate_rtt(transport: CalTransport, clock: Clock, samples: int = 20) -> Calibration:
    """Measure SCPI round-trip time; median is an error budget, NOT an offset."""
    rtts: list[int] = []
    for _ in range(max(1, samples)):
        t0 = clock.mono()
        transport.query("*IDN?")
        rtts.append(clock.mono() - t0)
    rtts.sort()
    median = rtts[len(rtts) // 2]
    return Calibration(
        method="rtt",
        rtt_ns_median=median,
        uncertainty_s=median / 2e9,
        samples=samples,
        note="SCPI link only; serial latency_timer must be added separately. "
             "This is an uncertainty budget, NOT a clock offset.",
    )


def calibrate_gpio_anchor(
    deltas_s: list[float],
    fingerprints: dict[str, Any] | None = None,
    valid_hours: float = 24.0,
) -> Calibration:
    """Build a calibration from measured (log line -> trigger) delays.

    ``deltas_s`` comes from firmware flipping a GPIO at the same instant it
    prints a SYNC line, with the GPIO wired to the trigger channel.  Each
    sample is ``t_trigger - t_log_line`` on a common time base.
    """
    if not deltas_s:
        raise ValueError("deltas_s must not be empty")
    ordered = sorted(deltas_s)
    median = statistics.median(ordered)
    valid_until = (
        datetime.now(timezone.utc) + timedelta(hours=valid_hours)
    ).isoformat()
    fp = dict(fingerprints or {})
    return Calibration(
        method="gpio_anchor",
        d_sys_us_median=median * 1e6,
        uncertainty_s=3e-3,  # dominated by trigger poll granularity
        samples=len(ordered),
        fingerprints=fp,
        valid_until=valid_until,
        note="Uncertainty dominated by trigger polling; re-calibrate after "
             "USB port / driver / baud / firmware change.",
    )


def fingerprint_matches(cal: Calibration, current: dict[str, Any]) -> bool:
    """Return False if any bound fingerprint attribute changed."""
    return all(cal.fingerprints.get(k) == v for k, v in current.items())


def is_valid(cal: Calibration, current: dict[str, Any] | None = None,
             now: datetime | None = None) -> bool:
    if now is None:
        now = datetime.now(timezone.utc)
    if cal.valid_until:
        try:
            if now > datetime.fromisoformat(cal.valid_until):
                return False
        except ValueError:
            return False
    if current is not None and not fingerprint_matches(cal, current):
        return False
    return True


def save_calibration(cal: Calibration, path: str | Path) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cal.as_dict(), ensure_ascii=False, indent=2), encoding="utf-8")


def load_calibration(path: str | Path) -> Calibration:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return Calibration(**data)
