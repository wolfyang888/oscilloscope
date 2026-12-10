"""Hit event model, event-id generation and session storage (doc/plan2.md 15.2)."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .clock import Clock, mono_ns
from .evidence import EvidenceChain
from .rules import RuleHit
from .serial_link import LogLine


@dataclass
class HitEvent:
    event_id: str
    line: LogLine
    hit: RuleHit
    created_ns: int
    type: str = "hit"
    seq: int = 0
    wall: str = ""
    line_no: int = 0
    # --- populated by CaptureWorker ---
    waveform: str = ""
    waveform_sha256: str = ""
    waveform_points: int = 0
    image: str = ""
    image_sha256: str = ""
    #: freeze = immediate :STOP on hit; rearm = legacy :SINGle after hit.
    capture_mode: str = ""
    #: record_screen action: relative paths of the captured frames.
    frames: list[str] = field(default_factory=list)
    frame_sha256s: list[str] = field(default_factory=list)
    trigger_status: str = ""
    t_trig_rel_us: float | None = None
    align_method: str = "causal"
    align_error_us: float | None = None
    cross_check: str = ""
    scope: dict[str, Any] = field(default_factory=dict)
    commands: list[str] = field(default_factory=list)
    error: str = ""
    # --- evidence chain ---
    prev_hash: str = ""
    digest: str = ""

    def as_record(self) -> dict[str, Any]:
        rec = asdict(self)
        rec["line"] = asdict(self.line)
        rec["hit"] = asdict(self.hit)
        return rec


def make_event_id(clock: Clock, seq: int) -> str:
    """``EVT-<yyyymmddTHHMMSS>-<seq:04d>-<hash4>``."""
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime())
    digest = hashlib.sha1(f"{seq}-{mono_ns()}".encode()).hexdigest()[:4]
    return f"EVT-{stamp}-{seq:04d}-{digest}"


class SessionStore:
    """Owns one ``captures/sessions/<sid>/`` tree and its evidence chain."""

    def __init__(self, root: str | Path, sid: str, clock: Clock):
        self.dir = Path(root) / sid
        self.clock = clock
        self.dir.mkdir(parents=True, exist_ok=True)
        for sub in ("logs", "images", "waveforms", "bus"):
            (self.dir / sub).mkdir(parents=True, exist_ok=True)
        self.events_path = self.dir / "events.jsonl"
        self.chain = EvidenceChain(self.events_path)
        import threading
        self._append_lock = threading.Lock()

    def append(self, event: HitEvent | dict[str, Any]) -> dict[str, Any]:
        rec = event.as_record() if isinstance(event, HitEvent) else dict(event)
        rec.setdefault("mono_ns", mono_ns())
        rec.setdefault("wall", self.clock.wall_iso(rec["mono_ns"]))
        with self._append_lock:
            return self.chain.append(rec)

    def append_many(self, events: list[HitEvent]) -> None:
        for ev in events:
            self.append(ev)

    def records(self) -> list[dict[str, Any]]:
        return EvidenceChain.load(self.events_path)

    def write_session_json(self, data: dict[str, Any]) -> None:
        path = self.dir / "session.json"
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
