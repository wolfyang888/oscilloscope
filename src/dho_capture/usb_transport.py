"""SCPI transport over USB TMC.

The native, dependency-free channel uses WinUSB on Windows (see
:mod:`dho_capture.usbtmc`). On Linux/macOS the same device is reached through
PyVISA (``pyvisa-py`` + ``PyUSB`` + ``libusb``); this class is only used for the
native Windows path, while PyVISA is selected by the CLI on other platforms.

Implements the same interface as :class:`dho_capture.transport.ScopeTransport`
and :class:`dho_capture.socket_transport.SocketTransport`:

    write(cmd) -> None
    query(cmd) -> str
    query_binary(cmd) -> bytes   (raw IEEE 488.2 block, header included)
    close() -> None
    resource_name -> str
"""

from __future__ import annotations

import os
import time
from typing import Any

from .errors import ScopeNotConnectedError, ScopeTimeoutError
from .platforms import native_usb_supported
from .usbtmc import UsbTmcSession, WinUsbChannel
from .utils.ieee488 import find_binary_block

DEFAULT_VID = 0x1AB1  # RIGOL
DEFAULT_PID = 0x044C  # DHO900 series


def parse_usb_resource(resource: str) -> tuple[int, int, str]:
    """Parse ``USB::0x1AB1::0x044C::<SERIAL>::INSTR`` into VID/PID/serial."""
    parts = resource.split("::")
    if len(parts) < 3 or parts[0].upper() != "USB":
        raise ScopeNotConnectedError(f"Cannot parse USB resource: {resource!r}")
    try:
        vid = int(parts[1], 16)
        pid = int(parts[2], 16)
    except ValueError as exc:
        raise ScopeNotConnectedError(f"Invalid VID/PID in USB resource: {resource!r}") from exc
    serial = parts[3] if len(parts) > 3 and parts[3].upper() != "INSTR" else ""
    if len(parts) > 4 and parts[4].upper() == "INSTR":
        serial = parts[3]
    return vid, pid, serial


def to_visa_usb_resource(resource: str) -> str:
    """Convert the project's ``USB::VID::PID::SERIAL::INSTR`` shorthand to the
    standard VISA name ``USB0::0xVID::0xPID::SERIAL::0::INSTR`` used by PyVISA.

    Standard VISA names (already starting with ``USB<digit>::``) pass through.
    """
    upper = resource.upper()
    if upper.startswith("USB") and not upper.startswith("USB::"):
        return resource
    vid, pid, serial = parse_usb_resource(resource)
    if serial:
        return f"USB0::0x{vid:04X}::0x{pid:04X}::{serial}::0::INSTR"
    return f"USB0::0x{vid:04X}::0x{pid:04X}::::INSTR"


def resource_serial(resource: str) -> str:
    """Best-effort serial number extraction from either USB resource style."""
    parts = resource.split("::")
    if len(parts) > 3 and parts[3].upper() not in ("INSTR", ""):
        return parts[3]
    return ""


class UsbTmcTransport:
    """SCPI over a native USB TMC interface."""

    def __init__(self, vid: int = DEFAULT_VID, pid: int = DEFAULT_PID, serial: str = "",
                 timeout_ms: int = 10000):
        self.vid = vid
        self.pid = pid
        self.serial = serial
        self.timeout_ms = timeout_ms
        self._channel: Any | None = None
        self._session: UsbTmcSession | None = None
        self._buffer = b""
        self._resource_name = f"USB::{vid:04X}::{pid:04X}::{serial}::INSTR"

    # ----- discovery -------------------------------------------------
    @staticmethod
    def _discover(vid: int, pid: int, serial: str,
                  timeout_ms: int) -> list[WinUsbChannel]:
        return WinUsbChannel.discover(
            vid=vid or 0, pid=pid or 0, serial=serial, timeout_ms=timeout_ms
        )

    @classmethod
    def list_resources(cls, vid: int = DEFAULT_VID, pid: int = DEFAULT_PID,
                       serial: str = "", timeout_ms: int = 10000) -> list[str]:
        """List USB TMC devices as VISA-style resource names.

        Returns ``[]`` on platforms without the native WinUSB channel so callers
        can fall back to PyVISA (Linux/macOS).
        """
        if not native_usb_supported():
            return []
        channels = cls._discover(vid, pid, serial, timeout_ms)
        resources = [ch.resource_name for ch in channels]
        for ch in channels:
            ch.close()
        return resources

    @classmethod
    def available(cls, vid: int = DEFAULT_VID, pid: int = DEFAULT_PID,
                  serial: str = "", timeout_ms: int = 10000) -> bool:
        """Return whether at least one matching USB TMC device is reachable."""
        return bool(cls.list_resources(vid, pid, serial, timeout_ms))

    @staticmethod
    def diagnose(vid: int = DEFAULT_VID, pid: int = DEFAULT_PID) -> list[dict]:
        """Explain per interface why USB enumeration did or did not succeed."""
        if not native_usb_supported():
            return [{"path": "", "ok": False, "error": "native USB only on Windows"}]
        try:
            return WinUsbChannel.diagnose(vid=vid, pid=pid)
        except Exception as exc:  # noqa: BLE001 - diagnostics must never raise
            return [{"path": "", "ok": False, "error": f"{type(exc).__name__}: {exc}"}]

    # ----- lifecycle -------------------------------------------------
    def _explain_absent(self) -> str:
        """Build a failure message that names the real cause when we can see it."""
        head = f"No USB TMC device found (VID {self.vid:04X}, PID {self.pid:04X})."
        entries = self.diagnose(vid=self.vid, pid=self.pid)
        denied = [e for e in entries if e.get("win32_error") == 5]
        if denied:
            return (
                f"{head} 设备本身存在，但接口句柄已被占用（Win32 error 5 "
                "ACCESS_DENIED）——通常是有另一个进程（多为残留的 dho_capture "
                "服务）仍打开着它。关闭该进程或点「USB 复位」释放句柄即可，"
                "不需要重装驱动。"
            )
        if any(e.get("ok") for e in entries):
            return f"{head} 接口可打开，但没有可用的 Bulk-IN/Bulk-OUT 端点。"
        if not entries:
            return (
                f"{head} 系统里没有该 VID/PID 的 WinUSB 接口：请检查 USB 线、"
                "设备是否上电，并在干扰仪上用 Zadig 把接口绑定到 WinUSB。"
            )
        return head

    def connect(self, resource: str = "") -> None:
        """Connect to the first matching USB TMC device.

        ``resource`` may be a VISA-style USB name and overrides VID/PID/serial.
        """
        if self._channel is not None:
            return
        if not native_usb_supported():
            raise ScopeNotConnectedError(
                "The native USB TMC channel is Windows-only. "
                "On Linux/macOS use PyVISA (--mode usb with pyvisa-py + PyUSB + libusb)."
            )
        if resource and resource.upper().startswith("USB::"):
            self.vid, self.pid, self.serial = parse_usb_resource(resource)
            self._resource_name = resource

        channels = self._discover(self.vid, self.pid, self.serial, self.timeout_ms)
        if not channels:
            raise ScopeNotConnectedError(self._explain_absent())
        self._channel = channels[0]
        for extra in channels[1:]:
            extra.close()
        self._session = UsbTmcSession(self._channel, timeout_ms=self.timeout_ms)
        self._resource_name = self._channel.resource_name
        self._buffer = b""
        # Discard answers the instrument still holds from an earlier, aborted
        # session; otherwise the first query of this session returns stale data.
        # DHO924S 实测：连接时多发一次 Bulk-IN 请求会让固件把 Bulk-OUT 卡住，
        # 之后只能断电恢复。因此默认关闭，需要时用 DHO_USB_DRAIN=1 显式打开。
        if os.environ.get("DHO_USB_DRAIN") == "1":
            try:
                self._session.drain()
            except Exception:  # pragma: no cover - best effort only
                pass

    def close(self) -> None:
        if self._channel is not None:
            self._channel.close()
            self._channel = None
            self._session = None
        self._buffer = b""

    def reset(self) -> None:
        """Local USB reset: abort pending I/O and clear halted bulk pipes.

        Deliberately does NOT issue a USBTMC CLEAR: running that on a live
        session makes the DHO924S accept writes but never answer them again.
        The device-level CLEAR belongs in :meth:`device_clear`, on a fresh
        handle, after this transport has been closed.
        """
        if self._channel is None:
            raise ScopeNotConnectedError("USB TMC transport is not connected")
        resetter = getattr(self._channel, "reset_pipes", None)
        if not callable(resetter):
            raise ScopeNotConnectedError("This USB channel does not support reset")
        resetter()
        self._buffer = b""
        if self._session is not None:
            self._session._raw.clear()

    @classmethod
    def device_clear(cls, vid: int = DEFAULT_VID, pid: int = DEFAULT_PID,
                     timeout_ms: int = 2500) -> bool:
        """Revive a wedged instrument with the USBTMC CLEAR sequence.

        Opens a throwaway handle, issues INITIATE_CLEAR + CHECK_CLEAR_STATUS,
        drops the noise it leaves on Bulk-IN with a pipe reset, then closes.
        This is what restores a Bulk-OUT pipe stuck by an interrupted transfer,
        and it must never run on a live session (see :meth:`reset`).
        """
        if not native_usb_supported():
            return False
        channels = cls._discover(vid, pid, "", timeout_ms)
        if not channels:
            return False
        cleared = False
        for channel in channels:
            try:
                clearer = getattr(channel, "device_clear", None)
                if callable(clearer) and clearer():
                    cleared = True
                    resetter = getattr(channel, "reset_pipes", None)
                    if callable(resetter):
                        resetter()
            except Exception:  # noqa: BLE001 - best effort
                pass
            finally:
                try:
                    channel.close()
                except Exception:  # noqa: BLE001
                    pass
        return cleared

    @classmethod
    def force_close_all(cls) -> int:
        """Release every WinUSB handle this process still owns.

        A connect() that fails after opening the interface can leave a handle
        with no reachable owner; only this can free it without exiting.
        """
        return WinUsbChannel.close_all()

    @classmethod
    def live_channel_count(cls) -> int:
        """How many WinUSB handles this process currently holds."""
        return WinUsbChannel.live_channels()

    @property
    def resource_name(self) -> str:
        return self._resource_name

    def _require_session(self) -> UsbTmcSession:
        if self._session is None:
            raise ScopeNotConnectedError("USB TMC transport is not connected")
        return self._session

    def _read_more(self, size: int) -> None:
        self._buffer += self._require_session().receive(size)

    # ----- I/O -------------------------------------------------------
    def write(self, cmd: str) -> None:
        session = self._require_session()
        data = cmd if cmd.endswith("\n") else cmd + "\n"
        try:
            session.send(data.encode("ascii"))
        except UnicodeEncodeError as exc:
            raise ScopeTimeoutError(f"SCPI write failed: {cmd}: {exc}") from exc

    def query(self, cmd: str, *, strip: bool = True) -> str:
        self.write(cmd)
        deadline = time.monotonic() + self.timeout_ms / 1000.0 + 1.0
        while b"\n" not in self._buffer:
            if time.monotonic() > deadline:
                raise ScopeTimeoutError("Timeout while waiting for USB TMC response")
            self._read_more(4096)
        line, self._buffer = self._buffer.split(b"\n", 1)
        text = line.rstrip(b"\r").decode("ascii", errors="replace")
        return text.strip() if strip else text

    def query_binary(self, cmd: str) -> bytes:
        self.write(cmd)
        deadline = time.monotonic() + self.timeout_ms / 1000.0 + 1.0
        while True:
            self._buffer = self._buffer.lstrip(b"\r\n")
            block = find_binary_block(self._buffer)
            if block is not None:
                raw, consumed = block
                self._buffer = self._buffer[consumed:].lstrip(b"\r\n")
                return raw
            if time.monotonic() > deadline:
                raise ScopeTimeoutError(
                    f"Timeout while waiting for binary block (got {self._buffer[:16]!r})"
                )
            self._read_more(1 << 20)
