"""Resumable chunked transfer: journal, byte-exact chunks, atomic publish."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from dho_capture.errors import DhoCaptureError
from dho_capture.local_transfer import (
    TransferProgress,
    finalise_journal,
    prepare_transfer,
    read_journal,
    transfer_all,
    transfer_chunk,
)
from dho_capture.utils.ieee488 import build_binary_block

PREAMBLE = "1,2,10000,1,1.000000E-8,0,0,1.000000E-3,0,32768"


class ChunkScope:
    """Generates deterministic BYTE codes and honours :WAVeform:STARt/STOP."""

    def __init__(self, total: int = 25000, code=lambda i: i % 256):
        self.total = total
        self.code = code
        self.writes: list[str] = []
        self.start = 1
        self.stop = total

    def write(self, cmd: str) -> None:
        self.writes.append(cmd)
        upper = cmd.upper()
        if upper.startswith(":WAVEFORM:START "):
            self.start = int(cmd.split()[1])
        elif upper.startswith(":WAVEFORM:STOP "):
            self.stop = int(cmd.split()[1])

    def query(self, cmd: str, *, strip: bool = True) -> str:
        if "PREAMBLE" in cmd.upper():
            return PREAMBLE
        return ""

    def query_binary(self, cmd: str) -> bytes:
        payload = bytes(self.code(i) for i in range(self.start, self.stop + 1))
        return build_binary_block(payload)


def _progress(total=25000, chunk=10000):
    return TransferProgress(
        file_a="session_local_000001_ch1.wfm", channel="CHANnel1",
        total_points=total, chunk_points=chunk, next_point=1, fmt="BYTE",
    )


def test_transfer_all_writes_exact_bytes_and_sha(tmp_path):
    scope = ChunkScope(total=25000)
    target = tmp_path / "session_local_000001_ch1.wfm"
    p = prepare_transfer(scope, target, "CHANnel1", total_points=25000, chunk_points=10000)
    transfer_all(scope, target, p)
    assert p.done
    assert p.next_point == 25001
    assert p.bytes_written == 25000
    payload = target.read_bytes()
    assert len(payload) == 25000
    assert payload == bytes(i % 256 for i in range(1, 25001))
    assert p.partial_sha256 == hashlib.sha256(payload).hexdigest()
    assert not target.with_name(target.name + ".part").exists()


def test_resume_from_journal_skips_committed_chunks(tmp_path):
    scope = ChunkScope(total=25000)
    target = tmp_path / "session_local_000001_ch1.wfm"
    p = prepare_transfer(scope, target, "CHANnel1", total_points=25000, chunk_points=10000)
    # Commit two chunks, then simulate a crash (keep journal + part).
    transfer_chunk(scope, target, p)
    transfer_chunk(scope, target, p)
    assert p.next_point == 20001
    part = target.with_name(target.name + ".part")
    assert part.stat().st_size == 20000

    resumed = read_journal(target)
    assert resumed is not None and resumed.next_point == 20001
    scope2 = ChunkScope(total=25000)
    transfer_all(scope2, target, resumed)
    assert resumed.done
    payload = target.read_bytes()
    assert payload == bytes(i % 256 for i in range(1, 25001))
    # The resumed run only requested the final 5000-point window.
    start_cmds = [w for w in scope2.writes if "START" in w.upper()]
    assert start_cmds[-1].endswith("20001")


def test_corrupt_part_invalidates_journal(tmp_path):
    scope = ChunkScope(total=25000)
    target = tmp_path / "a.wfm"
    p = prepare_transfer(scope, target, "CHANnel1", total_points=25000, chunk_points=10000)
    transfer_chunk(scope, target, p)
    part = target.with_name(target.name + ".part")
    part.write_bytes(b"x")  # truncate -> size no longer matches next_point
    p2 = prepare_transfer(scope, target, "CHANnel1", total_points=25000, chunk_points=10000)
    assert p2.next_point == 1  # restarted from zero, stale part removed


def test_short_block_raises(tmp_path):
    class Short(ChunkScope):
        def query_binary(self, cmd):
            return build_binary_block(b"\x01\x02")  # fewer bytes than requested

    scope = Short(total=100)
    target = tmp_path / "b.wfm"
    p = prepare_transfer(scope, target, "CHANnel1", total_points=100, chunk_points=100)
    with pytest.raises(DhoCaptureError, match="short waveform block"):
        transfer_chunk(scope, target, p)


def test_bad_format_rejected(tmp_path):
    scope = ChunkScope()
    with pytest.raises(DhoCaptureError, match="BYTE or WORD"):
        prepare_transfer(scope, tmp_path / "c.wfm", "CHANnel1",
                         total_points=100, fmt="ASCii")


def test_finalise_journal_removes_file(tmp_path):
    target = tmp_path / "d.wfm"
    prepare_transfer(ChunkScope(), target, "CHANnel1", total_points=100)
    assert read_journal(target) is not None
    finalise_journal(target)
    assert read_journal(target) is None
