"""Serial-triggered evidence capture (doc/plan2.md step 15.3).

A single worker thread drains ``hit_q`` and serialises all device access via
the caller's lock (``ScopeService.lock``).

Two acquisition modes:

* ``freeze`` (default, correct): trigger conditions are applied at session
  start and the scope runs continuously.  On a hit the FIRST command is
  ``:STOP``, so the pre-trigger buffer still holds the log event.
      :STOP  ->  (BUS table)  ->  WAVeform  ->  DISPlay
* ``rearm`` (legacy): configure + ``:SINGle`` after the hit.  This captures a
  *later* trigger event and has no causal time relation to the log line.

Never ``:RUN`` after freezing (that would refresh the memory), and never send
compound ``;`` commands (verified to corrupt responses on the DHO924S).  The
waveform is the primary evidence; the screenshot is auxiliary.
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .clock import Clock, mono_ns
from .correlate import HitEvent, SessionStore, make_event_id
from .models import TriggerConfig
from .png_meta import inject_text
from .rules import RuleHit
from .screenshot import capture_image
from .trigger import TriggerController
from .waveform import read_waveform


@dataclass
class CaptureDeps:
    transport: Any
    lock: threading.RLock
    store: SessionStore
    clock: Clock
    trigger_cfg: TriggerConfig
    fmt: str = "PNG"
    png_metadata: bool = True
    freeze_before_capture: bool = True
    #: "freeze" (default) pre-arms at session start and stops on hit;
    #: "rearm" is the legacy post-hit :SINGle behaviour.
    capture_mode: str = "freeze"
    record_frames: int = 5
    record_interval_ms: int = 200
    waveform_channels: tuple[str, ...] = ("CHANnel1",)
    waveform_mode: str = "RAW"
    waveform_points: int = 20000
    waveform_format: str = "WORD"
    # optional hooks (injected by stage 16 / scope service)
    apply_bus: Callable[[], None] | None = None
    query_bus: Callable[[], list[Any]] | None = None
    locate: Callable[[list[str], list[Any], dict[str, Any]], Any] | None = None
    recent_lines: Callable[[int], list[Any]] | None = None
    cross_check: Callable[[dict[str, Any]], str] | None = None
    acquire_scope: Callable[[], bool] | None = None
    release_scope: Callable[[], None] | None = None
    #: freeze mode only: re-arm + ``:RUN`` AFTER the evidence is on disk, so
    #: the next hit stops a fresh memory.  Returns the SCPI commands issued.
    resume_scope: Callable[[], list[str]] | None = None
    # injectable for unit tests / timing tests
    capture_png: Callable[[Any, str], bytes] | None = None
    read_wave: Callable[..., Any] | None = None
    sleep: Callable[[float], None] | None = None


class CaptureWorker:
    """Consume one hit at a time; produce waveform + image + sealed event."""

    def __init__(self, deps: CaptureDeps):
        self.deps = deps
        self._seq = 0
        self._lock = threading.Lock()

    # ----- public ----------------------------------------------------
    def handle_lines(self, lines: list[Any], hits_by_line: dict[int, list[RuleHit]]) -> list[HitEvent]:
        events: list[HitEvent] = []
        for line in lines:
            for hit in hits_by_line.get(line.seq, []):
                ev = self.make_event(line, hit)
                self.handle(ev)
                events.append(ev)
        return events

    def make_event(self, line: Any, hit: RuleHit) -> HitEvent:
        with self._lock:
            self._seq += 1
            seq = self._seq
        return HitEvent(
            event_id=make_event_id(self.deps.clock, seq),
            line=line,
            hit=hit,
            created_ns=mono_ns(),
            seq=seq,
            line_no=line.seq,
        )

    def handle(self, ev: HitEvent) -> None:
        d = self.deps
        with d.lock:
            acquired = d.acquire_scope() if d.acquire_scope else True
            if not acquired:
                ev.error = "scope_busy"
                self.deps.store.append(ev)
                return
            try:
                self._capture(ev)
            except Exception as exc:  # noqa: BLE001 - record, never crash the worker
                ev.error = f"{type(exc).__name__}: {exc}"
            finally:
                # Freeze halts the scope.  The memory must be released even
                # when reading an artefact fails half-way: a scope left in
                # STOP would make the next hit file the *same* frozen screen
                # under a new event_id -- worse than a miss, because it looks
                # like valid evidence.
                if ev.capture_mode == "freeze" and d.resume_scope is not None:
                    try:
                        ev.commands.extend(d.resume_scope() or [])
                        ev.scope["resumed"] = True
                    except Exception as exc:  # noqa: BLE001 - artefacts are safe
                        ev.scope["resumed"] = False
                        ev.scope["resume_error"] = f"{type(exc).__name__}: {exc}"
                if d.release_scope:
                    d.release_scope()
            # Seal + append only after all fields are final, then mirror the
            # chain fields back onto the event for in-process consumers.
            rec = self.deps.store.append(ev)
            ev.prev_hash = rec["prev_hash"]
            ev.digest = rec["digest"]

    # ----- internals -------------------------------------------------
    def _capture(self, ev: HitEvent) -> None:
        d = self.deps
        action = ev.hit.action or "trigger_capture"
        # ``freeze_before_capture=False`` is a legacy alias for rearm.
        mode = "rearm" if not d.freeze_before_capture else (d.capture_mode or "freeze")
        if mode not in ("freeze", "rearm"):
            mode = "freeze"
        ev.capture_mode = mode
        ctrl = TriggerController(d.transport, poll_interval_ms=d.trigger_cfg.poll_interval_ms)

        if mode == "freeze":
            # Trigger conditions are configured at session start and the scope
            # has been acquiring continuously.  Freeze FIRST: the pre-trigger
            # buffer then still holds the moment the log line was emitted.
            # Re-configuring / re-arming here would be too late and would
            # capture a *later*, unrelated trigger event.
            ctrl.stop()
            ev.commands.append(":STOP")
            ev.trigger_status = "STOP"
            ev.scope = self._scope_snapshot()
            ev.scope["freeze"] = "immediate_on_hit"
        else:
            cfg = self._trigger_cfg_for(ev)
            ev.commands.extend(ctrl.apply(cfg))
            ev.trigger_status = ctrl.arm_and_wait(timeout_ms=cfg.timeout_ms)
            ev.scope = self._scope_snapshot()
            ev.scope["freeze"] = "rearm_after_hit"

        # Only trigger_capture produces the full evidence set (waveform data
        # + BUS table + cross-check).  ``capture`` is a lightweight screenshot.
        full_evidence = action == "trigger_capture"
        table: list[Any] = []
        if full_evidence:
            if d.apply_bus is not None:
                d.apply_bus()
            if d.query_bus is not None:
                table = d.query_bus()
                self._save_bus_table(ev, table)
            if d.locate is not None and table:
                ctx = {
                    "line_mono_ns": ev.line.mono_ns,
                    "trigger_mono_ns": ev.created_ns,
                    "lines": d.recent_lines(3) if d.recent_lines else [ev.line],
                }
                match = d.locate([ln.text for ln in ctx["lines"]], table, ctx)
                if match is not None:
                    ev.t_trig_rel_us = getattr(match, "t_s", 0.0) * 1e6
                    ev.align_method = "bus"
                    ev.align_error_us = 1e6 / float(ev.scope.get("srate") or 1e7)
                else:
                    ev.align_method = "causal"
                    ev.align_error_us = None

            self._capture_waveform(ev)

            if d.cross_check is not None:
                try:
                    ev.cross_check = d.cross_check({
                        "event": ev, "table": table, "scope": ev.scope,
                    })
                except Exception:  # noqa: BLE001
                    ev.cross_check = "skipped"

        if action == "record_screen":
            self._record_frames(ev)
        else:
            self._capture_image(ev)
        # NOTE: resuming the acquisition happens in ``handle()``'s ``finally``
        # so it also runs when one of the reads above raises.

    def _record_frames(self, ev: HitEvent) -> None:
        """``record_screen``: a burst of screenshots after freezing.

        Each frame is self-describing (event_id + frame index) and hashed, so
        the evidence chain covers the whole burst, not just the first image.
        """
        d = self.deps
        shot = d.capture_png or capture_image
        sleep = d.sleep or time.sleep
        images = d.store.dir / "images"
        images.mkdir(parents=True, exist_ok=True)
        for i in range(max(1, int(d.record_frames))):
            if i and d.record_interval_ms > 0:
                sleep(d.record_interval_ms / 1000.0)
            png = shot(d.transport, d.fmt)
            if d.png_metadata:
                png = inject_text(png, "event_id", ev.event_id)
                png = inject_text(png, "frame", str(i))
            name = f"{ev.event_id}_f{i:03d}.png"
            (images / name).write_bytes(png)
            ev.frames.append(f"images/{name}")
            ev.frame_sha256s.append(hashlib.sha256(png).hexdigest())
        if ev.frames:
            ev.image = ev.frames[0]          # primary image for report / verify
            ev.image_sha256 = ev.frame_sha256s[0]

    def _trigger_cfg_for(self, ev: HitEvent) -> TriggerConfig:
        base = self.deps.trigger_cfg
        params = ev.hit.params
        return TriggerConfig(
            type=base.type,
            mode=base.mode,
            source=str(params.get("source", base.source)),
            slope=str(params.get("slope", base.slope)),
            level=float(params.get("level", base.level)),
            sweep="SINGle",
            poll_interval_ms=int(params.get("poll_interval_ms", base.poll_interval_ms)),
            timeout_ms=int(params.get("timeout_ms", base.timeout_ms)),
        )

    def _scope_snapshot(self) -> dict[str, Any]:
        q = self.deps.transport.query
        snap: dict[str, Any] = {}
        for key, cmd in (
            ("srate", ":ACQuire:SRATe?"),
            ("mdepth", ":ACQuire:MDEPth?"),
            ("timebase_s_div", ":TIMebase:MAIN:SCALe?"),
            ("trig_pos", ":TRIGger:POSition?"),
        ):
            try:
                snap[key] = float(q(cmd))
            except Exception:  # noqa: BLE001 - optional metadata
                snap[key] = None
        try:
            pre = q(":WAVeform:PREamble?")
            nums = [float(p) for p in pre.split(",")]
            if len(nums) == 10:
                snap["preamble"] = {
                    "xorigin": nums[4], "xincrement": nums[5], "xreference": nums[6],
                    "yincrement": nums[7], "yorigin": nums[8], "yreference": nums[9],
                }
        except Exception:  # noqa: BLE001
            pass
        return snap

    def _capture_waveform(self, ev: HitEvent) -> None:
        d = self.deps
        reader = d.read_wave or read_waveform
        first: Any = None
        for channel in d.waveform_channels:
            wf = reader(
                d.transport, channel=channel, mode=d.waveform_mode,
                fmt=d.waveform_format, points=d.waveform_points,
            )
            if first is None:
                first = wf
            header = (
                f"# event_id={ev.event_id}  srate={ev.scope.get('srate')}  "
                f"xorigin={wf.preamble.xorigin!r}  xincrement={wf.preamble.xincrement!r}\n"
                f"# channels={','.join(d.waveform_channels)}  "
                f"trigger_status={ev.trigger_status}\n"
            )
            body = "t_s,voltage_v\n" + "\n".join(
                f"{t:.12g},{v:.9g}" for t, v in zip(wf.times_s, wf.voltages_v)
            ) + "\n"
            payload = (header + body).encode("utf-8")
            name = f"{ev.event_id}_{channel.replace('CHANnel', 'CH')}.csv"
            path = d.store.dir / "waveforms" / name
            path.write_bytes(payload)
            if ev.waveform == "":
                ev.waveform = f"waveforms/{name}"
                ev.waveform_sha256 = hashlib.sha256(payload).hexdigest()
                ev.waveform_points = len(wf.voltages_v)

    def _save_bus_table(self, ev: HitEvent, table: list[Any]) -> None:
        import json

        name = f"{ev.event_id}.json"
        path = self.deps.store.dir / "bus" / name
        rows = [
            {"t_s": getattr(e, "t_s", None), "value": getattr(e, "value", None)}
            for e in table
        ]
        path.write_text(json.dumps(rows), encoding="utf-8")
        ev.scope["bus_table"] = f"bus/{name}"

    def _capture_image(self, ev: HitEvent) -> None:
        d = self.deps
        shot = d.capture_png or capture_image
        png = shot(d.transport, d.fmt)
        if d.png_metadata and d.fmt.upper() == "PNG":
            png = inject_text(png, "event_id", ev.event_id)
            png = inject_text(png, "line_no", str(ev.line_no))
            png = inject_text(png, "waveform_sha256", ev.waveform_sha256)
            png = inject_text(png, "align", ev.align_method)
        name = f"{ev.event_id}.{d.fmt.lower()}"
        path = d.store.dir / "images" / name
        path.write_bytes(png)
        ev.image = f"images/{name}"
        ev.image_sha256 = hashlib.sha256(png).hexdigest()
