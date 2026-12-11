"""Unified event sources for plan3 §6.7.

Text logs, test vectors and send-completion statuses all become ``Event``
objects; the existing ``RuleEngine`` only sees ``event.text`` and needs no
changes when a new log format is added.
"""

from __future__ import annotations

import queue
import re
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from .clock import mono_ns
from .errors import ConfigError

# Common ISO-ish and uptime prefixes, e.g. "2026-12-11T10:20:30.123Z " or
# "[12:20:30.123] ".  Only the leading portion is removed.
_TIMESTAMP_RE = re.compile(
    r"^\s*(?:\[|\()?"
    r"(?:\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\d{2}:\d{2}:\d{2}(?:[.,]\d+)?)"
    r"(?:\]|\))?\s*[-|:]?\s*"
)


@dataclass(frozen=True)
class Event:
    """One normalized event from any log source."""

    kind: str                       # line | vector | status | error
    text: str                       # fed to RuleEngine.evaluate()
    payload: bytes = b""            # raw bytes when available (A1 tap)
    ts: int = 0                     # monotonic ns at arrival
    seq: int = 0
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def mono_ns(self) -> int:
        return self.ts


class LogSource(ABC):
    """Common lifecycle for all event sources."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._seq = 0
        self._count = 0

    @abstractmethod
    def events(self) -> Iterator[Event]:
        """Yield events until open=False / the underlying stream ends."""

    def open(self) -> None:
        self._stop.clear()

    def close(self) -> None:
        self._stop.set()

    def _new(self, kind: str, text: str, payload: bytes = b"",
             meta: dict[str, Any] | None = None, ts: int | None = None) -> Event:
        self._seq += 1
        self._count += 1
        return Event(kind=kind, text=text, payload=payload,
                     ts=ts if ts is not None else mono_ns(),
                     seq=self._seq, meta=dict(meta or {}))

    def stats(self) -> dict[str, Any]:
        return {"open": not self._stop.is_set(), "events": self._count}


class TextLogSource(LogSource):
    """Text lines from a serial/network/USB endpoint or direct ``feed()``."""

    def __init__(self, *, encoding: str = "utf-8", strip_timestamp: bool = False,
                 endpoint: Any | None = None):
        super().__init__()
        self.encoding = encoding
        self.strip_timestamp = strip_timestamp
        self.endpoint = endpoint
        self._queue: queue.Queue[Event] = queue.Queue()
        self._pull_thread: threading.Thread | None = None

    def open(self) -> None:
        super().open()
        if self.endpoint is not None and hasattr(self.endpoint, "read_lines"):
            if self._pull_thread is None or not self._pull_thread.is_alive():
                self._pull_thread = threading.Thread(
                    target=self._pull_loop, name="dho-log-text", daemon=True
                )
                self._pull_thread.start()

    def close(self) -> None:
        super().close()
        if self._pull_thread and self._pull_thread.is_alive():
            self._pull_thread.join(timeout=2)

    def feed(self, raw: str | bytes) -> Event | None:
        """Accept one line (without newline) and enqueue its event."""
        text = raw.decode(self.encoding, errors="replace") if isinstance(raw, bytes) else str(raw)
        text = text.rstrip("\r\n")
        if self.strip_timestamp:
            text = _TIMESTAMP_RE.sub("", text, count=1)
        if not text:
            return None
        ev = self._new("line", text, payload=raw if isinstance(raw, bytes) else raw.encode(),
                       meta={"encoding": self.encoding})
        self._queue.put(ev)
        return ev

    def _pull_loop(self) -> None:
        assert self.endpoint is not None
        while not self._stop.is_set():
            try:
                lines = self.endpoint.read_lines() or []
            except Exception as exc:  # noqa: BLE001 - keep the event stream alive
                self._queue.put(self._new(
                    "error", f"{type(exc).__name__}: {exc}",
                    meta={"source": "endpoint.read_lines"},
                ))
                break
            for line in lines:
                self.feed(line)
            time.sleep(0.01)

    def events(self) -> Iterator[Event]:
        while not self._stop.is_set():
            try:
                event = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            yield event


class VectorLogSource(LogSource):
    """Test-vector file: one event per byte/line, in file order."""

    def __init__(self, path: str | Path, *, vector_format: str = "hex",
                 frame_interval_ms: int = 0):
        super().__init__()
        self.path = Path(path)
        self.vector_format = vector_format
        self.frame_interval_ms = max(0, int(frame_interval_ms))
        self._vectors: list[bytes] = []

    def open(self) -> None:
        super().open()
        self._vectors = self._load()

    def _load(self) -> list[bytes]:
        if not self.path.is_file():
            raise ConfigError(f"vector_file not found: {self.path}")
        raw = self.path.read_bytes()
        fmt = self.vector_format.lower()
        if fmt == "bin":
            return [raw] if raw else []
        text = raw.decode("utf-8", errors="replace")
        if fmt == "ascii":
            return [line.strip().encode("utf-8") for line in text.splitlines() if line.strip()]
        if fmt != "hex":
            raise ConfigError(f"vector_format must be hex, bin or ascii, got {self.vector_format!r}")
        # Accept whitespace-separated bytes, one line per vector, or a
        # contiguous hex string.  Odd-length runs are treated as one vector.
        tokens: list[str] = []
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            compact = line.replace(" ", "")
            if re.fullmatch(r"[0-9A-Fa-f]+", compact):
                tokens.append(compact)
            else:
                tokens.extend(t for t in re.split(r"[\s,;]+", line) if t)
        vectors: list[bytes] = []
        for token in tokens:
            clean = re.sub(r"[^0-9A-Fa-f]", "", token)
            if not clean:
                continue
            if len(clean) % 2:
                clean = "0" + clean
            try:
                vectors.append(bytes.fromhex(clean))
            except ValueError as exc:
                raise ConfigError(f"invalid hex vector {token!r}: {exc}") from exc
        return vectors

    def events(self) -> Iterator[Event]:
        if not self._vectors:
            return
        for payload in self._vectors:
            if self._stop.is_set():
                return
            text = " ".join(f"{b:02X}" for b in payload)
            yield self._new("vector", text, payload=payload,
                            meta={"format": self.vector_format})
            if self.frame_interval_ms:
                deadline = time.monotonic() + self.frame_interval_ms / 1000.0
                while not self._stop.is_set() and time.monotonic() < deadline:
                    time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))


class StatusLogSource(LogSource):
    """Send-completion status: one event on each busy -> done transition."""

    def __init__(self, poll: Callable[[], Any], *, poll_interval_ms: int = 50,
                 done_values: Iterable[str] = ("done", "complete", "complete_",
                                               "idle", "ready", "1", "true")):
        super().__init__()
        self.poll = poll
        self.poll_interval_ms = max(1, int(poll_interval_ms))
        self.done_values = {str(v).strip().lower() for v in done_values}
        self._was_done = False

    @staticmethod
    def _is_done(value: Any, done_values: set[str]) -> bool:
        if isinstance(value, dict):
            for key in ("done", "complete", "completed", "idle", "ready", "send_done"):
                if key in value:
                    return StatusLogSource._is_done(value[key], done_values)
            return False
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in done_values

    def events(self) -> Iterator[Event]:
        while not self._stop.is_set():
            try:
                value = self.poll()
            except StopIteration:
                return
            except Exception as exc:  # noqa: BLE001 - report and keep polling
                yield self._new("error", f"{type(exc).__name__}: {exc}",
                                meta={"source": "status.poll"})
                value = False
            done = self._is_done(value, self.done_values)
            if done and not self._was_done:
                yield self._new("status", "SEND_COMPLETE", meta={"status": value})
            self._was_done = done
            time.sleep(self.poll_interval_ms / 1000.0)


def create_log_source(config: Any, endpoint: Any | None = None) -> LogSource:
    """Build the configured log source (plan3 §4.4 / §6.7)."""
    logs = config.logs
    kind = str(logs.kind).lower()
    if kind == "text":
        return TextLogSource(encoding=logs.line_encoding,
                             strip_timestamp=bool(logs.strip_timestamp),
                             endpoint=endpoint)
    if kind == "vector":
        return VectorLogSource(logs.vector_file,
                               vector_format=logs.vector_format,
                               frame_interval_ms=logs.frame_interval_ms)
    if kind == "status":
        if endpoint is not None and hasattr(endpoint, "status"):
            poll: Callable[[], Any] = lambda: endpoint.status()
        elif endpoint is not None and logs.poll_cmd and hasattr(endpoint, "query"):
            poll = lambda: endpoint.query(logs.poll_cmd)
        else:
            raise ConfigError("status log source requires an endpoint with status()/query()")
        return StatusLogSource(poll, poll_interval_ms=logs.poll_interval_ms)
    raise ConfigError(f"unknown log source kind: {logs.kind!r}")
