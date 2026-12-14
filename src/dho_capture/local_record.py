"""Local recording job: arm on trigger, save file A on the scope, resume-copy it.

Scenario 4 of plan4.md.  Unlike screen recording (PC polls at an interval),
local recording is trigger driven:

    arm -> wait for sender/receiver trigger -> :STOP
        -> :SAVE:MEMory:WAVeform C:/.../<A> -> poll :SAVE:STATus?
        -> chunked :WAVeform:DATA? copy to PC (resumable) -> DONE

The scope owns the single exclusive transport; all device access goes through
the caller-provided ``lock``.  Trigger hits from two sources are resolved
first-hit-wins under ``_lock`` so only one file A is ever produced per arming.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from .errors import DhoCaptureError
from .local_transfer import (
    TransferProgress,
    finalise_journal,
    prepare_transfer,
    transfer_chunk,
)
from .trigger import TriggerController

VALID_SOURCES = ("any", "sender", "receiver")
VALID_STATES = ("IDLE", "ARMED", "SAVING", "COPYING", "DONE", "ERROR")


class LocalTransport(Protocol):
    def write(self, cmd: str) -> None: ...
    def query(self, cmd: str, *, strip: bool = True) -> str: ...
    def query_binary(self, cmd: str) -> bytes: ...


def file_a_name(session: str, hit_seq: int, channels: list[str], ext: str = "wfm") -> str:
    """ASCII file-A name: <session>_local_<seq:06d>_<chans>.<ext>."""
    chans = "_".join(
        str(c).strip().lower().replace("channel", "ch") for c in channels
    ) or "ch1"
    return f"{session}_local_{hit_seq:06d}_{chans}.{ext.lstrip('.').lower()}"


def scope_save_path(scope_dir: str, file_a: str) -> str:
    """Build the C:/DHO_CAP/... path, always ASCII and forward-slashed."""
    base = scope_dir.rstrip("/") or "C:/DHO_CAP"
    return f"{base}/{file_a}"


@dataclass
class LocalRecordJob:
    """Mutable state + coordination for one armed local-recording session."""

    state: str = "IDLE"
    session: str = ""
    session_dir: str = ""
    trigger_source: str = "any"
    channels: list[str] = field(default_factory=lambda: ["CHANnel1"])
    scope_dir: str = "C:/DHO_CAP"
    file_ext: str = "wfm"
    chunk_points: int = 10000
    timeout_s: float = 60.0
    source: str = "memory"  # memory | screen
    hit_seq: int = 0
    hit_source: str = ""
    hit_at: str = ""
    file_a: str = ""
    scope_path: str = ""
    target_path: str = ""
    total_points: int = 0
    error: str = ""
    started_at: float = 0.0
    progress: TransferProgress | None = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    # Coordination primitives are not part of the public status.
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _hit_consumed: bool = field(default=False, repr=False)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "state": self.state,
            "session": self.session,
            "trigger_source": self.trigger_source,
            "hit_source": self.hit_source,
            "hit_at": self.hit_at,
            "file_a": self.file_a,
            "scope_path": self.scope_path,
            "target_path": self.target_path,
            "total_points": self.total_points,
            "error": self.error,
            "elapsed_s": round(time.time() - self.started_at, 1) if self.started_at else 0,
        }
        if self.progress is not None:
            out["transfer"] = self.progress.as_dict()
        return out

    # ----- trigger resolution ---------------------------------------
    def on_hit(self, source: str) -> bool:
        """Register a trigger hit. Return True if this hit wins (first wins)."""
        if source not in ("sender", "receiver"):
            return False
        if self.trigger_source != "any" and self.trigger_source != source:
            return False
        with self._lock:
            if self._hit_consumed or self.state != "ARMED":
                return False
            self._hit_consumed = True
            self.hit_source = source
            self.hit_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            return True

    def reset_hit(self) -> None:
        with self._lock:
            self._hit_consumed = False
            self.hit_source = ""

    # ----- state helpers ---------------------------------------------
    def can_accept_hit(self) -> bool:
        return self.state == "ARMED" and not self._hit_consumed

    def is_active(self) -> bool:
        return self.state in ("ARMED", "SAVING", "COPYING")


class LocalRecordController:
    """Drives a :class:`LocalRecordJob` over a shared, locked transport."""

    def __init__(
        self,
        transport_factory: Callable[[], Any],
        lock: threading.RLock,
        output_root: str | Path,
        trigger: TriggerController | None = None,
        on_complete: Callable[[LocalRecordJob], None] | None = None,
    ):
        self._transport_factory = transport_factory
        self.lock = lock
        self.output_root = Path(output_root)
        self._trigger = trigger
        self._on_complete = on_complete
        self.job = LocalRecordJob()

    def _transport(self) -> Any:
        return self._transport_factory()

    # ----- arm / stop -------------------------------------------------
    def arm(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.job.is_active():
            return {"ok": True, **self.job.as_dict(), "note": "already armed/active"}
        source = str(payload.get("trigger_source", "any")).lower()
        if source not in VALID_SOURCES:
            raise DhoCaptureError(
                f"trigger_source must be one of {VALID_SOURCES}, got {source!r}"
            )
        session = str(payload.get("session") or f"session_{time.strftime('%Y%m%d_%H%M%S')}")
        channels_raw = payload.get("channels") or ["CHANnel1"]
        if isinstance(channels_raw, str):
            channels = [c.strip() for c in channels_raw.split(",") if c.strip()]
        else:
            channels = [str(c).strip() for c in channels_raw if str(c).strip()]
        if not channels:
            channels = ["CHANnel1"]

        job = LocalRecordJob(
            state="ARMED",
            session=session,
            session_dir=str(self.output_root / Path(session).name / "local"),
            trigger_source=source,
            channels=channels,
            scope_dir=str(payload.get("scope_dir", "C:/DHO_CAP")),
            file_ext=str(payload.get("file_ext", "wfm")),
            chunk_points=max(1, int(payload.get("chunk_points", 10000))),
            timeout_s=float(payload.get("timeout_s", 60.0)),
            source=str(payload.get("source", "memory")),
            started_at=time.time(),
        )
        self.job = job
        return {"ok": True, **job.as_dict()}

    def stop(self) -> dict[str, Any]:
        job = self.job
        if not job.is_active() and job.state not in ("DONE", "ERROR"):
            return {"ok": True, "state": "IDLE", "note": "noop"}
        was = job.state
        job.stop_event.set()
        if job.thread is not None and job.thread.is_alive() \
                and job.thread is not threading.current_thread():
            job.thread.join(timeout=15)
        if was == "ARMED":
            job.state = "IDLE"
        # SAVING/COPYING keep their state data for retry; mark cancelled.
        if job.progress is not None:
            job.progress.cancelled = True
        return {"ok": True, "previous_state": was, **job.as_dict()}

    def status(self) -> dict[str, Any]:
        return {"ok": True, "mode": "local" if self.job.is_active() else "none",
                **self.job.as_dict()}

    # ----- trigger -> save -> transfer --------------------------------
    def run(self) -> None:
        """Background worker: wait for trigger, then save + copy file A."""
        job = self.job
        try:
            self._wait_for_hit(job)
            if job.stop_event.is_set():
                job.state = "IDLE"
                return
            job.state = "SAVING"
            self._save_on_scope(job)
            job.state = "COPYING"
            self._copy_to_pc(job)
            if job.progress is not None and job.progress.done:
                job.state = "DONE"
                finalise_journal(Path(job.target_path))
                if self._on_complete is not None:
                    self._on_complete(job)
        except Exception as exc:  # noqa: BLE001 - surfaced through status/error
            job.state = "ERROR"
            job.error = f"{type(exc).__name__}: {exc}"
        finally:
            job.stop_event.set()

    def _wait_for_hit(self, job: LocalRecordJob) -> None:
        deadline = time.monotonic() + max(1.0, job.timeout_s)
        # A sender hit may already have been registered before the worker starts
        # (on_hit sets _hit_consumed). Receiver path polls the scope status.
        while not job.stop_event.is_set() and time.monotonic() < deadline:
            if job._hit_consumed:
                return
            if job.trigger_source in ("any", "receiver") and self._trigger is not None:
                with self.lock:
                    status = self._trigger.status()
                if status.upper() in ("TD", "STOP") and job.on_hit("receiver"):
                    return
            time.sleep(0.05)
        if not job.stop_event.is_set():
            raise DhoCaptureError(f"local recording timeout after {job.timeout_s:g}s")

    def _save_on_scope(self, job: LocalRecordJob) -> None:
        job.hit_seq += 1
        job.file_a = file_a_name(job.session, job.hit_seq, job.channels, job.file_ext)
        job.scope_path = scope_save_path(job.scope_dir, job.file_a)
        with self.lock:
            transport = self._transport()
            if self._trigger is not None:
                self._trigger.stop()
            else:
                transport.write(":STOP")
            # Unique file name => do not overwrite; plan4 §5.1.1.
            transport.write(":SAVE:OVERlap OFF")
            cmd = ":SAVE:MEMory:WAVeform" if job.source == "memory" else ":SAVE:WAVeform"
            transport.write(f"{cmd} {job.scope_path}")
            deadline = time.monotonic() + max(1.0, job.timeout_s)
            while time.monotonic() < deadline:
                if job.stop_event.is_set():
                    return
                if transport.query(":SAVE:STATus?").strip() in ("1", "ON"):
                    return
                time.sleep(0.1)
            raise DhoCaptureError("scope save did not complete (:SAVE:STATus? != 1)")

    def _copy_to_pc(self, job: LocalRecordJob) -> None:
        target_dir = Path(job.session_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / job.file_a
        job.target_path = str(target)
        # Total points = the current memory depth (RAW read window).
        with self.lock:
            transport = self._transport()
            total = int(float(transport.query(":ACQuire:MDEPth?")))
        job.total_points = total
        with self.lock:
            transport = self._transport()
            job.progress = prepare_transfer(
                transport, target, job.channels[0],
                total_points=total,
                chunk_points=job.chunk_points,
                fmt="BYTE",
                resume=True,
            )
        while not job.progress.done and not job.stop_event.is_set():
            with self.lock:
                transport = self._transport()
                transfer_chunk(transport, target, job.progress, stop_event=job.stop_event)

    # ----- retry ------------------------------------------------------
    def retry(self) -> dict[str, Any]:
        job = self.job
        if job.state not in ("ERROR", "COPYING") or not job.target_path:
            raise DhoCaptureError("nothing to retry (no interrupted transfer)")
        target = Path(job.target_path)
        if job.progress is None:
            raise DhoCaptureError("no transfer journal to resume from")
        job.stop_event = threading.Event()
        job.progress.cancelled = False
        job.progress.error = ""
        job.state = "COPYING"
        with self.lock:
            transport = self._transport()
            prepare_transfer(
                transport, target, job.channels[0],
                total_points=job.total_points,
                chunk_points=job.chunk_points,
                fmt=job.progress.fmt,
                resume=True,
            )
            # Rebind to the validated/resumed progress object.
            from .local_transfer import read_journal
            resumed = read_journal(target)
            if resumed is not None:
                job.progress = resumed
        while not job.progress.done and not job.stop_event.is_set():
            with self.lock:
                transport = self._transport()
                transfer_chunk(transport, target, job.progress, stop_event=job.stop_event)
        if job.progress.done:
            job.state = "DONE"
            finalise_journal(target)
            if self._on_complete is not None:
                self._on_complete(job)
        elif job.progress.error:
            job.state = "ERROR"
            job.error = job.progress.error
        return self.status()
