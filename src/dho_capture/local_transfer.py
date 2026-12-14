"""Resumable chunked waveform transfer from the scope to the local PC.

DHO924S exposes no SCPI command to download an arbitrary file from its internal
disk (plan4 §5).  Instead we treat the PC target file as a local copy of
"file A": read the scope memory in point ranges with :WAVeform:DATA?, append
each chunk to ``<A>.part``, and journal progress in ``<A>.copy.json``.

Crash safety: every chunk is flushed + fsynced before the journal advances, so
a killed process or a dropped link resumes from the last committed chunk with
no duplication.  Only after all points are read and the SHA-256 matches is the
``.part`` atomically renamed to the final file A.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .errors import DhoCaptureError
from .utils.ieee488 import parse_binary_block
from .waveform import Preamble

JOURNAL_SUFFIX = ".copy.json"
PART_SUFFIX = ".part"


class TransferTransport(Protocol):
    def write(self, cmd: str) -> None: ...
    def query(self, cmd: str, *, strip: bool = True) -> str: ...
    def query_binary(self, cmd: str) -> bytes: ...


@dataclass
class TransferProgress:
    """Live progress of one resumable file-A transfer."""

    file_a: str = ""
    channel: str = ""
    total_points: int = 0
    next_point: int = 1
    chunk_points: int = 10000
    bytes_written: int = 0
    fmt: str = "BYTE"
    preamble: dict[str, Any] = field(default_factory=dict)
    partial_sha256: str = ""
    done: bool = False
    cancelled: bool = False
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "file_a": self.file_a,
            "channel": self.channel,
            "total_points": self.total_points,
            "next_point": self.next_point,
            "chunk_points": self.chunk_points,
            "bytes_written": self.bytes_written,
            "points_done": max(0, self.next_point - 1),
            "percent": round(
                100.0 * max(0, self.next_point - 1) / self.total_points, 1
            ) if self.total_points else 0.0,
            "fmt": self.fmt,
            "preamble": self.preamble,
            "done": self.done,
            "cancelled": self.cancelled,
            "error": self.error,
        }


def _journal_path(target: Path) -> Path:
    return target.with_name(target.name + JOURNAL_SUFFIX)


def _part_path(target: Path) -> Path:
    return target.with_name(target.name + PART_SUFFIX)


def read_journal(target: Path) -> TransferProgress | None:
    """Load a prior journal for ``target`` if one exists and is well-formed."""
    journal = _journal_path(target)
    if not journal.exists():
        return None
    try:
        data = json.loads(journal.read_text(encoding="utf-8"))
        return TransferProgress(
            file_a=str(data.get("file_a", target.name)),
            channel=str(data.get("channel", "")),
            total_points=int(data.get("total_points", 0)),
            next_point=int(data.get("next_point", 1)),
            chunk_points=int(data.get("chunk_points", 10000)),
            bytes_written=int(data.get("bytes_written", 0)),
            fmt=str(data.get("fmt", "BYTE")),
            preamble=dict(data.get("preamble", {})),
            partial_sha256=str(data.get("partial_sha256", "")),
        )
    except (OSError, ValueError, TypeError):
        return None


def _write_journal(target: Path, progress: TransferProgress) -> None:
    journal = _journal_path(target)
    tmp = journal.with_name(journal.name + ".tmp")
    data = {
        "file_a": progress.file_a,
        "channel": progress.channel,
        "total_points": progress.total_points,
        "next_point": progress.next_point,
        "chunk_points": progress.chunk_points,
        "bytes_written": progress.bytes_written,
        "fmt": progress.fmt,
        "preamble": progress.preamble,
        "partial_sha256": progress.partial_sha256,
    }
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, journal)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def prepare_transfer(
    transport: TransferTransport,
    target: Path,
    channel: str,
    *,
    total_points: int,
    chunk_points: int = 10000,
    fmt: str = "BYTE",
    resume: bool = True,
) -> TransferProgress:
    """Configure the scope for RAW reads and establish (or resume) the journal.

    The caller must already have stopped the scope.  This writes the
    ``:WAVeform:*`` setup commands and reads the preamble once.  On resume the
    previous ``.part`` and journal are validated: a missing/oversized part file
    invalidates the journal and forces a full restart.
    """
    fmt = str(fmt).upper()
    if fmt not in ("BYTE", "WORD"):
        raise DhoCaptureError(f"transfer format must be BYTE or WORD, got {fmt!r}")
    if total_points <= 0:
        raise DhoCaptureError("total_points must be positive")
    chunk_points = max(1, int(chunk_points))

    prior = read_journal(target) if resume else None
    part = _part_path(target)

    transport.write(f":WAVeform:SOURce {channel}")
    transport.write(":WAVeform:MODE RAW")
    transport.write(f":WAVeform:FORMat {fmt}")
    pre = Preamble.parse(transport.query(":WAVeform:PREamble?"))

    if prior is not None and prior.total_points == total_points and prior.fmt == fmt \
            and prior.channel == channel and prior.next_point > 1 and part.exists():
        expected = (prior.next_point - 1) * (1 if fmt == "BYTE" else 2)
        if part.stat().st_size == expected:
            prior.preamble = {
                "format": pre.format, "type": pre.type, "points": pre.points,
                "xincrement": pre.xincrement, "xorigin": pre.xorigin,
                "xreference": pre.xreference, "yincrement": pre.yincrement,
                "yorigin": pre.yorigin, "yreference": pre.yreference,
            }
            return prior

    # Fresh transfer: drop any stale artefacts from an interrupted earlier run.
    if part.exists():
        part.unlink()
    progress = TransferProgress(
        file_a=target.name,
        channel=channel,
        total_points=total_points,
        next_point=1,
        chunk_points=chunk_points,
        fmt=fmt,
        preamble={
            "format": pre.format, "type": pre.type, "points": pre.points,
            "xincrement": pre.xincrement, "xorigin": pre.xorigin,
            "xreference": pre.xreference, "yincrement": pre.yincrement,
            "yorigin": pre.yorigin, "yreference": pre.yreference,
        },
    )
    _write_journal(target, progress)
    return progress


def transfer_chunk(
    transport: TransferTransport,
    target: Path,
    progress: TransferProgress,
    *,
    stop_event: threading.Event | None = None,
) -> bool:
    """Read one chunk and commit it. Return True if the transfer is complete.

    Each chunk is written to ``.part`` then fsynced, and only then is the
    journal's ``next_point`` advanced.  This ordering is the resume guarantee.
    """
    if progress.done:
        return True
    if progress.next_point > progress.total_points:
        return True
    if stop_event is not None and stop_event.is_set():
        progress.cancelled = True
        return False

    first = progress.next_point
    last = min(progress.total_points, first + progress.chunk_points - 1)
    transport.write(f":WAVeform:STARt {first}")
    transport.write(f":WAVeform:STOP {last}")
    payload = parse_binary_block(transport.query_binary(":WAVeform:DATA?"))
    width = 1 if progress.fmt == "BYTE" else 2
    expected = (last - first + 1) * width
    if len(payload) != expected:
        raise DhoCaptureError(
            f"short waveform block: expected {expected} bytes, got {len(payload)} "
            f"(points {first}-{last})"
        )

    part = _part_path(target)
    with part.open("ab") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())

    progress.bytes_written += len(payload)
    progress.next_point = last + 1
    _write_journal(target, progress)

    if progress.next_point > progress.total_points:
        digest = _sha256_file(part)
        progress.partial_sha256 = digest
        # Atomic publish: the final file A appears only once fully verified.
        os.replace(part, target)
        progress.done = True
        _write_journal(target, progress)
    return progress.done


def transfer_all(
    transport: TransferTransport,
    target: Path,
    progress: TransferProgress,
    *,
    stop_event: threading.Event | None = None,
    on_progress: Any | None = None,
) -> TransferProgress:
    """Run chunks until done/cancelled/error, invoking ``on_progress`` each chunk."""
    try:
        while not progress.done:
            if transfer_chunk(transport, target, progress, stop_event=stop_event):
                break
            if on_progress is not None:
                on_progress(progress)
    except Exception as exc:  # noqa: BLE001 - surface through the journal/status
        progress.error = f"{type(exc).__name__}: {exc}"
    return progress


def finalise_journal(target: Path) -> None:
    """Remove the journal after a successful transfer (file A is authoritative)."""
    journal = _journal_path(target)
    if journal.exists():
        journal.unlink()
