"""Built-in UART/RS232 decoder adapter (plan3 v3.3 §6.9.2).

This module is a thin shell over the already-tested ``uart_replay`` and
``bus_decode`` helpers.  The legacy function signatures and behaviour stay
untouched; only the ``WaveformDecoder`` surface is new.
"""

from __future__ import annotations

from typing import Any

from .bus_decode import configure_rs232, parse_bus_table as parse_bus_events
from .decoder_api import (
    Annotation,
    CAP_BYTE_COMPARE,
    CAP_SCOPE_BUS,
    DecodedFrame,
    DecoderResult,
    ParamSpec,
    WaveformDecoder,
    validate_params_against_schema,
)
from .uart_replay import ByteRecord, bus_events_to_records, decode_uart_records


def records_to_frames(records: list[ByteRecord], *, protocol: str = "uart",
                      engine: str = "R", params: dict[str, Any] | None = None,
                      errors: list[str] | None = None) -> DecoderResult:
    """Convert legacy ``ByteRecord`` objects to the unified decoder result."""
    frames: list[DecodedFrame] = []
    for rec in records:
        bits = tuple(b.value for b in rec.bits)
        fields: dict[str, Any] = {
            "data_bits": len(bits),
            "bit_times_s": [b.t_s for b in rec.bits],
        }
        frames.append(DecodedFrame(
            index=rec.index, protocol=protocol, kind="byte",
            start_s=rec.t_start_s, end_s=rec.t_end_s,
            value=rec.value & 0xFF, status=rec.status,
            bits=bits, fields=fields, legacy=rec,
        ))
    return DecoderResult(
        frames=frames, params=dict(params or {}), engine=engine,
        warnings=[] if all(f.status == "ok" for f in frames) else ["存在错误帧"],
        errors=list(errors or []),
    )


class UartDecoder:
    """Built-in UART decoder — wraps the existing engines without changing them."""

    name = "uart"
    version = "1.0.0"
    description = "UART / RS232（双引擎：逻辑电平回放 + 示波器 BUS 解码）"

    _SCHEMA = [
        ParamSpec("baudrate", "波特率", "int", 115200, minimum=1,
                  help="每秒位数，需采样率 ≥ 16×波特率"),
        ParamSpec("data_bits", "数据位", "int", 8, minimum=5, maximum=9),
        ParamSpec("stop_bits", "停止位", "int", 1, minimum=1, maximum=2),
        ParamSpec("parity", "校验", "enum", "N", ("N", "EVEN", "ODD")),
        ParamSpec("invert", "电平反转", "bool", False),
        ParamSpec("channel", "示波器通道", "str", "CHANnel1"),
        ParamSpec("bus", "示波器 BUS 索引", "int", 1, minimum=0, maximum=8,
                  help="0 表示关闭引擎 S"),
        ParamSpec("threshold_v", "比较阈值 (V)", "float", 1.65),
    ]

    def capabilities(self) -> set[str]:
        return {CAP_SCOPE_BUS, CAP_BYTE_COMPARE}

    def params_schema(self) -> list[ParamSpec]:
        return list(self._SCHEMA)

    def validate_params(self, params: dict[str, Any]) -> dict[str, Any]:
        return validate_params_against_schema(self._SCHEMA, params)

    def decode_logic(self, levels: list[int], t0_s: float, dt_s: float,
                     params: dict[str, Any]) -> DecoderResult:
        p = self.validate_params(params)
        try:
            records = decode_uart_records(
                list(levels), t0_s, dt_s, p["baudrate"], 0.5,
                data_bits=p["data_bits"], stop_bits=p["stop_bits"],
                parity=p["parity"], invert=p["invert"],
            )
        except Exception as exc:  # noqa: BLE001 - surface as DecoderResult.errors
            return DecoderResult(params=p, engine="R", errors=[f"{type(exc).__name__}: {exc}"])
        return records_to_frames(records, params=p, engine="R")

    def annotations(self, result: DecoderResult) -> list[Annotation]:
        out: list[Annotation] = []
        severity = {"ok": "info", "framing_error": "danger", "parity_error": "danger"}
        for frame in result.frames:
            color_kind = "error" if frame.status != "ok" else "data"
            out.append(Annotation(
                start_s=frame.start_s, end_s=frame.end_s,
                label=f"{frame.index}:{frame.value:02X}" if isinstance(frame.value, int)
                      else f"{frame.index}:{frame.value!r}",
                kind=color_kind, severity=severity.get(frame.status, "warning"),
            ))
        return out

    # ---- CAP_SCOPE_BUS -------------------------------------------------
    def configure_scope(self, scope: Any, params: dict[str, Any]) -> list[str]:
        p = self.validate_params(params)
        return configure_rs232(
            scope, bus=p.get("bus", 1), channel=p["channel"],
            baudrate=p["baudrate"], threshold_v=p["threshold_v"],
            data_bits=p["data_bits"], stop_bits=p["stop_bits"], parity=p["parity"],
        )

    def parse_bus_table(self, raw: bytes, params: dict[str, Any]) -> DecoderResult:
        p = self.validate_params(params)
        events = parse_bus_events(raw)
        records = bus_events_to_records(events, baudrate=p["baudrate"])
        return records_to_frames(records, protocol="uart", engine="S", params=p)

    # ---- CAP_BYTE_COMPARE ---------------------------------------------
    def canonical_bytes(self, result: DecoderResult) -> bytes:
        out = bytearray()
        for frame in result.frames:
            if frame.status != "ok":
                continue
            if isinstance(frame.value, int):
                out.append(frame.value & 0xFF)
            elif isinstance(frame.value, bytes):
                out.extend(frame.value)
        return bytes(out)


def create_decoder() -> UartDecoder:
    """Entry-point-compatible factory."""
    return UartDecoder()
