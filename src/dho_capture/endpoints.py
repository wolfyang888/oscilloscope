"""Endpoint abstractions for plan3 §3.4.

The decode/align/compare pipeline only talks to these interfaces, never to
pyserial / sockets / WinUSB directly.  The concrete adapters live in
``sender_adapters.py``; the scope side is a thin adapter over the existing
``ScopeTransport`` / native USB transports.

Capabilities are explicit so the UI can degrade instead of silently waiting
for events that an endpoint will never produce (e.g. USBTMC text logs).
"""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from typing import Any, Callable

# Capability names used by SenderEndpoint.capabilities().
CAP_READ_BYTES = "read_bytes"      # raw bytes may be used as A1 (tap)
CAP_READ_LINES = "read_lines"      # text log events are available
CAP_SEND_PATTERN = "send_pattern"  # PC can download a pattern (downlink)
CAP_STATUS = "status"              # completion status is queryable


class SenderEndpoint(ABC):
    """A sender-side access path: serial, network or USB."""

    @abstractmethod
    def open(self) -> None:
        """Open the connection. Idempotent."""

    @abstractmethod
    def close(self) -> None:
        """Close the connection. Idempotent."""

    @abstractmethod
    def read_bytes(self) -> bytes:
        """Return one raw byte chunk, or b'' if none arrived."""

    @abstractmethod
    def read_lines(self) -> list[str]:
        """Return text lines produced since the previous call."""

    @abstractmethod
    def send_pattern(self, data: bytes) -> None:
        """Download A1 to the sender (optional capability)."""

    @abstractmethod
    def status(self) -> dict[str, Any]:
        """Return connection state, including send-completion state."""

    @abstractmethod
    def capabilities(self) -> set[str]:
        """Declare which optional operations are supported."""


class ReceiverEndpoint(ABC):
    """A receiver-side scope control path (USB TMC / VXI-11 / LAN socket)."""

    @abstractmethod
    def open(self) -> None:
        """Open the connection. Idempotent."""

    @abstractmethod
    def close(self) -> None:
        """Close the connection. Idempotent."""

    @abstractmethod
    def write(self, cmd: str) -> None:
        """Send one SCPI command."""

    @abstractmethod
    def query(self, cmd: str) -> str:
        """Send one SCPI query and return the stripped text answer."""

    @abstractmethod
    def query_binary(self, cmd: str) -> bytes:
        """Send one SCPI query and return the raw IEEE 488.2 block."""

    @abstractmethod
    def status(self) -> dict[str, Any]:
        """Return connection state."""


class ScopeTransportEndpoint(ReceiverEndpoint):
    """Thin adapter over any transport exposing write/query/query_binary.

    ``ScopeTransport`` already satisfies the receiver semantics; this class
    only adds the uniform lifecycle and shares the caller's lock so scope
    operations remain serialized (plan3 §3.4 constraint 2).
    """

    def __init__(self, transport: Any, *, lock: threading.RLock | None = None,
                 descriptor: str = ""):
        self.transport = transport
        self.lock = lock or threading.RLock()
        self.descriptor = descriptor
        self._connected = False

    def open(self) -> None:
        with self.lock:
            if self._connected:
                return
            if self.descriptor and hasattr(self.transport, "connect"):
                self.transport.connect(self.descriptor)
            self._connected = True

    def close(self) -> None:
        with self.lock:
            if not self._connected:
                return
            if hasattr(self.transport, "close"):
                self.transport.close()
            self._connected = False

    def write(self, cmd: str) -> None:
        with self.lock:
            self.transport.write(cmd)

    def query(self, cmd: str) -> str:
        with self.lock:
            result = self.transport.query(cmd)
            return result.strip() if isinstance(result, str) else result

    def query_binary(self, cmd: str) -> bytes:
        with self.lock:
            return self.transport.query_binary(cmd)

    def status(self) -> dict[str, Any]:
        with self.lock:
            name = getattr(self.transport, "resource_name", "")
            return {
                "connected": self._connected,
                "resource": self.descriptor or name,
                "transport": type(self.transport).__name__,
            }


def create_sender_endpoint(config: Any, *, on_bytes: Callable[[bytes], None] | None = None,
                           on_lines: Callable[[str], None] | None = None):
    """Build the configured sender adapter (lazy import avoids import cycles)."""
    from .sender_adapters import create_sender_endpoint as factory

    return factory(config, on_bytes=on_bytes, on_lines=on_lines)
