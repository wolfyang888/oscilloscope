"""Modbus RTU over UART — third-party decoder plugin example (plan3 §8.8).

This decoder demonstrates stacking: it reuses the built-in UART byte replay,
then groups bytes into Modbus RTU frames (address + function + data + CRC16)
and validates the CRC.  No main-flow code needs to change to add it.

Register via one of:

* local directory: point ``[decode].plugin_dirs`` at the folder containing
  ``decoder.toml`` and add ``modbus_rtu`` to ``enabled_plugins``;
* installed package: ``pip install -e examples/decoders`` — the entry point
  ``dho_capture.decoders`` exposes ``create_decoder``.
"""

from __future__ import annotations

from typing import Any

from dho_capture.decoder_api import (
    Annotation,
    CAP_BYTE_COMPARE,
    CAP_CUSTOM_REPORT,
    CAP_STACKED,
    DecodedFrame,
    DecoderResult,
    ParamSpec,
    validate_params_against_schema,
)
from dho_capture.uart_decoder import UartDecoder

_MODBUS_FUNCS = {
    0x01: "读线圈", 0x02: "读离散输入", 0x03: "读保持寄存器",
    0x04: "读输入寄存器", 0x05: "写单线圈", 0x06: "写单寄存器",
    0x0F: "写多线圈", 0x10: "写多寄存器",
}


def _crc16(data: bytes) -> int:
    """Modbus CRC-16 (poly 0xA001, init 0xFFFF)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc & 0xFFFF


class ModbusRtuDecoder:
    """Example third-party decoder: Modbus RTU frames carried over UART."""

    name = "modbus_rtu"
    version = "1.0.0"
    description = "Modbus RTU（UART 之上，含 CRC16 校验）— 第三方插件示例"

    _SCHEMA = [
        ParamSpec("baudrate", "波特率", "int", 9600, minimum=1,
                  help="Modbus RTU 常用 9600 / 19200"),
        ParamSpec("data_bits", "数据位", "int", 8, minimum=5, maximum=9),
        ParamSpec("stop_bits", "停止位", "int", 1, minimum=1, maximum=2),
        ParamSpec("parity", "校验", "enum", "N", ("N", "EVEN", "ODD")),
    ]
    _UART = UartDecoder()

    def capabilities(self) -> set[str]:
        return {CAP_BYTE_COMPARE, CAP_STACKED, CAP_CUSTOM_REPORT}

    def params_schema(self) -> list[ParamSpec]:
        return list(self._SCHEMA)

    def validate_params(self, params: dict[str, Any]) -> dict[str, Any]:
        return validate_params_against_schema(self._SCHEMA, params)

    def decode_logic(self, levels: list[int], t0_s: float, dt_s: float,
                     params: dict[str, Any]) -> DecoderResult:
        p = self.validate_params(params)
        uart = self._UART.decode_logic(
            levels, t0_s, dt_s,
            {"baudrate": p["baudrate"], "data_bits": p["data_bits"],
             "stop_bits": p["stop_bits"], "parity": p["parity"],
             "invert": False, "channel": "", "bus": 0, "threshold_v": 0.5},
        )
        if uart.errors:
            return DecoderResult(params=p, engine="R", errors=uart.errors)

        raw = bytes(f.value & 0xFF for f in uart.frames
                    if isinstance(f.value, int) and f.status == "ok")
        frames, errors = self._parse_frames(raw, uart.frames)
        anns: list[Annotation] = []
        for fr in frames:
            anns.append(Annotation(
                start_s=fr.start_s, end_s=fr.end_s,
                label=f"{fr.fields.get('func_name', 'RTU')} " +
                      (fr.value.hex().upper() if isinstance(fr.value, bytes) else ""),
                kind=fr.kind,
                severity="danger" if fr.status != "ok" else "info",
            ))
        result = DecoderResult(frames=frames, annotations=anns, params=p, engine="R",
                               errors=errors)
        return result

    def _parse_frames(self, raw: bytes, byte_frames: list[DecodedFrame]):
        """Group UART bytes into Modbus RTU frames and check CRC."""
        out: list[DecodedFrame] = []
        errors: list[str] = []
        i = 0
        idx = 0
        while i + 4 <= len(raw):
            addr = raw[i]
            func = raw[i + 1]
            if func & 0x80:
                count = 3  # exception response: addr func code crc(2)
            elif func in (0x01, 0x02, 0x03, 0x04):
                if i + 5 > len(raw):
                    break
                # addr + func + bytecount + N data bytes + crc(2) = 5 + N
                count = 5 + raw[i + 2]
            elif func in (0x05, 0x06):
                count = 6
            elif func in (0x0F, 0x10):
                if i + 6 > len(raw):
                    break
                count = 6 + raw[i + 5]  # + register/data byte count
            else:
                i += 1
                continue
            chunk = raw[i:i + count]
            if len(chunk) < count:
                break
            payload = chunk[:-2]
            crc_recv = int.from_bytes(chunk[-2:], "little")
            crc_ok = _crc16(payload) == crc_recv
            t0 = byte_frames[min(i, len(byte_frames) - 1)].start_s if byte_frames else 0.0
            t1 = byte_frames[min(i + count - 1, len(byte_frames) - 1)].end_s if byte_frames else 0.0
            children = tuple(
                DecodedFrame(index=k, protocol="uart", kind="byte",
                             start_s=byte_frames[min(i + k, len(byte_frames) - 1)].start_s
                             if byte_frames else 0.0,
                             end_s=byte_frames[min(i + k, len(byte_frames) - 1)].end_s
                             if byte_frames else 0.0,
                             value=raw[i + k])
                for k in range(min(count, len(byte_frames) - i)) if byte_frames
            )
            out.append(DecodedFrame(
                index=idx, protocol="modbus_rtu", kind="frame",
                start_s=t0, end_s=t1, value=payload,
                status="ok" if crc_ok else "crc_error",
                fields={
                    "slave_addr": addr, "function": func,
                    "func_name": _MODBUS_FUNCS.get(func, f"0x{func:02X}"),
                    "crc_received": crc_recv, "crc_calculated": _crc16(payload),
                },
                children=children,
            ))
            if not crc_ok:
                errors.append(f"帧 {idx} CRC 校验失败")
            idx += 1
            i += count
        return out, errors

    def annotations(self, result: DecoderResult) -> list[Annotation]:
        return list(result.annotations)

    def canonical_bytes(self, result: DecoderResult) -> bytes:
        """Normalized A11: concatenated Modbus payloads (excluding CRC)."""
        out = bytearray()
        for fr in result.frames:
            if fr.status == "ok" and isinstance(fr.value, bytes):
                out.extend(fr.value)
        return bytes(out)

    def children_of(self, frame: DecodedFrame) -> list[DecodedFrame]:
        return list(frame.children)

    def render_summary(self, result: DecoderResult) -> dict[str, Any]:
        funcs: dict[str, int] = {}
        for fr in result.frames:
            name = str(fr.fields.get("func_name", "?"))
            funcs[name] = funcs.get(name, 0) + 1
        return {"frame_count": len(result.frames), "functions": funcs,
                "error_count": sum(1 for f in result.frames if f.status != "ok")}


def create_decoder() -> ModbusRtuDecoder:
    """Entry-point factory (``dho_capture.decoders`` group)."""
    return ModbusRtuDecoder()
