"""Screen recording (PC-side frame loop) and scope-internal waveform recording.

Two different things, both commonly called "recording":

* :func:`record_screen` — the PC asks for ``:DISPlay:DATA?`` on a timer and
  writes PNG frames. Limited by USB round-trip: a frame costs ~0.4–0.6 s on a
  DHO924S, so expect 2–3 fps regardless of the requested interval.
* :func:`start_waveform_recording` — the scope itself records acquisitions into
  its own frame buffer (``:RECord:WRECord``). Fast (frame interval down to
  nanoseconds) but the frame count is capped by ``:RECord:WRECord:FMAX?``.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Protocol

from .errors import DhoCaptureError
from .screenshot import capture_image
from .trigger import TriggerController
from .waveform import VALID_MODES, read_waveform, write_waveform


class CaptureTransport(Protocol):
    def write(self, cmd: str) -> None: ...
    def query(self, cmd: str, *, strip: bool = True) -> str: ...
    def query_binary(self, cmd: str) -> bytes: ...


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


@dataclass
class RecordResult:
    """Summary of a screen recording session."""

    session_dir: str
    frame_count: int
    started_at: str
    finished_at: str
    requested_interval_ms: int
    requested_duration_s: float
    effective_fps: float
    wait_trigger: bool
    stopped_early: bool = False
    errors: list[str] = field(default_factory=list)
    capture_screen: bool = True
    waveform_mode: str = "NORMal"

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_dir": self.session_dir,
            "frame_count": self.frame_count,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "requested_interval_ms": self.requested_interval_ms,
            "requested_duration_s": self.requested_duration_s,
            "effective_fps": round(self.effective_fps, 2),
            "wait_trigger": self.wait_trigger,
            "capture_screen": self.capture_screen,
            "waveform_mode": self.waveform_mode,
            "stopped_early": self.stopped_early,
            "errors": self.errors,
        }


def _wave_name(seq: int, channel: str, fmt: str) -> str:
    """Waveform file for a frame, sharing the screenshot's frame number.

    ``frame_000004.png`` and ``frame_000004_ch1.csv`` therefore sit side by
    side in the session directory and are obviously the same capture.
    """
    suffix = channel.lower().replace("channel", "ch")
    return f"frame_{seq:06d}_{suffix}.{fmt.lower()}"


def _frame_name(seq: int, fmt: str) -> str:
    return f"frame_{seq:06d}.{fmt.lower()}"


def record_screen(
    transport: CaptureTransport,
    session_dir: str | Path,
    interval_ms: int = 200,
    duration_s: float = 10.0,
    fmt: str = "PNG",
    wait_trigger: bool = False,
    trigger: TriggerController | None = None,
    stop_event: threading.Event | None = None,
    on_frame: Callable[[int, dict[str, Any]], None] | None = None,
    max_frames: int | None = None,
    lock: threading.Lock | threading.RLock | None = None,
    waveform_channels: list[str] | None = None,
    waveform_points: int = 1000,
    waveform_format: str = "csv",
    waveform_mode: str = "NORMal",
    waveform_read_format: str = "WORD",
    capture_screen: bool = True,
) -> RecordResult:
    """Record waveform samples (and optionally screenshots) on a timer.

    With ``wait_trigger`` the scope is re-armed before every frame and the loop
    blocks until the trigger fires, giving one frame per trigger event.

    Waveform recording is the primary function: when ``waveform_channels`` is
    non-empty, the raw samples of each channel are read in the same locked
    device window and written next to the screenshots in the session folder,
    using the same ``frame_NNNNNN`` prefix (``frame_000004.png`` plus
    ``frame_000004_ch1.csv``). Each frame entry records the corresponding
    waveform files in its ``waveforms`` field. Screen capture is optional via
    ``capture_screen``; when False no PNG is produced and each frame entry
    carries only the waveform data (``file`` is null). ``waveform_format`` is
    the output file type (csv/json/tsv); ``waveform_read_format`` is the SCPI
    transfer type (BYTE/WORD), where BYTE halves the USB/LAN bandwidth.
    """
    out = Path(session_dir)
    out.mkdir(parents=True, exist_ok=True)
    fmt = fmt.upper()
    wave_fmt = waveform_format.lower().lstrip(".")
    read_fmt = str(waveform_read_format).upper()
    if read_fmt not in ("BYTE", "WORD"):
        raise DhoCaptureError("waveform_read_format must be BYTE or WORD")
    wave_channels = list(waveform_channels or [])
    mode = next((m for m in VALID_MODES if m.upper() == str(waveform_mode).upper()), None)
    if mode is None:
        raise DhoCaptureError(f"waveform_mode must be one of {VALID_MODES}")
    raw_mode = mode == "RAW"
    # Waveforms live in the session root with the same frame_NNNNNN prefix as
    # the screenshot, so both halves of a frame stay together.
    started_at = _now()
    t0 = time.monotonic()
    deadline = t0 + max(0.0, duration_s)
    frames: list[dict[str, Any]] = []
    errors: list[str] = []
    stopped_early = False
    seq = _next_seq(out, fmt, capture_screen=capture_screen)

    while True:
        if stop_event is not None and stop_event.is_set():
            stopped_early = True
            break
        if time.monotonic() >= deadline:
            break
        if max_frames is not None and len(frames) >= max_frames:
            break

        frame_start = time.monotonic()
        status = ""
        try:
            # 设备访问（触发 + 截图）必须独占：pyvisa/libusb 非线程安全，
            # 与 HTTP 轮询并发访问同一设备会导致底层崩溃（WinError 10053 / 段错误）。
            # 帧间 sleep 不持锁，页面查询仍可穿插。
            with lock if lock is not None else nullcontext():
                if wait_trigger and not raw_mode:
                    if trigger is None:
                        raise DhoCaptureError("wait_trigger requires a TriggerController")
                    trigger.single()
                    status = trigger.wait_trigger()
                else:
                    status = trigger.status() if trigger is not None else ""

                wave_files: list[dict[str, Any]] = []
                wave_errors: list[str] = []
                if raw_mode:
                    # RAW reads need frozen memory. Never leave the device in
                    # STOP if a waveform or screenshot read fails half-way.
                    if trigger is not None:
                        trigger.stop()
                    else:
                        transport.write(":STOP")
                try:
                    # A failed screenshot must not cost us the waveform data:
                    # on USB the PNG read is the first thing to time out when
                    # the bulk pipe stalls, and the samples are still readable.
                    if capture_screen:
                        try:
                            payload = capture_image(transport, fmt)
                        except Exception as exc:  # noqa: BLE001
                            errors.append(f"frame {seq} screen: {type(exc).__name__}: {exc}")
                            payload = b""
                            capture_screen_frame = False
                        else:
                            capture_screen_frame = True
                    else:
                        payload = b""
                        capture_screen_frame = True
                    # Read waveform samples in the same exclusive device window as
                    # the screenshot. A failure here must not discard the screenshot.
                    for channel in wave_channels:
                        try:
                            wf = read_waveform(
                                transport,
                                channel=channel,
                                mode=mode,
                                fmt=read_fmt,
                                points=waveform_points,
                            )
                            wname = _wave_name(seq, channel, wave_fmt)
                            write_waveform(wf, out / wname, wave_fmt)
                            wave_files.append(
                                {
                                    "channel": channel,
                                    "file": wname,
                                    "points": len(wf),
                                    "xincrement": wf.preamble.xincrement,
                                }
                            )
                        except Exception as exc:  # noqa: BLE001
                            wave_errors.append(f"{channel}: {type(exc).__name__}: {exc}")
                finally:
                    if raw_mode:
                        if trigger is not None:
                            trigger.run()
                        else:
                            transport.write(":RUN")
            name = _frame_name(seq, fmt) if capture_screen and capture_screen_frame else None
            if name is not None:
                (out / name).write_bytes(payload)
            entry = {
                "seq": seq,
                "file": name,
                "bytes": len(payload),
                "trigger_status": status,
                "elapsed_ms": int((time.monotonic() - frame_start) * 1000),
                "saved_at": _now(),
                "waveforms": wave_files,
                "waveform_mode": mode,
            }
            if wave_errors:
                entry["waveform_errors"] = wave_errors
                errors.extend(f"frame {seq} waveform {e}" for e in wave_errors)
            frames.append(entry)
            seq += 1
            if on_frame is not None:
                on_frame(len(frames), entry)
        except Exception as exc:  # noqa: BLE001 - keep the session going
            errors.append(f"frame {seq}: {type(exc).__name__}: {exc}")
            if on_frame is not None:
                on_frame(len(frames), {"seq": seq, "error": str(exc)})
            # A device-side timeout usually clears on the next attempt.
            time.sleep(max(0.2, interval_ms / 1000.0))

        # Pace the loop: interval is the gap between frame starts.
        wait = interval_ms / 1000.0 - (time.monotonic() - frame_start)
        if wait > 0 and stop_event is not None:
            stop_event.wait(wait)
        elif wait > 0:
            time.sleep(wait)

    elapsed = max(1e-6, time.monotonic() - t0)
    result = RecordResult(
        session_dir=str(out),
        frame_count=len(frames),
        started_at=started_at,
        finished_at=_now(),
        requested_interval_ms=interval_ms,
        requested_duration_s=duration_s,
        effective_fps=len(frames) / elapsed,
        wait_trigger=wait_trigger,
        stopped_early=stopped_early,
        errors=errors,
        capture_screen=capture_screen,
        waveform_mode=mode,
    )
    summary = {
        **result.as_dict(),
        "format": fmt,
        "frames": frames,
        "waveform_read_format": read_fmt,
    }
    (out / "session.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


def _next_seq(out: Path, fmt: str, *, capture_screen: bool = True) -> int:
    """First unused frame number in a session.

    Screenshots and waveforms share the ``frame_NNNNNN`` prefix now, so both
    are considered. Legacy ``waveforms/wave_NNNNNN_*`` files count too when
    resuming an older session.
    """
    taken: set[int] = set()
    for path in out.glob("frame_*"):
        digits = path.name[6:12]
        if digits.isdigit():
            taken.add(int(digits))
    for path in (out / "waveforms").glob("wave_*.csv"):
        digits = path.name[5:11]
        if digits.isdigit():
            taken.add(int(digits))
    seq = 1
    while seq in taken:
        seq += 1
    return seq


# ----- scope-internal waveform recording -----------------------------

@dataclass
class WaveformRecordState:
    enabled: bool
    frames: int
    frame_max: int
    frame_interval_s: float
    operate: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "frames": self.frames,
            "frame_max": self.frame_max,
            "frame_interval_s": self.frame_interval_s,
            "operate": self.operate,
        }


def waveform_record_state(transport: CaptureTransport) -> WaveformRecordState:
    return WaveformRecordState(
        enabled=transport.query(":RECord:WRECord:ENABle?").strip() in ("1", "ON"),
        frames=int(float(transport.query(":RECord:WRECord:FRAMes?"))),
        frame_max=int(float(transport.query(":RECord:WRECord:FMAX?"))),
        frame_interval_s=float(transport.query(":RECord:WRECord:FINTerval?")),
        operate=transport.query(":RECord:WRECord:OPERate?").strip(),
    )


def start_waveform_recording(
    transport: CaptureTransport,
    frames: int = 100,
    interval_s: float = 0.01,
) -> dict[str, Any]:
    """Enable the scope's internal frame recorder and start it.

    ``frame_max`` is reported by the device and depends on memory depth; a
    larger ``frames`` is clamped instead of being rejected with -222.
    """
    transport.write(":RECord:WRECord:ENABle ON")
    state = waveform_record_state(transport)
    effective_frames = max(1, min(int(frames), state.frame_max))
    clamped = effective_frames != int(frames)
    transport.write(f":RECord:WRECord:FRAMes {effective_frames}")
    transport.write(f":RECord:WRECord:FINTerval {interval_s:g}")
    transport.write(":RECord:WRECord:OPERate RUN")
    return {
        "ok": True,
        "requested_frames": int(frames),
        "frames": effective_frames,
        "clamped": clamped,
        "frame_max": state.frame_max,
        "frame_interval_s": interval_s,
        "operate": "RUN",
    }


def stop_waveform_recording(transport: CaptureTransport) -> dict[str, Any]:
    transport.write(":RECord:WRECord:OPERate STOP")
    state = waveform_record_state(transport)
    return {"ok": True, **state.as_dict()}
