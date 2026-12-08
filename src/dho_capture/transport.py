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

        Uses write + read_raw to avoid PyVISA backend differences in
        query_binary_values. The caller parses the block via utils.ieee488.
        """
        self._require()
        try:
            self._resource.write(cmd)
            first = self._resource.read_raw(1)
            if not first or first[0:1] != b"#":
                # Some backends strip the header; collect until EOF as fallback.
                rest = self._resource.read_raw()
                return (first or b"") + (rest or b"")
            width_byte = self._resource.read_raw(1)
            width = int(width_byte)
            length_bytes = self._resource.read_raw(width)
            payload_len = int(length_bytes)
            payload = b""
            while len(payload) < payload_len:
                chunk = self._resource.read_raw(payload_len - len(payload))
                if not chunk:
                    break
                payload += chunk
            return b"#" + width_byte + length_bytes + payload
        except Exception as exc:
            raise ScopeTimeoutError(f"SCPI binary query failed: {cmd}: {exc}") from exc
