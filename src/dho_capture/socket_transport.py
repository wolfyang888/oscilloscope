"""Dependency-free SCPI transport over raw TCP socket (LAN port 5025).

This module uses only the Python standard library, so it works even when
PyVISA cannot be installed. It implements the same interface as
:class:`dho_capture.transport.ScopeTransport`:

    write(cmd) -> None
    query(cmd) -> str
    query_binary(cmd) -> bytes   (raw IEEE 488.2 block, header included)
    close() -> None
    resource_name -> str
"""

from __future__ import annotations

import socket
from typing import Any

from .errors import ScopeNotConnectedError, ScopeTimeoutError

DEFAULT_PORT = 5025


class SocketTransport:
    """SCPI over a raw TCP socket (Rigol LAN instrument port 5025)."""

    def __init__(self, host: str, port: int = DEFAULT_PORT, timeout_ms: int = 10000):
        self.host = host
        self.port = port
        self.timeout_ms = timeout_ms
        self._sock: socket.socket | None = None
        self._buffer = b""
        self._resource_name = f"TCPIP::{host}::{port}::SOCKET"

    # ----- lifecycle -------------------------------------------------
    def connect(self, resource: str = "") -> None:
        """Open the TCP connection. ``resource`` is accepted for interface parity
        with ScopeTransport but ignored."""
        if self._sock is not None:
            return
        try:
            self._sock = socket.create_connection(
                (self.host, self.port), timeout=self.timeout_ms / 1000.0
            )
            self._sock.settimeout(self.timeout_ms / 1000.0)
        except OSError as exc:
            raise ScopeNotConnectedError(
                f"Failed to connect {self.host}:{self.port}: {exc}"
            ) from exc

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
                self._buffer = b""

    @property
    def resource_name(self) -> str:
        return self._resource_name

    def _require(self) -> socket.socket:
        if self._sock is None:
            raise ScopeNotConnectedError("Socket transport is not connected")
        return self._sock

    # ----- low-level read -------------------------------------------
    def _recv_exact(self, n: int) -> bytes:
        """Read exactly n bytes, using the internal buffer first."""
        sock = self._require()
        while len(self._buffer) < n:
            try:
                chunk = sock.recv(65536)
            except socket.timeout as exc:
                raise ScopeTimeoutError(
                    f"Timeout while reading {n} bytes (got {len(self._buffer)})"
                ) from exc
            except OSError as exc:
                raise ScopeNotConnectedError(f"Socket read failed: {exc}") from exc
            if not chunk:
                raise ScopeNotConnectedError("Socket closed by remote host")
            self._buffer += chunk
        data, self._buffer = self._buffer[:n], self._buffer[n:]
        return data

    def _read_line(self) -> bytes:
        """Read until newline (LF). CRLF is normalized by the caller."""
        sock = self._require()
        while b"\n" not in self._buffer:
            try:
                chunk = sock.recv(65536)
            except socket.timeout as exc:
                raise ScopeTimeoutError("Timeout while waiting for line response") from exc
            except OSError as exc:
                raise ScopeNotConnectedError(f"Socket read failed: {exc}") from exc
            if not chunk:
                raise ScopeNotConnectedError("Socket closed by remote host")
            self._buffer += chunk
        line, self._buffer = self._buffer.split(b"\n", 1)
        return line.rstrip(b"\r")

    # ----- I/O -------------------------------------------------------
    def write(self, cmd: str) -> None:
        sock = self._require()
        try:
            sock.sendall(cmd.encode("ascii") + b"\n")
        except (OSError, UnicodeEncodeError) as exc:
            raise ScopeTimeoutError(f"SCPI write failed: {cmd}: {exc}") from exc

    def query(self, cmd: str, *, strip: bool = True) -> str:
        self.write(cmd)
        line = self._read_line()
        text = line.decode("ascii", errors="replace")
        return text.strip() if strip else text

    def query_binary(self, cmd: str) -> bytes:
        """Send a query and read the raw IEEE 488.2 definite-length block."""
        self.write(cmd)
        first = self._recv_exact(1)
        if not first or first != b"#":
            # Fallback: some devices may not send a header; read until newline.
            rest = self._read_line()
            return first + rest

        width_byte = self._recv_exact(1)
        if not width_byte.isdigit():
            raise ScopeTimeoutError(f"Invalid block length digit: {width_byte!r}")
        width = int(width_byte)
        if width == 0:
            raise ScopeTimeoutError("Indefinite-length blocks are not supported")

        length_bytes = self._recv_exact(width)
        if not length_bytes.isdigit():
            raise ScopeTimeoutError(f"Invalid block length field: {length_bytes!r}")
        payload_len = int(length_bytes)
        payload = self._recv_exact(payload_len)
        # Devices often append a trailing LF after the block; consume it so it
        # does not pollute the next query.
        if self._buffer.startswith(b"\n"):
            self._buffer = self._buffer[1:]
        elif self._buffer.startswith(b"\r\n"):
            self._buffer = self._buffer[2:]
        return b"#" + width_byte + length_bytes + payload


def parse_resource_ip(resource: str) -> tuple[str, int]:
    """Extract (host, port) from a resource like TCPIP::1.2.3.4::5025::SOCKET.

    If no port field is present, the default SCPI port 5025 is returned.
    """
    parts = resource.split("::")
    if len(parts) < 2 or not parts[1]:
        raise ScopeNotConnectedError(f"Cannot parse IP from resource: {resource!r}")
    host = parts[1]
    port = DEFAULT_PORT
    if len(parts) >= 3 and parts[2].isdigit():
        port = int(parts[2])
    return host, port
