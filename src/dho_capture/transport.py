"""SCPI transport layer built on PyVISA (pyvisa-py backend).

Connection modes:
- auto: prefer USB TMC, fall back to LAN INSTR
- usb:  USB::0x1AB1::0x044C::<SERIAL>::INSTR
- lan:  TCPIP::<ip>::INSTR           (VISA / VXI-11 / HiSLIP)
- socket: TCPIP::<ip>::5025::SOCKET  (raw LAN socket)
"""

from __future__ import annotations

import logging
from typing import Any

from .errors import ScopeNotConnectedError, ScopeTimeoutError

log = logging.getLogger(__name__)


class ScopeTransport:
    """Thin wrapper around a PyVISA instrument resource."""

    def __init__(self, timeout_ms: int = 10000):
        self.timeout_ms = timeout_ms
        self._resource: Any | None = None
        self._resource_name: str = ""
        self._rm: Any | None = None

    # ----- discovery -------------------------------------------------
    @staticmethod
    def list_resources() -> list[str]:
        """List available VISA resources. Returns [] if PyVISA unavailable."""
        try:
            import pyvisa
        except ImportError:
            log.warning("pyvisa not installed; cannot enumerate resources")
            return []
        rm = pyvisa.ResourceManager()
        try:
            return list(rm.list_resources())
        finally:
            rm.close()

    @classmethod
    def detect_resource(cls, mode: str = "auto", ip: str = "", resource: str = "") -> str:
        """Resolve a resource name from config.

        Priority: explicit resource > mode-specific > auto (USB then LAN).
        """
        if resource:
            return resource
        if mode == "socket":
            if not ip:
                raise ScopeNotConnectedError("socket mode requires an IP address")
            return f"TCPIP::{ip}::5025::SOCKET"
        if mode == "lan":
            if not ip:
                raise ScopeNotConnectedError("lan mode requires an IP address")
            return f"TCPIP::{ip}::INSTR"
        if mode == "usb":
            usb = [r for r in cls.list_resources() if r.upper().startswith("USB::")]
            if usb:
                return usb[0]
            raise ScopeNotConnectedError("No USB TMC resource found")

        # auto
        if ip:
            resources = cls.list_resources()
            usb = [r for r in resources if r.upper().startswith("USB::")]
            if usb:
                return usb[0]
            return f"TCPIP::{ip}::INSTR"
        resources = cls.list_resources()
        usb = [r for r in resources if r.upper().startswith("USB::")]
        if usb:
            return usb[0]
        lan = [r for r in resources if r.upper().startswith("TCPIP::")]
        if lan:
            return lan[0]
        raise ScopeNotConnectedError("No USB or LAN VISA resource found")

    # ----- lifecycle -------------------------------------------------
    def connect(self, resource: str) -> None:
        """Open a VISA resource. Injection-friendly: accepts any object with
        write/query/read_raw/close methods for testing."""
        if self._resource is not None:
            return
        if hasattr(resource, "query") and hasattr(resource, "write"):
            # Injected mock resource
            self._resource = resource
            self._resource_name = getattr(resource, "resource_name", "<mock>")
            return
        try:
            import pyvisa
        except ImportError as exc:
            raise ScopeNotConnectedError(
                "pyvisa is not installed; run 'pip install -e .'"
            ) from exc
        try:
            self._rm = pyvisa.ResourceManager()
            self._resource = self._rm.open_resource(resource)
            self._resource.timeout = self.timeout_ms
            self._resource_name = resource
        except Exception as exc:
            raise ScopeNotConnectedError(f"Failed to open {resource}: {exc}") from exc

    def close(self) -> None:
        if self._resource is not None:
            try:
                self._resource.close()
            finally:
                self._resource = None
        if self._rm is not None:
            self._rm.close()
            self._rm = None

    @property
    def resource_name(self) -> str:
        return self._resource_name

    def _require(self):
        if self._resource is None:
            raise ScopeNotConnectedError("Transport is not connected")

    # ----- I/O -------------------------------------------------------
    def write(self, cmd: str) -> None:
        self._require()
        try:
            self._resource.write(cmd)
        except Exception as exc:
            raise ScopeTimeoutError(f"SCPI write failed: {cmd}: {exc}") from exc

    def query(self, cmd: str, *, strip: bool = True) -> str:
        self._require()
        try:
            result = self._resource.query(cmd)
        except Exception as exc:
            raise ScopeTimeoutError(f"SCPI query failed: {cmd}: {exc}") from exc
        if isinstance(result, bytes):
            result = result.decode("ascii", errors="replace")
        return result.strip() if strip else result

    def query_binary(self, cmd: str) -> bytes:
        """Return the raw IEEE 488.2 binary block (header included).

        Uses write + read_raw with explicit chunk sizes. A real DHO924S PNG
        screenshot is ~136 KB while a single Bulk-IN transfer tops out around
        20480 bytes, so the block must be drained in a loop until the length
        declared in the ``#<n><len>`` header is satisfied.
        """
        self._require()
        chunk_size = 20480
        try:
            self._resource.write(cmd)
            first = self._resource.read_raw(chunk_size)
        except Exception as exc:
            raise ScopeTimeoutError(f"SCPI binary query failed: {cmd}: {exc}") from exc

        if not first:
            raise ScopeTimeoutError(f"SCPI binary query returned no data: {cmd}")

        if first[0:1] != b"#":
            # Backend stripped the header; drain until a short/empty read.
            data = first
            while len(data) % chunk_size == 0:
                try:
                    more = self._resource.read_raw(chunk_size)
                except Exception:  # noqa: BLE001 - device finished sending
                    break
                if not more:
                    break
                data += more
            return data

        # Block header: "#" <digits> <payload length, `digits` chars wide>
        head = first
        if len(head) < 2:
            extra = self._read_more(chunk_size)
            if not extra:
                raise ScopeTimeoutError(f"Truncated binary block header: {cmd}")
            head += extra
        digits = int(head[1:2])
        header_len = 2 + digits
        while len(head) < header_len:
            extra = self._read_more(chunk_size)
            if not extra:
                raise ScopeTimeoutError(f"Truncated binary block header: {cmd}")
            head += extra

        try:
            payload_len = int(head[2:header_len])
        except ValueError as exc:
            raise ScopeTimeoutError(f"Invalid binary block header {head[:12]!r}: {cmd}") from exc

        body = head[header_len:]
        while len(body) < payload_len:
            want = min(chunk_size, payload_len - len(body))
            piece = self._read_more(want)
            if not piece:
                break
            body += piece

        return head[:header_len] + body

    def _read_more(self, size: int) -> bytes:
        """Read one more chunk, treating a device-side timeout as end-of-data."""
        try:
            return self._resource.read_raw(size) or b""
        except Exception:  # noqa: BLE001 - VI_ERROR_TMO means the device is done
            return b""
