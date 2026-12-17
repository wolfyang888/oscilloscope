"""Shared fake transport for trigger/record/server tests (no hardware)."""

from __future__ import annotations

import math
from typing import Any

from dho_capture.utils.ieee488 import build_binary_block

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 96 + b"IEND\xaeB`\x82"

_DEFAULT_STATE = {
    ":TRIGGER:MODE?": "EDGE",
    ":TRIGGER:EDGE:SOURCE?": "CHAN1",
    ":TRIGGER:EDGE:SLOPE?": "NEG",
    ":TRIGGER:EDGE:LEVEL?": "1.480000E+1",
    ":TRIGGER:SWEEP?": "AUTO",
    ":TRIGGER:STATUS?": "AUTO",
    ":RECORD:WRECORD:ENABLE?": "0",
    ":RECORD:WRECORD:FRAMES?": "30",
    ":RECORD:WRECORD:FMAX?": "30",
    ":RECORD:WRECORD:FINTERVAL?": "1.000000E-8",
    ":RECORD:WRECORD:OPERATE?": "STOP",
    ":WAVEFORM:PREAMBLE?": "1,2,1000,1,1.000000E-8,0,0,1.000000E-3,0,32768",
    ":ACQUIRE:SRATE?": "6.250000E+6",
    ":ACQUIRE:MDEPTH?": "1.0000E+06",
    ":TIMEBASE:MAIN:SCALE?": "1.000000E-2",
    ":WAVEFORM:MODE?": "NORM",
    ":WAVEFORM:POINTS?": "1000",
    ":WAVEFORM:FORMAT?": "WORD",
}


class FakeScope:
    """Minimal SCPI responder: records writes, answers known queries."""

    resource_name = "FAKE::SCOPE::INSTR"

    def __init__(self, idn: str = "RIGOL TECHNOLOGIES,DHO924S,DS1A0000001,00.01.04"):
        self.idn = idn
        self.writes: list[str] = []
        self.state: dict[str, str] = dict(_DEFAULT_STATE)
        self.status_queue: list[str] = []
        self.streams: list[bytes] = []
        self.closed = False
        self.waveform_points = 1000

    # ----- lifecycle --------------------------------------------------
    def connect(self, resource: str = "") -> None:  # pragma: no cover - trivial
        return None

    def close(self) -> None:
        self.closed = True

    # ----- SCPI -------------------------------------------------------
    def write(self, cmd: str) -> None:
        self.writes.append(cmd)
        upper = cmd.strip().upper()
        # Reflect a few writes so read-back assertions are meaningful.
        if upper.startswith(":TRIGGER:EDGE:LEVEL "):
            self.state[":TRIGGER:EDGE:LEVEL?"] = cmd.split(maxsplit=1)[1]
        elif upper.startswith(":TRIGGER:EDGE:SLOPE "):
            self.state[":TRIGGER:EDGE:SLOPE?"] = cmd.split(maxsplit=1)[1]
        elif upper.startswith(":TRIGGER:EDGE:SOURCE "):
            self.state[":TRIGGER:EDGE:SOURCE?"] = cmd.split(maxsplit=1)[1]
        elif upper.startswith(":TRIGGER:SWEEP "):
            self.state[":TRIGGER:SWEEP?"] = cmd.split(maxsplit=1)[1]
        elif upper == ":SINGLE":
            self.state[":TRIGGER:SWEEP?"] = "SING"
            self.state[":TRIGGER:STATUS?"] = "WAIT"
        elif upper.startswith(":WAVEFORM:POINTS "):
            self.waveform_points = int(cmd.split(maxsplit=1)[1])
            self.state[":WAVEFORM:POINTS?"] = str(self.waveform_points)
        elif upper.startswith(":WAVEFORM:MODE "):
            self.state[":WAVEFORM:MODE?"] = cmd.split(maxsplit=1)[1]
        elif upper.startswith(":WAVEFORM:FORMAT "):
            self.state[":WAVEFORM:FORMAT?"] = cmd.split(maxsplit=1)[1]
        elif upper.startswith(":TIMEBASE:MAIN:SCALE "):
            scale = float(cmd.split(maxsplit=1)[1])
            self.state[":TIMEBASE:MAIN:SCALE?"] = f"{scale:.6E}"
            self.state[":ACQUIRE:SRATE?"] = f"{62500.0 / scale:.6E}"

    def query(self, cmd: str, *, strip: bool = True) -> str:
        upper = " ".join(cmd.strip().upper().split())
        if upper == "*IDN?":
            return self.idn
        if upper == ":TRIGGER:STATUS?" and self.status_queue:
            # Consume queued statuses; the last one repeats forever.
            value = self.status_queue.pop(0) if len(self.status_queue) > 1 else self.status_queue[0]
            self.state[upper] = value
            return value
        if upper in self.state:
            return self.state[upper]
        return "\n" if strip else "\n"

    def query_binary(self, cmd: str) -> bytes:
        if self.streams:
            return self.streams.pop(0)
        if "WAVEFORM:DATA" in cmd.upper():
            codes = [
                int(32768 + 1000 * math.sin(i / 20))
                for i in range(self.waveform_points)
            ]
            if self.state.get(":WAVEFORM:FORMAT?", "WORD").upper() == "BYTE":
                payload = bytes(c & 0xFF for c in codes)
            else:
                payload = b"".join(c.to_bytes(2, "little") for c in codes)
            return build_binary_block(payload)
        return build_binary_block(PNG_BYTES)

    # ----- helpers ----------------------------------------------------
    def set_status_sequence(self, *statuses: str) -> None:
        self.state[":TRIGGER:STATUS?"] = statuses[0]
        self.status_queue = list(statuses)

    def wrote(self, needle: str) -> bool:
        return any(needle.upper() in w.upper() for w in self.writes)

    def as_dict(self) -> dict[str, Any]:  # pragma: no cover - debug helper
        return {"writes": self.writes, "state": self.state}
