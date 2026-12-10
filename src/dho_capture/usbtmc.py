"""USBTMC framing and a dependency-free WinUSB channel (Windows).

Only the Python standard library is used.  The WinUSB API is called through
``ctypes`` so USB TMC works without PyVISA / pyusb / libusb.  The device must
be bound to the WinUSB driver (for example with Zadig).

The framing logic (:class:`UsbTmcSession`) is separate from the Windows
channel (:class:`WinUsbChannel`) so it can be tested with a fake channel.
"""

from __future__ import annotations

import ctypes
import struct
import sys
import time
from dataclasses import dataclass
from typing import Any, Protocol

from .errors import ScopeNotConnectedError, ScopeTimeoutError

MSG_DEV_DEP_MSG_OUT = 0x01
MSG_REQUEST_DEV_DEP_MSG_IN = 0x02
MSG_DEV_DEP_MSG_IN = 0x02

REQUEST_INITIATE_CLEAR = 0x05
REQUEST_CHECK_CLEAR_STATUS = 0x06

# Bulk-IN requests ask for at most this many bytes.  The DHO firmware gets
# confused when a single request asks for megabytes, so keep the window small;
# :meth:`UsbTmcSession.receive` simply issues more requests as needed.
BULK_IN_REQUEST_CHUNK = 4096

# WinUSB pipe policy types.
SHORT_PACKET_TERMINATE = 0x01
AUTO_CLEAR_STALL = 0x02
PIPE_TRANSFER_TIMEOUT = 0x03

USBD_PIPE_TYPE_BULK = 2

ERROR_INSUFFICIENT_BUFFER = 122
ERROR_ACCESS_DENIED = 5
ERROR_SHARING_VIOLATION = 32
ERROR_NO_MORE_ITEMS = 259
ERROR_TIMEOUT = 1460
ERROR_SEM_TIMEOUT = 121
ERROR_OPERATION_ABORTED = 995
ERROR_IO_PENDING = 997
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258

_GUID_USB_DEVICE = "{A5DCBF10-6530-11D2-901F-00C04FB951ED}"
_DIGCF_PRESENT = 0x00000002
_DIGCF_DEVICEINTERFACE = 0x00000010
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x00000080
# WinUSB requires the device handle to be opened for overlapped I/O, otherwise
# WinUsb_Initialize fails with ERROR_INVALID_HANDLE (6).
_FILE_FLAG_OVERLAPPED = 0x40000000
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


# ----- USBTMC message framing ---------------------------------------
def build_bulk_out(tag: int, payload: bytes, eom: bool = True) -> bytes:
    """Build a 12-byte USBTMC Bulk-OUT header plus padded payload."""
    if not 1 <= tag <= 255:
        raise ValueError(f"USBTMC bTag out of range: {tag}")
    return (
        struct.pack("<BBBx", MSG_DEV_DEP_MSG_OUT, tag, (~tag) & 0xFF)
        + struct.pack("<LBxxx", len(payload), 1 if eom else 0)
        + payload
        + b"\x00" * ((-len(payload)) % 4)
    )


def build_bulk_in_request(tag: int, size: int, term_char: int | None = None) -> bytes:
    """Build a 12-byte Bulk-IN request sent over the Bulk-OUT endpoint."""
    if not 1 <= tag <= 255:
        raise ValueError(f"USBTMC bTag out of range: {tag}")
    attributes = 0 if term_char is None else 2
    char = 0 if term_char is None else term_char
    return (
        struct.pack("<BBBx", MSG_REQUEST_DEV_DEP_MSG_IN, tag, (~tag) & 0xFF)
        + struct.pack("<LBBxx", size, attributes, char)
    )


@dataclass(frozen=True)
class BulkInHeader:
    msgid: int
    tag: int
    tag_inverse: int
    transfer_size: int
    attributes: int

    @property
    def eom(self) -> bool:
        return bool(self.attributes & 0x01)


def _win32_hint(code: int) -> str:
    """Turn a Win32 error into an actionable hint for the device interface."""
    if code == ERROR_ACCESS_DENIED:
        return ("Win32 error 5 (ACCESS_DENIED): the interface is already open. "
                "Another process (often a stale copy of this service) holds the "
                "WinUSB handle; close it or use the USB reset.")
    if code == ERROR_SHARING_VIOLATION:
        return ("Win32 error 32 (SHARING_VIOLATION): another handle opened the "
                "device without sharing; close that program first.")
    return f"Win32 error {code}"


# Every open WinUSB channel is tracked here.  A failed connect() can otherwise
# leave a handle owned by no reachable object, which blocks all later opens with
# ACCESS_DENIED until the process exits; close_all() is the escape hatch.
_LIVE_CHANNELS: list[Any] = []


def parse_bulk_in_header(raw: bytes) -> BulkInHeader:
    """Parse a 12-byte Bulk-IN header from a device response."""
    if len(raw) < 12:
        raise ScopeTimeoutError(f"Truncated USBTMC Bulk-IN header ({len(raw)} bytes)")
    msgid, tag, inverse = struct.unpack_from("<BBBx", raw, 0)
    transfer_size, attributes = struct.unpack_from("<LBxxx", raw, 4)
    if msgid != MSG_DEV_DEP_MSG_IN:
        raise ScopeTimeoutError(f"Unexpected USBTMC response MsgID 0x{msgid:02X}")
    if inverse != ((~tag) & 0xFF):
        raise ScopeTimeoutError("USBTMC bTag inverse mismatch in response")
    return BulkInHeader(msgid, tag, inverse, transfer_size, attributes)


class BulkChannel(Protocol):
    """Low-level USB channel required by :class:`UsbTmcSession`."""

    max_packet_size: int

    def bulk_write(self, data: bytes) -> None: ...
    def bulk_read(self, size: int) -> bytes: ...
    def control_out(self, request: int, value: int, index: int, data: bytes) -> None: ...
    def control_in(self, request: int, value: int, index: int, size: int) -> bytes: ...
    def close(self) -> None: ...


class UsbTmcSession:
    """USBTMC message layer on top of a bulk channel."""

    def __init__(self, channel: BulkChannel, timeout_ms: int = 10000):
        self.channel = channel
        self.timeout_ms = timeout_ms
        self._tag = 0
        self._raw = bytearray()

    def _next_tag(self) -> int:
        self._tag = (self._tag % 255) + 1
        return self._tag

    def send(self, payload: bytes) -> None:
        """Send one device-dependent message, splitting by max packet size."""
        packet = max(1, self.channel.max_packet_size)
        offset = 0
        while True:
            chunk = payload[offset : offset + packet]
            offset += len(chunk)
            tag = self._next_tag()
            self.channel.bulk_write(build_bulk_out(tag, chunk, eom=offset >= len(payload)))
            if offset >= len(payload):
                return

    def receive(self, size: int) -> bytes:
        """Request and read up to ``size`` bytes of device-dependent data.

        The DHO-series firmware does not echo the host bTag: responses carry the
        instrument's own tag counter.  It also delivers every queued response
        back to back instead of one per Bulk-IN request.  Therefore messages are
        framed by their own USBTMC headers (msgID + bTag inverse) and read in
        ``max_packet_size`` units, which is the only size a bulk transfer is
        guaranteed to complete with.
        """
        if size <= 0:
            return b""
        deadline = time.monotonic() + self.timeout_ms / 1000.0 + 1.0
        collected = bytearray()
        self.channel.bulk_write(
            build_bulk_in_request(self._next_tag(), min(size, BULK_IN_REQUEST_CHUNK))
        )

        while len(collected) < size:
            header = self._read_header(deadline)
            if header is None:
                break
            data = self._read_exact(header.transfer_size, deadline)
            if len(data) < header.transfer_size:
                raise ScopeTimeoutError(
                    f"Truncated USBTMC message: expected {header.transfer_size} "
                    f"bytes, got {len(data)}"
                )
            collected.extend(data)
            if header.eom:
                break
            self.channel.bulk_write(
                build_bulk_in_request(
                    self._next_tag(),
                    max(1, min(size - len(collected), BULK_IN_REQUEST_CHUNK)),
                )
            )

        return bytes(collected[:size])

    # ----- framing helpers -------------------------------------------
    def _pump(self, deadline: float) -> bool:
        """Read one USB packet into the raw buffer; return False when out of time."""
        if time.monotonic() > deadline:
            return False
        packet = max(1, self.channel.max_packet_size)
        try:
            chunk = self.channel.bulk_read(packet)
        except ScopeTimeoutError:
            return False
        if chunk:
            self._raw.extend(chunk)
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
        return True

    def _read_header(self, deadline: float) -> BulkInHeader | None:
        while len(self._raw) < 12:
            if not self._pump(deadline):
                return None
        raw = bytes(self._raw[:12])
        del self._raw[:12]
        return parse_bulk_in_header(raw)

    def _read_exact(self, count: int, deadline: float) -> bytes:
        out = bytearray()
        while len(out) < count:
            if not self._raw and not self._pump(deadline):
                break
            take = min(len(self._raw), count - len(out))
            out.extend(self._raw[:take])
            del self._raw[:take]
        return bytes(out)

    def drain(self, quiet_ms: int = 400, max_bytes: int = 8 << 20,
              overall_ms: int = 20000) -> int:
        """Discard responses left queued by an earlier (aborted) session.

        The instrument keeps answers that were never read, so the first read of
        a fresh session can return an *old* reply.  Whole messages are read and
        thrown away until the pipe stays quiet, which restores a clean message
        boundary without ever leaving the device blocked mid-transfer.
        """
        channel = self.channel
        previous = getattr(channel, "timeout_ms", None)
        retime = getattr(channel, "_set_timeouts", None)
        if previous is not None and callable(retime):
            channel.timeout_ms = quiet_ms
            retime()
        total = 0
        give_up = time.monotonic() + overall_ms / 1000.0
        try:
            channel.bulk_write(
                build_bulk_in_request(self._next_tag(), BULK_IN_REQUEST_CHUNK)
            )
            while total < max_bytes and time.monotonic() < give_up:
                header = self._read_header(time.monotonic() + quiet_ms / 1000.0)
                if header is None:
                    break
                data = self._read_exact(
                    header.transfer_size, time.monotonic() + quiet_ms / 1000.0
                )
                total += 12 + len(data)
                if len(data) < header.transfer_size:
                    break
        except ScopeTimeoutError:
            pass
        finally:
            if previous is not None and callable(retime):
                channel.timeout_ms = previous
                retime()
            self._raw.clear()
        return total


# ----- Windows ctypes structures ------------------------------------
class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _SPDeviceInterfaceData(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("InterfaceClassGuid", _GUID),
        ("Flags", ctypes.c_ulong),
        ("Reserved", ctypes.c_void_p),
    ]


class _SPDeviceInterfaceDetailDataW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("DevicePath", ctypes.c_wchar * 1),
    ]


class _USBDeviceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_ubyte),
        ("bDescriptorType", ctypes.c_ubyte),
        ("bcdUSB", ctypes.c_ushort),
        ("bDeviceClass", ctypes.c_ubyte),
        ("bDeviceSubClass", ctypes.c_ubyte),
        ("bDeviceProtocol", ctypes.c_ubyte),
        ("bMaxPacketSize0", ctypes.c_ubyte),
        ("idVendor", ctypes.c_ushort),
        ("idProduct", ctypes.c_ushort),
        ("bcdDevice", ctypes.c_ushort),
        ("iManufacturer", ctypes.c_ubyte),
        ("iProduct", ctypes.c_ubyte),
        ("iSerialNumber", ctypes.c_ubyte),
        ("bNumConfigurations", ctypes.c_ubyte),
    ]


class _USBInterfaceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_ubyte),
        ("bDescriptorType", ctypes.c_ubyte),
        ("bInterfaceNumber", ctypes.c_ubyte),
        ("bAlternateSetting", ctypes.c_ubyte),
        ("bNumEndpoints", ctypes.c_ubyte),
        ("bInterfaceClass", ctypes.c_ubyte),
        ("bInterfaceSubClass", ctypes.c_ubyte),
        ("bInterfaceProtocol", ctypes.c_ubyte),
        ("iInterface", ctypes.c_ubyte),
    ]


class _WinUsbPipeInformation(ctypes.Structure):
    _fields_ = [
        ("PipeType", ctypes.c_int),
        ("PipeId", ctypes.c_ubyte),
        ("MaximumPacketSize", ctypes.c_ushort),
        ("Interval", ctypes.c_ubyte),
    ]


class _WinUsbSetupPacket(ctypes.Structure):
    _fields_ = [
        ("RequestType", ctypes.c_ubyte),
        ("Request", ctypes.c_ubyte),
        ("Value", ctypes.c_ushort),
        ("Index", ctypes.c_ushort),
        ("Length", ctypes.c_ushort),
    ]


class _Overlapped(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", ctypes.c_uint32),
        ("OffsetHigh", ctypes.c_uint32),
        ("hEvent", ctypes.c_void_p),
    ]


def _guid_from_string(text: str) -> _GUID:
    first, second, third, fourth, fifth = text.strip("{}").split("-")
    tail = bytes.fromhex((fourth + fifth).replace("-", ""))
    return _GUID(
        int(first, 16),
        int(second, 16),
        int(third, 16),
        (ctypes.c_ubyte * 8)(*tail),
    )


class _WinUsbApi:
    """Wraps the three DLLs needed to talk to a WinUSB device."""

    def __init__(self) -> None:
        if sys.platform != "win32" or not hasattr(ctypes, "WinDLL"):
            raise ScopeNotConnectedError(
                "Native USB TMC requires Windows; on other platforms install pyvisa + pyvisa-py"
            )
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
        self.winusb = ctypes.WinDLL("WinUsb", use_last_error=True)
        self._configure()

    def _configure(self) -> None:
        k, s, w = self.kernel32, self.setupapi, self.winusb

        k.CreateFileW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ]
        k.CreateFileW.restype = ctypes.c_void_p
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        k.CloseHandle.restype = ctypes.c_bool
        k.CreateEventW.argtypes = [
            ctypes.c_void_p, ctypes.c_bool, ctypes.c_bool, ctypes.c_wchar_p
        ]
        k.CreateEventW.restype = ctypes.c_void_p
        k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k.WaitForSingleObject.restype = ctypes.c_uint32
        k.GetOverlappedResult.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_Overlapped),
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_bool,
        ]
        k.GetOverlappedResult.restype = ctypes.c_bool
        k.ResetEvent.argtypes = [ctypes.c_void_p]
        k.ResetEvent.restype = ctypes.c_bool
        k.CancelIo.argtypes = [ctypes.c_void_p]
        k.CancelIo.restype = ctypes.c_bool

        s.SetupDiGetClassDevsW.argtypes = [
            ctypes.POINTER(_GUID), ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint32
        ]
        s.SetupDiGetClassDevsW.restype = ctypes.c_void_p
        s.SetupDiEnumDeviceInterfaces.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_GUID),
            ctypes.c_uint32, ctypes.POINTER(_SPDeviceInterfaceData),
        ]
        s.SetupDiEnumDeviceInterfaces.restype = ctypes.c_bool
        s.SetupDiGetDeviceInterfaceDetailW.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_SPDeviceInterfaceData), ctypes.c_void_p,
            ctypes.c_uint32, ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
        ]
        s.SetupDiGetDeviceInterfaceDetailW.restype = ctypes.c_bool
        s.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
        s.SetupDiDestroyDeviceInfoList.restype = ctypes.c_bool

        w.WinUsb_Initialize.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        w.WinUsb_Initialize.restype = ctypes.c_bool
        w.WinUsb_Free.argtypes = [ctypes.c_void_p]
        w.WinUsb_Free.restype = ctypes.c_bool
        w.WinUsb_QueryInterfaceSettings.argtypes = [
            ctypes.c_void_p, ctypes.c_ubyte, ctypes.POINTER(_USBInterfaceDescriptor)
        ]
        w.WinUsb_QueryInterfaceSettings.restype = ctypes.c_bool
        w.WinUsb_QueryPipe.argtypes = [
            ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_ubyte,
            ctypes.POINTER(_WinUsbPipeInformation),
        ]
        w.WinUsb_QueryPipe.restype = ctypes.c_bool
        w.WinUsb_GetDescriptor.argtypes = [
            ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ushort,
            ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
        ]
        w.WinUsb_GetDescriptor.restype = ctypes.c_bool
        w.WinUsb_SetPipePolicy.argtypes = [
            ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p
        ]
        w.WinUsb_SetPipePolicy.restype = ctypes.c_bool
        w.WinUsb_FlushPipe.argtypes = [ctypes.c_void_p, ctypes.c_ubyte]
        w.WinUsb_FlushPipe.restype = ctypes.c_bool
        w.WinUsb_AbortPipe.argtypes = [ctypes.c_void_p, ctypes.c_ubyte]
        w.WinUsb_AbortPipe.restype = ctypes.c_bool
        w.WinUsb_ResetPipe.argtypes = [ctypes.c_void_p, ctypes.c_ubyte]
        w.WinUsb_ResetPipe.restype = ctypes.c_bool
        w.WinUsb_ReadPipe.argtypes = [
            ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
        ]
        w.WinUsb_ReadPipe.restype = ctypes.c_bool
        w.WinUsb_WritePipe.argtypes = [
            ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
        ]
        w.WinUsb_WritePipe.restype = ctypes.c_bool
        w.WinUsb_ControlTransfer.argtypes = [
            ctypes.c_void_p, _WinUsbSetupPacket, ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
        ]
        w.WinUsb_ControlTransfer.restype = ctypes.c_bool


class WinUsbChannel:
    """A USBTMC interface opened through the Windows WinUSB driver."""

    def __init__(self, api: _WinUsbApi, device_handle, interface_handle, path: str,
                 vid: int, pid: int, serial: str, interface_number: int,
                 bulk_in: int, bulk_out: int, max_packet_size: int,
                 timeout_ms: int):
        self._api = api
        self._device_handle = device_handle
        self._handle = interface_handle
        self.path = path
        self.vid = vid
        self.pid = pid
        self.serial = serial
        self.interface_number = interface_number
        self._bulk_in = bulk_in
        self._bulk_out = bulk_out
        self.max_packet_size = max(1, max_packet_size)
        self.timeout_ms = timeout_ms
        self._closed = False
        self._last_buffer: memoryview = memoryview(b"")
        _LIVE_CHANNELS.append(self)
        # Manual-reset event used to wait for overlapped transfers.
        self._event = api.kernel32.CreateEventW(None, True, False, None)
        if not self._event:
            raise ScopeNotConnectedError("CreateEvent failed for USB transfer")

    @property
    def resource_name(self) -> str:
        return f"USB::{self.vid:04X}::{self.pid:04X}::{self.serial}::INSTR"

    # ----- low-level I/O --------------------------------------------
    def _set_timeouts(self) -> None:
        self._api.winusb.WinUsb_SetPipePolicy(
            self._handle, self._bulk_out, AUTO_CLEAR_STALL,
            ctypes.sizeof(ctypes.c_ubyte), ctypes.byref(ctypes.c_ubyte(1)),
        )
        self._api.winusb.WinUsb_SetPipePolicy(
            self._handle, self._bulk_in, AUTO_CLEAR_STALL,
            ctypes.sizeof(ctypes.c_ubyte), ctypes.byref(ctypes.c_ubyte(1)),
        )
        timeout = ctypes.c_ulong(self.timeout_ms)
        # PIPE_TRANSFER_TIMEOUT is expressed in milliseconds for both pipes.
        for pipe in (self._bulk_in, self._bulk_out):
            self._api.winusb.WinUsb_SetPipePolicy(
                self._handle, pipe, PIPE_TRANSFER_TIMEOUT,
                ctypes.sizeof(timeout), ctypes.byref(timeout),
            )

    def flush(self) -> None:
        """Discard any pending bytes on the Bulk-IN pipe."""
        self._api.winusb.WinUsb_FlushPipe(self._handle, self._bulk_in)

    def reset_pipes(self) -> None:
        """Abort in-flight transfers and clear a stalled Bulk-IN/Bulk-OUT pipe.

        This is the software-level USB reset: it cancels pending overlapped I/O
        and issues CLEAR_FEATURE(ENDPOINT_HALT) through ``WinUsb_ResetPipe``, so
        a pipe left halted by an aborted transfer works again without unplugging
        the cable or restarting the process.
        """
        for pipe in (self._bulk_in, self._bulk_out):
            try:
                self._api.kernel32.CancelIo(self._device_handle)
            except Exception:  # noqa: BLE001 - best effort
                pass
            try:
                self._api.winusb.WinUsb_AbortPipe(self._handle, pipe)
            except Exception:  # noqa: BLE001 - best effort
                pass
            self._api.winusb.WinUsb_ResetPipe(self._handle, pipe)
        self._set_timeouts()
        self.flush()

    def _run_overlapped(self, call, size: int, operation: str,
                        allow_partial_timeout: bool = False) -> bytes:
        """Issue one overlapped WinUSB transfer and wait for it to finish.

        ``call(overlapped_ptr)`` must start the I/O and return its BOOL. When the
        handle is opened with FILE_FLAG_OVERLAPPED the ``lpNumberOfBytesTransferred``
        argument of the WinUSB functions must be NULL, so completion is read from
        the OVERLAPPED structure via :func:`GetOverlappedResult`.
        """
        overlapped = _Overlapped()
        overlapped.hEvent = self._event
        self._api.kernel32.ResetEvent(self._event)
        ok = call(ctypes.byref(overlapped))
        if not ok:
            error = ctypes.get_last_error()
            if error != ERROR_IO_PENDING:
                if allow_partial_timeout and error in (
                    ERROR_TIMEOUT, ERROR_SEM_TIMEOUT, ERROR_OPERATION_ABORTED
                ):
                    return b""
                raise ScopeTimeoutError(f"USBTMC {operation} failed (Win32 error {error})")
        wait = self._api.kernel32.WaitForSingleObject(self._event, self.timeout_ms)
        transferred = ctypes.c_ulong(0)
        if wait != WAIT_OBJECT_0:
            self._api.kernel32.CancelIo(self._device_handle)
            self._api.kernel32.GetOverlappedResult(
                self._device_handle, ctypes.byref(overlapped),
                ctypes.byref(transferred), True,
            )
            if allow_partial_timeout and transferred.value:
                return bytes(self._last_buffer[: transferred.value])
            raise ScopeTimeoutError(f"USBTMC {operation} timed out")
        done = self._api.kernel32.GetOverlappedResult(
            self._device_handle, ctypes.byref(overlapped), ctypes.byref(transferred), False
        )
        if not done:
            error = ctypes.get_last_error()
            if allow_partial_timeout and transferred.value and error in (
                ERROR_TIMEOUT, ERROR_SEM_TIMEOUT, ERROR_OPERATION_ABORTED
            ):
                return bytes(self._last_buffer[: transferred.value])
            raise ScopeTimeoutError(f"USBTMC {operation} failed (Win32 error {error})")
        return bytes(self._last_buffer[: transferred.value])

    def _transfer(self, buffer, size: int, call, operation: str,
                  allow_partial_timeout: bool = False) -> bytes:
        self._last_buffer = memoryview(buffer)
        return self._run_overlapped(call, size, operation, allow_partial_timeout)

    def bulk_write(self, data: bytes) -> None:
        buffer = ctypes.create_string_buffer(data, len(data)) if data else ctypes.create_string_buffer(1)
        sent = self._transfer(
            buffer, len(data),
            lambda ov: self._api.winusb.WinUsb_WritePipe(
                self._handle, self._bulk_out, buffer, len(data), None, ov,
            ),
            "bulk write",
        )
        if len(sent) != len(data):
            raise ScopeTimeoutError(
                f"USBTMC bulk write incomplete ({len(sent)}/{len(data)} bytes)"
            )

    def bulk_read(self, size: int) -> bytes:
        if size <= 0:
            return b""
        buffer = ctypes.create_string_buffer(size)
        return self._transfer(
            buffer, size,
            lambda ov: self._api.winusb.WinUsb_ReadPipe(
                self._handle, self._bulk_in, buffer, size, None, ov,
            ),
            "bulk read", allow_partial_timeout=True,
        )

    def control_out(self, request: int, value: int, index: int, data: bytes) -> None:
        packet = _WinUsbSetupPacket(0x21, request, value, index, len(data))
        buffer = ctypes.create_string_buffer(data, len(data)) if data else ctypes.create_string_buffer(1)
        self._transfer(
            buffer, len(data),
            lambda ov: self._api.winusb.WinUsb_ControlTransfer(
                self._handle, packet, buffer, len(data), None, ov,
            ),
            f"control request 0x{request:02X}",
        )

    def control_in(self, request: int, value: int, index: int, size: int) -> bytes:
        packet = _WinUsbSetupPacket(0xA1, request, value, index, size)
        buffer = ctypes.create_string_buffer(max(1, size))
        return self._transfer(
            buffer, size,
            lambda ov: self._api.winusb.WinUsb_ControlTransfer(
                self._handle, packet, buffer, size, None, ov,
            ),
            f"control request 0x{request:02X}",
        )

    def device_clear(self, timeout_s: float = 1.5) -> bool:
        """USBTMC CLEAR: reset the instrument's bulk protocol state.

        DHO firmware wedges its Bulk-OUT pipe when a client dies mid-transfer;
        Abort/ResetPipe alone cannot fix that (the device still refuses writes),
        but the standard INITIATE_CLEAR + CHECK_CLEAR_STATUS sequence can, which
        saves a power cycle.  Must be followed by ``reset_pipes()`` so the noise
        the clear leaves on Bulk-IN is dropped.
        """
        try:
            self.control_in(REQUEST_INITIATE_CLEAR, 0, 0, 1)
        except Exception:  # noqa: BLE001 - firmware may not answer at all
            return False
        deadline = time.monotonic() + max(0.1, timeout_s)
        while time.monotonic() < deadline:
            try:
                status = self.control_in(REQUEST_CHECK_CLEAR_STATUS, 0, 0, 1)
            except Exception:  # noqa: BLE001
                return False
            if status and status[0] == 0x01:  # CLEAR_STATUS_DONE
                return True
            time.sleep(0.05)
        return False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._event:
            self._api.kernel32.CloseHandle(self._event)
            self._event = None
        self._api.winusb.WinUsb_Free(self._handle)
        self._api.kernel32.CloseHandle(self._device_handle)
        try:
            _LIVE_CHANNELS.remove(self)
        except ValueError:
            pass

    @classmethod
    def close_all(cls) -> int:
        """Close every channel this process still owns; returns the count.

        Used by the USB reset button: a handle leaked by a failed connect() has
        no reachable owner, so nothing else can free it.
        """
        closed = 0
        for channel in list(_LIVE_CHANNELS):
            try:
                channel.close()
                closed += 1
            except Exception:  # noqa: BLE001 - keep releasing the rest
                pass
        _LIVE_CHANNELS.clear()
        return closed

    @classmethod
    def live_channels(cls) -> int:
        """How many WinUSB handles this process currently holds."""
        return len(_LIVE_CHANNELS)

    # ----- enumeration ----------------------------------------------
    @classmethod
    def diagnose(cls, vid: int = 0, pid: int = 0) -> list[dict]:
        """Probe every matching interface and explain, per interface, why it failed.

        ``discover()`` deliberately skips interfaces it cannot open, which turns
        "the handle is already held by another process" (Win32 error 5) into a
        misleading "no device found".  This helper keeps the reason.
        """
        if sys.platform != "win32":
            return [{"path": "", "ok": False, "error": "native USB only on Windows"}]
        api = _WinUsbApi()
        guid = _guid_from_string(_GUID_USB_DEVICE)
        info_set = api.setupapi.SetupDiGetClassDevsW(
            ctypes.byref(guid), None, None, _DIGCF_PRESENT | _DIGCF_DEVICEINTERFACE
        )
        if info_set in (None, _INVALID_HANDLE_VALUE):
            return [{"path": "", "ok": False, "error": "SetupDiGetClassDevs failed"}]
        out: list[dict] = []
        index = 0
        try:
            while index < 1000:
                interface = _SPDeviceInterfaceData()
                interface.cbSize = ctypes.sizeof(interface)
                if not api.setupapi.SetupDiEnumDeviceInterfaces(
                    info_set, None, ctypes.byref(guid), index, ctypes.byref(interface)
                ):
                    if ctypes.get_last_error() == ERROR_NO_MORE_ITEMS:
                        break
                    index += 1
                    continue
                index += 1
                required = ctypes.c_ulong(0)
                api.setupapi.SetupDiGetDeviceInterfaceDetailW(
                    info_set, ctypes.byref(interface), None, 0, ctypes.byref(required), None
                )
                if not required.value:
                    continue
                buffer = ctypes.create_string_buffer(required.value)
                detail_ptr = ctypes.cast(buffer, ctypes.POINTER(_SPDeviceInterfaceDetailDataW))
                detail_ptr.contents.cbSize = ctypes.sizeof(_SPDeviceInterfaceDetailDataW)
                if not api.setupapi.SetupDiGetDeviceInterfaceDetailW(
                    info_set, ctypes.byref(interface), detail_ptr, required.value,
                    ctypes.byref(required), None
                ):
                    continue
                path = ctypes.cast(
                    ctypes.addressof(detail_ptr.contents) + ctypes.sizeof(ctypes.c_ulong),
                    ctypes.c_wchar_p,
                ).value
                if not path:
                    continue
                # Filter by the VID/PID embedded in the interface path before
                # opening anything: probing every USB device on the machine is
                # both slow and rude to unrelated hardware.
                lowered = path.lower()
                if vid and f"vid_{vid:04x}" not in lowered:
                    continue
                if pid and f"pid_{pid:04x}" not in lowered:
                    continue
                entry = {"path": path, "ok": False, "win32_error": 0, "stage": ""}
                handle = api.kernel32.CreateFileW(
                    path, _GENERIC_READ | _GENERIC_WRITE,
                    _FILE_SHARE_READ | _FILE_SHARE_WRITE, None,
                    _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OVERLAPPED, None,
                )
                if handle in (None, _INVALID_HANDLE_VALUE):
                    entry.update(
                        stage="CreateFileW",
                        win32_error=ctypes.get_last_error(),
                        error=_win32_hint(ctypes.get_last_error()),
                    )
                    out.append(entry)
                    continue
                entry["stage"] = "open"
                interface_handle = ctypes.c_void_p()
                if not api.winusb.WinUsb_Initialize(handle, ctypes.byref(interface_handle)):
                    entry.update(stage="WinUsb_Initialize",
                                 win32_error=ctypes.get_last_error())
                    api.kernel32.CloseHandle(handle)
                    out.append(entry)
                    continue
                descriptor = _USBDeviceDescriptor()
                transferred = ctypes.c_ulong(0)
                if not api.winusb.WinUsb_GetDescriptor(
                    interface_handle, 1, 0, 0, ctypes.byref(descriptor),
                    ctypes.sizeof(descriptor), ctypes.byref(transferred),
                ):
                    entry.update(stage="GetDescriptor",
                                 win32_error=ctypes.get_last_error())
                else:
                    entry.update(
                        ok=True,
                        vid=f"0x{descriptor.idVendor:04X}",
                        pid=f"0x{descriptor.idProduct:04X}",
                    )
                api.winusb.WinUsb_Free(interface_handle)
                api.kernel32.CloseHandle(handle)
                if vid and descriptor.idVendor != vid:
                    entry["ok"] = False
                if pid and descriptor.idProduct != pid:
                    entry["ok"] = False
                out.append(entry)
        finally:
            api.setupapi.SetupDiDestroyDeviceInfoList(info_set)
        return out

    @classmethod
    def discover(cls, vid: int = 0, pid: int = 0, serial: str = "",
                 timeout_ms: int = 10000) -> list["WinUsbChannel"]:
        """Open all matching USB TMC interfaces.

        ``vid`` / ``pid`` of 0 and empty ``serial`` act as wildcards.
        """
        api = _WinUsbApi()
        guid = _guid_from_string(_GUID_USB_DEVICE)
        info_set = api.setupapi.SetupDiGetClassDevsW(
            ctypes.byref(guid), None, None, _DIGCF_PRESENT | _DIGCF_DEVICEINTERFACE
        )
        if info_set in (None, _INVALID_HANDLE_VALUE):
            raise ScopeNotConnectedError("Failed to enumerate USB devices")
        found: list[WinUsbChannel] = []
        index = 0
        try:
            while index < 1000:
                interface = _SPDeviceInterfaceData()
                interface.cbSize = ctypes.sizeof(interface)
                if not api.setupapi.SetupDiEnumDeviceInterfaces(
                    info_set, None, ctypes.byref(guid), index, ctypes.byref(interface)
                ):
                    if ctypes.get_last_error() == ERROR_NO_MORE_ITEMS:
                        break
                    index += 1
                    continue
                index += 1

                required = ctypes.c_ulong(0)
                api.setupapi.SetupDiGetDeviceInterfaceDetailW(
                    info_set, ctypes.byref(interface), None, 0, ctypes.byref(required), None
                )
                if not required.value:
                    continue
                buffer = ctypes.create_string_buffer(required.value)
                detail_ptr = ctypes.cast(buffer, ctypes.POINTER(_SPDeviceInterfaceDetailDataW))
                detail_ptr.contents.cbSize = ctypes.sizeof(_SPDeviceInterfaceDetailDataW)
                if not api.setupapi.SetupDiGetDeviceInterfaceDetailW(
                    info_set, ctypes.byref(interface), detail_ptr, required.value,
                    ctypes.byref(required), None
                ):
                    continue
                path = ctypes.cast(
                    ctypes.addressof(detail_ptr.contents) + ctypes.sizeof(ctypes.c_ulong),
                    ctypes.c_wchar_p,
                ).value
                if not path:
                    continue

                try:
                    channel = cls._open_path(api, path, vid, pid, serial, timeout_ms)
                except (OSError, ScopeNotConnectedError):
                    continue
                if channel is not None:
                    found.append(channel)
        finally:
            api.setupapi.SetupDiDestroyDeviceInfoList(info_set)
        return found

    @classmethod
    def _open_path(cls, api: _WinUsbApi, path: str, vid: int, pid: int,
                   serial: str, timeout_ms: int) -> "WinUsbChannel | None":
        handle = api.kernel32.CreateFileW(
            path, _GENERIC_READ | _GENERIC_WRITE,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE, None,
            _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OVERLAPPED, None,
        )
        if handle in (None, _INVALID_HANDLE_VALUE):
            return None
        interface_handle = ctypes.c_void_p()
        if not api.winusb.WinUsb_Initialize(handle, ctypes.byref(interface_handle)):
            api.kernel32.CloseHandle(handle)
            return None

        def abandon() -> None:
            api.winusb.WinUsb_Free(interface_handle)
            api.kernel32.CloseHandle(handle)

        descriptor = _USBDeviceDescriptor()
        transferred = ctypes.c_ulong(0)
        ok = api.winusb.WinUsb_GetDescriptor(
            interface_handle, 1, 0, 0, ctypes.byref(descriptor),
            ctypes.sizeof(descriptor), ctypes.byref(transferred),
        )
        if not ok or transferred.value < ctypes.sizeof(descriptor):
            abandon()
            return None

        device_vid, device_pid = descriptor.idVendor, descriptor.idProduct
        if vid and device_vid != vid:
            abandon()
            return None
        if pid and device_pid != pid:
            abandon()
            return None

        device_serial = ""
        if descriptor.iSerialNumber:
            string_buffer = ctypes.create_string_buffer(256)
            length = ctypes.c_ulong(0)
            if api.winusb.WinUsb_GetDescriptor(
                interface_handle, 3, descriptor.iSerialNumber, 0x0409,
                string_buffer, 256, ctypes.byref(length),
            ) and length.value >= 4:
                device_serial = string_buffer.raw[2 : length.value].decode(
                    "utf-16-le", errors="replace"
                ).rstrip("\x00")
        if serial and device_serial.lower() != serial.lower():
            abandon()
            return None

        interface = _USBInterfaceDescriptor()
        if not api.winusb.WinUsb_QueryInterfaceSettings(
            interface_handle, 0, ctypes.byref(interface)
        ):
            abandon()
            return None

        bulk_in = bulk_out = 0
        packet_size = 64
        for pipe_index in range(interface.bNumEndpoints):
            pipe = _WinUsbPipeInformation()
            if not api.winusb.WinUsb_QueryPipe(
                interface_handle, 0, pipe_index, ctypes.byref(pipe)
            ) or pipe.PipeType != USBD_PIPE_TYPE_BULK:
                continue
            if pipe.PipeId & 0x80:
                bulk_in = pipe.PipeId
                packet_size = pipe.MaximumPacketSize
            else:
                bulk_out = pipe.PipeId
        if not bulk_in or not bulk_out:
            abandon()
            return None

        channel = cls(
            api, handle, interface_handle, path, device_vid, device_pid, device_serial,
            interface.bInterfaceNumber, bulk_in, bulk_out, packet_size, timeout_ms,
        )
        channel._set_timeouts()
        # Drain any stale bytes left by a previous client. We deliberately do
        # NOT issue USBTMC INITIATE_CLEAR here: several scopes (including the
        # RIGOL DHO series) end up returning noise on the Bulk-IN pipe after a
        # clear unless the full CHECK_CLEAR_STATUS polling sequence is done,
        # and pyvisa-py does not clear either. A pipe flush is enough.
        channel.flush()
        return channel
