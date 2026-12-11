"""Sender-side adapters (plan3 §3.4).

* :class:`SerialEndpoint` wraps the existing :class:`SerialReader`, preserving
  every plan2 serial behavior.
* :class:`SocketEndpoint` implements TCP/UDP with raw / newline / 4-byte
  length-prefix framing and raw / hex payload encoding.
* :class:`UsbEndpoint` reuses the existing USB TMC transport for SCPI pattern
  download and send-completion polling; vendor protocols can be injected.
"""

from __future__ import annotations

import queue
import re
import socket
import threading
from typing import Any, Callable

from .clock import Clock
from .endpoints import (
    CAP_READ_BYTES,
    CAP_READ_LINES,
    CAP_SEND_PATTERN,
    CAP_STATUS,
    SenderEndpoint,
)
from .errors import ConfigError
from .serial_link import SerialReader

_HEX_RE = re.compile(r"^[0-9A-Fa-f\s]+$")


class SerialEndpoint(SenderEndpoint):
    """Serial / USB-CDC sender endpoint backed by :class:`SerialReader`."""

    def __init__(self, serial_cfg: Any, clock: Clock | None = None, *,
                 on_event: Callable[[dict[str, Any]], None] | None = None,
                 reconnect_ms: int | None = None,
                 serial_factory: Callable[..., Any] | None = None):
        self.clock = clock or Clock()
        self._lines: queue.Queue[str] = queue.Queue()
        self._bytes: queue.Queue[bytes] = queue.Queue()
        self._lock = threading.RLock()
        self.reader = SerialReader(
            serial_cfg, self.clock,
            on_line=self._on_line,
            on_event=on_event,
            reconnect_ms=(int(reconnect_ms) if reconnect_ms is not None
                          else int(getattr(serial_cfg, "reconnect_ms", 1000))),
            serial_factory=serial_factory,
        )

    def _on_line(self, line: Any) -> None:
        self._lines.put(line.text)
        self._bytes.put(line.text.encode("utf-8", errors="replace"))

    def open(self) -> None:
        self.reader.start()

    def close(self) -> None:
        self.reader.stop()

    def read_bytes(self) -> bytes:
        chunks: list[bytes] = []
        while True:
            try:
                chunks.append(self._bytes.get_nowait())
            except queue.Empty:
                break
        return b"".join(chunks)

    def read_lines(self) -> list[str]:
        lines: list[str] = []
        while True:
            try:
                lines.append(self._lines.get_nowait())
            except queue.Empty:
                break
        return lines

    def send_pattern(self, data: bytes) -> int:
        return self.reader.write(data)

    def status(self) -> dict[str, Any]:
        stats = self.reader.stats()
        return {**stats, "done": False, "endpoint": "serial"}

    def capabilities(self) -> set[str]:
        return {CAP_READ_BYTES, CAP_READ_LINES, CAP_SEND_PATTERN, CAP_STATUS}

    def recent_lines(self, count: int | None = None) -> list[Any]:
        return self.reader.recent_lines(count)


class SocketEndpoint(SenderEndpoint):
    """TCP/UDP sender endpoint with explicit framing and encoding."""

    def __init__(self, cfg: Any, *,
                 on_bytes: Callable[[bytes], None] | None = None,
                 on_lines: Callable[[str], None] | None = None):
        self.cfg = cfg
        self.role = str(getattr(cfg, "role", "server")).lower()
        self.protocol = str(getattr(cfg, "protocol", "tcp")).lower()
        self.framing = str(getattr(cfg, "framing", "length_prefix")).lower()
        self.encoding = str(getattr(cfg, "encoding", "raw")).lower()
        self.host = str(getattr(cfg, "host", "")) or "127.0.0.1"
        self.port = int(getattr(cfg, "port", 9000))
        self.timeout = max(0.05, int(getattr(cfg, "timeout_ms", 2000)) / 1000.0)
        self.on_bytes = on_bytes
        self.on_lines = on_lines
        self._sock: socket.socket | None = None
        self._peer: socket.socket | None = None
        self._peer_addr: tuple[str, int] | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._rx = bytearray()
        self._bytes_q: queue.Queue[bytes] = queue.Queue()
        self._lines_q: queue.Queue[str] = queue.Queue()
        self._connected = False
        self._error = ""
        self._bound_port = 0

    # ----- lifecycle -------------------------------------------------
    def open(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="dho-sender-socket",
                                        daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        for sock in (self._peer, self._sock):
            if sock is None:
                continue
            try:
                sock.close()
            except OSError:
                pass
        self._peer = None
        self._sock = None
        self._connected = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)

    # ----- endpoint interface ---------------------------------------
    def read_bytes(self) -> bytes:
        chunks: list[bytes] = []
        while True:
            try:
                chunks.append(self._bytes_q.get_nowait())
            except queue.Empty:
                break
        return b"".join(chunks)

    def read_lines(self) -> list[str]:
        lines: list[str] = []
        while True:
            try:
                lines.append(self._lines_q.get_nowait())
            except queue.Empty:
                break
        return lines

    def send_pattern(self, data: bytes) -> int:
        payload = self._encode(data)
        if self.framing == "length_prefix":
            frame = len(payload).to_bytes(4, "big") + payload
        elif self.framing == "line":
            frame = payload + b"\n"
        else:
            frame = payload
        with self._lock:
            if self.protocol == "udp":
                target = self._peer_addr or (self.host, self.port)
                if self._sock is None:
                    raise ConfigError("SocketEndpoint is not open")
                return self._sock.sendto(frame, target)
            target_sock = self._peer or self._sock
            if target_sock is None:
                raise ConfigError("SocketEndpoint has no peer connection")
            target_sock.sendall(frame)
            return len(frame)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "connected": self._connected,
                "endpoint": "network",
                "role": self.role,
                "protocol": self.protocol,
                "framing": self.framing,
                "encoding": self.encoding,
                "port": self._bound_port,
                "done": False,
                "error": self._error,
            }

    def capabilities(self) -> set[str]:
        return {CAP_READ_BYTES, CAP_READ_LINES, CAP_SEND_PATTERN, CAP_STATUS}

    # ----- internals -------------------------------------------------
    def _encode(self, data: bytes) -> bytes:
        if self.encoding == "hex":
            return data.hex().upper().encode("ascii")
        return data

    def _decode(self, payload: bytes) -> tuple[bytes, str]:
        """Return (A1 bytes, event text) according to the configured encoding."""
        if self.encoding == "hex":
            text = payload.decode("ascii", errors="replace").strip()
            try:
                raw = bytes.fromhex(re.sub(r"[^0-9A-Fa-f]", "", text))
            except ValueError:
                raw = payload
            return raw, text.upper()
        return payload, payload.decode("utf-8", errors="replace")

    def _handle(self, payload: bytes) -> None:
        if not payload:
            return
        raw, text = self._decode(payload)
        self._bytes_q.put(raw)
        self._lines_q.put(text)
        if self.on_bytes:
            self.on_bytes(raw)
        if self.on_lines:
            self.on_lines(text)

    def _consume(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._rx.extend(chunk)
        if self.framing == "length_prefix":
            while len(self._rx) >= 4:
                size = int.from_bytes(self._rx[:4], "big")
                if len(self._rx) < 4 + size:
                    break
                payload = bytes(self._rx[4:4 + size])
                del self._rx[:4 + size]
                self._handle(payload)
        elif self.framing == "line":
            while b"\n" in self._rx:
                raw, _, rest = bytes(self._rx).partition(b"\n")
                self._rx = bytearray(rest)
                self._handle(raw.rstrip(b"\r"))
        else:  # raw: one recv = one frame
            payload = bytes(self._rx)
            self._rx.clear()
            self._handle(payload)

    def _run(self) -> None:
        try:
            if self.protocol == "udp":
                self._run_udp()
            else:
                self._run_tcp()
        except Exception as exc:  # noqa: BLE001 - surfaced via status(), thread stays alive
            self._error = f"{type(exc).__name__}: {exc}"

    def _run_udp(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.2)
        self._sock = sock
        try:
            if self.role == "server":
                sock.bind((self.host, self.port))
            else:
                sock.connect((self.host, self.port))
                self._peer_addr = (self.host, self.port)
            self._bound_port = sock.getsockname()[1]
            self._connected = True
            while not self._stop.is_set():
                try:
                    data, addr = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                self._peer_addr = addr
                self._consume(data)
        finally:
            sock.close()
            self._sock = None
            self._connected = False

    def _run_tcp(self) -> None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.settimeout(0.2)
        self._sock = listener
        try:
            if self.role == "server":
                listener.bind((self.host, self.port))
                listener.listen(1)
                self._bound_port = listener.getsockname()[1]
                while not self._stop.is_set():
                    try:
                        peer, _ = listener.accept()
                        break
                    except socket.timeout:
                        continue
                else:
                    return
            else:
                peer = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                peer.settimeout(0.2)
                while not self._stop.is_set():
                    try:
                        peer.connect((self.host, self.port))
                        break
                    except (ConnectionRefusedError, socket.timeout):
                        if self._stop.wait(0.2):
                            return
                else:
                    return
            peer.settimeout(0.2)
            self._peer = peer
            self._connected = True
            while not self._stop.is_set():
                try:
                    data = peer.recv(65535)
                except socket.timeout:
                    continue
                if not data:
                    break
                self._consume(data)
        finally:
            if self._peer is not None:
                self._peer.close()
                self._peer = None
            listener.close()
            self._sock = None
            self._connected = False


class UsbEndpoint(SenderEndpoint):
    """USB sender endpoint: SCPI download + status polling (no text log)."""

    _DONE_VALUES = {"1", "true", "done", "complete", "completed", "idle", "ready"}

    def __init__(self, cfg: Any, *, transport: Any | None = None,
                 poll_cmd: str = "", on_bytes: Callable[[bytes], None] | None = None):
        self.cfg = cfg
        self.interface = str(getattr(cfg, "interface", "usbtmc")).lower()
        self.transport = transport
        self.poll_cmd = poll_cmd
        self.on_bytes = on_bytes
        self._connected = False
        self._lock = threading.RLock()

    def open(self) -> None:
        with self._lock:
            if self._connected:
                return
            if self.transport is None:
                if self.interface == "vendor":
                    raise ConfigError("vendor USB endpoint requires an injected transport")
                from .usb_transport import UsbTmcTransport

                self.transport = UsbTmcTransport(
                    vid=int(getattr(self.cfg, "vid", 0x1AB1)),
                    pid=int(getattr(self.cfg, "pid", 0x044C)),
                    serial=str(getattr(self.cfg, "serial", "")),
                )
            if hasattr(self.transport, "connect"):
                self.transport.connect()
            self._connected = True

    def close(self) -> None:
        with self._lock:
            if self.transport is not None:
                try:
                    self.transport.close()
                except Exception:  # noqa: BLE001
                    pass
            self._connected = False

    def read_bytes(self) -> bytes:
        # USBTMC has no unsolicited byte stream; A1 comes from downlink.
        return b""

    def read_lines(self) -> list[str]:
        return []

    def send_pattern(self, data: bytes) -> None:
        if self.transport is None:
            raise ConfigError("UsbEndpoint is not open")
        template = str(getattr(self.cfg, "scpi_pattern_cmd", "") or "")
        hex_data = data.hex().upper()
        if template:
            try:
                cmd = template.format(data=hex_data, hex=hex_data,
                                      ascii=data.decode("ascii", errors="replace"))
            except (KeyError, ValueError):
                cmd = f"{template} {hex_data}"
        elif self.interface == "usbtmc":
            cmd = f":SOURce:DATA {hex_data}"
        else:
            raise ConfigError("vendor USB endpoint needs scpi_pattern_cmd")
        self.transport.write(cmd)

    def status(self) -> dict[str, Any]:
        with self._lock:
            value = ""
            error = ""
            if self.poll_cmd and self.transport is not None and hasattr(self.transport, "query"):
                try:
                    value = str(self.transport.query(self.poll_cmd)).strip()
                except Exception as exc:  # noqa: BLE001 - status polling must not throw
                    error = f"{type(exc).__name__}: {exc}"
            done = value.strip().lower() in self._DONE_VALUES
            return {
                "connected": self._connected,
                "endpoint": "usb",
                "interface": self.interface,
                "status": value,
                "done": done,
                "error": error,
            }

    def capabilities(self) -> set[str]:
        return {CAP_SEND_PATTERN, CAP_STATUS}


def create_sender_endpoint(config: Any, *, on_bytes: Callable[[bytes], None] | None = None,
                           on_lines: Callable[[str], None] | None = None,
                           on_event: Callable[[dict[str, Any]], None] | None = None,
                           clock: Clock | None = None,
                           serial_factory: Callable[..., Any] | None = None,
                           usb_transport: Any | None = None) -> SenderEndpoint:
    """Build the configured sender adapter.

    ``config`` may be a full ``Config`` or just its ``sender`` section.  For
    the serial path the effective port parameters live on ``cfg.serial`` so
    the plan2 behavior is unchanged.
    """
    sender_cfg = getattr(config, "sender", config)
    mode = str(getattr(sender_cfg, "mode", "serial")).lower()
    if mode == "serial":
        serial_cfg = getattr(config, "serial", None) or getattr(sender_cfg, "serial", None)
        if serial_cfg is None:
            serial_cfg = sender_cfg.serial
        return SerialEndpoint(serial_cfg, clock, on_event=on_event,
                               serial_factory=serial_factory)
    if mode == "network":
        return SocketEndpoint(sender_cfg.network, on_bytes=on_bytes, on_lines=on_lines)
    if mode == "usb":
        if str(getattr(sender_cfg.usb, "interface", "cdc")).lower() == "cdc":
            return SerialEndpoint(sender_cfg.usb, clock, on_event=on_event,
                                  serial_factory=serial_factory)
        return UsbEndpoint(sender_cfg.usb, transport=usb_transport,
                           poll_cmd=str(getattr(sender_cfg.logs, "poll_cmd", "")),
                           on_bytes=on_bytes)
    raise ConfigError(f"unknown sender mode: {mode!r}")
