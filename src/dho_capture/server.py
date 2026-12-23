"""Local HTTP service exposing the scope over REST plus a small Web console.

Start it with::

    PYTHONPATH=src python -m dho_capture serve --port 8765

The scope is a single exclusive resource, so every capture goes through one
lock and recording runs in a background thread.
"""

from __future__ import annotations

import ipaddress
import json
import re
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from .config import Config
from .decoder_service import DecoderService
from .errors import DhoCaptureError, ScopeNotConnectedError, ScopeTimeoutError
from .local_record import LocalRecordController
from .models import TriggerConfig
from .record import (
    RecordResult,
    record_screen,
    start_waveform_recording,
    stop_waveform_recording,
    waveform_record_state,
)
from .screenshot import capture_image
from .scope import ensure_supported, identify
from .trigger import TriggerController
from .waveform import (
    VALID_MODES,
    append_sample_record,
    read_waveform,
    read_waveform_file,
    waveform_payload,
    write_waveform,
)

TransportFactory = Callable[[], tuple[Any, str]]


class IoMeter:
    """Rolling payload-byte counter used for the UI bandwidth readout."""

    def __init__(self, window_s: float = 5.0):
        self.window_s = window_s
        self._lock = threading.Lock()
        self._events: deque[tuple[float, int]] = deque()
        self.total = 0

    def add(self, count: int) -> None:
        if count <= 0:
            return
        now = time.monotonic()
        with self._lock:
            self._events.append((now, count))
            self.total += count
            cutoff = now - self.window_s
            while self._events and self._events[0][0] < cutoff:
                self._events.popleft()

    def byte_rate(self) -> float:
        """Average payload bytes/s over the last ``window_s`` seconds."""
        now = time.monotonic()
        with self._lock:
            cutoff = now - self.window_s
            while self._events and self._events[0][0] < cutoff:
                self._events.popleft()
            total = sum(count for _, count in self._events)
        return total / self.window_s

    def reset(self) -> None:
        with self._lock:
            self._events.clear()
            self.total = 0


class MeteredTransport:
    """Delegate SCPI calls to the real transport while counting payload bytes.

    Counting is done at the SCPI layer, so it works for USB TMC, VISA and raw
    LAN sockets alike and never opens an extra device handle.
    """

    def __init__(self, inner: Any, meter: IoMeter):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_meter", meter)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @property
    def inner_type(self) -> str:
        return type(self._inner).__name__

    @staticmethod
    def _cmd_bytes(cmd: str) -> int:
        return len(str(cmd).encode("utf-8", errors="replace"))

    @staticmethod
    def _result_bytes(result: Any) -> int:
        if isinstance(result, (bytes, bytearray, memoryview)):
            return len(result)
        return len(str(result).encode("utf-8", errors="replace"))

    def write(self, cmd: str) -> None:
        self._meter.add(self._cmd_bytes(cmd))
        return self._inner.write(cmd)

    def query(self, cmd: str, *, strip: bool = True) -> str:
        self._meter.add(self._cmd_bytes(cmd))
        result = self._inner.query(cmd, strip=strip)
        self._meter.add(self._result_bytes(result))
        return result

    def query_binary(self, cmd: str) -> bytes:
        self._meter.add(self._cmd_bytes(cmd))
        result = self._inner.query_binary(cmd)
        self._meter.add(self._result_bytes(result))
        return result

    def close(self) -> None:
        return self._inner.close()


def _format_sample_rate(hz: float) -> str:
    if hz <= 0:
        return "—"
    if hz >= 1e6:
        return f"{hz / 1e6:.3g} MSa/s"
    if hz >= 1e3:
        return f"{hz / 1e3:.3g} kSa/s"
    return f"{hz:.0f} Sa/s"


def _format_bps(bps: float) -> str:
    if bps <= 0:
        return "0 bps"
    if bps >= 1e6:
        return f"{bps / 1e6:.2f} Mbps"
    if bps >= 1e3:
        return f"{bps / 1e3:.2f} kbps"
    return f"{bps:.0f} bps"


def _is_stale_usb_response(exc: BaseException) -> bool:
    """True when a USBTMC answer was garbage or lost, not permanently absent.

    Killing a process in the middle of a query leaves the answer queued on the
    device, so the next session reads that orphan message first and sees a bogus
    MsgID / bTag; and right after a device CLEAR the first query is often
    dropped.  Both are cured by asking once more, so retry before failing.

    A wedged DHO924S looks the same from here: the interface still opens, but
    Bulk-OUT or Bulk-IN simply never completes, so every transfer times out.
    Those timeouts are recoverable with :meth:`ScopeService.recover_if_wedged`,
    which is why they count as "stale" rather than fatal.
    """
    text = f"{type(exc).__name__}: {exc}"
    return isinstance(exc, ScopeTimeoutError) or any(
        marker in text
        for marker in ("Unexpected USBTMC response", "Truncated USBTMC",
                       "bTag inverse mismatch",
                       "Timeout while waiting for USB TMC response")
    )


@dataclass
class ServiceState:
    connected: bool = False
    resource: str = ""
    idn: str = ""
    model: str = ""
    firmware: str = ""
    error: str = ""
    started_at: str = ""
    last_frame: str = ""
    srate_hz: float = 0.0
    srate_error: str = ""
    srate_at: float = 0.0


@dataclass
class RecordingJob:
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    session_dir: str = ""
    running: bool = False
    result: RecordResult | None = None
    error: str = ""
    frames: int = 0
    started_at: float = 0.0
    waveform_mode: str = "NORMal"


class ScopeService:
    """Owns the single transport and serialises all device access."""

    def __init__(self, factory: TransportFactory, config: Config):
        self.meter = IoMeter()
        self._raw_factory = factory

        def metered_factory() -> tuple[Any, str]:
            transport, desc = factory()
            return MeteredTransport(transport, self.meter), desc

        self.factory = metered_factory
        self.config = config
        self.decoder_service = DecoderService(config)
        self.lock = threading.RLock()
        self.transport: Any | None = None
        self.state = ServiceState(started_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        self.job = RecordingJob()
        self.local_record = LocalRecordController(
            transport_factory=self._require_transport,
            lock=self.lock,
            output_root=config.http.output_root,
            trigger=None,  # bound lazily in local_record_start via self.trigger()
            on_complete=lambda job: self._append_local_record_meta(job),
        )
        self.trigger_cfg = config.trigger
        self.waveform_mode = config.record_screen.waveform_mode
        # Timestamp of the last watchdog revival, so a device that keeps dying
        # cannot make every request pay for a CLEAR + reconnect cycle.
        self._last_recover = 0.0
        self._recover_count = 0

    # ----- lifecycle --------------------------------------------------
    def _release_handles(self, transport: Any | None) -> int:
        """Close one transport plus any orphaned WinUSB handle; return freed."""
        if transport is not None:
            try:
                transport.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            from .usb_transport import UsbTmcTransport as _Usb

            return _Usb.force_close_all()
        except Exception:  # noqa: BLE001
            return 0

    def _revive_usb(self) -> bool:
        """Run the USBTMC CLEAR on a throwaway handle (USB modes only)."""
        if self.config.connection.mode not in ("usb", "auto"):
            return False
        try:
            from .usb_transport import UsbTmcTransport as _Usb

            conn = self.config.connection
            return _Usb.device_clear(conn.vid, conn.pid)
        except Exception:  # noqa: BLE001
            return False

    def recover_if_wedged(self, exc: BaseException, *, cooldown: float = 5.0) -> bool:
        """Revive a USB instrument that went silent in the middle of a transfer.

        A broken binary read (screen preview is the usual victim) leaves this
        firmware accepting writes but never answering again; every later query
        then times out.  Dropping the handle and running the USBTMC CLEAR on a
        throwaway one brings it back, so do that instead of staying dead until
        somebody power-cycles the scope.  ``cooldown`` keeps a permanently sick
        device from paying a CLEAR on every single request.
        """
        if self.config.connection.mode not in ("usb", "auto"):
            return False
        if not _is_stale_usb_response(exc):
            return False
        now = time.monotonic()
        if now - self._last_recover < cooldown:
            return False
        self._last_recover = now
        print(f"[usb] 设备无响应（{type(exc).__name__}），执行自愈：清管道 + 重连", flush=True)
        self.close()
        self._release_handles(None)
        cleared = self._revive_usb()
        print(f"[usb] 设备清除{'成功' if cleared else '失败'}", flush=True)
        ok = self.connect()
        if ok:
            self._recover_count += 1
        return ok

    def connect(self, required: bool = False) -> bool:
        with self.lock:
            if self.transport is not None:
                return True
            transport = None
            last_exc: BaseException | None = None
            for attempt in range(3):
                try:
                    transport, desc = self.factory()
                    self.meter.reset()
                    transport.connect(desc)
                    info = identify(transport)
                    ensure_supported(info)
                    self.transport = transport
                    self.state.connected = True
                    self.state.resource = desc
                    self.state.idn = info.raw
                    self.state.model = info.model
                    self.state.firmware = info.firmware
                    self.state.error = ""
                    return True
                except Exception as exc:  # noqa: BLE001 - service stays up
                    last_exc = exc
                    freed = self._release_handles(transport)
                    transport = None
                    if freed:
                        print(f"[usb] 连接失败后释放了 {freed} 个遗留句柄", flush=True)
                    if attempt == 2 or not _is_stale_usb_response(exc):
                        break
                    # A scope whose client died mid-transfer accepts writes but
                    # never answers; the USBTMC CLEAR revives it, then retry.
                    cleared = self._revive_usb()
                    print(
                        f"[usb] 设备无响应，已{'执行' if cleared else '尝试'}设备清除，重试连接",
                        flush=True,
                    )
                    time.sleep(0.25)
            self.state.connected = False
            self.state.error = (
                f"{type(last_exc).__name__}: {last_exc}" if last_exc else "unknown error"
            )
            if required and last_exc is not None:
                raise last_exc
            return False

    def close(self) -> None:
        with self.lock:
            if self.transport is not None:
                try:
                    self.transport.close()
                except Exception:  # noqa: BLE001
                    pass
                self.transport = None
            self.state.connected = False

    # ----- runtime connection configuration (Web UI) -----------------
    def list_connections(self) -> dict[str, Any]:
        """Return current connection settings (fast; no device enumeration)."""
        from .platforms import os_name

        return {
            "ok": True,
            "mode": self.config.connection.mode,
            "ip": self.config.connection.ip,
            "port": self.config.connection.port,
            "vid": f"0x{self.config.connection.vid:04X}",
            "pid": f"0x{self.config.connection.pid:04X}",
            "platform": os_name(),
            "active": self.scope_info(),
        }

    def remote_control_url(self, ip: str = "") -> dict[str, Any]:
        """Build the URL of the scope's built-in Web Control page.

        The UI input takes precedence; otherwise the configured connection IP
        is used.  Only IPv4 literals and simple hostnames are accepted so the
        returned URL cannot be smuggled into a javascript:/data: scheme.
        """
        host = str(ip or self.config.connection.ip).strip()
        if not host:
            raise DhoCaptureError("未配置示波器 IP，请先在「设备连接」中填写 LAN IP")
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host) or ".." in host:
                raise DhoCaptureError(f"非法示波器地址: {host!r}") from None
        return {
            "ok": True,
            "ip": host,
            "url": f"http://{host}/",
            "hint": "首次登录用户名 admin / 密码 rigol；进入后点左侧 Web Control",
        }

    def scan_connections(self) -> dict[str, Any]:
        """Enumerate USB/LAN resources on demand (can be slow)."""
        from .cli import _list_usb  # local import avoids CLI<->server cycle

        try:
            usb = _list_usb(self.config)
        except Exception as exc:  # noqa: BLE001
            usb = {"resources": [], "count": 0, "error": str(exc)}
        return {
            "ok": True,
            "usb_resources": usb.get("resources", []),
            "usb_count": usb.get("count", 0),
            "platform": usb.get("platform", ""),
            "hint": "LAN: fill IP and choose socket/lan mode; "
                    "USB: install WinUSB driver (Zadig) or pyvisa-py.",
        }

    def configure_connection(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Apply USB/LAN/socket settings from the UI and reconnect.

        Accepted keys: mode(auto|usb|lan|socket), ip, port, resource, vid, pid,
        serial, timeout_ms.  The change is in-memory for this process only
        (persist by editing examples/config.toml).
        """
        from .cli import make_transport

        conn = self.config.connection
        with self.lock:
            if self.transport is not None:
                try:
                    self.transport.close()
                except Exception:  # noqa: BLE001
                    pass
                self.transport = None
            self.state.connected = False

            if "mode" in payload:
                mode = str(payload["mode"]).lower()
                if mode not in ("auto", "usb", "lan", "socket"):
                    raise DhoCaptureError(f"invalid connection mode: {mode}")
                conn.mode = mode
            for key in ("ip", "resource", "serial"):
                if key in payload:
                    setattr(conn, key, str(payload[key]))
            for key in ("port", "vid", "pid", "timeout_ms"):
                if key in payload:
                    setattr(conn, key, int(payload[key]))
            if not conn.ip and conn.mode in ("lan", "socket"):
                raise DhoCaptureError("LAN/socket mode requires an IP address")

            transport = None
            try:
                transport, desc = make_transport(self.config)
                transport = MeteredTransport(transport, self.meter)
                self.meter.reset()
                transport.connect(desc)
                info = identify(transport)
                ensure_supported(info)
            except Exception as exc:
                # Same leak as connect(): a WinUSB handle that is never closed
                # blocks every later open with ACCESS_DENIED.
                if transport is not None:
                    try:
                        transport.close()
                    except Exception:  # noqa: BLE001
                        pass
                self.state.connected = False
                self.state.error = f"{type(exc).__name__}: {exc}"
                raise
            self.transport = transport
            self.state.connected = True
            self.state.resource = desc
            self.state.idn = info.raw
            self.state.model = info.model
            self.state.firmware = info.firmware
            self.state.error = ""
            self.state.srate_hz = 0.0
            self.state.srate_error = ""
            self.state.srate_at = 0.0
            self.trigger_cfg = self.config.trigger
            return {
                "ok": True,
                "mode": conn.mode,
                "resource": desc,
                "idn": info.raw,
                "model": info.model,
                "transport": transport.inner_type,
            }

    # ----- USB reset --------------------------------------------------
    def usb_diagnostics(self) -> dict[str, Any]:
        """Explain the current USB state without opening a second handle."""
        from .usb_transport import UsbTmcTransport

        conn = self.config.connection
        # While our own USB transport is live we legitimately own the interface,
        # so probing it would only return ACCESS_DENIED and read like a fault.
        # A LAN/socket session holds no USB handle at all, so it must still probe.
        usb_active = self.transport is not None and self.state.resource.upper().startswith("USB")
        if usb_active:
            return {
                "ok": True,
                "entries": [],
                "interface_count": 0,
                "service_holds_handle": True,
                "held_elsewhere": False,
                "holder_hint": "",
                "usable_here": True,
                "live_channels": 1,
                "recover_count": self._recover_count,
                "note": "接口由本服务正常持有（连接正在使用中），无需处理。",
            }
        entries = UsbTmcTransport.diagnose(vid=conn.vid, pid=conn.pid)
        live = UsbTmcTransport.live_channel_count()
        open_here = [
            e for e in entries
            if e.get("ok") or e.get("win32_error") == 0
        ]
        # Two different owners produce the same ACCESS_DENIED: a stale handle
        # leaked by a failed connect() in this very process, or another app.
        leaked = live > 0
        blocked = any(e.get("win32_error") == 5 for e in entries)
        return {
            "ok": True,
            "entries": entries,
            "interface_count": len(entries),
            "service_holds_handle": leaked,
            "held_elsewhere": blocked and not leaked,
            "live_channels": live,
            "holder_hint": (
                f"本进程仍有 {live} 个未释放的 WinUSB 句柄（上次连接失败遗留），"
                "点「USB 复位」即可清理并重连。"
                if leaked and blocked else
                ("接口已被另一个进程占用（Win32 error 5）。请关闭那个进程"
                 "（常见是残留的 dho_capture 服务）后重试。"
                 if blocked and not leaked else "")
            ),
            "usable_here": bool(open_here),
            "recover_count": self._recover_count,
        }

    def reset_usb(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Release and re-acquire the USB device: the USB reset button.

        Steps: (1) close our handle, (2) free any handle whose owner is gone,
        (3) reconnect when the active mode is USB.  Nothing is sent to the
        instrument except the *IDN? of a normal reconnect, so a running
        acquisition is only disturbed if the mode is USB.
        """
        payload = payload or {}
        reconnect = bool(payload.get("reconnect", True))
        with self.lock:
            before = self.usb_diagnostics()
            steps: list[str] = []

            if self.transport is not None:
                # Deliberately no AbortPipe/ResetPipe here: on this firmware it
                # can leave the instrument accepting writes but never answering.
                # Dropping the handle and reconnecting is enough, and connect()
                # issues a USBTMC CLEAR only if the probe actually fails.
                try:
                    self.transport.close()
                    steps.append("handle_closed")
                except Exception as exc:  # noqa: BLE001
                    steps.append(f"close_failed:{type(exc).__name__}")
                self.transport = None
                self.state.connected = False
            else:
                steps.append("no_active_handle")

            # Free handles whose owner is gone (failed connect) - otherwise the
            # device stays locked and every reconnect reports ACCESS_DENIED.
            from .usb_transport import UsbTmcTransport as _Usb

            try:
                freed = _Usb.force_close_all()
                if freed:
                    steps.append(f"orphan_handles_closed:{freed}")
            except Exception as exc:  # noqa: BLE001
                steps.append(f"orphan_cleanup_failed:{type(exc).__name__}")

            # No forced device CLEAR here: connect() already tries a plain
            # reconnect first and only revives the instrument when the probe
            # itself fails.  Clearing a healthy device needlessly can leave it
            # accepting writes but not answering (observed on this firmware).

            after = self.usb_diagnostics()
            result: dict[str, Any] = {
                "ok": True,
                "steps": steps,
                "before": before,
                "after": after,
            }
            if reconnect and self.config.connection.mode in ("usb", "auto"):
                try:
                    self.connect()
                    result["reconnected"] = self.state.connected
                    result["idn"] = self.state.idn
                    if not self.state.connected:
                        result["error"] = self.state.error
                except Exception as exc:  # noqa: BLE001
                    result["reconnected"] = False
                    result["error"] = f"{type(exc).__name__}: {exc}"
            return result

    def _require_transport(self):
        if self.transport is None:
            if not self.connect():
                raise ScopeNotConnectedError(
                    "Scope not connected: " + (self.state.error or "unknown error")
                )
        return self.transport

    def trigger(self) -> TriggerController:
        return TriggerController(self._require_transport())

    def _refresh_sample_rate(self, force: bool = False) -> None:
        """Cache the hardware sample rate; never query during a recording."""
        now = time.monotonic()
        if not force and now - self.state.srate_at < 6.0:
            return
        if self.job.running and not force:
            return
        with self.lock:
            if self.transport is None:
                return
            try:
                text = self.transport.query(":ACQuire:SRATe?")
                value = float(str(text).strip().split()[0])
                if value > 0:
                    self.state.srate_hz = value
                    self.state.srate_error = ""
                    self.state.srate_at = now
            except Exception as exc:  # noqa: BLE001 - keep last good value
                self.state.srate_error = f"{type(exc).__name__}: {exc}"

    def set_waveform_mode(self, mode: str) -> dict[str, Any]:
        canonical = next((m for m in VALID_MODES if m.upper() == str(mode).upper()), None)
        if canonical is None:
            raise DhoCaptureError(f"mode must be one of {VALID_MODES}")
        self.waveform_mode = canonical
        return {"ok": True, "mode": canonical}

    def max_supported_srate(self) -> dict[str, Any]:
        """plan3 §6.1: SDK-side highest usable rate for the current interface.

        RIGOL does not publish a separate DHO SDK; this is the software layer's
        stable transfer ceiling by access mode, not the ADC's hardware RAW rate.
        Values are the documented starting points and still require on-device
        confirmation (plan3 §10.3).  The UI uses this as a default only; the
        actual rate always comes from ``:ACQuire:SRATe?``.
        """
        by_mode = {
            "usb": 6_250_000, "auto": 6_250_000,
            "vxi11": 1_250_000, "lan": 1_250_000,
            "socket": 1_250_000, "lan_socket": 1_250_000,
        }
        mode = str(self.config.connection.mode).lower()
        hz = by_mode.get(mode, 6_250_000)
        target = int(getattr(self.config.record_screen, "target_srate_hz", 0) or 0)
        minimum = int(getattr(self.config.record_screen, "decode_min_srate_hz", 0) or 0)
        recommended = min(hz, target) if target > 0 else hz
        warning = ""
        if minimum > 0 and recommended < minimum:
            warning = (
                f"当前链路 BYTE 上限约 {hz} Hz，低于 LSULC 解码下限 {minimum} Hz；"
                "请改用 USB，或降低期望解码能力"
            )
        return {
            "ok": True,
            "srate_hz": hz,
            "recommended_hz": recommended,
            "mode": mode,
            "basis": "USB TMC / LAN 带宽表（待设备实测确认）",
            "warning": warning,
        }

    def acquire_settings(self) -> dict[str, Any]:
        """Read the acquisition settings that determine the effective rate."""
        if self.state.connected:
            self._refresh_sample_rate(force=True)
        with self.lock:
            transport = self._require_transport()
            result: dict[str, Any] = {
                "ok": True,
                "mode": self.waveform_mode,
                "srate_hz": self.state.srate_hz,
            }
            queries = {
                "mdepth": (":ACQuire:MDEPth?", float),
                "timebase_s": (":TIMebase:MAIN:SCALe?", float),
                "device_mode": (":WAVeform:MODE?", str),
                "points": (":WAVeform:POINts?", int),
            }
            for key, (cmd, cast) in queries.items():
                try:
                    value = transport.query(cmd)
                    result[key] = cast(float(value) if cast is float else value)
                except Exception:  # noqa: BLE001 - unsupported query on some firmware
                    result[key] = None
            return result

    def set_sample_rate(self, hz: float) -> dict[str, Any]:
        """Set the hardware sample rate via the timebase.

        DHO924S ignores a direct ``:ACQuire:SRATe`` write; the rate is derived
        from the horizontal scale.  On this model ``SRATe * SCALe ~= 62500``
        until the analogue front-end cap is reached, so invert that relation
        and always read the real value back for confirmation.
        """
        try:
            target = float(hz)
        except (TypeError, ValueError) as exc:
            raise DhoCaptureError("srate_hz must be a positive number") from exc
        if target <= 0:
            raise DhoCaptureError("srate_hz must be a positive number")
        with self.lock:
            transport = self._require_transport()
            factor = 62500.0  # DHO924S: SRATe * SCALe at the current setting
            try:
                cur_scale = float(transport.query(":TIMebase:MAIN:SCALe?"))
                cur_srate = float(transport.query(":ACQuire:SRATe?"))
                if cur_scale > 0 and cur_srate > 0:
                    factor = cur_srate * cur_scale
            except Exception:  # noqa: BLE001 - fall back to the measured default
                pass
            scale = max(2e-4, min(factor / target, 1000.0))
            transport.write(f":TIMebase:MAIN:SCALe {scale:.9g}")
            time.sleep(0.15)
            actual = float(str(transport.query(":ACQuire:SRATe?")).strip().split()[0])
            self.state.srate_hz = actual
            self.state.srate_at = time.monotonic()
            self.state.srate_error = ""
            mdepth = 0.0
            try:
                mdepth = float(transport.query(":ACQuire:MDEPth?"))
            except Exception:  # noqa: BLE001
                pass
            return {
                "ok": True,
                "requested_hz": round(target, 3),
                "actual_hz": round(actual, 3),
                "timebase_s": scale,
                "mdepth": mdepth,
                "clamped": abs(actual - target) / target > 0.05,
                "srate": _format_sample_rate(actual),
            }

    # ----- operations -------------------------------------------------
    def scope_info(self) -> dict[str, Any]:
        if self.state.connected:
            self._refresh_sample_rate()
        byte_rate = self.meter.byte_rate() if self.transport is not None else 0.0
        bps = byte_rate * 8.0
        return {
            "connected": self.state.connected,
            "resource": self.state.resource,
            "idn": self.state.idn,
            "model": self.state.model,
            "firmware": self.state.firmware,
            "error": self.state.error,
            "srate_hz": round(self.state.srate_hz, 3),
            "srate": _format_sample_rate(self.state.srate_hz),
            "srate_error": self.state.srate_error,
            "bandwidth_bps": round(bps, 1),
            "bandwidth": _format_bps(bps),
            "byte_rate": round(byte_rate, 1),
            "bytes_total": self.meter.total,
        }

    def preview(self, fmt: str = "PNG") -> bytes:
        with self.lock:
            transport = self._require_transport()
            return capture_image(transport, fmt)

    def capture(self, fmt: str = "PNG", filename: str = "") -> dict[str, Any]:
        with self.lock:
            transport = self._require_transport()
            ctrl = TriggerController(transport)
            status = ""
            try:
                status = ctrl.status()
            except DhoCaptureError:
                status = ""
            payload = capture_image(transport, fmt)
            out_dir = Path(self.config.http.output_root)
            out_dir.mkdir(parents=True, exist_ok=True)
            fmt = fmt.upper()
            name = filename or f"shot_{time.strftime('%Y%m%d_%H%M%S')}.{fmt.lower()}"
            name = Path(name).name  # no path traversal
            (out_dir / name).write_bytes(payload)
            self._append_manifest(out_dir, name, fmt, status)
            self.state.last_frame = name
            return {
                "ok": True,
                "file": name,
                "bytes": len(payload),
                "format": fmt,
                "trigger_status": status,
                "download_url": f"/api/v1/files/{name}",
            }

    def _append_manifest(self, out_dir: Path, name: str, fmt: str, status: str) -> None:
        manifest = out_dir / "manifest.json"
        records: list[dict[str, Any]] = []
        if manifest.exists():
            try:
                loaded = json.loads(manifest.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    records = loaded
            except (json.JSONDecodeError, OSError):
                records = []
        records.append(
            {
                "file": name,
                "format": fmt,
                "trigger_status": status,
                "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "source": "http",
            }
        )
        manifest.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")

    def trigger_state(self) -> dict[str, Any]:
        with self.lock:
            return self.trigger().read_state().as_dict()

    def set_trigger(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            cfg = TriggerConfig(
                type=str(payload.get("mode") or payload.get("type") or self.trigger_cfg.type),
                mode=str(payload.get("mode") or self.trigger_cfg.mode),
                source=str(payload.get("source") or self.trigger_cfg.source),
                slope=str(payload.get("slope") or self.trigger_cfg.slope),
                level=float(payload.get("level", self.trigger_cfg.level)),
                sweep=str(payload.get("sweep") or self.trigger_cfg.sweep),
                poll_interval_ms=int(payload.get("poll_interval_ms", self.trigger_cfg.poll_interval_ms)),
                timeout_ms=int(payload.get("timeout_ms", self.trigger_cfg.timeout_ms)),
            )
            ctrl = self.trigger()
            cmds = ctrl.apply(cfg)
            # Keep the config object in sync: SerialSyncService pre-arms from
            # ``config.trigger`` when a session starts, so a GUI edit must be
            # visible there too, not only on this attribute.
            self.trigger_cfg = cfg
            self.config.trigger = cfg
            return {"ok": True, "commands": cmds, "state": ctrl.read_state().as_dict()}

    def fire_trigger(self) -> dict[str, Any]:
        with self.lock:
            ctrl = self.trigger()
            ctrl.force()
            time.sleep(0.2)
            return {"ok": True, "status": ctrl.status()}

    def set_running(self, running: bool) -> dict[str, Any]:
        """Resume or freeze acquisition; needed after an external stop."""
        with self.lock:
            ctrl = self.trigger()
            if running:
                ctrl.run()
            else:
                ctrl.stop()
            return {"ok": True, "running": running}

    def wait_and_capture(self, payload: dict[str, Any]) -> dict[str, Any]:
        timeout_ms = int(payload.get("timeout_ms", self.config.trigger.timeout_ms))
        fmt = str(payload.get("format", self.config.capture.format)).upper()
        with self.lock:
            ctrl = self.trigger()
            if payload.get("configure", True):
                cfg = self.trigger_cfg
                if "level" in payload or "source" in payload or "slope" in payload:
                    cfg = TriggerConfig(
                        type=self.trigger_cfg.type,
                        mode=self.trigger_cfg.mode,
                        source=str(payload.get("source", self.trigger_cfg.source)),
                        slope=str(payload.get("slope", self.trigger_cfg.slope)),
                        level=float(payload.get("level", self.trigger_cfg.level)),
                        sweep=str(payload.get("sweep", self.trigger_cfg.sweep)),
                        poll_interval_ms=self.trigger_cfg.poll_interval_ms,
                        timeout_ms=timeout_ms,
                    )
                    ctrl.apply(cfg)
                    self.trigger_cfg = cfg
                    self.config.trigger = cfg
            status = ctrl.arm_and_wait(timeout_ms=timeout_ms)
            payload_bytes = capture_image(self._require_transport(), fmt)
            out_dir = Path(self.config.http.output_root)
            out_dir.mkdir(parents=True, exist_ok=True)
            name = Path(str(payload.get("filename") or f"trigger_{time.strftime('%Y%m%d_%H%M%S')}.{fmt.lower()}")).name
            (out_dir / name).write_bytes(payload_bytes)
            self._append_manifest(out_dir, name, fmt, status)
            return {
                "ok": True,
                "file": name,
                "bytes": len(payload_bytes),
                "trigger_status": status,
                "download_url": f"/api/v1/files/{name}",
            }

    # ----- recording --------------------------------------------------
    def start_screen_recording(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.job.running or (self.job.thread is not None and self.job.thread.is_alive()):
            raise DhoCaptureError("A recording is already running")
        with self.lock:
            self._require_transport()
        session = str(payload.get("session") or f"session_{time.strftime('%Y%m%d_%H%M%S')}")
        interval_ms = int(payload.get("interval_ms", self.config.record_screen.interval_ms))
        duration_s = float(payload.get("duration_s", self.config.record_screen.duration_s))
        fmt = str(payload.get("format", self.config.capture.format)).upper()
        wait_trigger = bool(payload.get("wait_trigger", self.config.record_screen.wait_trigger))
        requested_mode = (
            payload.get("mode") or payload.get("waveform_mode") or self.waveform_mode
        )
        wave_mode = self.set_waveform_mode(requested_mode)["mode"]
        srate_result = None
        hz = payload.get("srate_hz", payload.get("sample_rate_hz"))
        if hz is None:
            hz = getattr(self.config.record_screen, "target_srate_hz", 0)
        if hz:
            srate_result = self.set_sample_rate(hz)
        # Per-frame waveform capture; request may override the configured channels.
        if "waveform_channels" in payload:
            raw_ch = payload["waveform_channels"]
            if isinstance(raw_ch, str):
                wave_channels = [c.strip() for c in raw_ch.split(",") if c.strip()]
            elif isinstance(raw_ch, list):
                wave_channels = [str(c).strip() for c in raw_ch if str(c).strip()]
            else:
                wave_channels = []
        else:
            wave_channels = list(self.config.record_screen.waveform_channels)
        # Waveform is the primary recording target: always keep at least CH1.
        if not wave_channels:
            wave_channels = ["CHANnel1"]
        wave_points = int(
            payload.get("waveform_points") or self.config.record_screen.waveform_points
        )
        read_fmt = str(
            payload.get("waveform_read_format")
            or getattr(self.config.record_screen, "waveform_read_format", "BYTE")
        ).upper()
        if read_fmt not in ("BYTE", "WORD"):
            raise DhoCaptureError("waveform_read_format must be BYTE or WORD")
        # Screen capture is opt-in; default off so "start recording" means data.
        capture_screen = bool(payload.get("capture_screen", False))
        out_dir = Path(self.config.http.output_root) / Path(session).name

        job = RecordingJob(
            session_dir=str(out_dir),
            running=True,
            started_at=time.time(),
            waveform_mode=wave_mode,
        )

        def _run() -> None:
            try:
                result = record_screen(
                    self._require_transport(),
                    out_dir,
                    interval_ms=interval_ms,
                    duration_s=duration_s,
                    fmt=fmt,
                    wait_trigger=wait_trigger,
                    trigger=self.trigger(),
                    stop_event=job.stop_event,
                    on_frame=lambda n, entry: setattr(job, "frames", n),
                    lock=self.lock,
                    waveform_channels=wave_channels,
                    waveform_points=wave_points,
                    waveform_format=self.config.storage.format,
                    waveform_mode=wave_mode,
                    waveform_read_format=read_fmt,
                    capture_screen=capture_screen,
                )
                job.result = result
            except Exception as exc:  # noqa: BLE001
                job.error = f"{type(exc).__name__}: {exc}"
            finally:
                job.running = False

        job.thread = threading.Thread(target=_run, name="dho-record", daemon=True)
        self.job = job
        job.thread.start()
        return {
            "ok": True,
            "session": Path(job.session_dir).name,
            "session_dir": job.session_dir,
            "interval_ms": interval_ms,
            "duration_s": duration_s,
            "waveform_channels": wave_channels,
            "waveform_points": wave_points,
            "waveform_mode": wave_mode,
            "waveform_read_format": read_fmt,
            "srate": srate_result,
            "capture_screen": capture_screen,
        }

    def recording_status(self) -> dict[str, Any]:
        job = self.job
        out: dict[str, Any] = {
            "running": job.running,
            "session_dir": job.session_dir,
            "frames": job.frames,
            "elapsed_s": round(time.time() - job.started_at, 1) if job.started_at else 0,
            "waveform_mode": job.waveform_mode,
            "error": job.error,
        }
        if job.result is not None:
            out["result"] = job.result.as_dict()
        return out

    def stop_screen_recording(self) -> dict[str, Any]:
        job = self.job
        if job.thread is None or not job.thread.is_alive():
            return {"ok": True, "running": False, "frames": job.frames}
        job.stop_event.set()
        job.thread.join(timeout=20)
        return {"ok": True, **self.recording_status()}

    # ----- local recording (scenario 4) ------------------------------
    def _local_busy(self) -> bool:
        return self.job.running or (self.job.thread is not None and self.job.thread.is_alive())

    def local_record_start(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Arm local recording; mutually exclusive with remote screen recording."""
        if self._local_busy() or self.local_record.job.is_active():
            raise DhoCaptureError(
                "A recording is already running (remote or local)"
            )
        with self.lock:
            self._require_transport()
            # Bind the trigger controller once a transport exists (lazy).
            self.local_record._trigger = self.trigger()
            result = self.local_record.arm(payload)
            job = self.local_record.job
            job.thread = threading.Thread(
                target=self.local_record.run, name="dho-local-record", daemon=True
            )
        job.thread.start()
        return {"ok": True, **result}

    def local_record_stop(self) -> dict[str, Any]:
        return self.local_record.stop()

    def local_record_status(self) -> dict[str, Any]:
        return self.local_record.status()

    def local_record_retry(self) -> dict[str, Any]:
        if self._local_busy():
            raise DhoCaptureError("Stop the remote recording before retrying")
        return self.local_record.retry()

    def local_record_transfers(self) -> dict[str, Any]:
        job = self.local_record.job
        return {
            "ok": True,
            "session": job.session,
            "file_a": job.file_a,
            "transfer": job.progress.as_dict() if job.progress else None,
        }

    def record_mode(self) -> dict[str, Any]:
        """Return which recording mode is active, for the unified stop button."""
        remote = self._local_busy()
        local_job = self.local_record.job
        local = local_job.is_active()
        if local:
            mode = "local"
        elif remote:
            mode = "remote"
        else:
            mode = "none"
        return {
            "ok": True,
            "mode": mode,
            "remote": {
                "running": self.job.running,
                "frames": self.job.frames,
            },
            "local": local_job.as_dict(),
        }

    def stop_recording(self) -> dict[str, Any]:
        """Unified stop: terminate whichever recording is currently active."""
        mode = self.record_mode()["mode"]
        if mode == "remote":
            return {"ok": True, "stopped": "remote", **self.stop_screen_recording()}
        if mode == "local":
            return {"ok": True, "stopped": "local", **self.local_record_stop()}
        return {"ok": True, "stopped": "none", "note": "no active recording"}

    def on_sender_hit(self) -> bool:
        """Called from the sender pipeline when a rule fires (plan4 §6.4)."""
        return self.local_record.job.on_hit("sender")

    def _append_local_record_meta(self, job: Any) -> None:
        """Persist the local_record section into the session.json (P5)."""
        if not job.target_path:
            return
        session_root = Path(job.session_dir).parent
        meta_path = session_root / "session.json"
        section = {
            "trigger_source": job.trigger_source,
            "hit_source": job.hit_source,
            "hit_at": job.hit_at,
            "file_a": job.file_a,
            "scope_path": job.scope_path,
            "target_path": job.target_path,
            "points": job.total_points,
            "copied_points": (
                job.progress.next_point - 1 if job.progress else 0
            ),
            "sha256": job.progress.partial_sha256 if job.progress else "",
            "status": job.state.lower(),
        }
        data: dict[str, Any] = {"local_record": section}
        if meta_path.exists():
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            data["local_record"] = section
        else:
            data = {
                "session_dir": str(session_root),
                "started_at": job.hit_at,
                "local_record": section,
            }
        meta_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def list_record_sessions(self) -> dict[str, Any]:
        """List screen-recording sessions by reading each session.json."""
        root = self._root()
        sessions: list[dict[str, Any]] = []
        if root.exists():
            for meta in sorted(root.glob("*/session.json")):
                try:
                    data = json.loads(meta.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                name = meta.parent.name
                frames = data.get("frames") or []
                sessions.append(
                    {
                        "name": name,
                        "session_dir": data.get("session_dir", name),
                        "frame_count": data.get("frame_count", len(frames)),
                        "started_at": data.get("started_at", ""),
                        "finished_at": data.get("finished_at", ""),
                        "interval_ms": data.get("requested_interval_ms", 0),
                        "duration_s": data.get("requested_duration_s", 0),
                        "effective_fps": data.get("effective_fps", 0),
                        "stopped_early": data.get("stopped_early", False),
                        "errors": data.get("errors", []),
                        "format": data.get("format", "PNG"),
                        "capture_screen": data.get("capture_screen", True),
                        "frames": frames,
                    }
                )
        sessions.sort(key=lambda s: s.get("started_at", ""), reverse=True)
        return {"ok": True, "count": len(sessions), "sessions": sessions}

    def start_waveform_recording(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            transport = self._require_transport()
            frames = int(payload.get("frames", self.config.record_waveform.frames))
            interval = float(payload.get("interval", self.config.record_waveform.interval))
            return start_waveform_recording(transport, frames=frames, interval_s=interval)

    def stop_waveform_recording(self) -> dict[str, Any]:
        with self.lock:
            return stop_waveform_recording(self._require_transport())

    def waveform_state(self) -> dict[str, Any]:
        with self.lock:
            return waveform_record_state(self._require_transport()).as_dict()

    # ----- waveform data / external stop ------------------------------
    def _waveform_root(self) -> Path:
        return Path(self.config.storage.waveform_dir).resolve()

    def _sample_root(self) -> Path:
        return Path(self.config.storage.sample_dir).resolve()

    def _index_path(self) -> Path:
        return self._waveform_root() / "waveform_index.json"

    def _read_index(self) -> list[dict[str, Any]]:
        path = self._index_path()
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError):
            return []

    def _write_index(self, entries: list[dict[str, Any]]) -> None:
        path = self._index_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entries[-100:], ensure_ascii=False, indent=2), encoding="utf-8")

    def _resolve_in(self, root: Path, name: str) -> Path:
        candidate = (root / name).resolve()
        if not str(candidate).startswith(str(root)) or not candidate.is_file():
            raise DhoCaptureError(f"File not found: {name}")
        return candidate

    def _snapshot_name(self, channel: str, fmt: str) -> str:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        suffix = f"{int(time.time() * 1000) % 1000:03d}"
        safe = channel.lower().replace("channel", "ch")
        return f"wave_{stamp}_{suffix}_{safe}.{fmt}"

    def _acquire_waveform(self, payload: dict[str, Any]) -> Waveform:
        """Read one waveform under the device lock."""
        cfg = self.config
        with self.lock:
            transport = self._require_transport()
            channel = str(payload.get("channel") or cfg.waveform.channel)
            raw_mode = str(payload.get("mode") or cfg.waveform.mode)
            mode = {"NORMAL": "NORMal", "MAXIMUM": "MAXimum", "RAW": "RAW"}.get(
                raw_mode.upper(), raw_mode
            )
            raw_fmt = str(payload.get("format") or cfg.waveform.format)
            fmt = {"ASCII": "ASCii", "WORD": "WORD", "BYTE": "BYTE"}.get(
                raw_fmt.upper(), raw_fmt
            )
            default_points = (
                cfg.storage.preview_points if mode == "NORMal"
                else cfg.storage.snapshot_points
            )
            points = int(payload.get("points") or default_points)
            return read_waveform(transport, channel=channel, mode=mode, fmt=fmt, points=points)

    def _save_waveform(self, wf: Waveform, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        fmt = self.config.storage.format.lower()
        name = self._snapshot_name(wf.channel, fmt)
        target = self._waveform_root() / name
        write_waveform(wf, target, fmt)
        extras = dict(extra or {})
        # A group ties all channels saved by one multi-channel capture together
        # so the console can overlay them again later. Fall back to a per-file
        # id for standalone snapshots and for older entries without the field.
        group = extras.pop("group", None) or name.rsplit("_", 2)[0]
        entry = {
            "id": name,
            "file": name,
            "channel": wf.channel,
            "mode": wf.mode,
            "format": fmt,
            "points": len(wf),
            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "xincrement": wf.preamble.xincrement,
            "group": group,
            **extras,
        }
        self._write_index([*self._read_index(), entry])
        return {"id": name, "file": name, "path": str(target), "saved": True}

    @staticmethod
    def _channels_from(payload: dict[str, Any]) -> list[str]:
        """Accept either ``channels=[...]`` or a legacy single ``channel``."""
        raw = payload.get("channels")
        if isinstance(raw, list):
            channels = [str(c).strip() for c in raw if str(c).strip()]
        elif isinstance(raw, str):
            channels = [c.strip() for c in raw.split(",") if c.strip()]
        else:
            channels = []
        if not channels and payload.get("channel"):
            channels = [str(payload["channel"])]
        return channels

    def waveform_preview(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Live NORMal-mode waveform(s) for the browser canvas (not persisted)."""
        request = {"mode": "NORMal", **payload}
        channels = self._channels_from(request)
        if len(channels) > 1:
            series = [
                waveform_payload(self._acquire_waveform({**request, "channel": ch}), source="live", snapshot="")
                for ch in channels
            ]
            return {
                "ok": True, "multi": True, "channels": channels, "series": series,
                "points": series[0]["points"], "mode": series[0]["mode"], "source": "live",
            }
        wf = self._acquire_waveform(request)
        return waveform_payload(wf, source="live", snapshot="")

    def waveform_snapshot(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Read waveform(s) now and persist them according to [storage]."""
        channels = self._channels_from(payload)
        if len(channels) > 1:
            now = time.time()
            group = f"wave_{time.strftime('%Y%m%d_%H%M%S', time.localtime(now))}_{int(now * 1000) % 1000:03d}"
            series = []
            for ch in channels:
                wf = self._acquire_waveform({**payload, "channel": ch})
                series.append(waveform_payload(wf, source="snapshot", **self._save_waveform(wf, {"group": group})))
            return {
                "ok": True, "multi": True, "channels": channels, "series": series,
                "points": series[0]["points"], "mode": series[0]["mode"], "source": "snapshot",
            }
        wf = self._acquire_waveform(payload)
        return waveform_payload(wf, source="snapshot", **self._save_waveform(wf))

    def external_stop(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Freeze acquisition on an external signal and snapshot the memory.

        Any third-party program can call ``POST /api/v1/external/stop``.
        The scope is left in STOP so the operator can inspect the exact
        moment; the waveform is read in RAW mode from device memory.
        """
        with self.lock:
            transport = self._require_transport()
            transport.write(":STOP")
            time.sleep(0.15)
        request = {"mode": "RAW", **payload}
        channels = self._channels_from(request)
        stopped_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        extra = {"stopped_at": stopped_at, "event": "external_stop"}

        if len(channels) > 1:
            now = time.time()
            group = f"wave_{time.strftime('%Y%m%d_%H%M%S', time.localtime(now))}_{int(now * 1000) % 1000:03d}"
            series = []
            for ch in channels:
                wf = self._acquire_waveform({**request, "channel": ch})
                series.append(
                    waveform_payload(
                        wf, source="external_stop", scope_stopped=True,
                        stopped_at=stopped_at, **self._save_waveform(wf, {**extra, "group": group}),
                    )
                )
            first = series[0]
            return {
                "ok": True, "multi": True, "channels": channels, "series": series,
                "source": "external_stop", "scope_stopped": True, "stopped_at": stopped_at,
                "mode": "RAW", "channel": first["channel"], "points": first["points"],
                "times": first["times"], "voltages": first["voltages"],
                "preamble": first["preamble"], "file": first["file"], "path": first["path"],
            }

        wf = self._acquire_waveform(request)
        return waveform_payload(
            wf,
            source="external_stop",
            scope_stopped=True,
            stopped_at=stopped_at,
            **self._save_waveform(wf, extra),
        )

    def list_snapshots(self) -> dict[str, Any]:
        """Snapshots saved from the viewer plus waveforms from recording sessions.

        The two live in different places: direct snapshots are tracked in
        ``waveforms/waveform_index.json``, while ``record_screen()`` writes CSVs
        next to the screenshots in ``captures/session_*/``.  Exposing both here lets
        the waveform page load any frame of a recorded session, using the same
        ``session_YYYYMMDD_HHMMSS`` name as the replay panel.
        """
        entries: list[dict[str, Any]] = list(self._read_index())
        root = self._root()
        for manifest in sorted(root.glob("session_*/session.json")):
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            session_name = manifest.parent.name
            for frame in data.get("frames", []) if isinstance(data, dict) else []:
                seq = int(frame.get("seq") or 0)
                for wave in frame.get("waveforms", []):
                    rel = str(wave.get("file") or "")
                    if not rel or not (manifest.parent / rel).is_file():
                        continue
                    file_key = f"{session_name}/{rel}"
                    entries.append({
                        "id": file_key,
                        "file": file_key,
                        "channel": wave.get("channel", ""),
                        "mode": frame.get("waveform_mode", ""),
                        "format": "csv",
                        "points": int(wave.get("points") or 0),
                        "saved_at": frame.get("saved_at", ""),
                        "xincrement": wave.get("xincrement", 0),
                        # One dropdown entry per recorded frame: selecting it
                        # overlays all channels captured in that frame.
                        "group": f"{session_name}/frame_{seq:06d}",
                        "session": session_name,
                        "frame": seq,
                        "source": "recorded_session",
                    })
        # Device-saved captures (e.g. captures/session_20261222_150000/) have
        # no session.json because they were written by :SAVE:WAVeform on the
        # scope, not by this app.  Discover their native Rigol CSVs so the
        # "刷新列表" dropdown can load and decode them directly.
        known = {str(e.get("file") or "") for e in entries}
        for session_dir in sorted(root.glob("session_*/")):
            if (session_dir / "session.json").exists():
                continue
            # The scope's RTC is often unset (files carry a 2013 mtime), so
            # the filesystem timestamp would push a brand-new capture to the
            # bottom of the dropdown. Trust the session_YYYYMMDD_HHMMSS
            # directory name written when the files were copied off the
            # device; fall back to mtime only for non-standard names.
            stamp = re.fullmatch(r"session_(\d{8})_(\d{6})", session_dir.name)
            if stamp:
                try:
                    session_saved_at = time.strftime(
                        "%Y-%m-%dT%H:%M:%S",
                        time.strptime("".join(stamp.groups()), "%Y%m%d%H%M%S"),
                    )
                except ValueError:
                    session_saved_at = ""
            else:
                session_saved_at = ""
            # Group native CSVs by their t0: channels captured at the same
            # instant overlay as one frame, while separate triggers (e.g. two
            # CH1 files 352 us apart) become separate dropdown entries.
            frames: dict[str, list[dict[str, Any]]] = {}
            for csv_path in sorted(session_dir.glob("*.csv")):
                rel = f"{session_dir.name}/{csv_path.name}"
                if rel in known:
                    continue
                try:
                    with csv_path.open("r", encoding="utf-8", errors="replace") as fh:
                        header = fh.readline()
                        points = sum(1 for _ in fh)
                except OSError:
                    continue
                match = re.match(r"^\s*CH(\d+)V\b", header, re.IGNORECASE)
                if not match:
                    continue
                tinc = re.search(r"tInc\s*=\s*([-+0-9.eE]+)", header, re.IGNORECASE)
                t0 = re.search(r"t0\s*=\s*([-+0-9.eE]+)", header, re.IGNORECASE)
                saved_at = session_saved_at
                if not saved_at:
                    try:
                        saved_at = time.strftime(
                            "%Y-%m-%dT%H:%M:%S", time.localtime(csv_path.stat().st_mtime)
                        )
                    except OSError:
                        saved_at = ""
                frames.setdefault(t0.group(1) if t0 else "", []).append({
                    "id": rel,
                    "file": rel,
                    "channel": f"CHANnel{match.group(1)}",
                    "mode": "RAW",
                    "format": "csv",
                    "points": points,
                    "saved_at": saved_at,
                    "xincrement": float(tinc.group(1)) if tinc else 0,
                    "session": session_dir.name,
                    "source": "device_csv",
                })
            for key, items in frames.items():
                tag = items[0]["file"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
                group = f"{session_dir.name}/{tag}"
                for item in items:
                    entries.append({**item, "group": group})
        return {"ok": True, "count": len(entries), "snapshots": entries}

    def load_snapshot(self, name: str) -> dict[str, Any]:
        # Nested names (recorded sessions) are relative to captures/, plain
        # snapshot names to captures/waveforms/. Both stay inside that root.
        # Decode once here so URL-encoded '/' (%2F) also counts as nested.
        decoded = unquote(name)
        root = self._root() if "/" in decoded or "\\" in decoded else self._waveform_root()
        target = self._resolve_in(root, decoded)
        wf = read_waveform_file(target)
        return waveform_payload(wf, source="snapshot", id=name, file=name, path=str(target), saved=True)

    def save_cursor_sample(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Persist the sample currently under the cursor in the web viewer."""
        fmt = self.config.storage.format.lower()
        name = f"samples_{time.strftime('%Y%m%d')}.{fmt}"
        target = self._sample_root() / name
        record = {
            "index": int(payload.get("index", 0)),
            "time_s": f"{float(payload.get('time_s', 0.0)):.12g}",
            "voltage_v": f"{float(payload.get('voltage_v', 0.0)):.9g}",
            "channel": str(payload.get("channel", "")),
            "snapshot": str(payload.get("snapshot", "")),
            "note": str(payload.get("note", "")),
            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        append_sample_record(target, fmt, record)
        return {"ok": True, "file": name, "path": str(target), "sample": record}

    # ----- files ------------------------------------------------------
    def _root(self) -> Path:
        return Path(self.config.http.output_root).resolve()

    def list_files(self) -> dict[str, Any]:
        root = self._root()
        items: list[dict[str, Any]] = []
        if root.exists():
            for p in sorted(root.rglob("*")):
                if not p.is_file() or p.name == "manifest.json":
                    continue
                rel = p.relative_to(root).as_posix()
                items.append(
                    {
                        "name": rel,
                        "bytes": p.stat().st_size,
                        "modified": time.strftime(
                            "%Y-%m-%dT%H:%M:%S", time.localtime(p.stat().st_mtime)
                        ),
                        "url": f"/api/v1/files/{rel}",
                    }
                )
        return {"ok": True, "root": str(root), "count": len(items), "files": items}

    def resolve_file(self, name: str) -> Path:
        root = self._root()
        candidate = (root / unquote(name)).resolve()
        if not str(candidate).startswith(str(root)) or not candidate.is_file():
            raise DhoCaptureError(f"File not found: {name}")
        return candidate


CONSOLE_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>DHO924S 控制台</title>
<style>
 body{font-family:system-ui,"Segoe UI",sans-serif;margin:0;background:#0f1419;color:#e6edf3}
 header{padding:12px 18px;background:#161b22;border-bottom:1px solid #30363d;display:flex;gap:14px;align-items:center}
 h1{font-size:15px;margin:0;font-weight:600}
 .dot{width:9px;height:9px;border-radius:50%;background:#8b949e}
 .dot.on{background:#3fb950}
 .metric{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#7ee787;background:#0d1117;border:1px solid #30363d;border-radius:12px;padding:3px 9px;white-space:nowrap}
 main{display:grid;grid-template-columns:minmax(560px,1fr) 8px 330px;gap:8px;padding:14px;align-items:start}
 .vsplit{cursor:col-resize;background:#21262d;border:1px solid #30363d;border-radius:4px;
  min-height:420px;position:relative;touch-action:none;transition:background .15s}
 .vsplit:hover,.vsplit.dragging{background:#1f6feb;border-color:#1f6feb}
 .vsplit::after{content:'⋮';position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);
  color:#8b949e;font-size:14px;pointer-events:none}
 .vsplit:hover::after,.vsplit.dragging::after{color:#fff}
 .card{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:12px}
 .card h2{font-size:13px;margin:0 0 10px;color:#8b949e;font-weight:600;text-transform:uppercase;letter-spacing:.4px}
 img{width:100%;border-radius:6px;background:#000;display:block}
 label{display:block;font-size:12px;color:#8b949e;margin:8px 0 3px}
 input,select{width:100%;padding:6px;border-radius:5px;border:1px solid #30363d;background:#0d1117;color:#e6edf3;font-size:12px;box-sizing:border-box}
 .row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
 .usbChip{font-size:11px;color:#8b949e;white-space:nowrap;padding:3px 7px;border-radius:10px;
  border:1px solid #30363d;background:#0d1117}
 .usbChip.ok{color:#3fb950;border-color:#238636}
 .usbChip.warn{color:#d29922;border-color:#9e6a03}
 .usbChip.bad{color:#f85149;border-color:#da3633}
 .row>*{flex:1}
 button{margin-top:8px;width:100%;padding:7px;border-radius:5px;border:1px solid #30363d;background:#21262d;color:#e6edf3;font-size:12px;cursor:pointer}
 button:hover{background:#30363d}
 button.primary{background:#1f6feb;border-color:#1f6feb}
 button.headerBtn{width:auto;margin:0;padding:6px 12px;flex:0 0 auto}
 button.warn{background:#9e3b2e;border-color:#9e3b2e}
 button.sel{background:#1f6feb;border-color:#1f6feb}
 button:disabled{opacity:.45;cursor:not-allowed}
 button:disabled:hover{background:#21262d}
 button.primary:disabled:hover{background:#1f6feb}
 pre{font-size:11px;background:#0d1117;padding:8px;border-radius:5px;overflow:auto;max-height:150px;margin:8px 0 0;color:#7ee787}
 .tabs{display:flex;gap:6px;margin-bottom:10px}
 .tabs button{margin:0}
 canvas{width:100%;height:auto;background:#0d1117;border:1px solid #30363d;border-radius:6px;display:block;touch-action:none}
 #annCanvas{margin-top:6px}
 .readout{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#7ee787;background:#0d1117;padding:7px 9px;border-radius:5px;margin-top:8px}
 .hint{font-size:11px;color:#8b949e;margin-top:6px}
 .chbox{display:flex;gap:12px;align-items:center;flex-wrap:wrap;font-size:12px}
 .chbox label{margin:0;white-space:nowrap;color:#e6edf3}
 .chbox input{width:auto}
 .ruleHead,.ruleRow{display:grid;grid-template-columns:58px 86px minmax(60px,1fr) 22px;gap:4px;align-items:center;margin:5px 0}
 .triggerGrid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px}
 .triggerGrid>div{min-width:0}.triggerGrid label{margin:0 0 3px;white-space:nowrap}
 .triggerGrid input,.triggerGrid select{min-width:0;font-size:11px;padding:5px}
 .ruleHead{font-size:10px;color:#8b949e;margin:8px 0 2px}
 .ruleRow input,.ruleRow select{min-width:0;width:100%;font-size:11px;padding:4px}
 .ruleRow button{width:22px;margin:0;padding:3px 0}
 .caseLbl{display:flex;align-items:center;gap:4px;margin:0;white-space:nowrap;font-size:11px;color:#e6edf3}
 .caseLbl input{width:auto;margin:0;padding:0}
 .commonRow{display:flex;gap:6px;align-items:center;flex-wrap:wrap;font-size:11px}
 .commonRow select{max-width:168px}.commonRow input[type=number]{width:72px}
 .mini{font-size:10px;color:#8b949e;line-height:1.5;margin:4px 0}
 .overlay{position:fixed;inset:0;background:rgba(0,0,0,.82);display:none;z-index:50;flex-direction:column;align-items:center;justify-content:center;gap:10px;padding:18px}
 .overlay.on{display:flex}
 .overlay img{width:auto;max-width:min(94vw,1100px);max-height:70vh;object-fit:contain;border-radius:6px}
 .overlay canvas{width:min(94vw,1100px);height:60vh;background:#0d1117;border:1px solid #30363d;border-radius:6px}
 .hoverReadout{position:absolute;pointer-events:none;background:rgba(13,17,23,.92);border:1px solid #30363d;
  border-radius:6px;padding:6px 9px;font:12px/1.5 ui-monospace,monospace;color:#c9d1d9;white-space:nowrap;z-index:2}
 .bar{display:flex;gap:8px;align-items:center;width:min(94vw,1100px);color:#c9d1d9;font-size:12px;flex-wrap:wrap}
 .bar button{width:auto;margin:0;padding:6px 10px}
 .bar input[type=range]{flex:1;min-width:180px;padding:0}
 .bar select{width:auto;padding:5px}
 .secTitle{font-size:11px;color:#7ee787;margin:14px 0 4px;padding-bottom:4px;border-bottom:1px solid #30363d;font-weight:600}
 .hide{display:none!important}
 .decodeParamsGrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px}
 .decodeParamsGrid label{margin:0;white-space:nowrap;font-size:11px}
 .decodeParamsGrid input,.decodeParamsGrid select{min-width:0;font-size:11px;padding:5px}
 table.frameTable{border-collapse:collapse;width:100%;font-family:ui-monospace,Consolas,monospace;font-size:11px;margin-top:8px}
 .frameTable td,.frameTable th{border:1px solid #30363d;padding:3px 5px;text-align:left;white-space:nowrap}
 .frameTable tbody tr{cursor:pointer}.frameTable tbody tr:hover{background:#1f6feb33}
 .frameTable tr.err{color:#f85149}.frameTable tr.sel{background:#1f6feb55}
 .annLegend{display:flex;gap:10px;flex-wrap:wrap;font-size:10px;color:#8b949e;margin-top:4px}
 .annLegend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:3px;vertical-align:middle}
</style></head><body>
<header><span class="dot" id="dot"></span><h1>DHO924S 控制台</h1>
<button class="headerBtn primary" onclick="openRemoteControl()" title="打开示波器内置 Web Control 远程桌面">远程控制</button>
<span class="metric" id="srate" title="设备 :ACQuire:SRATe?">采样率 —</span>
<span class="metric" id="bw" title="最近 5 秒 SCPI 载荷平均传输速率">带宽 —</span>
<span id="idn" style="font-size:12px;color:#8b949e"></span></header>
<main>
 <div id="leftPane">
  <div class="card" id="receiverCard"><h2>接收方配置</h2>
   <div class="secTitle">设备连接（示波器 / USB TMC 或 LAN VXI-11）</div>
   <div class="row">
    <select id="connMode"><option value="auto">auto</option><option value="usb">USB TMC</option><option value="vxi11">LAN VXI-11</option><option value="lan_socket">LAN Socket（兼容备选）</option></select>
    <input id="connIp" placeholder="示波器 IP，如 192.168.1.100">
   </div>
   <div class="row">
    <input id="connPort" type="number" value="5025" title="SCPI socket 端口">
    <input id="connVid" value="0x1AB1" title="USB VID">
    <input id="connPid" value="0x044C" title="USB PID">
   </div>
   <div class="row"><button onclick="listConnections()">扫描设备</button><button class="primary" onclick="applyConnection()">应用并连接</button><button onclick="resetUsb()" title="释放并重新打开 USB 设备句柄，清除停滞的 Bulk 管道">USB 复位</button></div>
   <pre id="connOut">未连接。选择 USB 或填写 IP 后点「应用并连接」。</pre>
   <div class="secTitle">触发设置（接收方 / 示波器）</div>
   <div class="triggerGrid">
    <div><label>触发源</label><select id="source"><option>CHANnel1</option><option>CHANnel2</option><option>CHANnel3</option><option>CHANnel4</option></select></div>
    <div><label>边沿</label><select id="slope"><option>POSitive</option><option>NEGative</option><option>RFALl</option></select></div>
    <div><label>电平 (V)</label><input id="level" type="number" step="0.1" value="1.0"></div>
    <div><label>扫描方式</label><select id="sweep"><option>AUTO</option><option>NORMal</option><option>SINGle</option></select></div>
   </div>
   <div class="row"><button onclick="setTrigger()">应用触发设置</button><button onclick="fire()">强制触发</button><button class="primary" onclick="waitTrigger()">等待触发并截图</button></div>
   <pre id="trigOut"></pre>
  </div>

  <div class="card"><h2>屏幕预览 / 波形数据</h2>
   <div class="tabs"><button id="tabShot" class="sel" onclick="switchTab('shot')">屏幕截图</button><button id="tabWave" onclick="switchTab('wave')">波形数据</button></div>
   <div id="shotPane"><img id="preview" alt="preview">
    <button class="primary" onclick="refresh()">刷新预览</button></div>
   <div id="wavePane" style="display:none">
    <div class="chbox" id="chPick">
     <label><input type="checkbox" id="ch1" checked> CH1（黄）</label>
     <label><input type="checkbox" id="ch2"> CH2（蓝）</label>
     <label><input type="checkbox" id="ch3"> CH3（紫）</label>
     <label><input type="checkbox" id="ch4"> CH4（青）</label>
     <label><input type="checkbox" id="chm1"> MATH1</label>
    </div>
    <div class="row">
     <input id="wvPoints" type="number" value="4000" min="100" max="50000" title="NORMal 预览点数">
     <button onclick="loadWavePreview()">读取当前波形</button>
     <button onclick="resumeRun()">恢复采集 RUN</button>
    </div>
    <canvas id="waveCanvas" tabindex="0"></canvas>
    <canvas id="annCanvas" tabindex="0"></canvas>
    <div class="readout" id="wvReadout">未加载波形。点击「读取当前波形」或「外部停止并快照」。</div>
    <div class="hint">时间以触发点为零点，负值表示触发前的采样 · 鼠标拖动平移 · 滚轮缩放 · 方向键移动光标 · Shift+方向键单步 · +/- 缩放 · Home/End 跳到两端</div>
    <div class="row">
     <button class="warn" onclick="waveExternalStop()">外部停止并快照</button>
     <button onclick="waveSnapshot()">保存当前波形</button>
     <button onclick="saveCursorSample()">保存光标采样点</button>
    </div>
    <div class="row">
     <button onclick="wavePan(-0.1)">← 前移</button><button onclick="wavePan(0.1)">后移 →</button>
     <button onclick="waveZoomFactor(0.6)">放大</button><button onclick="waveZoomFactor(1.6)">缩小</button>
     <button onclick="waveReset()">复位</button>
    </div>
    <div class="row"><label>历史会话（含快照与录屏会话的波形；选中即叠加该会话全部通道并自动解析，顶部通道框可再筛选；录制会话可点「回放」）</label><select id="sessionSel" onchange="loadSession()"><option value="">— 加载中 —</option></select><button onclick="refreshSnaps(true)">刷新列表</button><button onclick="openReplay()">▶ 回放</button></div>
    <pre id="wvMsg"></pre>
    <pre id="replayOut"></pre>
   </div>
  </div>

  <div class="card" id="decodeCard"><h2>协议解析（可插拔解码器）</h2>
   <div class="row">
    <div><label>解析器（含第三方插件）</label><select id="decoderSel" onchange="onDecoderChange()"><option value="">— 加载中 —</option></select></div>
    <div class="mini">解析对象取自上方「屏幕预览 / 波形数据」选中的会话，选中波形即自动解析。</div>
   </div>
   <div class="mini" id="decoderMeta">解析器版本、来源与能力将在选择后显示。</div>
   <div class="secTitle">解析参数（由解析器 schema 自动生成）</div>
   <div id="decodeParams" class="decodeParamsGrid"></div>
   <div class="secTitle">A1 / Golden 与比对</div>
   <div class="row"><input id="decodeA1" placeholder="A1 十六进制，如 AA55A65A010203（留空仅预览）"><select id="decodeAlign"><option value="sync">同步头对齐</option><option value="start">起始对齐</option></select></div>
   <div class="row"><input id="decodeSync" value="AA 55 A6 5A" placeholder="同步头"><label class="caseLbl"><input type="checkbox" id="decodeLive"> 用实时波形（需连接设备）</label></div>
   <div class="row"><button class="primary" onclick="decodeRun()">解析并比对</button><button onclick="refreshDecodeSessions()">刷新报告</button></div>
   <div class="annLegend"><span><i style="background:#39d0d8"></i>帧边界(SOF/EOF)</span><span><i style="background:#3fb950"></i>载荷</span><span><i style="background:#d2a8ff"></i>校验</span><span><i style="background:#d29922"></i>帧结果</span><span><i style="background:#f85149"></i>错误</span></div>
   <div id="decodeFrames" class="readout" style="max-height:220px;overflow:auto">尚未解析。在上方「屏幕预览 / 波形数据」选中波形后会自动解析。</div>
   <div class="row"><select id="decodeSessions"><option value="">— 解析报告 —</option></select><button onclick="openDecodeReport()">打开报告</button></div>
   <pre id="decodeOut"></pre>
  </div>
 </div>
 <div id="vsplit" class="vsplit" title="拖动调整左右栏宽度（双击恢复默认）"></div>
 <div id="rightPane">
  <div class="card" id="senderCard"><h2>发送方配置（事件触发配置）</h2>
   <div class="row">
    <div><label>设备类型</label><select id="sdDeviceType" onchange="updateSenderVisibility()"><option value="embedded">嵌入式设备</option><option value="generator">信号发生器</option></select></div>
    <div><label>接入方式</label><select id="sdMode" onchange="updateSenderVisibility()"><option value="serial">串口</option><option value="network">网络</option><option value="usb">USB</option></select></div>
   </div>
   <div id="sdSerialParams">
    <label>串口端口 / 波特率（含 USB CDC 虚拟串口）</label>
    <div class="row"><input id="syPort" placeholder="COM5"><input id="syBaud" type="number" value="115200"></div>
   </div>
   <div id="sdNetworkParams" class="hide">
    <div class="row">
     <div><label>角色</label><select id="sdNetRole"><option value="server">PC 监听</option><option value="client">PC 主动连接</option></select></div>
     <div><label>协议</label><select id="sdNetProto"><option value="tcp">TCP</option><option value="udp">UDP</option></select></div>
     <div><label>帧定界</label><select id="sdNetFraming"><option value="length_prefix">长度前缀</option><option value="line">换行</option><option value="raw">整包</option></select></div>
    </div>
    <div class="row">
     <div><label>IP</label><input id="sdNetHost" placeholder="192.168.1.50"></div>
     <div><label>端口</label><input id="sdNetPort" type="number" value="9000"></div>
     <div><label>编码</label><select id="sdNetEncoding"><option value="raw">原始字节</option><option value="hex">十六进制文本</option></select></div>
     <div><label>超时 (ms)</label><input id="sdNetTimeout" type="number" value="2000"></div>
    </div>
   </div>
   <div id="sdUsbParams" class="hide">
    <label>USB 接口类型</label>
    <select id="sdUsbIf" onchange="updateSenderVisibility()"><option value="cdc">CDC 虚拟串口</option><option value="usbtmc">USBTMC</option><option value="vendor">厂商自定义</option></select>
    <div id="sdUsbCdcParams">
     <div class="row"><input id="sdUsbPort" placeholder="COM7"><input id="sdUsbBaud" type="number" value="115200"></div>
    </div>
    <div id="sdUsbIdParams" class="hide">
     <div class="row"><input id="sdUsbVid" value="0x1AB1" title="USB VID"><input id="sdUsbPid" value="0x044C" title="USB PID"><input id="sdUsbSerial" placeholder="序列号（可选）"></div>
     <label>下发码型命令模板（{hex} 为十六进制载荷）</label>
     <input id="sdUsbCmd" placeholder=":SOURce:DATA {hex}">
    </div>
   </div>
   <div id="sdNoTextHint" class="hint hide">该接口通常拿不到文本日志：请把日志源切到「发送完成状态」，或改用接收方同步头触发；规则表中的关键字不会生效。</div>
   <div class="secTitle">日志源（通道②）</div>
   <label>类型</label>
   <select id="sdLogKind" onchange="updateSenderVisibility()"><option value="text">文本日志</option><option value="vector">测试向量文件</option><option value="status">发送完成状态</option></select>
   <div id="sdLogTextParams">
    <div class="row">
     <div><label>行编码</label><select id="sdLogEncoding"><option value="utf-8">UTF-8</option><option value="gbk">GBK</option><option value="hex">HEX</option></select></div>
     <label class="caseLbl"><input type="checkbox" id="sdStripTs"> 去掉行首时间戳</label>
    </div>
   </div>
   <div id="sdLogVectorParams" class="hide">
    <div class="row"><input id="sdVectorFile" placeholder="vectors/a1.hex"><select id="sdVectorFormat"><option value="hex">hex</option><option value="bin">bin</option><option value="ascii">ascii</option></select><input id="sdFrameMs" type="number" value="0" title="帧间隔 ms，0=立即"></div>
   </div>
   <div id="sdLogStatusParams" class="hide">
    <div class="row"><input id="sdPollCmd" placeholder=":SYSTem:STATus?"><input id="sdPollMs" type="number" value="50" title="轮询间隔 ms"></div>
   </div>
   <div class="secTitle">Golden（A1）</div>
   <div class="row">
    <div><label>来源</label><select id="sdGoldenSource"><option value="file">测试向量文件</option><option value="downlink">PC 下发码型</option><option value="tap">旁路字节</option></select></div>
    <div><label>文件</label><input id="sdGoldenFile" placeholder="vectors/a1.hex"></div>
   </div>
   <label>同步头（用于 A1 / A11 对齐）</label><input id="sdSyncHeader" value="AA 55 A6 5A">
   <div class="secTitle">事件触发配置（发送方）</div>
   <label>采集模式（命中后怎么冻结波形）</label>
   <select id="syMode" title="freeze=启动时预置触发并连续采集，命中即 STOP；rearm=命中后才武装单次触发">
    <option value="freeze">freeze（推荐）— 启动时预置触发并连续采集，命中即冻结</option>
    <option value="rearm">rearm — 命中后才武装单次触发，抓下一个触发事件</option>
   </select>
   <div class="mini">freeze 用预触发缓冲保住日志那一刻的波形；要求时基窗口大于「命中→冻结」延迟（约 0.1~0.5 s），建议 ≥ 200 ms/div。rearm 抓的是日志之后的另一个事件，与日志无时间关联。</div>
   <label class="caseLbl" title="证据写完并算完哈希后再 :RUN，保证连续命中每次都是新波形"><input type="checkbox" id="syResume" checked> 抓拍完成后自动恢复采集（连续抓拍必开）</label>
   <label>规则公共设置（对所有规则生效，不必每条重复填）</label>
   <div class="commonRow">
    <select id="syAction" title="所有规则命中后执行的动作"><option value="trigger_capture">trigger_capture（完整证据链）</option><option value="capture">capture（仅截图）</option><option value="record_screen">record_screen（多帧）</option></select>
    <label class="caseLbl" title="勾选后不区分大小写"><input type="checkbox" id="syIgnoreCase"> 忽略大小写</label>
    <label class="caseLbl">冷却ms <input id="syCool" type="number" value="2000" min="0" title="每条规则各自的冷却时间"></label>
   </div>
   <div class="mini">多条规则是「或」关系：任意一条命中即抓拍；同一行日志同时命中多条会抓拍多次，请用互斥的关键字避免重复。关键字/正则针对每一个统一事件文本，不是下面的测试样例。</div>
   <div class="ruleHead"><span>名称</span><span>匹配方式</span><span>关键字/正则</span><span></span></div>
   <div id="ruleRows"></div>
   <button onclick="addRule()">+ 添加规则</button>
   <label>测试匹配（不接设备、不开串口也能验证规则）</label>
   <div class="row"><input id="sySample" placeholder="粘贴一行样例日志，如 [12:00] ERROR=0x0001 code=5"><button onclick="testRules()">测试匹配</button></div>
   <div class="row"><button id="btnSyncStart" class="primary" onclick="syncStart()">启动联动</button><button class="warn" onclick="syncStop()">停止并生成报告</button></div>
   <div class="row"><button onclick="syncReport()">打开证据报告</button><button onclick="syncVerify()">链校验</button></div>
   <pre id="sdEndpointState">端点状态：串口 / 未启动</pre>
   <pre id="syncOut">未启动。配置规则后点「启动联动」。</pre>
  </div>
  <div class="card" id="recordCard"><h2>录制 / 回放（接收方）</h2>
   <div class="secTitle">采集 / 录制</div>
   <div class="row"><div><label>间隔 (ms)</label><input id="interval" type="number" value="200"></div>
   <div><label>时长 (s)</label><input id="duration" type="number" value="10"></div></div>
   <div class="row">
    <div><label>取数模式</label><select id="recMode"><option value="RAW" selected>RAW（冻结全采样，推荐解码）</option><option value="NORMal">NORMal（连续）</option></select></div>
    <div><label>采样率 (Hz)</label><input id="recSrate" type="number" placeholder="由 SDK 上限填入" title="留空表示使用配置中的 5 MHz 目标采样率"></div>
    <div><label>点数</label><input id="recPoints" type="number" value="20000"></div>
   </div>
   <div class="mini" id="srateHint">默认 5 MHz + RAW + BYTE + 20000 点：兼顾 LSULC 解码与 USB 近实时回传；LAN 链路会自动给出告警。实际值以回读为准。</div>
   <div class="row"><button onclick="applySrate()">应用采样率</button><button onclick="readAcquire()">读取采集设置</button></div>
   <label>波形通道（必录，至少保留一个；默认 CH1）</label>
   <div class="chbox">
    <label><input type="checkbox" id="rw1" checked> CH1</label>
    <label><input type="checkbox" id="rw2"> CH2</label>
    <label><input type="checkbox" id="rw3"> CH3</label>
    <label><input type="checkbox" id="rw4"> CH4</label>
   </div>
   <div class="chbox"><label><input type="checkbox" id="recShot"> 同时录屏（每帧截图，默认关闭）</label></div>
   <div class="secTitle">本地录制（触发命中 → 存示波器 → 断点回传）</div>
   <div class="row"><div><label>触发来源</label><select id="localTrigSource"><option value="any">任一方</option><option value="sender">发送方</option><option value="receiver">接收方（示波器）</option></select></div>
   <div><label>回传分块(点)</label><input id="localChunk" type="number" value="10000"></div></div>
   <button id="btnStartRec" class="primary" onclick="startRec()">远程录制</button>
   <button id="btnLocalRec" onclick="startLocalRec()">本地录制</button>
   <button id="btnStopRec" disabled onclick="stopRec()">停止录制</button>
   <div class="mini" id="recModeOut">当前任务：无</div>
   <div class="mini" id="localRecOut">本地录制状态：未布防</div>
   <button id="btnLocalRecRetry" disabled onclick="retryLocalRec()">断点续传</button>
   <pre id="recOut">远程录制：波形经 SDK 直接写入 PC。开始后按钮变灰、「停止录制」可用。</pre>
   <div class="mini">回放已移至左侧「屏幕预览 / 波形数据」面板：在「历史会话」中选中录制会话后点「▶ 回放」。</div>
  </div>

  <div class="card"><h2>文件</h2><pre id="files"></pre></div>
 </div>
</main>
<div id="replayOverlay" class="overlay">
 <div class="bar" style="justify-content:space-between"><b id="replayTitle">回放</b><button onclick="closeReplay()" style="background:#9e3b2e">关闭 ✕</button></div>
 <img id="replayImg" alt="回放帧">
 <div id="replayCanvasWrap" style="position:relative;display:none">
  <canvas id="replayCanvas"></canvas>
  <div id="replayHover" class="hoverReadout" style="display:none"></div>
 </div>
 <div class="bar">
  <button onclick="replayStep(-1)">◀ 上一帧</button>
  <button id="replayPlay" class="primary" onclick="replayToggle()">▶ 播放</button>
  <button onclick="replayStep(1)">下一帧 ▶</button>
  <input id="replaySeek" type="range" min="0" max="0" value="0" oninput="replaySeekTo(this.value)">
  <span id="replayPos">0 / 0</span>
  <select id="replaySpeed"><option value="1">1×</option><option value="2">2×</option><option value="0.5">0.5×</option><option value="4">4×</option></select>
 </div>
 <div id="replayMeta" class="bar" style="justify-content:flex-start"></div>
</div>
<script>
const out=(id,v)=>document.getElementById(id).textContent=typeof v==='string'?v:JSON.stringify(v,null,1);
async function j(url,opt){const r=await fetch(url,opt);return r.json();}
const post=(url,body)=>j(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});
let currentTab='shot',WAVE=null,cursor=0,view={a:0,b:0},drag=null,annDrag=null;
let DECODE_ANNOT=[],DECODE_SEL=-1;  // v3.3: waveform annotation track
const WAVE_BASE_H=380,ANN_MIN_H=38,ANN_MAX_H=260;
let ANN_H=84;  // 解码标注轨道高度，可拖动轨道上沿向下拉长
// 解码标注按「段类型」分色：帧边界(SOF/EOF)=青、载荷=绿、校验=紫、帧结果=黄、错误=红。
// 取色规则见 drawDecodeAnnotations：danger 优先红，否则按 kind 段色，不再让 info 盖掉段色。
const ANN_COLOR={info:'#3fb950',warning:'#d29922',danger:'#f85149',address:'#58a6ff',data:'#3fb950',error:'#f85149',crc:'#d2a8ff',start:'#39d0d8',stop:'#39d0d8',frame:'#d29922'};
const canvas=document.getElementById('waveCanvas'),ctx=canvas.getContext('2d');
const annCanvas=document.getElementById('annCanvas'),annCtx=annCanvas.getContext('2d');
function switchTab(t){
 currentTab=t;
 document.getElementById('shotPane').style.display=t==='shot'?'':'none';
 document.getElementById('wavePane').style.display=t==='wave'?'':'none';
 document.getElementById('tabShot').className=t==='shot'?'sel':'';
 document.getElementById('tabWave').className=t==='wave'?'sel':'';
 if(t==='wave'){fitCanvas();drawBoth();refreshSnaps();}
}
function refresh(){document.getElementById('preview').src='/api/v1/capture/preview?t='+Date.now();}
function fitCanvas(){
 const width=canvas.clientWidth||900;
 // The waveform and the annotation track live in separate stacked canvases,
 // so annotations can never cover the waveform.
 canvas.width=width;canvas.height=WAVE_BASE_H;canvas.style.height=WAVE_BASE_H+'px';
 annCanvas.width=annCanvas.clientWidth||width;
 annCanvas.height=ANN_H;annCanvas.style.height=ANN_H+'px';
}
function clamp(v,a,b){return Math.max(a,Math.min(b,v));}
function fmtTime(s){
 const a=Math.abs(s);
 if(a<1e-6)return (s*1e9).toFixed(2)+' ns';
 if(a<1e-3)return (s*1e6).toFixed(2)+' us';
 if(a<1)return (s*1e3).toFixed(3)+' ms';
 return s.toFixed(6)+' s';
}
const COLORS=['#58a6ff','#f0883e','#3fb950','#d2a8ff','#79c0ff','#ff7b72'];
// 示波器通道标准色：CH1 黄 / CH2 蓝 / CH3 紫 / CH4 青 / MATH 白
const CHCOLOR={'CHANnel1':'#ffd700','CHANnel2':'#58a6ff','CHANnel3':'#d2a8ff','CHANnel4':'#39d0d8','MATH1':'#e6edf3'};
// When several files of the same channel are overlaid (e.g. two CH1 captures
// from one device session), give each series its own colour so they do not
// collapse into a single trace.
function colorOf(ch,si){
 const dup=((WAVE&&WAVE.multi&&WAVE.series)||[]).filter(s=>s.channel===ch).length>1;
 return (!dup&&CHCOLOR[ch])||COLORS[si%COLORS.length];
}
const CH_MAP=[['ch1','CHANnel1'],['ch2','CHANnel2'],['ch3','CHANnel3'],['ch4','CHANnel4'],['chm1','MATH1']];
function checkedChannels(){return CH_MAP.filter(p=>document.getElementById(p[0]).checked).map(p=>p[1]);}
function selectedChannels(){const ch=checkedChannels();return ch.length?ch:['CHANnel1'];}
// Return the series to draw. For snapshot sessions the top channel checkboxes
// act as a display filter; live/external-stop data is shown as captured.
function seriesList(){
 if(!WAVE)return [];
 const all=WAVE.multi&&WAVE.series?WAVE.series:[WAVE];
 if(WAVE.source!=='snapshot')return all;
 const sel=checkedChannels();
 if(!sel.length)return all;           // nothing checked -> show the whole session
 const filtered=all.filter(s=>sel.includes(s.channel));
 return filtered.length?filtered:all; // no overlap -> keep previous view
}
function setWave(data){
 let normalized=data;
 if(data.multi&&data.series&&data.series.length){
  const first=data.series[0];
  normalized={...data,points:first.points,times:first.times,voltages:first.voltages,preamble:first.preamble};
 }
 WAVE=normalized;cursor=Math.floor(normalized.points/2);view={a:0,b:normalized.points-1};
 fitCanvas();drawBoth();
}
// Exact min/max of each visible channel over the current view window,
// refreshed on every zoom/pan so the readout follows the waveform dynamically.
let WAVE_STATS=[];
function computeStats(series,a,b){
 return series.map((s,si)=>{
  const vv=s.voltages;let mn=Infinity,mx=-Infinity;
  for(let i=a;i<=b;i++){const v=vv[i];if(v<mn)mn=v;if(v>mx)mx=v;}
  return {channel:s.channel,min:mn===Infinity?0:mn,max:mx===-Infinity?0:mx,
          color:colorOf(s.channel,si)};
 });
}
function drawWave(){
 const w=canvas.width,h=canvas.height;
 ctx.fillStyle='#0d1117';ctx.fillRect(0,0,w,h);
 if(!WAVE||!WAVE.points){ctx.fillStyle='#8b949e';ctx.font='13px sans-serif';ctx.fillText('等待波形数据…',20,30);return;}
 const series=seriesList(),t=WAVE.times,n=WAVE.points;
 const a=clamp(Math.floor(view.a),0,n-1),b=clamp(Math.ceil(view.b),a+1,n-1);
 WAVE_STATS=computeStats(series,a,b);
 let lo=Infinity,hi=-Infinity;
 const step=Math.max(1,Math.floor((b-a)/4000));
 for(const s of series){const vv=s.voltages;for(let i=a;i<=b;i+=step){if(vv[i]<lo)lo=vv[i];if(vv[i]>hi)hi=vv[i];}}
 if(hi-lo<1e-9){hi+=1e-3;lo-=1e-3;}
 const pad=(hi-lo)*0.08;lo-=pad;hi+=pad;
 const y=val=>h-(val-lo)/(hi-lo)*h;
 ctx.strokeStyle='#21262d';ctx.lineWidth=1;
 for(let g=1;g<8;g++){const gy=Math.round(h*g/8)+0.5;ctx.beginPath();ctx.moveTo(0,gy);ctx.lineTo(w,gy);ctx.stroke();}
 for(let g=1;g<10;g++){const gx=Math.round(w*g/10)+0.5;ctx.beginPath();ctx.moveTo(gx,0);ctx.lineTo(gx,h);ctx.stroke();}
 // Fewer visible samples than canvas columns: connect adjacent samples with
 // a polyline. The previous per-column min/max loop made i0===i1 and drew
 // zero-length segments, so a 1000-point snapshot showed as scattered dots.
 // With more samples than columns, keep the min/max envelope so spikes survive.
 const span=Math.max(1,b-a),polyline=(b-a+1)<=w;
 series.forEach((s,si)=>{
  const vv=s.voltages;
  ctx.strokeStyle=colorOf(s.channel,si);ctx.lineWidth=1.2;ctx.beginPath();
  if(polyline){
   for(let i=a;i<=b;i++){
    const x=(i-a)/span*(w-1);
    if(i===a)ctx.moveTo(x,y(vv[i]));else ctx.lineTo(x,y(vv[i]));
   }
  }else{
   for(let x=0;x<w;x++){
    const i0=a+Math.floor(x/w*(b-a+1)),i1=Math.min(b,a+Math.floor((x+1)/w*(b-a+1))-1);
    let mn=Infinity,mx=-Infinity;
    for(let i=i0;i<=i1;i++){if(vv[i]<mn)mn=vv[i];if(vv[i]>mx)mx=vv[i];}
    if(mn===Infinity)continue;
    const minSpan=(hi-lo)/h;
    if(mx-mn<minSpan)mx=mn+minSpan;
    ctx.moveTo(x+0.5,y(mn));ctx.lineTo(x+0.5,y(mx));
   }
  }
  ctx.stroke();
 });
 const cx=Math.round((cursor-a)/(b-a)*w)+0.5;
 ctx.strokeStyle='#e6edf3';ctx.lineWidth=1;ctx.beginPath();ctx.moveTo(cx,0);ctx.lineTo(cx,h);ctx.stroke();
 ctx.fillStyle='#8b949e';ctx.font='11px ui-monospace,monospace';
 ctx.fillText(fmtTime(t[a]),6,h-6);ctx.fillText(fmtTime(t[b]),w-92,h-6);
 ctx.fillText(hi.toFixed(3)+' V',6,14);ctx.fillText(lo.toFixed(3)+' V',6,h-26);
 ctx.font='12px sans-serif';
 series.forEach((s,si)=>{ctx.fillStyle=colorOf(s.channel,si);ctx.fillText(s.channel.replace('CHANnel','CH'),w-90,16+si*15);});
}
// v3.3: draw the protocol annotation track in its own canvas below the
// waveform (never overlapping it). All segments share one coloured baseline;
// dense labels are placed across multiple sub-lanes by measured width.
function drawDecodeAnnotations(){
 const w=annCanvas.width,h=annCanvas.height;
 annCtx.fillStyle='#0d1117';annCtx.fillRect(0,0,w,h);
 // 顶部拖拽把手：按住向下拉即可加高标注轨道
 annCtx.fillStyle=annDrag?'#58a6ff':'#30363d';annCtx.fillRect(0,0,w,3);
 annCtx.fillStyle='#8b949e';annCtx.font='11px ui-monospace,monospace';
 annCtx.fillText('解码标注（拖动上沿可加高）',6,14);
 const t=WAVE&&WAVE.times;
 if(!DECODE_ANNOT.length||!t||!t.length)return;
 const a=clamp(Math.floor(view.a),0,WAVE.points-1),b=clamp(Math.ceil(view.b),a+1,WAVE.points-1);
 const t0=t[a],t1=t[b],tr=Math.max(t1-t0,1e-12);
 const y=30;
 const laneH=15,lanes=clamp(Math.floor((h-38)/laneH),2,8);
 // 关键标签（载荷 data / 校验 crc / 错误 error）必须显示；帧摘要、SOF/EOF 空间不足才抽稀。
 // 段色块画在同一条基线；文字在轨道内用多条子档错位，密集多字节也不互相盖。
 const KEY=new Set(['data','crc','error']);
 const textEnd=Array.from({length:lanes},()=>-Infinity);
 annCtx.font='10px ui-monospace,monospace';
 const vis=[];
 DECODE_ANNOT.forEach((an,idx)=>{
  const st=Number(an.start_s),en=Number(an.end_s);
  if(en<t0||st>t1)return;
  const kind=an.kind||'data';
  const x0=clamp((st-t0)/tr*(w-1),0,w-1),x1=clamp((en-t0)/tr*(w-1),0,w-1);
  // danger 段（校验错/帧错误）强制红；其余按段类型分色，不再被 info 盖成一片绿。
  const color=an.severity==='danger'?ANN_COLOR.danger:(ANN_COLOR[kind]||ANN_COLOR[an.severity]||'#8b949e');
  const bx=Math.min(x0,x1),bw=Math.max(2,Math.abs(x1-x0));
  const label=String(an.label||'');
  const sel=idx===DECODE_SEL;
  // 色块 + 选中框：所有段都画，与是否显示文字无关。
  annCtx.fillStyle=color;annCtx.fillRect(bx,y-9,bw,4);
  if(sel){annCtx.strokeStyle='#e6edf3';annCtx.lineWidth=1;annCtx.strokeRect(bx-1,y-12,bw+2,10+lanes*laneH);}
  vis.push({label,color,bx,bw,sel,key:KEY.has(kind)||sel});
 });
 const place=(it)=>{
  if(!it.label)return;
  const tw=annCtx.measureText(it.label).width;
  const lx=clamp(it.bx+it.bw/2-tw/2,0,Math.max(0,w-tw));
  let lane=-1;
  for(let L=0;L<lanes;L++){if(lx>=textEnd[L]+3){lane=L;break;}}
  // 关键标签所有子档都被占时强制放置（挑占用最早的那条），确保载荷/校验不被吞掉。
  if(lane<0&&it.key)lane=textEnd.indexOf(Math.min(...textEnd));
  if(lane<0)return;
  annCtx.fillStyle=it.sel?'#e6edf3':it.color;
  annCtx.fillText(it.label,lx,y+lane*laneH+4);
  textEnd[lane]=Math.max(textEnd[lane],lx+tw);
 };
 vis.filter(it=>it.key).forEach(place);   // 载荷/校验/错误优先
 vis.filter(it=>!it.key).forEach(place);  // 帧摘要/SOF/EOF 让位
}
function fmtRate(s){
 if(!s||s<=0)return '';
 if(s>=1e6)return (s/1e6).toFixed(2)+' MSa/s';
 if(s>=1e3)return (s/1e3).toFixed(2)+' kSa/s';
 return s.toFixed(2)+' Sa/s';
}
function updateReadout(){
 if(!WAVE)return;
 const i=clamp(cursor,0,WAVE.points-1);
 const dt=Number(WAVE.preamble&&WAVE.preamble.xincrement)||
          (WAVE.times&&WAVE.times.length>1?WAVE.times[1]-WAVE.times[0]:0);
 const rate=dt>0?'采样率 '+fmtRate(1/dt)+'　':'';
 const seen=new Set();
 const stats=WAVE_STATS.filter(x=>{
  const k=x.channel+':'+x.max.toFixed(3)+':'+x.min.toFixed(3);
  if(seen.has(k))return false;seen.add(k);return true;
 }).map(x=>'<span style="color:'+x.color+'">'+x.channel.replace('CHANnel','CH')+
  ' 最大 '+x.max.toFixed(3)+' V 最小 '+x.min.toFixed(3)+' V</span>').join('　');
 const head=rate+(stats?stats+'　':'')+'索引 '+i+'/'+WAVE.points+'    时间 '+fmtTime(WAVE.times[i])+'    间隔 '+fmtTime(dt)+'　';
 // 每个通道的数值按示波器标准色显示，与曲线/图例一致
 const vals=seriesList().map((s,si)=>'<span style="color:'+colorOf(s.channel,si)+'">'+s.channel.replace('CHANnel','CH')+'='+s.voltages[i].toFixed(5)+'V</span>').join('　');
 document.getElementById('wvReadout').innerHTML=head+vals;
}
function drawBoth(){drawWave();updateReadout();drawDecodeAnnotations();}
function idxAt(e){const r=canvas.getBoundingClientRect();return clamp(Math.round(view.a+(e.clientX-r.left)/r.width*(view.b-view.a)),0,WAVE.points-1);}
function onAnnHandle(e){
 const r=annCanvas.getBoundingClientRect();
 const y=(e.clientY-r.top)*(annCanvas.height/(r.height||annCanvas.height));
 return y<=8;
}
annCanvas.addEventListener('mousedown',e=>{
 if(onAnnHandle(e)){annDrag={y:e.clientY,h:ANN_H};annCanvas.style.cursor='ns-resize';return;}
});
annCanvas.addEventListener('mouseup',()=>{annDrag=null;annCanvas.style.cursor='';});
annCanvas.addEventListener('mouseleave',()=>{annDrag=null;annCanvas.style.cursor='';});
annCanvas.addEventListener('mousemove',e=>{
 if(annDrag){
  ANN_H=clamp(annDrag.h+(e.clientY-annDrag.y),ANN_MIN_H,ANN_MAX_H);
  fitCanvas();drawBoth();return;
 }
 annCanvas.style.cursor=onAnnHandle(e)?'ns-resize':'';
});
canvas.addEventListener('mousedown',e=>{if(!WAVE)return;drag={x:e.clientX,a:view.a,b:view.b};canvas.focus();});
canvas.addEventListener('mouseup',()=>drag=null);
canvas.addEventListener('mouseleave',()=>drag=null);
canvas.addEventListener('mousemove',e=>{
 if(!WAVE)return;
 if(drag){const span=drag.b-drag.a,shift=Math.round((e.clientX-drag.x)/(canvas.clientWidth||900)*span);
  const a=clamp(drag.a-shift,0,WAVE.points-1),b=clamp(drag.b-shift,1,WAVE.points-1);
  view={a:Math.min(a,b-1),b:Math.max(b,a+1)};}
 cursor=idxAt(e);drawBoth();
});
canvas.addEventListener('wheel',e=>{
 if(!WAVE)return;e.preventDefault();zoomAt(idxAt(e),e.deltaY>0?1.25:0.8);
},{passive:false});
canvas.addEventListener('keydown',e=>{
 if(!WAVE)return;
 const step=e.shiftKey?1:Math.max(1,Math.round((view.b-view.a)*0.1));
 if(e.key==='ArrowLeft')cursor=clamp(cursor-step,0,WAVE.points-1);
 else if(e.key==='ArrowRight')cursor=clamp(cursor+step,0,WAVE.points-1);
 else if(e.key==='+'||e.key==='=')zoomAt(cursor,0.6);
 else if(e.key==='-')zoomAt(cursor,1.6);
 else if(e.key==='Home'){view={a:0,b:WAVE.points-1};cursor=0;}
 else if(e.key==='End'){view={a:0,b:WAVE.points-1};cursor=WAVE.points-1;}
 else return;
 e.preventDefault();
 if(cursor<view.a||cursor>view.b){const span=view.b-view.a;const a=clamp(cursor-Math.round(span/2),0,WAVE.points-1-span);view={a,b:a+span};}
 drawBoth();
});
function zoomAt(idx,factor){
 const n=WAVE.points,span=clamp(Math.round((view.b-view.a)*factor),8,n-1);
 let a=clamp(Math.round(idx-span/2),0,n-1-span);view={a,b:a+span};drawBoth();
}
function waveZoomFactor(f){if(WAVE)zoomAt(cursor,f);}
function wavePan(frac){
 if(!WAVE)return;
 const n=WAVE.points;
 // 全量程时 view 已覆盖全部采样点，没有可平移空间(upper=0)，
 // 先收缩到 80% 让前移/后移真正生效。
 let span=view.b-view.a;
 if(span>=n-1){
  span=clamp(Math.round(n*0.5),8,n-1);
  const a0=clamp(Math.round(cursor-span/2),0,n-1-span);
  view={a:a0,b:a0+span};
 }
 const shift=Math.round(span*frac);
 const a=clamp(view.a+shift,0,n-1-span);
 if(a===view.a){out('wvMsg',frac<0?'已到最左端（无更多数据）':'已到最右端（无更多数据）');return;}
 view={a,b:a+span};
 // 光标跟随视图，保持可见并让 readout 数值同步更新
 cursor=clamp(cursor+shift,a,a+span);
 drawBoth();
}
function waveReset(){if(!WAVE)return;view={a:0,b:WAVE.points-1};cursor=Math.floor(WAVE.points/2);drawBoth();}
async function resumeRun(){out('wvMsg',await post('/api/v1/trigger/run'));}
async function loadWavePreview(){
 out('wvMsg','读取中…');
 const ch=selectedChannels();
 const query=ch.map(c=>'channels='+encodeURIComponent(c)).join('&')+'&points='+document.getElementById('wvPoints').value;
 const d=await j('/api/v1/waveform/preview?'+query);
 if(!d.ok){out('wvMsg',d);return;}
 setWave(d);out('wvMsg',{channels:d.channels||[d.channel],points:d.points,mode:d.mode});
}
async function waveExternalStop(){
 out('wvMsg','已发送停止信号，正在读取 RAW 内存…');
 const d=await post('/api/v1/external/stop',{channels:selectedChannels()});
 if(!d.ok){out('wvMsg',d);return;}
 setWave(d);out('wvMsg',{channels:d.channels||[d.channel],files:(d.series||[d]).map(s=>s.file),points:d.points,stopped_at:d.stopped_at,scope_stopped:d.scope_stopped});refreshSnaps();
}
async function waveSnapshot(){
 out('wvMsg','读取并保存中…');
 const d=await post('/api/v1/waveform/snapshot',{channels:selectedChannels(),points:parseInt(document.getElementById('wvPoints').value)});
 if(!d.ok){out('wvMsg',d);return;}
 setWave(d);out('wvMsg',{channels:d.channels||[d.channel],files:(d.series||[d]).map(s=>s.file),points:d.points});refreshSnaps();
}
async function saveCursorSample(){
 if(!WAVE)return;
 const items=seriesList().map(s=>({index:cursor,time_s:WAVE.times[cursor],voltage_v:s.voltages[cursor],channel:s.channel,snapshot:s.file||'',note:''}));
 const results=[];
 for(const item of items)results.push(await post('/api/v1/waveform/sample',item));
 out('wvMsg',results);
}
let SNAPS=[],SESSIONS=[];
function snapKey(s){return s.group||(s.file.match(/^wave_\\d{8}_\\d{6}/)||[s.file])[0];}
// Session label: newest saved_at first; show channel list so users can tell batches apart.
function sessionLabel(items){
 const chans=[...new Set(items.map(s=>s.channel.replace('CHANnel','CH')))].join('/');
 // Recorded frames carry the same session_YYYYMMDD_HHMMSS name as the replay
 // panel, so use it verbatim to make the two lists easy to match by eye.
 const m=(items[0].group||'').match(/^(session_[^/]+)\\/frame_(\\d+)$/);
 if(m)return m[1]+' 帧'+parseInt(m[2])+' · '+items.length+' 通道 ('+chans+')';
 const sess=(items.find(s=>s.session)||{}).session||'';
 if(/^session_\\d{8}_\\d{6}$/.test(sess)){
  const sub=(items[0].group||'').match(/^session_[^/]+\\/(.+)$/);
  return sess+(sub?'/'+sub[1]:'')+' · '+items.length+' 通道 ('+chans+')';
 }
 const stamp=(items[0].saved_at||items[0].file||'').replace('T',' ').replace(/[+-]\\d{4}$/,'');
 return stamp+' · '+items.length+' 通道 ('+chans+')';
}
// Sort key: the session directory name is the capture time written by the
// operator/copy workflow, whereas saved_at can come from an unset scope RTC.
function sessionTs(items){
 const sess=(items.find(s=>s.session)||{}).session||'';
 const m=sess.match(/^session_(\\d{4})(\\d{2})(\\d{2})_(\\d{2})(\\d{2})(\\d{2})$/);
 if(m)return m[1]+'-'+m[2]+'-'+m[3]+'T'+m[4]+':'+m[5]+':'+m[6];
 return items.reduce((mx,s)=>s.saved_at>mx?s.saved_at:mx,'')||'';
}
// Load one or more saved snapshots and overlay them as separate coloured series.
async function loadWaveFiles(files){
 files=[...new Set(files||[])];
 if(!files.length){out('wvMsg','该会话没有波形文件');return;}
 out('wvMsg','加载 '+files.length+' 个波形…');
 const series=[],failed=[];
 for(const f of files){
  try{
   const x=await j('/api/v1/waveform/snapshots/'+encodeURIComponent(f));
   if(!x.ok){failed.push(f);continue;}
   series.push({channel:x.channel,times:x.times,voltages:x.voltages,points:x.points,preamble:x.preamble,file:f});
  }catch(e){failed.push(f);}
 }
 if(!series.length){out('wvMsg','加载波形失败: '+failed.join(', '));return;}
 // Keep all series index-aligned when files were captured with different depths.
 const minPts=Math.min(...series.map(s=>s.points));
 series.forEach(s=>{if(s.points>minPts){s.times=s.times.slice(0,minPts);s.voltages=s.voltages.slice(0,minPts);s.points=minPts;}});
 // setWave reads top-level times/voltages for the cursor and axis labels,
 // so surface the first series there even for a single-channel session.
 const first=series[0];
 setWave({ok:true,multi:series.length>1,series,channel:first.channel,
          channels:series.map(s=>s.channel),
          times:first.times,voltages:first.voltages,preamble:first.preamble,
          points:minPts,mode:first.mode||'NORMal',source:'snapshot'});
 out('wvMsg',{loaded:files,channels:series.map(s=>s.channel),points:minPts});
}
// Selecting a session in the dropdown overlays every channel captured in it.
function loadSession(){
 const sel=document.getElementById('sessionSel');
 sel.dataset.idx=String(sel.selectedIndex);
 const sess=SESSIONS[Number(sel.value)];
 if(!sess){out('wvMsg','没有可加载的会话');return;}
 loadWaveFiles(sess.files).then(()=>{
  // Sync the top channel checkboxes to this session so the whole batch shows
  // by default; afterwards the checkboxes filter the loaded channels.
  const chans=new Set((WAVE&&WAVE.channels)||[]);
  CH_MAP.forEach(p=>{const el=document.getElementById(p[0]);if(el)el.checked=chans.has(p[1]);});
  drawBoth();
  // 选中波形即用当前解析器自动解析，无需再点「预览解析」。
  autoDecode();
 });
}
// The single source of truth for decoding: the first waveform of the session
// selected in the "屏幕预览 / 波形数据" panel.
function currentSessionSnapshot(){
 const sel=document.getElementById('sessionSel');
 const sess=SESSIONS[Number(sel.value)];
 return (sess&&sess.files&&sess.files.length)?sess.files[0]:'';
}
// Kick off a decode when the decoders are ready; otherwise remember to do it
// as soon as initDecode() finishes (page load races with the first session).
let AUTO_DECODE_PENDING=false;
function autoDecode(){
 if(!DECODE_INFO.length){AUTO_DECODE_PENDING=true;return;}
 if(!currentSessionSnapshot())return;
 AUTO_DECODE_PENDING=false;
 decodePreview();
}
// Populate the dropdown, newest session first. Pass loadLatest=true to also
// read the newest session after populating (used on first load / refresh list).
async function refreshSnaps(loadLatest){
 const sel=document.getElementById('sessionSel');
 try{const d=await j('/api/v1/waveform/snapshots');
  SNAPS=d.snapshots||[];
  const groups=new Map();
  SNAPS.forEach(s=>{
   const k=snapKey(s);if(!groups.has(k))groups.set(k,[]);groups.get(k).push(s);});
  SESSIONS=[...groups.entries()].map(([k,items])=>({
   key:k,files:items.map(s=>s.file),label:sessionLabel(items),
   ts:sessionTs(items),
   // Recorded frames are grouped as "session_xxx/frame_N". Keep the session
   // name so the single replay button can match the matching recording.
   recSession:((items.find(s=>s.session)||{}).session)||
    (k.indexOf('session_')===0&&k.indexOf('/frame_')>0?k.slice(0,k.indexOf('/frame_')):''),
  })).sort((a,b)=>b.ts.localeCompare(a.ts));
  // A device session can hold several independent captures (different t0).
  // Keep one dropdown entry per file AND add an all-files overlay option.
  const byDevice=new Map();
  SESSIONS.forEach(s=>{
   const items=s.files.map(f=>SNAPS.find(x=>x.file===f)).filter(Boolean);
   if(!items.some(x=>x.source==='device_csv'))return;
   const sess=items[0].session||'';
   if(!sess)return;
   if(!byDevice.has(sess))byDevice.set(sess,[]);
   byDevice.get(sess).push(s);
  });
  for(const [sess,list] of byDevice){
   if(list.length<2)continue;
   const all=[...new Set(list.flatMap(s=>s.files))];
   SESSIONS.push({key:sess,files:all,label:sess+' · 全部 '+all.length+' 个文件',
                  ts:list[0].ts,recSession:sess,order:-1});
  }
  SESSIONS.sort((a,b)=>b.ts.localeCompare(a.ts)||(a.order||0)-(b.order||0));
  sel.innerHTML='';
  if(!SESSIONS.length){
   const o=document.createElement('option');o.value='';o.textContent='— 暂无会话，请先快照 —';sel.appendChild(o);return;
  }
  SESSIONS.forEach((s,i)=>{const o=document.createElement('option');o.value=String(i);o.textContent=s.label;sel.appendChild(o);});
  // Default to the newest session. Keep a manual selection only when the user
  // is refreshing the list without the explicit "load latest" request.
  const prev=loadLatest===true?-1:Number(sel.dataset.idx);
  sel.selectedIndex=(Number.isInteger(prev)&&prev>=0&&prev<SESSIONS.length)?prev:0;
  sel.dataset.idx=String(sel.selectedIndex);
  if(loadLatest===true)loadSession();
 }catch(e){}
}
// ---- 设备连接（USB / LAN）----
async function listConnections(){
 out('connOut','扫描 USB 设备中…');
 const d=await j('/api/v1/connections/scan');
 out('connOut',{usb_resources:d.usb_resources,usb_count:d.usb_count,
  platform:d.platform,hint:d.hint});}
async function applyConnection(){
 const hex=s=>{const n=parseInt(s,0);return Number.isNaN(n)?0:n;};
 const uiMode=document.getElementById('connMode').value;
 const mode=uiMode==='vxi11'?'lan':uiMode==='lan_socket'?'socket':uiMode;
 const body={mode:mode,
  ip:document.getElementById('connIp').value.trim(),
  port:parseInt(document.getElementById('connPort').value)||5025,
  vid:hex(document.getElementById('connVid').value),
  pid:hex(document.getElementById('connPid').value)};
 out('connOut','连接中…');out('connOut',await post('/api/v1/connections',body));usbState(true);}
// 释放并重新打开 USB 设备句柄；若能重连则顺带恢复会话
async function resetUsb(){
 out('connOut','USB 复位中…');
 try{
  const d=await post('/api/v1/usb/reset',{reconnect:true});
  const a=d.after||{},b=d.before||{};
  out('connOut',{
   steps:d.steps,reconnected:d.reconnected,idn:d.idn,error:d.error,
   before:{接口数:b.interface_count,本进程持有句柄:b.service_holds_handle,被其他进程占用:b.held_elsewhere,可打开:b.usable_here},
   after:{接口数:a.interface_count,本进程持有句柄:a.service_holds_handle,被其他进程占用:a.held_elsewhere,可打开:a.usable_here},
   hint:a.holder_hint||b.holder_hint||undefined,
   interfaces:a.entries});
  if(d.reconnected)refresh();
  usbState(true);
 }catch(e){out('connOut','USB 复位失败：'+e.message);usbState(true);}}
// USB 诊断信息只追加到下方输出框（connOut），不在按钮行单独显示状态标签。
// 周期 tick 内容不变则跳过，避免刷屏覆盖连接/复位的详细诊断。
let usbStateAt=0,usbLastLine='';
async function usbState(force){
 if(!force&&Date.now()-usbStateAt<10000)return;
 usbStateAt=Date.now();
 try{
  const d=await j('/api/v1/usb/diagnostics');
  let text='USB —';
  if(d.service_holds_handle)text='USB 正常（本服务在用）';
  else if(d.held_elsewhere)text='USB 被其他进程占用';
  else if(d.usable_here)text='USB 空闲，可连接';
  else if(!d.interface_count)text='USB 未发现设备';
  else text='USB 未知';
  const detail=(d.note||d.holder_hint||'')||('接口数 '+(d.interface_count||0));
  const line='[USB] '+text+' · '+detail;
  if(!force&&line===usbLastLine)return;
  usbLastLine=line;
  const el=document.getElementById('connOut');
  if(!el)return;
  const prev=el.textContent.length>4000?'':el.textContent.trimEnd();
  el.textContent=(prev?prev+String.fromCharCode(10):'')+line;
 }catch(e){}}
async function openRemoteControl(){
 const ip=document.getElementById('connIp').value.trim();
 try{
  const d=await post('/api/v1/remote-control',{ip});
  if(!d.ok)throw new Error(d.error||'无法获取远程控制地址');
  const w=window.open(d.url,'dho924s-web-control','noopener,noreferrer');
  if(!w)out('connOut','浏览器拦截了弹窗，请允许弹出窗口后重试：'+d.url);
  else out('connOut','已打开示波器 Web Control：'+d.url+'\\n'+d.hint);
 }catch(e){out('connOut','打开远程控制失败：'+e.message);}
}

// ---- 串口日志规则触发 ----
const MATCHES=['contains','regex','equals','startswith','threshold'];
const ACTIONS=['trigger_capture','capture','record_screen'];
let ruleSeq=0;
function addRule(r){
 r=r||{name:'rule'+(++ruleSeq),match:'contains',pattern:'ERROR=0x0001'};
 const box=document.getElementById('ruleRows');const d=document.createElement('div');d.className='ruleRow';
 d.innerHTML='<input type="text" class="rName" value="'+r.name+'" title="规则名">'+
  '<select class="rMatch">'+MATCHES.map(m=>'<option'+(m===r.match?' selected':'')+'>'+m+'</option>').join('')+'</select>'+
  '<input type="text" class="rPattern" value="'+String(r.pattern).replace(/"/g,'&quot;')+'" title="针对每行日志文本的关键字或正则">'+
  '<button onclick="this.parentNode.remove()" title="删除此规则">×</button>';
 box.appendChild(d);}
function collectRules(){
 // Action / case flag / cooldown are global: one choice for every rule.
 const action=document.getElementById('syAction').value;
 const cs=!document.getElementById('syIgnoreCase').checked;
 const cool=parseInt(document.getElementById('syCool').value)||0;
 return Array.from(document.querySelectorAll('#ruleRows .ruleRow')).map(d=>({
  name:d.querySelector('.rName').value.trim(),match:d.querySelector('.rMatch').value,
  pattern:d.querySelector('.rPattern').value,action:action,
  cooldown_ms:cool,case_sensitive:cs,enabled:true}));}
async function testRules(){
 const rules=collectRules();
 if(!rules.length){out('syncOut','请先添加规则');return;}
 const sample=document.getElementById('sySample').value;
 const lines=await Promise.all(rules.map(async r=>{
  try{
   const d=await post('/api/v1/serial/sync/rules/test',{
    pattern:r.pattern,match:r.match,sample:sample,
    case_sensitive:r.case_sensitive,params:{}});
   return r.name+' ['+r.match+' / '+r.pattern+'] → '+(d.matched?'命中 ✔':'未命中')+
    (r.case_sensitive?'':' （忽略大小写）');
  }catch(e){return r.name+' → 测试失败: '+e;}
 }));
 out('syncOut','样例日志: '+(sample||'(空)')+String.fromCharCode(10)+lines.join(String.fromCharCode(10)));}
function setVisible(id,show){const el=document.getElementById(id);if(el)el.classList.toggle('hide',!show);}
function updateSenderVisibility(){
 const val=id=>document.getElementById(id).value;
 const mode=val('sdMode'), usbIf=val('sdUsbIf'), logKind=val('sdLogKind');
 setVisible('sdSerialParams',mode==='serial');
 setVisible('sdNetworkParams',mode==='network');
 setVisible('sdUsbParams',mode==='usb');
 setVisible('sdUsbCdcParams',mode==='usb'&&usbIf==='cdc');
 setVisible('sdUsbIdParams',mode==='usb'&&usbIf!=='cdc');
 setVisible('sdLogTextParams',logKind==='text');
 setVisible('sdLogVectorParams',logKind==='vector');
 setVisible('sdLogStatusParams',logKind==='status');
 const noText=val('sdDeviceType')==='generator'||(mode==='usb'&&usbIf!=='cdc')||logKind==='status';
 setVisible('sdNoTextHint',noText);
 validateSenderConfig();}
function senderConfigPayload(){
 const v=id=>document.getElementById(id).value.trim();
 const c=id=>document.getElementById(id).checked;
 const n=(id,d)=>{const x=parseInt(v(id),10);return Number.isNaN(x)?d:x;};
 return {device_type:v('sdDeviceType'),mode:v('sdMode'),
  golden_source:v('sdGoldenSource'),golden_file:v('sdGoldenFile'),sync_header:v('sdSyncHeader'),
  serial:{port:v('syPort'),baudrate:n('syBaud',115200),bytesize:8,parity:'N',stopbits:1},
  network:{role:v('sdNetRole'),host:v('sdNetHost'),port:n('sdNetPort',9000),
   protocol:v('sdNetProto'),framing:v('sdNetFraming'),encoding:v('sdNetEncoding'),timeout_ms:n('sdNetTimeout',2000)},
  usb:{interface:v('sdUsbIf'),port:v('sdUsbPort'),baudrate:n('sdUsbBaud',115200),
   vid:v('sdUsbVid'),pid:v('sdUsbPid'),serial:v('sdUsbSerial'),scpi_pattern_cmd:v('sdUsbCmd')},
  logs:{kind:v('sdLogKind'),line_encoding:v('sdLogEncoding'),strip_timestamp:c('sdStripTs'),
   vector_file:v('sdVectorFile'),vector_format:v('sdVectorFormat'),frame_interval_ms:n('sdFrameMs',0),
   poll_cmd:v('sdPollCmd'),poll_interval_ms:n('sdPollMs',50)},
  events:{capture_mode:v('syMode'),resume_after_capture:c('syResume'),action:v('syAction'),
   ignore_case:c('syIgnoreCase'),cooldown_ms:n('syCool',2000),rules:collectRules()}};}
function validateSenderConfig(){
 const cfg=senderConfigPayload(),btn=document.getElementById('btnSyncStart');
 let reason='';
 if(cfg.mode==='serial'&&!cfg.serial.port)reason='串口接入需要填写 COM 口';
 else if(cfg.mode==='serial'&&!(cfg.serial.baudrate>0))reason='串口接入需要有效波特率';
 else if(cfg.mode==='network'&&!cfg.network.host)reason='网络接入需要填写 IP';
 else if(cfg.mode==='network'&&!(cfg.network.port>0))reason='网络接入需要有效端口';
 else if(cfg.mode==='usb'&&cfg.usb.interface==='cdc'&&!cfg.usb.port)reason='USB CDC 需要填写 COM 口';
 else if(cfg.logs.kind==='vector'&&!cfg.logs.vector_file)reason='测试向量日志源需要填写文件路径';
 else if(cfg.logs.kind==='status'&&!cfg.logs.poll_cmd)reason='发送完成状态源需要填写轮询命令';
 if(btn){btn.disabled=!!reason;btn.title=reason;}
 const st=document.getElementById('sdEndpointState');
 if(st)st.textContent='端点状态：'+({serial:'串口',network:'网络',usb:'USB'}[cfg.mode])+
  ' / 日志源：'+({text:'文本日志',vector:'测试向量',status:'发送完成状态'}[cfg.logs.kind])+
  (reason?(' / 不可启动：'+reason):' / 就绪');
 return {ok:!reason,reason:reason};}
let srateTouched=false;
async function fillDefaultSrate(){
 const input=document.getElementById('recSrate'),hint=document.getElementById('srateHint');
 if(!input||srateTouched)return;
 try{const d=await j('/api/v1/acquire/default-srate');
  const hz=d.recommended_hz||d.srate_hz;
  if(d.ok&&hz>0){input.value=hz;
   if(hint)hint.textContent='推荐 '+hz+' Hz（链路上限 '+d.srate_hz+' Hz）'+(d.warning?('；'+d.warning):'')+'；实际值以回读为准。';}
 }catch(e){}}
async function syncStart(){
 const rules=collectRules();
 if(!rules.length){out('syncOut','请至少添加一条规则');return;}
 const check=validateSenderConfig();
 if(!check.ok){out('syncOut',{ok:false,error:check.reason});return;}
 const cfg=senderConfigPayload();
 await post('/api/v1/sender/config',cfg);
 const body={port:cfg.serial.port,baudrate:cfg.serial.baudrate,
  capture_mode:document.getElementById('syMode').value,
  rules:cfg.events.rules,
  resume_after_capture:document.getElementById('syResume').checked,sender:cfg};
 const applied=await post('/api/v1/serial/sync/rules',{rules:rules});
 if(!applied.ok){out('syncOut',applied);return;}
 out('syncOut','启动中…');out('syncOut',await post('/api/v1/serial/sync/start',body));}
async function syncStop(){out('syncOut',await post('/api/v1/serial/sync/stop'));}
async function syncReport(){const d=await post('/api/v1/serial/sync/report',{});
 if(d.ok)window.open(d.url,'_blank');else out('syncOut',d);}
async function syncVerify(){out('syncOut',await post('/api/v1/serial/sync/verify',{}));}
addRule({name:'error_keyword',match:'contains',pattern:'ERROR|FAULT',action:'trigger_capture',cooldown_ms:2000});

async function setTrigger(){
 out('trigOut',await post('/api/v1/trigger',{source:document.getElementById('source').value,slope:document.getElementById('slope').value,level:parseFloat(document.getElementById('level').value),sweep:document.getElementById('sweep').value}));}
async function fire(){out('trigOut',await post('/api/v1/trigger/fire'));}
async function waitTrigger(){
 out('trigOut','等待中...');
 out('trigOut',await post('/api/v1/trigger/wait',{source:document.getElementById('source').value,slope:document.getElementById('slope').value,level:parseFloat(document.getElementById('level').value),sweep:'SINGle',timeout_ms:10000}));refresh();}
async function applySrate(){
 const hz=parseFloat(document.getElementById('recSrate').value);
 if(!(hz>0)){out('recOut',{error:'采样率必须为正数'});return;}
 out('recOut',await post('/api/v1/acquire',{srate_hz:hz}));}
async function readAcquire(){out('recOut',await j('/api/v1/acquire'));}
let recBusy=false,recMode='none';
function setRecordButtons(mode,busy){
 recBusy=!!busy;recMode=mode||'none';
 const s=document.getElementById('btnStartRec'),l=document.getElementById('btnLocalRec'),
       t=document.getElementById('btnStopRec'),r=document.getElementById('btnLocalRecRetry');
 if(!s||!l||!t)return;
 const anyActive=recMode!=='none';
 s.disabled=anyActive||busy;l.disabled=anyActive||busy;
 t.disabled=(!anyActive)||busy;
 s.textContent=busy?'启动中…':(recMode==='remote'?'远程录制中…':'远程录制');
 l.textContent=busy?'布防中…':(recMode==='local'?'本地录制中…':'本地录制');
 t.textContent=busy?'停止中…':'停止录制';
 if(r){const st=document.getElementById('localRecOut').textContent||'';
  r.disabled=busy||!(st.indexOf('ERROR')>=0||st.indexOf('COPYING')>=0||st.indexOf('中断')>=0);}
}
async function syncRecordState(){
 try{const m=await j('/api/v1/record/mode');
  const rs=await j('/api/v1/record/status');if(!recBusy){
  setRecordButtons(m.mode||'none',false);
  document.getElementById('recModeOut').textContent='当前任务：'+
   (m.mode==='remote'?'远程录制中':m.mode==='local'?'本地录制中':'无');
  const st=m.local||{};
  if(m.mode==='local'||st.file_a){
   const tp=st.transfer||{};
   document.getElementById('localRecOut').textContent='本地录制状态：'+st.state+
    (st.total_points?' · '+tp.points_done+'/'+st.total_points+' 点':'')+
    (st.error?' · '+st.error:'');
   if(m.mode==='none'&&(st.state==='DONE'||st.state==='ERROR')){
    document.getElementById('recModeOut').textContent=
     '当前任务：本地录制'+(st.state==='DONE'?'完成':'失败');
   }
  }
 }}catch(e){}
}
function selectedRecChannels(){
 let chans=['CHANnel1','CHANnel2','CHANnel3','CHANnel4'].filter((c,i)=>document.getElementById('rw'+(i+1)).checked);
 if(!chans.length){chans=['CHANnel1'];document.getElementById('rw1').checked=true;}
 return chans;
}
async function startRec(){
 if(document.getElementById('btnStartRec').disabled)return;
 const shot=document.getElementById('recShot').checked;
 const hz=parseFloat(document.getElementById('recSrate').value);
 const req={interval_ms:parseInt(document.getElementById('interval').value),duration_s:parseFloat(document.getElementById('duration').value),waveform_channels:selectedRecChannels(),capture_screen:shot,mode:document.getElementById('recMode').value,waveform_points:parseInt(document.getElementById('recPoints').value)||20000};
 if(hz>0)req.srate_hz=hz;
 setRecordButtons('none',true);out('recOut','启动远程录制中…');
 try{
  const d=await post('/api/v1/record/screen/start',req);out('recOut',d);
  setRecordButtons(d.ok?'remote':'none',false);
  if(d.ok)refreshReplaySessions();
 }catch(e){out('recOut',{error:String(e)});setRecordButtons('none',false);}
}
async function startLocalRec(){
 if(document.getElementById('btnLocalRec').disabled)return;
 const req={trigger_source:document.getElementById('localTrigSource').value,
  channels:selectedRecChannels(),chunk_points:parseInt(document.getElementById('localChunk').value)||10000,
  source:'memory'};
 setRecordButtons('none',true);
 document.getElementById('localRecOut').textContent='本地录制状态：ARMED（等待触发）';
 out('recOut','本地录制布防中…');
 try{
  const d=await post('/api/v1/record/local/start',req);out('recOut',d);
  setRecordButtons('local',false);
 }catch(e){out('recOut',{error:String(e)});setRecordButtons('none',false);
  document.getElementById('localRecOut').textContent='本地录制状态：ERROR '+String(e);}
}
async function stopRec(){
 if(document.getElementById('btnStopRec').disabled)return;
 setRecordButtons(recMode,true);out('recOut','停止中…');
 try{const d=await post('/api/v1/record/stop',{});out('recOut',d);
  document.getElementById('localRecOut').textContent='本地录制状态：已停止（断点保留）';}
 catch(e){out('recOut',{error:String(e)});}
 refreshReplaySessions();setRecordButtons('none',false);
}
async function retryLocalRec(){
 if(document.getElementById('btnLocalRecRetry').disabled)return;
 out('recOut','断点续传中…');
 try{const d=await post('/api/v1/record/local/retry',{});out('recOut',d);
  setRecordButtons(d.state==='DONE'?'none':'local',false);
 }catch(e){out('recOut',{error:String(e)});}
}
// ----- 录屏回放 -----
let RPLAY={sessions:[],cur:null,frames:[],idx:0,timer:null,series:[]};
async function refreshReplaySessions(){
 try{
  const d=await j('/api/v1/record/sessions');
  RPLAY.sessions=d.sessions||[];
 }catch(e){out('replayOut',{error:String(e)});}
}
// 回放对象取自「屏幕预览 / 波形数据」里选中的会话，与波形/解析共用同一个选择器。
function openReplay(){
 const sel=document.getElementById('sessionSel');
 const sess=SESSIONS[Number(sel.value)];
 if(!sess||!sess.recSession||!RPLAY.sessions.length){out('replayOut','所选会话没有可回放的录制帧。请在「历史会话」中选一个录制会话（名称含帧数）后再点回放');return;}
 const s=RPLAY.sessions.find(x=>x.name===sess.recSession);
 if(!s){out('replayOut','未找到会话 '+sess.recSession+' 的录制帧');return;}
 RPLAY.cur=s;RPLAY.frames=s.frames||[];RPLAY.idx=0;
 document.getElementById('replayOverlay').classList.add('on');
 document.getElementById('replayTitle').textContent='回放 · '+s.name+'  ('+s.frame_count+' 帧 / '+s.effective_fps+' fps)';
 const seek=document.getElementById('replaySeek');seek.max=Math.max(0,RPLAY.frames.length-1);seek.value=0;
 const meta=s.errors&&s.errors.length?('错误: '+s.errors.join('; ')):
  (s.stopped_early?'提前停止 · ':'')+'间隔 '+s.interval_ms+'ms · 时长 '+s.duration_s+'s · 格式 '+s.format;
 document.getElementById('replayMeta').textContent=meta;
 const shots=RPLAY.frames.filter(f=>!!f.file).length;
 out('replayOut','已加载 '+RPLAY.frames.length+' 帧（含截图 '+shots+' 帧'+
  (shots?'':'，本会话录制时未勾选截图，只回放波形')+
  '），点「▶ 播放」或「下一帧」查看；关闭后可重新选择会话。');
 showReplayFrame();
}
// Parse a recorded waveform CSV (meta comments + index,time_s,voltage_v).
function parseWaveCsv(text){
 const meta={},rows=[];
 for(const line of text.split(/\\r?\\n/)){
  if(line.startsWith('# ')){const i=line.indexOf('=');if(i>2)meta[line.slice(2,i)]=line.slice(i+1);continue;}
  const p=line.split(',');if(p.length>=3&&p[0]!=='index')rows.push([parseFloat(p[1]),parseFloat(p[2])]);
 }
 return {channel:meta.channel||'',xinc:parseFloat(meta['preamble_xincrement'])||0,times:rows.map(r=>r[0]),voltages:rows.map(r=>r[1])};
}
let replayWaveSeq=0,replayHoverX=null;
async function drawReplayWave(waveRefs,seq){
 const series=[];
 for(const w of waveRefs){
  try{
   const txt=await fetch('/api/v1/files/'+encodeURIComponent(RPLAY.cur.name+'/'+w.file)).then(r=>r.text());
   const d=parseWaveCsv(txt);if(d.times.length)series.push({channel:w.channel||d.channel,...d});
  }catch(e){}
 }
 if(seq!==replayWaveSeq)return; // a newer frame was selected while fetching
 RPLAY.series=series;replayHoverX=null;paintReplayWave();
}
// Repaint from the cached series: hovering must not re-fetch the CSVs.
function paintReplayWave(cursorX){
 if(cursorX!==undefined)replayHoverX=cursorX;
 const series=RPLAY.series||[];
 const cv=document.getElementById('replayCanvas'),cx=cv.getContext('2d');
 cv.width=cv.clientWidth||1000;cv.height=cv.clientHeight||480;
 cx.fillStyle='#0d1117';cx.fillRect(0,0,cv.width,cv.height);
 if(!series.length){cx.fillStyle='#8b949e';cx.font='14px sans-serif';cx.fillText('无波形数据',20,30);return;}
 let lo=Infinity,hi=-Infinity,n=0;
 for(const s of series){n=Math.max(n,s.voltages.length);for(const v of s.voltages){if(v<lo)lo=v;if(v>hi)hi=v;}}
 if(hi-lo<1e-9){hi+=1e-3;lo-=1e-3;}
 const pad=(hi-lo)*0.08;lo-=pad;hi+=pad;
 const y=v=>cv.height-(v-lo)/(hi-lo)*cv.height;
 cx.strokeStyle='#21262d';cx.lineWidth=1;
 for(let g=1;g<8;g++){const gy=Math.round(cv.height*g/8)+0.5;cx.beginPath();cx.moveTo(0,gy);cx.lineTo(cv.width,gy);cx.stroke();}
 series.forEach((s,si)=>{
  const vv=s.voltages;cx.strokeStyle=colorOf(s.channel,si);cx.lineWidth=1.1;cx.beginPath();
  // One or two samples can land in a column.  Drawing a 0-length segment per
  // column (moveTo+lineTo at the same x/y) renders nothing at all, which is
  // why an otherwise good recording looked like an empty canvas; join the
  // columns into one polyline instead and keep the min/max spike envelope.
  const per=vv.length/cv.width;
  let started=false;
  for(let x=0;x<cv.width;x++){
   const i0=Math.min(vv.length-1,Math.floor(x*per));
   const i1=Math.min(vv.length,Math.max(i0+1,Math.floor((x+1)*per)));
   let mn=Infinity,mx=-Infinity;
   for(let i=i0;i<i1;i++){const v=vv[i];if(!isFinite(v))continue;if(v<mn)mn=v;if(v>mx)mx=v;}
   if(mn===Infinity)continue;
   if(!started){cx.moveTo(x+0.5,y(mn));started=true;}else{cx.lineTo(x+0.5,y(mn));}
   if(mx-mn>1e-12)cx.lineTo(x+0.5,y(mx));
  }
  if(started)cx.stroke();cx.fillStyle=colorOf(s.channel,si);cx.font='12px sans-serif';
  cx.fillText(s.channel.replace('CHANnel','CH'),12,18+si*16);
 });
 cx.fillStyle='#8b949e';cx.font='11px ui-monospace,monospace';
 cx.fillText(hi.toFixed(3)+' V',12,cv.height-8);
 // Hover readout: vertical cursor + one coloured value per channel, using
 // the same channel colours as the traces above.
 const hover=document.getElementById('replayHover');
 if(replayHoverX===null||replayHoverX<0||replayHoverX>=cv.width){hover.style.display='none';return;}
 const x=Math.round(replayHoverX),lines=[];
 cx.strokeStyle='#8b949e';cx.lineWidth=1;cx.setLineDash([4,4]);
 cx.beginPath();cx.moveTo(x+0.5,0);cx.lineTo(x+0.5,cv.height);cx.stroke();cx.setLineDash([]);
 series.forEach((s,si)=>{
  const i=clamp(Math.round(x/cv.width*(s.times.length-1)),0,s.times.length-1);
  const v=s.voltages[i],col=colorOf(s.channel,si);
  cx.fillStyle=col;cx.beginPath();cx.arc(x+0.5,y(v),3,0,Math.PI*2);cx.fill();
  lines.push('<div style="color:'+col+'">'+s.channel.replace('CHANnel','CH')+'&nbsp; '+v.toFixed(4)+
             ' V&nbsp; @&nbsp; '+fmtTime(s.times[i])+'</div>');
 });
 hover.innerHTML=lines.join('');
 hover.style.left=Math.max(4,Math.min(x+14,cv.width-230))+'px';
 hover.style.top='8px';hover.style.display='';
}
function showReplayFrame(){
 const f=RPLAY.frames[RPLAY.idx];if(!f)return;
 const img=document.getElementById('replayImg'),wrap=document.getElementById('replayCanvasWrap');
 const hasShot=!!f.file;
 img.style.display=hasShot?'':'none';wrap.style.display=hasShot?'none':'';
 if(hasShot)img.src='/api/v1/files/'+encodeURIComponent(RPLAY.cur.name+'/'+f.file)+'?t='+Date.now();
 document.getElementById('replaySeek').value=RPLAY.idx;
 document.getElementById('replayPos').textContent=(RPLAY.idx+1)+' / '+RPLAY.frames.length;
 document.getElementById('replayTitle').textContent='回放 · '+RPLAY.cur.name+' — 帧 '+f.seq+' · 相对 '+f.elapsed_ms+'ms · 触发 '+f.trigger_status;
 const waves=f.waveforms||[];
 const meta=document.getElementById('replayMeta');
 meta.innerHTML='<span style="color:#8b949e">帧 '+f.seq+' · '+f.saved_at+(hasShot?' · 含截图':' · 仅波形')+'</span>'+
  (waves.length?waves.map(w=>'<a style="color:#58a6ff;text-decoration:none" target="_blank" href="/api/v1/files/'+
   encodeURIComponent(RPLAY.cur.name+'/'+w.file)+'">'+w.channel.replace('CHANnel','CH')+' ('+w.points+'点)</a>').join('   ')
   :'<span style="color:#8b949e">本帧无波形数据（录制时未勾选通道）</span>');
 if(hasShot){replayWaveSeq++;RPLAY.series=[];replayHoverX=null;
  document.getElementById('replayHover').style.display='none';}
 else if(waves.length){const seq=++replayWaveSeq;drawReplayWave(waves,seq);}
}
function replayStep(d){
 if(!RPLAY.frames.length)return;
 RPLAY.idx=clamp(RPLAY.idx+d,0,RPLAY.frames.length-1);showReplayFrame();
}
function replaySeekTo(v){RPLAY.idx=clamp(parseInt(v)||0,0,RPLAY.frames.length-1);showReplayFrame();}
function replayToggle(){
 const btn=document.getElementById('replayPlay');
 if(RPLAY.timer){clearInterval(RPLAY.timer);RPLAY.timer=null;btn.textContent='▶ 播放';return;}
 if(!RPLAY.frames.length)return;
 // 上次播放到末帧后 idx 停在末尾；再次播放需从头开始，否则定时器首拍即判定结束。
 if(RPLAY.idx>=RPLAY.frames.length-1){RPLAY.idx=0;showReplayFrame();}
 btn.textContent='⏸ 暂停';
 const sp=parseFloat(document.getElementById('replaySpeed').value)||1;
 const base=(RPLAY.cur.interval_ms||500)/sp;
 RPLAY.timer=setInterval(()=>{
  if(RPLAY.idx>=RPLAY.frames.length-1){replayToggle();return;}
  RPLAY.idx++;showReplayFrame();
 },base);
}
function closeReplay(){
 if(RPLAY.timer){clearInterval(RPLAY.timer);RPLAY.timer=null;}
 document.getElementById('replayPlay').textContent='▶ 播放';
 document.getElementById('replayOverlay').classList.remove('on');
}
async function tick(){
 try{const s=await j('/api/v1/scope');
  document.getElementById('dot').className='dot'+(s.connected?' on':'');
  document.getElementById('idn').textContent=s.idn||s.error||'未连接';
  const sr=document.getElementById('srate'), bw=document.getElementById('bw');
  sr.textContent='采样率 '+(s.srate||'—');
  sr.title=s.srate_error?('读取失败: '+s.srate_error):'设备 :ACQuire:SRATe?';
  bw.textContent='带宽 '+(s.bandwidth||'—')+(s.byte_rate?' · '+s.byte_rate.toFixed(1)+' B/s':'');
  bw.title='最近 5 秒 SCPI 载荷平均速率（含命令与波形数据）';
  if(currentTab==='shot'&&!document.hidden)refresh();
 }catch(e){}
 await usbState();
 await syncRecordState();
 try{const y=await j('/api/v1/serial/sync/status');
  if(y.running){document.getElementById('syPort').value=y.serial.port||'';
   document.getElementById('syBaud').value=y.serial.baudrate||115200;
   out('syncOut',{running:true,session:y.session,hits:y.hits,captures:y.captures,
    events:y.events,raw_queue:y.raw_queue,hit_queue:y.hit_queue,
    lines:y.serial.lines,dropped:y.serial.dropped});}
 }catch(e){}
}
// Seed one editable example rule so the panel is usable without any setup.
addRule({name:'err',match:'contains',pattern:'ERROR|FAULT',action:'trigger_capture',
         cooldown_ms:2000,case_sensitive:false});
updateSenderVisibility();
document.querySelectorAll('#senderCard input,#senderCard select').forEach(el=>{
 el.addEventListener('input',validateSenderConfig);
 el.addEventListener('change',()=>{updateSenderVisibility();validateSenderConfig();});});
const srateInput=document.getElementById('recSrate');
if(srateInput)srateInput.addEventListener('input',()=>{srateTouched=true;});
fillDefaultSrate();
setInterval(tick,3000);tick();
j('/api/v1/connections').then(d=>{if(d.active&&d.active.connected){
 out('connOut','已连接: '+d.active.resource+'  ('+d.active.model+')');}}).catch(()=>{});
j('/api/v1/files').then(f=>out('files',f.files.slice(-12))).catch(()=>{});
refreshReplaySessions();
syncRecordState();
refreshSnaps(true);
// ---- v3.3 protocol decode panel ------------------------------------
let DECODE_INFO=[],DECODE_RESULT=null;
async function initDecode(){
 try{
  const d=await j('/api/v1/decoders');
  DECODE_INFO=d.decoders||[];
  const sel=document.getElementById('decoderSel');
  sel.innerHTML=DECODE_INFO.map(x=>'<option value="'+x.name+'">'+x.description+' ('+x.name+')</option>').join('')||'<option value="">无解析器</option>';
  const cfg=await j('/api/v1/decode/config');
  if(cfg.decoder&&[...sel.options].some(o=>o.value===cfg.decoder))sel.value=cfg.decoder;
  onDecoderChange();
  await refreshDecodeSessions();
  if(d.errors&&d.errors.length)out('decodeOut','插件加载告警：'+d.errors.join('；'));
  // 首屏时解码器加载与首个会话加载可能竞速；解码器就绪后补做自动解析。
  if(AUTO_DECODE_PENDING)autoDecode();
 }catch(e){out('decodeOut','解析器加载失败：'+e);}
}
function onDecoderChange(){
 const name=document.getElementById('decoderSel').value;
 const info=DECODE_INFO.find(x=>x.name===name);
 document.getElementById('decoderMeta').textContent=info
  ? ('版本 '+info.version+' · 来源 '+info.source+' · 能力 '+info.capabilities.join(', '))
  : '未选择解析器。';
 const box=document.getElementById('decodeParams');
 if(!info||!info.params.length){box.innerHTML='<span class="mini">该解析器无参数。</span>';return;}
 box.innerHTML=info.params.map(p=>{
  const id='dp_'+p.key;
  let ctl;
  if(p.type==='enum')ctl='<select id="'+id+'">'+p.options.map(o=>'<option value="'+o+'">'+o+'</option>').join('')+'</select>';
  else if(p.type==='bool')ctl='<select id="'+id+'"><option value="false">否</option><option value="true">是</option></select>';
  else ctl='<input id="'+id+'" type="'+(p.type==='int'||p.type==='float'?'number':'text')+'" value="'+(p.default??'')+'"'+(p.type==='float'?' step="any"':'')+'>';
  return '<div><label title="'+p.help+'">'+p.label+'</label>'+ctl+'</div>';
 }).join('');
}
function decodeParams(){
 const info=DECODE_INFO.find(x=>x.name===document.getElementById('decoderSel').value);
 const outp={};if(!info)return outp;
 for(const p of info.params){
  const el=document.getElementById('dp_'+p.key);if(!el)continue;
  let v=el.value;
  if(p.type==='int')v=parseInt(v,10);
  else if(p.type==='float')v=parseFloat(v);
  else if(p.type==='bool')v=(v==='true');
  outp[p.key]=v;
 }
 return outp;
}
function decodeBody(withA1){
 const body={decoder:document.getElementById('decoderSel').value,params:decodeParams(),
  snapshot:currentSessionSnapshot(),
  live:document.getElementById('decodeLive').checked,
  sync_header:document.getElementById('decodeSync').value,
  alignment:document.getElementById('decodeAlign').value};
 if(withA1)body.a1=document.getElementById('decodeA1').value.replace(/\\s/g,'');
 return body;
}
function renderDecodeFrames(d){
 DECODE_RESULT=d;DECODE_ANNOT=d.annotations||[];DECODE_SEL=-1;
 const head='解析器 '+d.decoder+' v'+d.version+' · '+d.points+' 点 · '+(d.annotations||[]).length+' 标注'+(d.errors&&d.errors.length?(' · 错误 '+d.errors.join(';')):'');
 const rows=(d.frames||[]).slice(0,300).map((f,i)=>
  '<tr class="'+(f.status!=='ok'?'err':'')+'" data-i="'+i+'" onclick="decodeSeek('+i+')"><td>'+f.index+'</td><td>'+f.kind+'</td><td>'+Number(f.start_s).toExponential(2)+'</td><td>'+(typeof f.value==='object'?JSON.stringify(f.value):f.value)+'</td><td>'+f.status+'</td></tr>').join('');
 document.getElementById('decodeFrames').innerHTML=head+'<table class="frameTable"><thead><tr><th>#</th><th>类型</th><th>起始(s)</th><th>值</th><th>状态</th></tr></thead><tbody>'+rows+'</tbody></table>';
 if(currentTab==='wave')drawBoth();
}
async function decodePreview(){
 out('decodeOut','解析中…');
 try{const d=await post('/api/v1/decode/preview',decodeBody(false));
  if(!d.ok){out('decodeOut',d);return;}
  renderDecodeFrames(d);out('decodeOut','预览完成。');
 }catch(e){out('decodeOut','解析失败：'+e);}
}
async function decodeRun(){
 const a1=document.getElementById('decodeA1').value.replace(/\\s/g,'');
 if(!a1){out('decodeOut','请先填写 A1（Golden）十六进制；不填可直接查看自动解析结果。');return;}
 out('decodeOut','解析并比对中…');
 try{const d=await post('/api/v1/decode/run',decodeBody(true));
  if(!d.ok){out('decodeOut',d);return;}
  renderDecodeFrames(d.decoder?{...d.decoder,points:d.capture?.points||0}:d);
  out('decodeOut',{verdict:d.verdict,reason:d.reason,report:d.report_url,frames:(d.decoder?.frames||[]).length});
  refreshDecodeSessions();
 }catch(e){out('decodeOut','比对失败：'+e);}
}
function decodeSeek(i){
 DECODE_SEL=i;
 const rows=document.querySelectorAll('#decodeFrames .frameTable tbody tr');
 rows.forEach((r,k)=>r.classList.toggle('sel',k===i));
 const an=(DECODE_RESULT?.annotations||[])[i];
 if(an&&WAVE&&WAVE.times&&WAVE.times.length){
  const t=Number(an.start_s);let lo=0,hi=WAVE.times.length-1;
  while(lo<hi){const m=(lo+hi)>>1;if(WAVE.times[m]<t)lo=m+1;else hi=m;}
  view={a:Math.max(0,lo-20),b:Math.min(WAVE.times.length-1,lo+20)};
  cursor=lo;drawBoth();
 }
}
async function refreshDecodeSessions(){
 try{const d=await j('/api/v1/decode/sessions');
  const sel=document.getElementById('decodeSessions');
  sel.innerHTML='<option value="">— 解析报告 —</option>'+(d.sessions||[]).map(s=>'<option value="'+s.report_url+'">'+s.id+' / '+s.verdict+' / '+s.protocol+'</option>').join('');
 }catch(e){}
}
function openDecodeReport(){
 const url=document.getElementById('decodeSessions').value;
 if(url)window.open(url,'_blank');
}
initDecode();
window.addEventListener('resize',()=>{if(currentTab==='wave'){fitCanvas();drawBoth();}});
// Draggable left/right splitter. The right pane takes the remaining width,
// so dragging this one boundary resizes both sides together.
(function(){
 const bar=document.getElementById('vsplit'),mainEl=document.querySelector('main');
 if(!bar||!mainEl)return;
 const KEY='dho.layout.leftWidth',MIN_LEFT=320,MIN_RIGHT=300,BAR=8,GAP=8;
 const leftWidth=()=>parseInt(getComputedStyle(mainEl).gridTemplateColumns,10);
 const clamp=w=>{
  const cs=getComputedStyle(mainEl);
  const contentW=mainEl.clientWidth-parseFloat(cs.paddingLeft)-parseFloat(cs.paddingRight);
  const maxLeft=Math.max(MIN_LEFT,contentW-BAR-2*GAP-MIN_RIGHT);
  return Math.round(Math.max(MIN_LEFT,Math.min(w,maxLeft)));
 };
 const apply=w=>{mainEl.style.gridTemplateColumns=clamp(w)+'px '+BAR+'px auto';};
 const saved=parseInt(localStorage.getItem(KEY)||'',10);
 if(saved)apply(saved);
 let dragging=false,startX=0,startLeft=0;
 bar.addEventListener('mousedown',e=>{
  dragging=true;startX=e.clientX;startLeft=clamp(leftWidth()||MIN_LEFT);
  bar.classList.add('dragging');e.preventDefault();
  document.body.style.cursor='col-resize';document.body.style.userSelect='none';
 });
 window.addEventListener('mousemove',e=>{
  if(!dragging)return;
  apply(startLeft+(e.clientX-startX));
 });
 window.addEventListener('mouseup',()=>{
  if(!dragging)return;
  dragging=false;bar.classList.remove('dragging');
  document.body.style.cursor='';document.body.style.userSelect='';
  const w=leftWidth();if(w)localStorage.setItem(KEY,String(w));
 });
 bar.addEventListener('dblclick',()=>{
  mainEl.style.removeProperty('grid-template-columns');localStorage.removeItem(KEY);
 });
 window.addEventListener('resize',()=>{
  const w=parseInt(localStorage.getItem(KEY)||'',10);if(w)apply(w);
 });
})();
// Replay hover: sample values while paused (or playing) without re-fetching.
(function(){
 const cv=document.getElementById('replayCanvas');
 if(!cv)return;
 cv.addEventListener('mousemove',e=>{
  if(!(RPLAY.series||[]).length)return;
  const r=cv.getBoundingClientRect();
  paintReplayWave(Math.round(e.clientX-r.left));
 });
 cv.addEventListener('mouseleave',()=>paintReplayWave(null));
})();
// Channel checkboxes: for a loaded session they filter the displayed traces
// (no device access); for live data they trigger a fresh acquisition.
let chTimer=null;
document.querySelectorAll('#ch1,#ch2,#ch3,#ch4,#chm1').forEach(el=>{
 el.addEventListener('change',()=>{
  if(currentTab!=='wave'||!WAVE)return;
  if(WAVE.source==='snapshot'){drawBoth();return;}
  clearTimeout(chTimer);chTimer=setTimeout(()=>loadWavePreview(),150);
 });
});
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    service: ScopeService
    sync: Any = None  # SerialSyncService, attached by build_server
    server_version = "dho-capture/0.1"

    # quiet-ish logging
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        print(f"[http] {self.address_string()} {fmt % args}", flush=True)

    # ----- helpers ----------------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code: int, payload: dict[str, Any]) -> None:
        self._send(code, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise DhoCaptureError("Request body must be JSON")
        return data if isinstance(data, dict) else {}

    def _authorized(self) -> bool:
        key = self.service.config.http.api_key
        if not key:
            return True
        header = self.headers.get("Authorization", "")
        return header == f"Bearer {key}"

    def _guard(self, fn: Callable[[], Any]) -> None:
        if not self._authorized():
            self._json(401, {"ok": False, "error": "Unauthorized"})
            return
        try:
            try:
                result = fn()
            except DhoCaptureError as exc:
                # A USB session that went silent mid-transfer is recoverable:
                # revive the instrument and replay the request once on the
                # fresh session, so the UI does not need a manual reset.
                if not self.service.recover_if_wedged(exc):
                    raise
                result = fn()
            if isinstance(result, dict):
                self._json(200, result)
        except ScopeNotConnectedError as exc:
            self._json(503, {"ok": False, "error": str(exc), "code": "ScopeNotConnected"})
        except DhoCaptureError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    # ----- routing ----------------------------------------------------
    def do_HEAD(self) -> None:  # noqa: N802
        """Answer health probes (preview panels, uptime checks) without a body."""
        path = urlparse(self.path).path
        known = path in ("/", "/index.html") or path.startswith("/api/")
        self.send_response(200 if known else 404)
        self.send_header(
            "Content-Type",
            "text/html; charset=utf-8" if path in ("/", "/index.html") else "application/json",
        )
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path == "/":
            self._send(200, CONSOLE_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/health":
            self._json(200, {"ok": True, "connected": self.service.state.connected})
            return
        if path == "/api/v1/waveform/preview":
            payload = {k: (v if k == "channels" else v[0]) for k, v in query.items()}
            self._guard(lambda: self.service.waveform_preview(payload))
            return
        if path == "/api/v1/waveform/snapshots":
            self._guard(lambda: self.service.list_snapshots())
            return
        if path.startswith("/api/v1/waveform/snapshots/"):
            name = path[len("/api/v1/waveform/snapshots/"):]
            self._guard(lambda: self.service.load_snapshot(name))
            return
        if path == "/api/v1/scope":
            self._json(200, {"ok": True, **self.service.scope_info()})
            return
        if path == "/api/v1/acquire":
            self._guard(lambda: self.service.acquire_settings())
            return
        if path == "/api/v1/acquire/default-srate":
            self._json(200, self.service.max_supported_srate())
            return
        if path in ("/api/v1/sender/config", "/api/v1/sender/logs", "/api/v1/sender/golden"):
            cfg = self.service.config.sender
            if path.endswith("/logs"):
                data = cfg.logs.__dict__
            elif path.endswith("/golden"):
                data = {"golden_source": cfg.golden_source,
                        "golden_file": cfg.golden_file,
                        "sync_header": cfg.sync_header}
            else:
                data = {"device_type": cfg.device_type, "mode": cfg.mode,
                        "serial": cfg.serial.__dict__, "network": cfg.network.__dict__,
                        "usb": cfg.usb.__dict__}
            self._json(200, {"ok": True, **data})
            return
        if path == "/api/v1/sender/devices":
            self._guard(lambda: self._sender_devices())
            return
        if path == "/api/v1/connections":
            self._guard(lambda: self.service.list_connections())
            return
        if path == "/api/v1/connections/scan":
            self._guard(lambda: self.service.scan_connections())
            return
        if path == "/api/v1/usb/diagnostics":
            self._guard(lambda: self.service.usb_diagnostics())
            return
        if path == "/api/v1/serial/sync/status":
            self._guard(lambda: self.sync.status() if self.sync else {"ok": False, "error": "sync service unavailable"})
            return
        if path == "/api/v1/events":
            self._guard(lambda: self._list_events(query))
            return
        if path.startswith("/api/v1/serial/sync/sessions/") and path.endswith("/report"):
            rel = path[len("/api/v1/serial/sync/sessions/"):-len("/report")]
            self._guard(lambda: self._serve_session_file(rel, "report.html", "text/html; charset=utf-8"))
            return
        if path == "/api/v1/capture/preview":
            self._guard(lambda: self._send(200, self.service.preview("PNG"), "image/png"))
            return
        if path == "/api/v1/trigger":
            self._guard(lambda: {"ok": True, "state": self.service.trigger_state()})
            return
        if path == "/api/v1/record/status":
            self._guard(lambda: {"ok": True, **self.service.recording_status()})
            return
        if path == "/api/v1/record/mode":
            self._guard(lambda: self.service.record_mode())
            return
        if path == "/api/v1/record/local/status":
            self._guard(lambda: self.service.local_record_status())
            return
        if path == "/api/v1/record/local/transfers":
            self._guard(lambda: self.service.local_record_transfers())
            return
        if path == "/api/v1/record/sessions":
            self._guard(lambda: self.service.list_record_sessions())
            return
        if path == "/api/v1/record/waveform":
            self._guard(lambda: {"ok": True, **self.service.waveform_state()})
            return
        if path == "/api/v1/decoders":
            self._guard(lambda: self.service.decoder_service.list_decoders())
            return
        if path == "/api/v1/decode/config":
            self._guard(lambda: self.service.decoder_service.decode_config())
            return
        if path == "/api/v1/decode/sessions":
            self._guard(lambda: self.service.decoder_service.list_sessions())
            return
        if path.startswith("/api/v1/decode/sessions/") and path.endswith("/report"):
            rel = path[len("/api/v1/decode/sessions/"):-len("/report")]
            self._guard(lambda: self._serve_decode_report(rel))
            return
        if path == "/api/v1/files":
            self._guard(lambda: self.service.list_files())
            return
        if path.startswith("/api/v1/files/"):
            name = path[len("/api/v1/files/"):]
            self._guard(lambda: self._send_file(name))
            return
        self._json(404, {"ok": False, "error": f"No route for GET {path}"})

    def _send_file(self, name: str) -> None:
        target = self.service.resolve_file(name)
        suffix = target.suffix.lower()
        ctype = {
            ".png": "image/png",
            ".bmp": "image/bmp",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".json": "application/json",
        }.get(suffix, "application/octet-stream")
        self._send(200, target.read_bytes(), ctype)

    def _serve_decode_report(self, name: str) -> dict[str, Any]:
        """Serve a consistency report.html, rejecting path traversal."""
        rel = unquote(name)
        if "/" in rel or "\\" in rel or ".." in rel:
            raise DhoCaptureError(f"Invalid session id: {name}")
        root = (Path(self.service.config.http.output_root) / "consistency").resolve()
        target = (root / rel / "report.html").resolve()
        if not str(target).startswith(str(root)) or not target.is_file():
            raise DhoCaptureError(f"Report not found: {name}")
        self._send(200, target.read_bytes(), "text/html; charset=utf-8")
        return {"ok": True}

    def _decode_waveform(self, body: dict[str, Any]) -> dict[str, Any]:
        """Resolve the waveform to decode: inline, saved snapshot, or live."""
        if body.get("voltages") and body.get("times"):
            return body
        snapshot = str(body.get("snapshot") or "")
        if snapshot:
            return self.service.load_snapshot(snapshot)
        if body.get("live"):
            return self.service.waveform_preview({
                "channel": str(body.get("channel") or ""),
                "mode": str(body.get("mode") or "RAW"),
                "points": body.get("points", 20000),
            })
        raise DhoCaptureError("请提供历史波形（snapshot）或勾选实时波形（live）")

    def _apply_decode_config(self, body: dict[str, Any]) -> dict[str, Any]:
        """Persist the selected decoder / params in memory for this run."""
        d = self.service.config.decode
        if "decoder" in body:
            name = str(body["decoder"])
            self.service.decoder_service._decoder(name)  # validate name
            d.decoder = name
        if "params" in body and isinstance(body["params"], dict):
            d.params = dict(body["params"])
        for key in ("plugin_dirs", "enabled_plugins"):
            if key in body and isinstance(body[key], list):
                setattr(d, key, [str(x) for x in body[key]])
        if any(key in body for key in ("plugin_dirs", "enabled_plugins")):
            # Rebuild the registry so newly enabled plugins show up at once.
            self.service.decoder_service.reload_registry()
        return {"ok": True, **self.service.decoder_service.decode_config()}

    def _decode_preview(self, body: dict[str, Any]) -> dict[str, Any]:
        wf = self._decode_waveform(body)
        result = self.service.decoder_service.decode_waveform(
            wf, decoder=str(body.get("decoder") or ""),
            params=body.get("params") if isinstance(body.get("params"), dict) else None,
        )
        # 预览接口本身成功（波形已加载、解析器已执行）。解码层面的问题
        # （校验错/缺SOF/EOF/采样率不足）属于"结果内容"，保留在 errors/
        # warnings 与红色标注里，不能当成接口失败——否则前端会在 !ok 时
        # 直接返回，导致用户看不到红色"缺啥"标注。
        result["ok"] = True
        return result

    def _decode_run(self, body: dict[str, Any]) -> dict[str, Any]:
        wf = self._decode_waveform(body)
        return self.service.decoder_service.run_offline(
            wf, a1_hex=str(body.get("a1") or ""),
            decoder=str(body.get("decoder") or ""),
            params=body.get("params") if isinstance(body.get("params"), dict) else None,
            sync_header=str(body.get("sync_header") or "AA 55 A6 5A"),
            alignment=str(body.get("alignment") or "sync"),
            session=str(body.get("session") or ""),
        )

    def _sender_devices(self) -> dict[str, Any]:
        """Best-effort sender-side device enumeration for the config panel."""
        serial_ports: list[str] = []
        try:
            from serial.tools import list_ports
            serial_ports = [p.device for p in list_ports.comports()]
        except Exception:  # noqa: BLE001 - pyserial is optional
            pass
        usb: list[str] = []
        try:
            from .usb_transport import UsbTmcTransport
            usb = UsbTmcTransport.list_resources()
        except Exception:  # noqa: BLE001 - no native USB on this platform
            pass
        return {
            "ok": True,
            "serial": serial_ports,
            "usb": usb,
            "network": [],
            "hint": "网络发送方需填写 IP / 端口；USB CDC 以 COM 口形式出现在串口列表中。",
        }

    def _apply_sender_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Apply Web-console sender settings to the live config (plan3 §4.6)."""
        from .models import SerialRule

        cfg = self.service.config.sender
        legacy = self.service.config.serial

        def as_int(value: Any, default: int) -> int:
            try:
                return int(value, 0) if isinstance(value, str) else int(value)
            except (TypeError, ValueError):
                return default

        for key in ("device_type", "mode", "golden_source", "golden_file", "sync_header"):
            if key in payload:
                setattr(cfg, key, str(payload[key]))
        for section, target in (
            ("serial", cfg.serial), ("network", cfg.network),
            ("usb", cfg.usb), ("logs", cfg.logs)
        ):
            values = payload.get(section)
            if not isinstance(values, dict):
                continue
            for key, value in values.items():
                if hasattr(target, key):
                    setattr(target, key, value)
        events = payload.get("events")
        if isinstance(events, dict):
            for key in ("capture_mode", "resume_after_capture", "action",
                        "ignore_case", "cooldown_ms"):
                if key in events:
                    setattr(cfg.events, key, events[key])
            rules = []
            for entry in events.get("rules", []):
                rules.append(SerialRule(
                    name=str(entry.get("name", "")), match=str(entry.get("match", "contains")),
                    pattern=str(entry.get("pattern", "")), action=str(entry.get("action", "trigger_capture")),
                    enabled=bool(entry.get("enabled", True)),
                    cooldown_ms=int(entry.get("cooldown_ms", cfg.events.cooldown_ms)),
                    case_sensitive=bool(entry.get("case_sensitive", not cfg.events.ignore_case)),
                    params=dict(entry.get("params") or {}),
                ))
            cfg.events.rules = rules
            legacy.rules = list(rules)
        # Keep the plan2 view in sync so the unchanged /serial/sync/* routes
        # and the SenderService default path see the same configuration.
        legacy.port = cfg.serial.port
        legacy.baudrate = as_int(cfg.serial.baudrate, 115200)
        legacy.bytesize = int(cfg.serial.bytesize)
        legacy.parity = str(cfg.serial.parity)
        legacy.stopbits = int(cfg.serial.stopbits)
        if isinstance(events, dict):
            for key in ("capture_mode", "resume_after_capture"):
                if key in events:
                    setattr(legacy.sync, key, events[key])
        return {"ok": True, "mode": cfg.mode, "rules": len(cfg.events.rules)}

    def _sync_call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.sync is None:
            raise DhoCaptureError("serial sync service unavailable")
        if action == "start":
            if isinstance(payload.get("sender"), dict):
                self._apply_sender_config(payload["sender"])
            return self.sync.start(payload)
        if action == "stop":
            return self.sync.stop()
        if action == "set_rules":
            return self.sync.set_rules(payload.get("rules", []))
        if action == "test_rule":
            return self.sync.test_rule(
                str(payload.get("pattern", "")), str(payload.get("match", "contains")),
                str(payload.get("sample", "")), dict(payload.get("params") or {}),
                bool(payload.get("case_sensitive", True)),
            )
        if action in ("report", "verify"):
            from .report import write_report
            from .verify import write_verify_report, verify_session

            if self.sync.store is None:
                raise DhoCaptureError("no active serial sync session")
            if action == "report":
                path = write_report(self.sync.store)
                return {"ok": True, "path": str(path),
                        "url": f"/api/v1/serial/sync/sessions/{self.sync.state.session}/report"}
            result = verify_session(self.sync.store)
            write_verify_report(result, self.sync.store)
            return {"ok": result["ok"], **result}
        raise DhoCaptureError(f"unknown sync action: {action}")

    def _list_events(self, query: dict[str, list[str]]) -> dict[str, Any]:
        from .evidence import EvidenceChain

        if self.sync is None or self.sync.store is None:
            return {"ok": True, "count": 0, "events": []}
        records = EvidenceChain.load(self.sync.store.events_path)
        rule_filter = query.get("rule", [None])[0]
        events = [r for r in records if r.get("type") in (None, "hit")]
        if rule_filter:
            events = [r for r in events if (r.get("hit") or {}).get("rule") == rule_filter]
        limit = int(query.get("limit", [200])[0])
        offset = int(query.get("offset", [0])[0])
        return {
            "ok": True, "count": len(events),
            "events": events[offset:offset + limit],
            "chain_ok": all(
                r.get("prev_hash", "") == (events[i - 1].get("digest", "") if i else "0" * 64)
                for i, r in enumerate(events)
            ) if events else True,
        }

    def _serve_session_file(self, sid: str, name: str, ctype: str) -> None:
        root = self.service.config.serial.sync.session_root
        base = Path(root).resolve()
        target = (base / sid / name).resolve()
        if not str(target).startswith(str(base)) or not target.is_file():
            raise DhoCaptureError(f"Session file not found: {sid}/{name}")
        self._send(200, target.read_bytes(), ctype)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/v1/acquire":
            def _apply_acquire() -> dict[str, Any]:
                body = self._body()
                result: dict[str, Any] = {}
                if "mode" in body:
                    result.update(self.service.set_waveform_mode(str(body["mode"])))
                if "srate_hz" in body or "sample_rate_hz" in body:
                    hz = body.get("srate_hz", body.get("sample_rate_hz"))
                    result.update(self.service.set_sample_rate(hz))
                return {"ok": True, **self.service.acquire_settings(), **result}

            self._guard(_apply_acquire)
            return
        routes: dict[str, Callable[[dict[str, Any]], Any]] = {
            "/api/v1/capture": lambda b: self.service.capture(
                str(b.get("format", "PNG")), str(b.get("filename", ""))
            ),
            "/api/v1/trigger": self.service.set_trigger,
            "/api/v1/trigger/fire": lambda b: self.service.fire_trigger(),
            "/api/v1/trigger/run": lambda b: self.service.set_running(True),
            "/api/v1/trigger/stop": lambda b: self.service.set_running(False),
            "/api/v1/trigger/wait": self.service.wait_and_capture,
            "/api/v1/record/screen/start": self.service.start_screen_recording,
            "/api/v1/record/screen/stop": lambda b: self.service.stop_screen_recording(),
            "/api/v1/record/stop": lambda b: self.service.stop_recording(),
            "/api/v1/record/local/start": self.service.local_record_start,
            "/api/v1/record/local/stop": lambda b: self.service.local_record_stop(),
            "/api/v1/record/local/retry": lambda b: self.service.local_record_retry(),
            "/api/v1/record/waveform/start": self.service.start_waveform_recording,
            "/api/v1/record/waveform/stop": lambda b: self.service.stop_waveform_recording(),
            "/api/v1/external/stop": self.service.external_stop,
            "/api/v1/waveform/snapshot": self.service.waveform_snapshot,
            "/api/v1/waveform/sample": self.service.save_cursor_sample,
            "/api/v1/connections": self.service.configure_connection,
            "/api/v1/usb/reset": self.service.reset_usb,
            "/api/v1/remote-control": lambda b: self.service.remote_control_url(str(b.get("ip", ""))),
            "/api/v1/sender/config": self._apply_sender_config,
            "/api/v1/sender/logs": self._apply_sender_config,
            "/api/v1/sender/golden": self._apply_sender_config,
            "/api/v1/serial/sync/start": lambda b: self._sync_call("start", b),
            "/api/v1/serial/sync/stop": lambda b: self._sync_call("stop", b),
            "/api/v1/serial/sync/rules": lambda b: self._sync_call("set_rules", b),
            "/api/v1/serial/sync/rules/test": lambda b: self._sync_call("test_rule", b),
            "/api/v1/serial/sync/report": lambda b: self._sync_call("report", b),
            "/api/v1/serial/sync/verify": lambda b: self._sync_call("verify", b),
            "/api/v1/decode/config": self._apply_decode_config,
            "/api/v1/decode/preview": self._decode_preview,
            "/api/v1/decode/run": self._decode_run,
        }
        handler = routes.get(path)
        if handler is None:
            self._json(404, {"ok": False, "error": f"No route for POST {path}"})
            return
        self._guard(lambda: handler(self._body()))


def build_server(service: ScopeService, host: str, port: int, sync: Any = None) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"service": service, "sync": sync})
    return ThreadingHTTPServer((host, port), handler)


def serve(config: Config, factory: TransportFactory, host: str = "", port: int = 0) -> int:
    host = host or config.http.host
    port = port or config.http.port
    service = ScopeService(factory, config)
    if not service.connect():
        print(f"[serve] 设备未连接，采集接口将返回 503：{service.state.error}", flush=True)

    from .serial_service import SerialSyncService

    sync = SerialSyncService(config, factory, on_hit=service.on_sender_hit)
    if config.serial.sync.enabled:
        result = sync.start({})
        print(f"[serve] 串口联动已启动：{result}", flush=True)

    httpd = build_server(service, host, port, sync)
    print(f"[serve] 控制台 http://{host}:{port}/  (Ctrl+C 退出)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[serve] 停止", flush=True)
    finally:
        httpd.shutdown()
        if sync.state.running:
            sync.stop()
        service.close()
    return 0
