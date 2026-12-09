"""Trigger control: configure edge trigger, arm single sweep, force, wait.

SCPI surface verified on a DHO924S (firmware 00.01.04):

    :TRIGger:MODE?              -> EDGE
    :TRIGger:EDGE:SOURce?       -> CHAN1      (writable as CHANnel1)
    :TRIGger:EDGE:SLOPe?        -> NEG        (writable as NEGative/POSitive)
    :TRIGger:EDGE:LEVel?        -> 1.480000E+1
    :TRIGger:SWEep?             -> AUTO | NORM | SING
    :TRIGger:STATus?            -> AUTO | WAIT | RUN | TD | STOP
    :SINGle  -> SWEep becomes SING and status becomes WAIT
    :TFORce  -> single sweep completes, status becomes STOP
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from .errors import TriggerTimeoutError
from .models import TriggerConfig

VALID_SWEEPS = ("AUTO", "NORMal", "SINGle")
VALID_SLOPES = ("POSitive", "NEGative", "RFALl")
#: ``TD`` = triggered; ``WAIT``/``RUN`` = armed and waiting; ``STOP`` = halted.
TRIGGERED_STATUS = "TD"
IDLE_STATUSES = ("WAIT", "RUN", "AUTO")


class ScpiTransport(Protocol):
    def write(self, cmd: str) -> None: ...
    def query(self, cmd: str, *, strip: bool = True) -> str: ...


@dataclass
class TriggerState:
    """Snapshot of the trigger subsystem."""

    mode: str = ""
    source: str = ""
    slope: str = ""
    level: float = 0.0
    sweep: str = ""
    status: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "source": self.source,
            "slope": self.slope,
            "level_v": self.level,
            "sweep": self.sweep,
            "status": self.status,
        }


def _as_float(value: str, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class TriggerController:
    """Configure and wait on the oscilloscope trigger."""

    def __init__(self, transport: ScpiTransport, poll_interval_ms: int = 50):
        self.transport = transport
        self.poll_interval_ms = max(10, poll_interval_ms)

    # ----- state ------------------------------------------------------
    def status(self) -> str:
        return self.transport.query(":TRIGger:STATus?").upper()

    def read_state(self) -> TriggerState:
        return TriggerState(
            mode=self.transport.query(":TRIGger:MODE?"),
            source=self.transport.query(":TRIGger:EDGE:SOURce?"),
            slope=self.transport.query(":TRIGger:EDGE:SLOPe?"),
            level=_as_float(self.transport.query(":TRIGger:EDGE:LEVel?")),
            sweep=self.transport.query(":TRIGger:SWEep?"),
            status=self.status(),
        )

    # ----- configuration ----------------------------------------------
    def apply(self, cfg: TriggerConfig) -> list[str]:
        """Write mode/source/slope/level/sweep. Returns the commands sent."""
        source = cfg.source or "CHANnel1"
        slope = cfg.slope or "POSitive"
        sweep = cfg.sweep or "AUTO"
        cmds = [
            f":TRIGger:MODE {cfg.mode or cfg.type or 'EDGE'}",
            f":TRIGger:EDGE:SOURce {source}",
            f":TRIGger:EDGE:SLOPe {slope}",
            f":TRIGger:EDGE:LEVel {cfg.level:g}",
            f":TRIGger:SWEep {sweep}",
        ]
        for cmd in cmds:
            self.transport.write(cmd)
        return cmds

    # ----- run control ------------------------------------------------
    def run(self) -> None:
        self.transport.write(":RUN")

    def stop(self) -> None:
        self.transport.write(":STOP")

    def single(self) -> None:
        """Arm one acquisition (equivalent to ``:TRIGger:SWEep SINGle``)."""
        self.transport.write(":SINGle")

    def force(self) -> None:
        """Fire the trigger immediately (normal/single mode only)."""
        self.transport.write(":TFORce")

    # ----- waiting ----------------------------------------------------
    def wait_trigger(
        self,
        timeout_ms: int | None = None,
        on_poll: Callable[[str, float], None] | None = None,
    ) -> str:
        """Poll ``:TRIGger:STATus?`` until the scope has triggered.

        Returns the final status. In single-sweep mode the device reports
        ``STOP`` once the acquisition completes (verified with ``:TFORce``),
        so both ``TD`` and a settled ``STOP`` count as triggered.
        """
        timeout = (timeout_ms if timeout_ms is not None else 10000) / 1000.0
        deadline = time.monotonic() + timeout
        started = time.monotonic()
        last = ""
        saw_armed = False
        while True:
            last = self.status()
            elapsed = time.monotonic() - started
            if on_poll is not None:
                on_poll(last, elapsed)
            if last == TRIGGERED_STATUS:
                return last
            if last in IDLE_STATUSES:
                # WAIT (armed, pre-trigger) or RUN/AUTO (free running)
                saw_armed = True
            elif last == "STOP":
                if saw_armed:
                    # Single sweep that fired ends in STOP (verified via :TFORce).
                    return last
                raise TriggerTimeoutError(
                    "Scope is in STOP before any acquisition; "
                    "send :RUN or arm a single sweep first"
                )
            if time.monotonic() >= deadline:
                raise TriggerTimeoutError(
                    f"No trigger within {timeout:.1f}s (last status {last or 'unknown'}); "
                    "check source/slope/level, or use --force"
                )
            time.sleep(self.poll_interval_ms / 1000.0)

    def arm_and_wait(
        self,
        timeout_ms: int | None = None,
        on_poll: Callable[[str, float], None] | None = None,
    ) -> str:
        """Switch to single sweep, arm, then wait for the acquisition."""
        self.single()
        return self.wait_trigger(timeout_ms=timeout_ms, on_poll=on_poll)
