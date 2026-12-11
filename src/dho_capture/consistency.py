"""Byte alignment, strict comparison and verdicts (plan3 §6.4/§6.5).

The comparison is deliberately byte-exact: plan2's three-way text helper
normalizes whitespace and drops non-printable bytes, which would hide exactly
the CR/LF and high-bit errors this feature must catch.
"""

from __future__ import annotations

import difflib
import hashlib
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .capture_raw import capture_raw
from .uart_replay import ByteRecord, bus_events_to_records, decode_uart_records
from .decoder_api import (
    CAP_BYTE_COMPARE, CAP_SCOPE_BUS, DecoderResult,
    get_decoder as _get_decoder, DEFAULT_REGISTRY,
)


@dataclass(frozen=True)
class Difference:
    kind: str                       # VALUE | MISSING | EXTRA | DECODE_ERROR
    index: int                      # index in A1 (or insertion point for EXTRA)
    value_a: int | None = None
    value_b: int | None = None
    bits: tuple[int, ...] = ()
    t_start_s: float | None = None
    t_end_s: float | None = None
    status: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "index": self.index,
            "value_a": self.value_a, "value_b": self.value_b,
            "bits": list(self.bits),
            "t_start_s": self.t_start_s, "t_end_s": self.t_end_s,
            "status": self.status,
        }


@dataclass
class CompareResult:
    verdict: str                    # PASS | FAIL | INCONCLUSIVE
    reason: str = ""
    differences: list[Difference] = field(default_factory=list)
    a1_len: int = 0
    a11_len: int = 0
    aligned_at: int = -1
    sync_candidates: int = 0

    @property
    def ok(self) -> bool:
        return self.verdict == "PASS"

    def as_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict, "reason": self.reason,
            "a1_len": self.a1_len, "a11_len": self.a11_len,
            "aligned_at": self.aligned_at,
            "sync_candidates": self.sync_candidates,
            "differences": [d.as_dict() for d in self.differences],
        }


def decode_engines_agree(records_a: Sequence[ByteRecord],
                         records_b: Sequence[ByteRecord]) -> tuple[bool, str]:
    """Two engines must agree on values, order and error status."""
    if len(records_a) != len(records_b):
        return False, f"解码长度不一致：{len(records_a)} vs {len(records_b)}"
    for i, (a, b) in enumerate(zip(records_a, records_b)):
        if a.value != b.value or a.status != b.status:
            return False, (
                f"第 {i} 字节分歧：engine A={a.value:02X}/{a.status}, "
                f"engine B={b.value:02X}/{b.status}"
            )
    return True, ""


def _values(records: Sequence[ByteRecord]) -> list[int]:
    return [r.value & 0xFF for r in records]


def _find_all(haystack: Sequence[int], needle: Sequence[int]) -> list[int]:
    if not needle or len(needle) > len(haystack):
        return []
    out: list[int] = []
    for i in range(len(haystack) - len(needle) + 1):
        if list(haystack[i:i + len(needle)]) == list(needle):
            out.append(i)
    return out


def _diff_at(a1: bytes, window: list[ByteRecord], start: int,
             *, tolerate_newlines: bool, tolerate_padding: bool) -> list[Difference]:
    source = list(a1)
    # Keep the whole tail so trailing EXTRA bytes are visible to SequenceMatcher.
    aligned = window[start:]
    if tolerate_newlines:
        source = [b for b in source if b not in (10, 13)]
        aligned = [r for r in aligned if r.value not in (10, 13)]
    if tolerate_padding:
        while aligned and aligned[-1].value == 0:
            aligned.pop()
    records = aligned
    matcher = difflib.SequenceMatcher(a=source, b=_values(records), autojunk=False)
    diffs: list[Difference] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for k in range(i1, i2):
                rec = records[j1 + (k - i1)]
                if rec.status != "ok":
                    diffs.append(Difference(
                        "DECODE_ERROR", k, rec.value, rec.value, (),
                        rec.t_start_s, rec.t_end_s, rec.status,
                    ))
        elif tag == "replace":
            common = min(i2 - i1, j2 - j1)
            for k in range(common):
                rec = records[j1 + k]
                av, bv = source[i1 + k], rec.value
                if rec.status != "ok":
                    diffs.append(Difference(
                        "DECODE_ERROR", i1 + k, av, bv, (),
                        rec.t_start_s, rec.t_end_s, rec.status,
                    ))
                else:
                    xor = av ^ bv
                    bits = tuple(i for i in range(8) if xor & (1 << i))
                    diffs.append(Difference(
                        "VALUE", i1 + k, av, bv, bits,
                        rec.t_start_s, rec.t_end_s, rec.status,
                    ))
            for k in range(common, i2 - i1):
                diffs.append(Difference("MISSING", i1 + k, source[i1 + k]))
            for k in range(common, j2 - j1):
                rec = records[j1 + k]
                diffs.append(Difference(
                    "EXTRA", i2, None, rec.value, (),
                    rec.t_start_s, rec.t_end_s, rec.status,
                ))
        elif tag == "delete":
            for k in range(i1, i2):
                diffs.append(Difference("MISSING", k, source[k]))
        elif tag == "insert":
            for k in range(j1, j2):
                rec = records[k]
                diffs.append(Difference(
                    "EXTRA", i1, None, rec.value, (),
                    rec.t_start_s, rec.t_end_s, rec.status,
                ))
    return diffs


def compare_bytes(a1: bytes, records: Sequence[ByteRecord], *,
                  sync_header: bytes = b"", alignment: str = "sync",
                  capture_complete: bool = True,
                  tolerate_newlines: bool = False,
                  tolerate_padding: bool = False) -> CompareResult:
    """Align A11 to A1 and classify every difference."""
    values = _values(records)
    result = CompareResult(verdict="INCONCLUSIVE", a1_len=len(a1), a11_len=len(records))
    if alignment not in ("sync", "start"):
        result.reason = f"unknown alignment mode: {alignment!r}"
        return result
    if not a1:
        result.reason = "A1 为空"
        return result
    if not records:
        result.reason = "A11 为空"
        return result

    if alignment == "sync":
        if not sync_header:
            result.reason = "同步头对齐模式需要 sync_header"
            return result
        candidates = _find_all(values, list(sync_header))
        result.sync_candidates = len(candidates)
        if not candidates:
            result.reason = "A11 中找不到同步头"
            return result
        if not capture_complete and any(len(records) - idx < len(a1) for idx in candidates):
            result.reason = "同步头存在，但采集窗口未覆盖完整 A1（采集被截断）"
            result.aligned_at = candidates[0]
            return result
        outcomes = [
            (_diff_at(a1, list(records), idx,
                      tolerate_newlines=tolerate_newlines,
                      tolerate_padding=tolerate_padding), idx)
            for idx in candidates
        ]
        distinct = {tuple((d.kind, d.index, d.value_a, d.value_b) for d in diffs)
                    for diffs, _ in outcomes}
        if len(distinct) > 1:
            result.reason = "同步头出现多处且比对结果互相矛盾"
            result.aligned_at = outcomes[0][1]
            return result
        diffs, idx = outcomes[0]
        result.aligned_at = idx
    else:
        if not capture_complete and len(records) < len(a1):
            result.reason = "采集窗口未覆盖完整 A1（采集被截断）"
            result.aligned_at = 0
            return result
        diffs = _diff_at(a1, list(records), 0,
                         tolerate_newlines=tolerate_newlines,
                         tolerate_padding=tolerate_padding)
        result.aligned_at = 0

    result.differences = diffs
    if not diffs:
        result.verdict = "PASS"
        result.reason = "逐字节一致"
    else:
        result.verdict = "FAIL"
        kinds = ", ".join(sorted({d.kind for d in diffs}))
        result.reason = f"发现 {len(diffs)} 处差异（{kinds}）"
    return result


def _sha256(path: Path | None) -> str:
    if path is None or not path.is_file():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_consistency(
    transport: Any, *, a1: bytes, baudrate: int, channel: str = "CHANnel1",
    bus: int = 1, sync_header: bytes = b"", points: int | None = None,
    output_dir: str | Path, data_bits: int = 8, stop_bits: int = 1,
    parity: str = "N", alignment: str = "sync",
    bus_events: Sequence[ByteRecord] | None = None,
    golden_path: Path | None = None,
    decoder: str = "uart", decoder_params: dict[str, Any] | None = None,
    registry: Any = None,
) -> dict[str, Any]:
    """One command path: capture -> decoder engines -> compare -> report.

    ``decoder`` selects a registered ``WaveformDecoder`` (default ``uart`` so
    legacy callers are unchanged).  The decoder decides how logic levels and
    the scope BUS table become frames; this module keeps the alignment, strict
    comparison and report structure protocol-agnostic (plan3 §6.9).
    """
    from .bus_decode import query_bus_table
    from .consistency_report import write_report, write_result
    from .decoder_api import validate_params_against_schema

    session_dir = Path(output_dir)
    capture = capture_raw(
        transport, channel=channel, baudrate=baudrate,
        points=points, output_dir=session_dir,
    )

    dec = (registry or DEFAULT_REGISTRY).get(decoder)
    caps = dec.capabilities()
    # Merge legacy CLI flags into the decoder's own parameter schema. Explicit
    # decoder_params win; the legacy keys keep their old behaviour.
    supplied = {
        "baudrate": baudrate, "data_bits": data_bits, "stop_bits": stop_bits,
        "parity": parity, "channel": channel, "bus": bus,
        "threshold_v": capture.logic_params.threshold_v,
        **(decoder_params or {}),
    }
    params = validate_params_against_schema(dec.params_schema(), supplied)

    wf = capture.waveform
    t0 = wf.times_s[0] if wf.times_s else 0.0
    dt = wf.preamble.xincrement

    # Engine R: decode the logic levels derived from the same RAW samples.
    r_result = dec.decode_logic(capture.levels, t0, dt, params)
    engine_r = [f.to_byte_record() for f in r_result.frames]

    # Engine S: optional scope firmware decoder, or injected records in tests.
    if bus_events is not None:
        engine_s = list(bus_events)
        engine_s_status = "injected"
    elif CAP_SCOPE_BUS in caps and params.get("bus", 0) > 0:
        try:
            dec.configure_scope(transport, params)
            s_raw = query_bus_table(transport, params.get("bus", 1))
            s_result = dec.parse_bus_table(s_raw, params)
            engine_s = [f.to_byte_record() for f in s_result.frames]
            engine_s_status = "ok" if engine_s else "empty"
        except Exception as exc:  # noqa: BLE001 - engine S is optional
            engine_s = []
            engine_s_status = f"skipped: {type(exc).__name__}: {exc}"
    else:
        engine_s = []
        engine_s_status = "skipped: 解析器不支持 scope_bus 能力"

    agree, disagreement = decode_engines_agree(engine_r, engine_s) if engine_s else (True, "")
    can_compare = CAP_BYTE_COMPARE in caps
    if capture.ok and agree and can_compare:
        compared = compare_bytes(
            a1, engine_r, sync_header=sync_header, alignment=alignment,
            capture_complete=capture.ok,
        )
        verdict, reason = compared.verdict, compared.reason
    else:
        compared = CompareResult(verdict="INCONCLUSIVE")
        reasons = list(capture.reasons)
        if not agree:
            reasons.append(disagreement)
        if not can_compare:
            reasons.append("该协议未提供规范化 A11（byte_compare 能力未声明）")
        if r_result.errors:
            reasons.extend(r_result.errors)
        compared.reason = "；".join(reasons) or "采集条件不满足"
        verdict, reason = compared.verdict, compared.reason

    # Legacy field names/values are preserved byte-for-byte; the decoder block
    # is additive so old result.json consumers keep working (plan3 §6.9.2).
    result: dict[str, Any] = {
        "ok": True,
        "protocol": decoder,
        "session": session_dir.name,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "verdict": verdict,
        "reason": reason,
        "capture": capture.as_dict(),
        "decode": {
            "params": {"baudrate": baudrate, "data_bits": data_bits,
                       "stop_bits": stop_bits, "parity": parity},
            "engine_s": {"status": engine_s_status, "bytes": len(engine_s)},
            "engine_r": {"status": "ok" if not r_result.errors else "error",
                         "bytes": len(engine_r)},
            "engines_agree": agree,
            "disagreement": disagreement,
        },
        "compare": compared.as_dict(),
        "sha256": {
            "golden": _sha256(golden_path),
            "waveform": _sha256(capture.waveform_path),
        },
        "decoder": {
            "name": dec.name, "version": dec.version,
            "description": dec.description,
            "source": (registry or DEFAULT_REGISTRY).source_of(dec.name),
            "capabilities": sorted(caps),
            "params": params,
            "frames": [f.as_dict() for f in r_result.frames],
            "annotations": [a.as_dict() for a in dec.annotations(r_result)],
            "warnings": list(r_result.warnings),
            "errors": list(r_result.errors),
        },
    }
    write_result(session_dir, result)
    write_report(session_dir, result)
    return result
