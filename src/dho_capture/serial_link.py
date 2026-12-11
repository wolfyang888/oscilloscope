"""Serial log reader: independent thread, timestamp on arrival, no parsing.

Design rules (doc/plan2.md §4.3):

* The read thread only does ``read -> mono_ns -> enqueue``.  Rule matching,
  disk I/O and SCPI all happen elsewhere so a slow capture can never stall
  the UART drain (which would silently drop log lines).
* ``timeout`` is ALWAYS set, otherwise a partial line can block ``readline``
  forever and ``stop()`` can never join the thread.
* A line longer than ``max_line_bytes`` is force-cut and flagged, so a device
  that never sends ``\\n`` cannot grow memory without bound.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from .clock import Clock, mono_ns

try:  # pyserial is an optional runtime dependency for pure-unit environments
    import serial as _serial
except ImportError:  # pragma: no cover - exercised only without pyserial
    _serial = None  # type: ignore[assignment]


@dataclass(frozen=True)
class LogLine:
    seq: int
    mono_ns: int
    text: str
    port: str
    truncated: bool = False


class SerialReader:
    """Read lines from a serial port in a dedicated thread.

    Args:
        port_cfg: object with ``port``, ``baudrate``, ``bytesize``, ``parity``,
            ``stopbits``, ``buffer_lines``, ``max_line_bytes``, ``reconnect_ms``
            attributes (``dho_capture.config.SerialConfig`` in production).
        clock: monotonic clock used for every stamp.
        on_line: callback invoked for each decoded line.
        on_event: optional callback for operational events (``reconnect``,
            ``drop``, ``truncate``) so they can be recorded in the evidence
            chain instead of being silently lost.
        reconnect_ms: base backoff, doubled on each failure up to 10 s.
        serial_factory: injectable ``serial.Serial`` replacement for tests.
    """

    def __init__(
        self,
        port_cfg: Any,
        clock: Clock,
        on_line: Callable[[LogLine], None],
        on_event: Callable[[dict[str, Any]], None] | None = None,
        reconnect_ms: int = 1000,
        serial_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.cfg = port_cfg
        self.clock = clock
        self.on_line = on_line
        self.on_event = on_event
        self.reconnect_ms = max(10, int(reconnect_ms))
        self._factory = serial_factory or self._default_factory

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._handle: Any | None = None
        self._seq = 0
        self._recent: deque[LogLine] = deque(maxlen=max(1, int(getattr(port_cfg, "buffer_lines", 2000))))
        self._stats = {
            "connected": False,
            "bytes": 0,
            "lines": 0,
            "dropped": 0,
            "truncated": 0,
            "reconnects": 0,
            "last_error": "",
            "port": str(getattr(port_cfg, "port", "")),
        }
        self._lock = threading.Lock()

    # ----- lifecycle --------------------------------------------------
    def _default_factory(self, **kwargs: Any) -> Any:
        if _serial is None:  # pragma: no cover
            raise RuntimeError("pyserial is not installed")
        return _serial.Serial(**kwargs)

    def _serial_kwargs(self) -> dict[str, Any]:
        return {
            "port": self.cfg.port,
            "baudrate": int(self.cfg.baudrate),
            "bytesize": int(getattr(self.cfg, "bytesize", 8)),
            "parity": getattr(self.cfg, "parity", "N"),
            "stopbits": float(getattr(self.cfg, "stopbits", 1)),
            # MUST be finite so the reader can notice stop() between reads.
            "timeout": 0.05,
        }

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="dho-serial-reader", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    # ----- internal ---------------------------------------------------
    def _emit(self, text: str, truncated: bool) -> None:
        with self._lock:
            self._seq += 1
            line = LogLine(
                seq=self._seq,
                mono_ns=mono_ns(),  # stamp the instant the read returned
                text=text,
                port=str(self.cfg.port),
                truncated=truncated,
            )
            self._recent.append(line)
            self._stats["lines"] += 1
        if truncated:
            with self._lock:
                self._stats["truncated"] += 1
            self._event("truncate", seq=line.seq)
        self.on_line(line)

    def _event(self, kind: str, **fields: Any) -> None:
        if self.on_event is None:
            return
        payload = {"type": kind, "mono_ns": mono_ns(), **fields}
        try:
            self.on_event(payload)
        except Exception:  # noqa: BLE001 - operational events must not kill the reader
            pass

    def _run(self) -> None:
        backoff_ms = self.reconnect_ms
        while not self._stop.is_set():
            handle = None
            try:
                handle = self._factory(**self._serial_kwargs())
                with self._lock:
                    self._handle = handle
                    self._stats["connected"] = True
                    self._stats["last_error"] = ""
                backoff_ms = self.reconnect_ms  # successful open resets backoff
                self._pump(handle)
            except Exception as exc:  # noqa: BLE001 - always recover & retry
                with self._lock:
                    self._stats["connected"] = False
                    self._stats["last_error"] = f"{type(exc).__name__}: {exc}"
                if not self._stop.is_set():
                    with self._lock:
                        self._stats["reconnects"] += 1
                    self._event("reconnect", attempt=self._stats["reconnects"],
                                error=self._stats["last_error"])
            finally:
                if handle is not None:
                    try:
                        handle.close()
                    except Exception:  # noqa: BLE001
                        pass
                with self._lock:
                    self._handle = None
                    self._stats["connected"] = False

            if self._stop.is_set():
                break
            time.sleep(backoff_ms / 1000.0)
            backoff_ms = min(backoff_ms * 2, 10_000)

    def _pump(self, handle: Any) -> None:
        limit = max(1, int(getattr(self.cfg, "max_line_bytes", 4096)))
        buf = bytearray()
        while not self._stop.is_set():
            # Batch-drain whatever is already buffered to avoid one syscall
            # per byte; readline semantics are reproduced by splitting on \n.
            try:
                chunk = handle.read(max(1, getattr(handle, "in_waiting", 0)) or 1)
            except Exception:
                # Let _run handle this: a read failure is a disconnect and
                # must be recorded as a reconnect event in the evidence chain.
                raise
            if not chunk:
                # timeout with no data: flush an overlong partial line
                if buf:
                    self._flush_partial(buf, limit)
                continue
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="replace")
            with self._lock:
                self._stats["bytes"] += len(chunk)
            buf.extend(chunk)

            while not self._stop.is_set():
                idx = buf.find(b"\n")
                if idx < 0:
                    break
                raw = bytes(buf[:idx])
                del buf[: idx + 1]
                self._decode_and_emit(raw)

            if len(buf) >= limit:
                self._flush_partial(buf, limit)
        if buf:
            self._flush_partial(buf, limit)

    def _flush_partial(self, buf: bytearray, limit: int) -> None:
        while len(buf) >= limit:
            raw = bytes(buf[:limit])
            del buf[:limit]
            self._decode_and_emit(raw, truncated=True)

    def _decode_and_emit(self, raw: bytes, truncated: bool = False) -> None:
        text = raw.decode("utf-8", errors="replace").rstrip("\r")
        self._emit(text, truncated)

    def write(self, data: bytes) -> int:
        """Write raw bytes to the active serial handle (sender downlink)."""
        with self._lock:
            if self._handle is None:
                raise RuntimeError("serial port is not connected")
            return int(self._handle.write(data))

    # ----- introspection ---------------------------------------------
    def recent_lines(self, count: int | None = None) -> list[LogLine]:
        with self._lock:
            lines = list(self._recent)
        return lines if count is None else lines[-count:]

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._stats)

    def drop(self, count: int = 1, reason: str = "raw_queue_full") -> None:
        """Record lines that were dropped downstream of the reader."""
        with self._lock:
            self._stats["dropped"] += count
        self._event("drop", dropped=count, reason=reason)
