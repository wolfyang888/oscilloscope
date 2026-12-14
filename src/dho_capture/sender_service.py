"""Sender-side orchestration service shared by CLI and HTTP console.

plan3 §3.4 generalizes the old SerialSyncService to::

    SenderEndpoint -> LogSource -> RuleEngine -> CaptureWorker -> SessionStore

The default path is still serial + text logs, so every plan2 behavior and
public method is preserved.  ``SerialSyncService`` remains available as an
alias from :mod:`dho_capture.serial_service`.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .bus_decode import configure_rs232, locate_in_table, query_bus_table
from .capture_worker import CaptureDeps, CaptureWorker
from .clock import Clock, mono_ns
from .config import Config
from .correlate import SessionStore
from .endpoints import SenderEndpoint
from .log_source import Event, LogSource, create_log_source
from .models import TriggerConfig
from .report import write_report
from .rules import RuleEngine
from .sender_adapters import create_sender_endpoint
from .serial_link import LogLine, SerialReader
from .uart_replay import cross_check_three_way, sample_rate_ok
from .verify import write_report_artifacts

TransportFactory = Callable[[], tuple[Any, str]]


@dataclass
class SyncState:
    running: bool = False
    session: str = ""
    started_at: str = ""
    hits: int = 0
    captures: int = 0
    errors: int = 0
    last_error: str = ""


class SenderService:
    """Run a sender event-triggered evidence session in background threads."""

    def __init__(self, config: Config, factory: TransportFactory, *,
                 endpoint: SenderEndpoint | None = None,
                 log_source: LogSource | None = None,
                 serial_factory: Callable[..., Any] | None = None,
                 on_hit: Callable[[], Any] | None = None):
        self.config = config
        # plan4 §6.4: notify local recording when a sender rule fires.
        self.on_hit = on_hit
        self.factory = factory
        self.lock = threading.RLock()
        self.state = SyncState()
        self.clock = Clock()
        self.store: SessionStore | None = None
        self.reader: SerialReader | None = None
        self.endpoint = endpoint
        self.log_source = log_source
        self.serial_factory = serial_factory
        self.worker: CaptureWorker | None = None
        self._raw_q: queue.Queue | None = None
        self._hit_q: queue.Queue | None = None
        self._parse_thread: threading.Thread | None = None
        self._capture_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._transport: Any | None = None
        self._session_owner = False
        self.rule_engine: RuleEngine | None = None
        self._rules: list[dict[str, Any]] = []

    # ----- status -----------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self.lock:
            endpoint_status = self.endpoint.status() if self.endpoint else {}
            out: dict[str, Any] = {
                "ok": True, **self.state.__dict__,
                "serial": self.reader.stats() if self.reader else {},
                "endpoint": endpoint_status,
                "log_source": self.log_source.stats() if self.log_source else {},
                "raw_queue": self._raw_q.qsize() if self._raw_q else 0,
                "hit_queue": self._hit_q.qsize() if self._hit_q else 0,
                "rules": list(self._rules),
            }
            if self.store:
                out["events"] = len(self.store.records())
                out["session_dir"] = str(self.store.dir)
                out["report_url"] = f"/api/v1/serial/sync/sessions/{self.state.session}/report"
            return out

    # ----- rule config (Web UI driven) -------------------------------
    def set_rules(self, rules: list[dict[str, Any]]) -> dict[str, Any]:
        """Replace the active rule set at runtime (UI "apply rules" button)."""
        from .models import SerialRule

        parsed: list[SerialRule] = []
        for entry in rules:
            for required in ("name", "match", "pattern", "action"):
                if not entry.get(required):
                    return {"ok": False, "error": f"missing required field: {required}"}
            parsed.append(SerialRule(
                name=str(entry["name"]), match=str(entry["match"]),
                pattern=str(entry["pattern"]), action=str(entry["action"]),
                enabled=bool(entry.get("enabled", True)),
                cooldown_ms=int(entry.get("cooldown_ms", 2000)),
                case_sensitive=bool(entry.get("case_sensitive", True)),
                params=dict(entry.get("params") or {}),
            ))
        with self.lock:
            self._rules = [dict(r) for r in rules]
            if self.rule_engine is not None:
                self.rule_engine.rules = parsed
                # Recompile regexes after a runtime rule change, honouring
                # the case flag (RuleEngine owns the canonical logic).
                self.rule_engine._compiled = RuleEngine.compile_patterns(parsed)
                self.rule_engine.reset_cooldowns()
            else:
                self.rule_engine = RuleEngine(parsed, self.clock)
        return {"ok": True, "count": len(parsed), "rules": self._rules}

    def test_rule(self, pattern: str, match: str, sample: str,
                  params: dict[str, Any] | None = None,
                  case_sensitive: bool = True) -> dict[str, Any]:
        """Dry-run one rule against a sample line without capturing.

        Used by the Web UI "测试匹配" button so a rule can be verified without
        a scope, without a serial cable and without the command line.
        """
        from .models import SerialRule

        rule = SerialRule("test", match, pattern, "capture", cooldown_ms=0,
                          case_sensitive=case_sensitive, params=params or {})
        engine = RuleEngine([rule], self.clock)
        hits = engine.evaluate(sample)
        return {"ok": True, "matched": bool(hits),
                "case_sensitive": case_sensitive,
                "groups": list(hits[0].groups) if hits else []}

    # ----- lifecycle --------------------------------------------------
    def start(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        with self.lock:
            if self.state.running:
                return {"ok": False, "error": "serial sync already running"}
            cfg = self.config
            serial_cfg = cfg.serial
            sync = serial_cfg.sync
            import copy

            sid = str(payload.get("session") or f"session_{time.strftime('%Y%m%d_%H%M%S')}")
            # Allow UI to override the serial port / baud without editing TOML.
            port = str(payload.get("port") or serial_cfg.port)
            baud = int(payload.get("baudrate") or serial_cfg.baudrate)
            if payload.get("port") or payload.get("baudrate"):
                serial_cfg = copy.copy(serial_cfg)
                serial_cfg.port, serial_cfg.baudrate = port, baud
            # Allow UI to override the capture mode.  Copy so the live Config
            # object is never mutated by a Web request.
            mode = str(payload.get("capture_mode") or sync.capture_mode)
            if mode not in ("freeze", "rearm"):
                mode = "freeze"
            sync = copy.copy(sync)
            sync.capture_mode = mode
            if "resume_after_capture" in payload:
                sync.resume_after_capture = bool(payload["resume_after_capture"])

            self.store = SessionStore(sync.session_root, sid, self.clock)
            self.store.write_session_json({
                "sid": sid,
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "serial": {"port": port, "baudrate": baud},
                "config": {
                    "waveform_channels": sync.waveform_channels,
                    "align_bus": sync.align_bus,
                    "capture_mode": sync.capture_mode,
                    "prearm": sync.prearm,
                    "resume_after_capture": sync.resume_after_capture,
                },
            })
            # Genesis record of the evidence chain.
            self.store.append({
                "type": "session_start", "sid": sid,
                "serial": {"port": port, "baudrate": baud},
                "capture_mode": sync.capture_mode,
            })
            self._raw_q = queue.Queue(maxsize=sync.queue_max)
            self._hit_q = queue.Queue(maxsize=sync.hit_queue_max)
            self._stop.clear()

            rules = [r for r in self._rules] if self._rules else [
                {"name": r.name, "match": r.match, "pattern": r.pattern,
                 "action": r.action, "enabled": r.enabled,
                 "cooldown_ms": r.cooldown_ms,
                 "case_sensitive": r.case_sensitive, "params": r.params}
                for r in serial_cfg.rules
            ]
            if not rules:
                rules = [
                    {"name": r.name, "match": r.match, "pattern": r.pattern,
                     "action": r.action, "enabled": r.enabled,
                     "cooldown_ms": r.cooldown_ms,
                     "case_sensitive": r.case_sensitive, "params": r.params}
                    for r in self.config.sender.events.rules
                ]
            if not rules:
                return {"ok": False, "error": "no serial rules configured"}
            from .models import SerialRule
            parsed = [SerialRule(
                name=r["name"], match=r["match"], pattern=r["pattern"],
                action=r["action"], enabled=r.get("enabled", True),
                cooldown_ms=r.get("cooldown_ms", 2000),
                case_sensitive=bool(r.get("case_sensitive", True)),
                params=r.get("params") or {},
            ) for r in rules]
            self.rule_engine = RuleEngine(parsed, self.clock)

            # Connect the scope for evidence capture (may be USB or LAN).
            self._transport = None
            try:
                self._transport, desc = self.factory()
                self._transport.connect(desc)
                self._session_owner = True
            except Exception as exc:  # noqa: BLE001 - log-only mode still useful
                self._transport = None
                self._session_owner = False
                self.state.last_error = f"scope unavailable: {type(exc).__name__}: {exc}"

            # freeze mode: configure the trigger ONCE here and let the scope
            # acquire continuously.  Doing this *after* a rule hit is already
            # too late -- the log event has passed and the next trigger is a
            # different event.  :STOP on hit then preserves the pre-trigger
            # buffer that still contains the log moment.
            prearm_error = ""
            if (self._transport is not None and sync.capture_mode == "freeze"
                    and sync.prearm):
                try:
                    self._apply_trigger_and_run()
                except Exception as exc:  # noqa: BLE001
                    prearm_error = f"prearm failed: {type(exc).__name__}: {exc}"

            self.worker = CaptureWorker(self._build_deps(sync))

            # plan3: endpoint + log source instead of a hard-wired reader.
            if self.endpoint is None:
                self.endpoint = create_sender_endpoint(
                    self.config,
                    on_event=self._on_serial_event,
                    clock=self.clock,
                    serial_factory=self.serial_factory,
                )
            if self.log_source is None:
                self.log_source = create_log_source(self.config.sender,
                                                    endpoint=self.endpoint)
            if hasattr(self.endpoint, "reader"):
                self.reader = self.endpoint.reader
            self._parse_thread = threading.Thread(
                target=self._parse_loop, name="dho-sync-parse", daemon=True
            )
            self._capture_thread = threading.Thread(
                target=self._capture_loop, name="dho-sync-capture", daemon=True
            )
            self.state = SyncState(
                running=True, session=sid,
                started_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            )
            if prearm_error:
                self.state.last_error = prearm_error
            self.endpoint.open()
            self.log_source.open()
            self._parse_thread.start()
            self._capture_thread.start()
            return {"ok": True, "session": sid, "rules": len(parsed),
                    "scope": self._transport is not None,
                    "capture_mode": sync.capture_mode,
                    "prearm_error": prearm_error}

    def stop(self) -> dict[str, Any]:
        with self.lock:
            if not self.state.running:
                return {"ok": True, "running": False, "session": self.state.session}
            self._stop.set()
            if self.log_source:
                self.log_source.close()
            if self.endpoint:
                self.endpoint.close()
            elif self.reader:
                self.reader.stop()
            if self._parse_thread and self._parse_thread.is_alive():
                self._parse_thread.join(timeout=3)
            if self._capture_thread and self._capture_thread.is_alive():
                self._capture_thread.join(timeout=15)
            if self._transport is not None and self._session_owner:
                try:
                    self._transport.close()
                except Exception:  # noqa: BLE001
                    pass
                self._transport = None
            report = ""
            if self.store:
                write_report_artifacts(self.store)
                report = str(write_report(self.store))
            self.state.running = False
            result = {"ok": True, "running": False, "session": self.state.session,
                      "hits": self.state.hits, "captures": self.state.captures,
                      "report": report}
            return result

    # ----- internals --------------------------------------------------
    def _apply_trigger_and_run(self) -> list[str]:
        """Apply the configured trigger and put the scope back into RUN.

        Shared by session pre-arm and post-capture resume.  A ``SINGle`` sweep
        is coerced to ``AUTO``: in freeze mode the scope must keep refreshing,
        otherwise the screen would stay stuck on the last trigger and the next
        hit would again file a stale picture.
        """
        from .trigger import TriggerController

        t = self.config.trigger
        pre = TriggerConfig(
            type=t.type, mode=t.mode, source=t.source,
            slope=t.slope, level=t.level,
            sweep="AUTO" if str(t.sweep).upper().startswith("SING") else t.sweep,
            poll_interval_ms=t.poll_interval_ms,
            timeout_ms=t.timeout_ms,
        )
        ctrl = TriggerController(self._transport, poll_interval_ms=t.poll_interval_ms)
        cmds = list(ctrl.apply(pre))
        ctrl.run()
        cmds.append(":RUN")
        return cmds

    def _build_deps(self, sync: Any) -> CaptureDeps:
        align_bus = int(sync.align_bus or 0)
        deps = CaptureDeps(
            transport=self._transport,
            lock=self.lock,
            store=self.store,
            clock=self.clock,
            trigger_cfg=TriggerConfig(**{
                k: getattr(self.config.trigger, k)
                for k in ("type", "mode", "source", "slope", "level", "sweep",
                          "poll_interval_ms", "timeout_ms")
            }),
            fmt=self.config.capture.format,
            png_metadata=sync.png_metadata,
            freeze_before_capture=sync.freeze_before_capture,
            capture_mode=sync.capture_mode,
            record_frames=sync.record_frames,
            record_interval_ms=sync.record_interval_ms,
            waveform_channels=tuple(sync.waveform_channels),
            waveform_mode=sync.waveform_mode,
            waveform_points=sync.waveform_points,
            waveform_format=sync.waveform_format,
        )
        if self._transport is not None and align_bus > 0:
            def apply_bus():
                configure_rs232(
                    self._transport, bus=align_bus,
                    channel=sync.align_channel, baudrate=sync.align_baudrate,
                    threshold_v=sync.align_threshold_v,
                )
            def query_bus():
                return query_bus_table(self._transport, align_bus)
            deps.apply_bus = apply_bus
            deps.query_bus = query_bus
            deps.locate = lambda lines, table, ctx: locate_in_table(
                lines, table,
                line_mono_ns=ctx.get("line_mono_ns", 0),
                trigger_mono_ns=ctx.get("trigger_mono_ns", 0),
                tolerance_s=sync.tolerance_s,
            )
            deps.recent_lines = self._recent_lines
            deps.cross_check = self._cross_check
        deps.acquire_scope = lambda: self._transport is not None
        deps.release_scope = lambda: None
        effective = ("rearm" if not sync.freeze_before_capture
                     else (sync.capture_mode or "freeze"))
        if sync.resume_after_capture and effective == "freeze" and self._transport is not None:
            deps.resume_scope = self._apply_trigger_and_run
        return deps

    def _cross_check(self, ctx: dict[str, Any]) -> str:
        ev = ctx["event"]
        scope = ctx.get("scope", {})
        pre = scope.get("preamble") or {}
        wf_rel = ev.waveform
        if not wf_rel or not self.store:
            return "skipped"
        path = self.store.dir / wf_rel
        if not path.is_file():
            return "skipped"
        # Read the first waveform channel back for replay.
        times, volts = [], []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("#") or line.startswith("t_s"):
                continue
            parts = line.split(",")
            if len(parts) >= 2:
                try:
                    times.append(float(parts[0])); volts.append(float(parts[1]))
                except ValueError:
                    continue
        if not times:
            return "skipped"
        dt = float(pre.get("xincrement") or (times[1] - times[0] if len(times) > 1 else 0))
        srate = float(scope.get("srate") or 0)
        baud = int(self.config.serial.sync.align_baudrate)
        if not sample_rate_ok(srate, baud):
            return "skipped"
        from .uart_replay import decode_uart_stream
        replay = decode_uart_stream(
            volts, times[0], dt, baud, float(self.config.serial.sync.align_threshold_v)
        )
        return cross_check_three_way(
            ev.line.text, ctx.get("table", []), replay,
            t_bus=ev.t_trig_rel_us / 1e6 if ev.t_trig_rel_us is not None else None,
            t_replay=replay[0].t_s if replay else None,
            bit_time_s=1.0 / baud,
        )

    def _on_line(self, line: Any) -> None:
        try:
            self._raw_q.put_nowait(line)
        except queue.Full:
            if self.reader:
                self.reader.drop(1, "raw_queue_full")

    def _recent_lines(self, count: int | None = None) -> list[Any]:
        if self.endpoint is not None and hasattr(self.endpoint, "recent_lines"):
            return self.endpoint.recent_lines(count)
        if self.reader is not None:
            return self.reader.recent_lines(count)
        return []

    def _on_serial_event(self, event: dict[str, Any]) -> None:
        if self.store:
            self.store.append(event)

    def _as_log_line(self, event: Event) -> LogLine:
        """Adapt a unified event to the evidence-chain line shape."""
        return LogLine(
            seq=event.seq,
            mono_ns=event.ts or mono_ns(),
            text=event.text,
            port=str(event.meta.get("port", self.config.sender.mode)),
            truncated=bool(event.meta.get("truncated", False)),
        )

    def _parse_loop(self) -> None:
        assert self._hit_q is not None and self.log_source is not None
        for event in self.log_source.events():
            if self._stop.is_set():
                break
            if self.rule_engine is None:
                continue
            line = self._as_log_line(event)
            hits = self.rule_engine.evaluate(line.text)
            if not hits:
                continue
            self.state.hits += 1
            if self.on_hit is not None:
                try:
                    self.on_hit()
                except Exception:  # noqa: BLE001 - never break the capture loop
                    pass
            assert self.worker is not None
            for hit in hits:
                ev = self.worker.make_event(line, hit)
                # hit_q is lossless: block with backpressure rather than drop
                while not self._stop.is_set():
                    try:
                        self._hit_q.put(ev, timeout=0.5)
                        break
                    except queue.Full:
                        continue
    def _capture_loop(self) -> None:
        """Consume hit_q exclusively; each hit becomes one evidence capture."""
        assert self._hit_q is not None
        while not self._stop.is_set() or not self._hit_q.empty():
            try:
                ev = self._hit_q.get(timeout=0.1)
            except queue.Empty:
                continue
            if self.worker is None:
                continue
            try:
                self.worker.handle(ev)
                self.state.captures += 1
                if ev.error:
                    self.state.errors += 1
                    self.state.last_error = ev.error
            except Exception as exc:  # noqa: BLE001
                self.state.errors += 1
                self.state.last_error = f"{type(exc).__name__}: {exc}"
