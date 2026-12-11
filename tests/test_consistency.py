"""plan3 §6.4/§6.5 and §7: golden data, alignment and strict comparison."""

import pytest

from dho_capture.consistency import (
    compare_bytes, decode_engines_agree,
)
from dho_capture.golden import (
    DEFAULT_SYNC_HEADER, build_test_vector, load_golden, parse_hex, parse_sync_header,
)
from dho_capture.uart_replay import ByteRecord

SYNC = DEFAULT_SYNC_HEADER
A1 = SYNC + bytes.fromhex("0102030405")


def recs(values, *, status="ok"):
    return [
        ByteRecord(i, v & 0xFF, i * 1e-5, (i + 1) * 1e-5, status)
        for i, v in enumerate(values)
    ]


def test_compare_pass_exact():
    result = compare_bytes(A1, recs(A1), sync_header=SYNC)
    assert result.verdict == "PASS"
    assert result.differences == []
    assert result.aligned_at == 0


def test_compare_fail_locates_value_and_bits():
    a11 = bytearray(A1)
    a11[5] ^= 0x05  # byte 0x01 -> 0x04, bits 0 and 2 differ
    result = compare_bytes(A1, recs(a11), sync_header=SYNC)
    assert result.verdict == "FAIL"
    assert len(result.differences) == 1
    diff = result.differences[0]
    assert diff.kind == "VALUE" and diff.index == 5
    assert diff.bits == (0, 2)
    assert diff.t_start_s == pytest.approx(5e-5)
    assert diff.t_end_s == pytest.approx(6e-5)


def test_missing_byte_and_truncated_window():
    result = compare_bytes(A1, recs(A1[:5] + A1[6:]), sync_header=SYNC)
    assert result.verdict == "FAIL"
    assert [d.kind for d in result.differences] == ["MISSING"]

    truncated = compare_bytes(A1, recs(A1[:6]), sync_header=SYNC,
                              capture_complete=False)
    assert truncated.verdict == "INCONCLUSIVE"
    assert "采集被截断" in truncated.reason


def test_extra_byte_is_reported():
    short = SYNC + bytes.fromhex("01")
    result = compare_bytes(short, recs(short + bytes.fromhex("FF")),
                           sync_header=SYNC)
    assert result.verdict == "FAIL"
    assert any(d.kind == "EXTRA" for d in result.differences)


def test_alignment_with_leading_noise():
    noisy = bytes.fromhex("FFFE") + A1
    result = compare_bytes(A1, recs(noisy), sync_header=SYNC)
    assert result.verdict == "PASS"
    assert result.aligned_at == 2


def test_sync_missing_and_multiple_candidates_are_inconclusive():
    no_sync = compare_bytes(A1, recs(bytes.fromhex("010203") + A1[4:]), sync_header=SYNC)
    assert no_sync.verdict == "INCONCLUSIVE"
    assert "同步头" in no_sync.reason

    doubled = recs(A1 + A1[:5] + bytes.fromhex("FF"))
    ambiguous = compare_bytes(A1[:6], doubled, sync_header=SYNC)
    assert ambiguous.verdict == "INCONCLUSIVE"
    assert "多处" in ambiguous.reason


def test_decode_error_status_is_a_difference():
    result = compare_bytes(A1, recs(A1, status="parity_error"), sync_header=SYNC)
    assert result.verdict == "FAIL"
    assert all(d.kind == "DECODE_ERROR" for d in result.differences)


def test_engine_disagreement_is_detected():
    ok, reason = decode_engines_agree(recs(A1), recs(A1))
    assert ok and not reason
    bad = list(recs(A1))
    bad[5] = ByteRecord(5, 0xFF, 5e-5, 6e-5)
    ok, reason = decode_engines_agree(recs(A1), bad)
    assert not ok and "第 5 字节" in reason


def test_golden_helpers(tmp_path):
    assert parse_hex("AA 55,0xA6;5A") == SYNC
    assert parse_sync_header("AA 55 A6 5A") == SYNC
    assert parse_sync_header("") == b""
    p = tmp_path / "a1.hex"
    p.write_text("AA 55 A6 5A 01 02\n", encoding="utf-8")
    assert load_golden(p, fmt="hex") == SYNC + bytes.fromhex("0102")
    p.write_bytes(A1)
    assert load_golden(p, fmt="bin") == A1
    v = build_test_vector()
    assert v.startswith(SYNC)
    assert v == build_test_vector()  # reproducible
    assert bytes.fromhex("000102") in v
