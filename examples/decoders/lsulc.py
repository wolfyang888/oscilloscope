"""LSULC 1IN2 解码器插件（依据 LSULC.c / LSULC.h 的 DecodeCapData 状态机）。

固件里的捕获缓冲区保存的是*交替的高低电平宽度*（单位：定时器 tick）。
1IN2 编码中每个字节由 4 个 PWM 周期组成，每个周期编码 2 bit（低位在前）：

    high = PulseTime                       （双沿编码时 high = PulseTime + code*interval）
    low  = Data0Time + code * CodeInterval
    period = high + low

本插件把波形逻辑电平还原成宽度序列，再按固件的 2*SOF、EOF、容差 ±Delta 规则
切帧，最后按 ``tempValue |= j << (2*k)`` 还原字节并做累加和校验。

注意：固件配置表里的 SOFTime/Data0Time/EOFTime 是完整周期（含高脉冲），
高电平基准才是 PulseTime。DHO924S 真实采集（156.25 MSa/s，200K 档，
13.56 MHz 定时器）实测：SOF 完整周期 282 tick、2×SOF 为 564 tick、
EOF 完整周期 402 tick、码元间隔 30 tick，与下表 200K 行逐项吻合。
定时器时钟默认 13.56 MHz（LSULC.h 的注释基准），如果现场固件被配置成
其他捕获时钟，可通过 ``timer_hz`` 参数修正。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from dho_capture.decoder_api import (
    Annotation,
    CAP_BYTE_COMPARE,
    CAP_CUSTOM_REPORT,
    DecodedFrame,
    DecoderResult,
    ParamSpec,
    validate_params_against_schema,
)

# LSULC.c: LSULC_PPS_TABLE + LSULC_1IN2_*；时间单位均为 13.56 MHz tick。
_PPS_TABLE: dict[str, dict[str, int]] = {
    "60K":  {"pulse": 306, "interval": 95, "sof_low": 902, "eof_low": 1286, "delta": 48, "hwtest": 32},
    "100K": {"pulse": 192, "interval": 60, "sof_low": 564, "eof_low": 804,  "delta": 30, "hwtest": 20},
    "200K": {"pulse": 96,  "interval": 30, "sof_low": 282, "eof_low": 402,  "delta": 15, "hwtest": 10},
    "300K": {"pulse": 64,  "interval": 20, "sof_low": 188, "eof_low": 268,  "delta": 10, "hwtest": 7},
    "400K": {"pulse": 48,  "interval": 15, "sof_low": 141, "eof_low": 201,  "delta": 7,  "hwtest": 5},
}
_PPS_NAMES = ("auto", "60K", "100K", "200K", "300K", "400K")
_MIN_WIDTH = 30    # LSULC_MIN_LEVEL
_MAX_WIDTH = 2100  # LSULC_MAX_LEVEL
_SOF_TOL = 30      # N15693DecodeIRQ: abs(2*SOF_Pulse1 - PosPulse) < 30


@dataclass(frozen=True)
class _Pulse:
    width: int
    start: float
    end: float


@dataclass(frozen=True)
class _Pair:
    high: _Pulse
    low: _Pulse

    @property
    def period(self) -> int:
        return self.high.width + self.low.width

    @property
    def start(self) -> float:
        return self.high.start

    @property
    def end(self) -> float:
        return self.low.end


def _pps_config(pps: str, sof_period: int | None = None) -> tuple[str, dict[str, int]]:
    """Resolve auto PPS from a detected 2xSOF *full period*."""
    if pps != "auto":
        return pps, _PPS_TABLE[pps]
    if sof_period is None:
        return "200K", _PPS_TABLE["200K"]
    best_name = "200K"
    best_err = abs(sof_period - 2 * _PPS_TABLE["200K"]["sof_low"])
    for name, cfg in _PPS_TABLE.items():
        expected = 2 * cfg["sof_low"]
        err = abs(sof_period - expected)
        if err < best_err:
            best_name, best_err = name, err
    return best_name, _PPS_TABLE[best_name]


def _pulses_from_levels(levels: list[int], t0: float, dt: float,
                        timer_hz: float) -> list[_Pulse]:
    """Convert logic samples into firmware-style alternating edge widths."""
    if not levels:
        return []
    runs: list[tuple[int, int, int]] = []
    start = 0
    current = levels[0]
    for i in range(1, len(levels) + 1):
        if i == len(levels) or levels[i] != current:
            runs.append((current, start, i))
            start = i
            if i < len(levels):
                current = levels[i]

    out: list[_Pulse] = []
    scan = 0
    while scan < len(runs):
        # 固件从第一次高电平捕获开始记录 N1BitBuf。
        if runs[scan][0] != 1:
            scan += 1
            continue
        cursor = scan
        while cursor < len(runs):
            _, first, last = runs[cursor]
            width = int(round((last - first) * dt * timer_hz))
            if not (_MIN_WIDTH <= width <= _MAX_WIDTH):
                break  # 固件在这里 N15693DecodeInit()，等待下一次高沿重新开始
            out.append(_Pulse(width, t0 + first * dt, t0 + last * dt))
            cursor += 1
        scan = max(cursor, scan + 1)
    return out


def _pairs(pulses: list[_Pulse]) -> list[_Pair]:
    return [_Pair(pulses[i], pulses[i + 1]) for i in range(0, len(pulses) - 1, 2)]


def _find_sof(pairs: list[_Pair], tol: int) -> tuple[int, int, int] | None:
    """Return (pair_index, sof_period, preceding_high_width)."""
    if len(pairs) < 2:
        return None
    first = pairs[0].period
    for i in range(1, len(pairs)):
        period = pairs[i].period
        if abs(2 * first - period) <= tol:
            return i, period, pairs[i - 1].high.width
        first = period
    return None


def _best_base(widths: list[int], candidates: list[int], interval: int,
               delta: int) -> int:
    """Pick the base that explains most observed widths (equal widths -> first)."""
    scored: list[tuple[int, int]] = []
    for rank, base in enumerate(candidates):
        good = 0
        for width in widths:
            if any(abs(width - (base + interval * j)) <= delta for j in range(4)):
                good += 1
        scored.append((good, -rank))
    best_good, best_rank = max(scored)
    return candidates[-best_rank]


def _symbol(value: int, base: int, interval: int, delta: int) -> tuple[int, int, bool]:
    j, err = min(
        ((j, abs(value - (base + interval * j))) for j in range(4)),
        key=lambda item: item[1],
    )
    return j, err, err <= delta


class LsulcDecoder:
    """LSULC 1IN2 / 双沿 PWM 解码器（插件名 ``lsulc``）。"""

    name = "lsulc"
    version = "1.1.1"
    description = "LSULC 1IN2 PWM（SOF/EOF + 2bit 码元 + 累加和校验）"

    _SCHEMA = [
        ParamSpec("pps", "PPS 档位", "enum", "auto", _PPS_NAMES,
                  help="auto 根据 SOF 周期识别；也可固定为 60K/100K/200K/300K/400K"),
        ParamSpec("timer_hz", "捕获定时器时钟(Hz)", "float", 13_560_000.0,
                  minimum=1_000_000.0, maximum=100_000_000.0,
                  help="LSULC.h 注释按 13.56MHz 换算 tick"),
        ParamSpec("sof_tol", "SOF 倍周期容差(tick)", "int", _SOF_TOL,
                  minimum=1, maximum=200),
        ParamSpec("skip_sof_pairs", "跳过的额外 SOF 周期数", "int", 0,
                  minimum=0, maximum=16,
                  help="若帧头有多个相同 SOF 周期，可设置跳过数量"),
    ]

    def capabilities(self) -> set[str]:
        return {CAP_BYTE_COMPARE, CAP_CUSTOM_REPORT}

    def params_schema(self) -> list[ParamSpec]:
        return list(self._SCHEMA)

    def validate_params(self, params: dict[str, Any]) -> dict[str, Any]:
        return validate_params_against_schema(self._SCHEMA, params)

    def decode_logic(self, levels: list[int], t0_s: float, dt_s: float,
                     params: dict[str, Any]) -> DecoderResult:
        p = self.validate_params(params)
        result = DecoderResult(params=dict(p), engine="R")

        anns: list[Annotation] = []
        t_end_s = t0_s + len(levels) * dt_s
        # 采样率太低：整窗红色标注 + 告警，避免用户误以为波形里没有帧。
        if dt_s > 0.5e-6:
            result.warnings.append(
                f"采样间隔 {dt_s * 1e6:.2f}us 大于 0.5us；LSULC 的 1 tick 容差约 "
                f"{15 / p['timer_hz'] * 1e6:.2f}us，该波形无法可靠解码"
            )
            anns.append(Annotation(
                start_s=t0_s, end_s=t_end_s,
                label=f"✗ 采样率不足({dt_s * 1e6:.0f}us>0.5us)",
                kind="error", severity="danger",
            ))
        if not levels:
            result.errors.append("波形为空")
            result.annotations = anns
            return result

        pulses = _pulses_from_levels(levels, t0_s, dt_s, p["timer_hz"])
        pairs = _pairs(pulses)
        frames: list[DecodedFrame] = []
        errors: list[str] = []
        warnings: list[str] = []
        symbol_errors = 0
        scan = 0
        packet_index = 0
        frame_index = 0

        while scan < len(pairs) - 1:
            sof = _find_sof(pairs[scan:], int(p["sof_tol"]))
            if sof is None:
                break
            sof_rel, sof_period, _ = sof
            sof_abs = scan + sof_rel
            pps_name, cfg = _pps_config(str(p["pps"]), sof_period)
            interval = cfg["interval"]
            delta = cfg["delta"]
            period_base = cfg["sof_low"]
            eof_period = cfg["eof_low"]
            data_start = sof_abs + 1 + int(p["skip_sof_pairs"])
            if data_start >= len(pairs):
                break

            data_pairs: list[_Pair] = []
            eof_pair: _Pair | None = None
            illegal_at: int | None = None
            cursor = data_start
            while cursor < len(pairs):
                period = pairs[cursor].period
                if abs(period - eof_period) <= delta:
                    eof_pair = pairs[cursor]
                    break
                if not (period_base - delta <= period <= period_base + interval * 3 + delta):
                    illegal_at = cursor
                    break
                data_pairs.append(pairs[cursor])
                cursor += 1

            # 只要收集到码元对就尝试解字节；即使缺 EOF/校验失败，也把能解出的
            # 字节标出来（绿色），再用红色整帧标注说明"缺啥"。
            byte_values: list[int] = []
            byte_spans: list[tuple[float, float]] = []
            if data_pairs:
                high_widths = [pair.high.width for pair in data_pairs[:16]]
                sof_high = pairs[sof_abs - 1].high.width if sof_abs > 0 else pairs[0].high.width
                half_base = _best_base(
                    high_widths,
                    [cfg["pulse"], min(high_widths), sof_high],
                    interval,
                    delta,
                )
                for group in range(0, len(data_pairs) - 1, 2):
                    left, right = data_pairs[group], data_pairs[group + 1]
                    bitcaps = [left.period, right.period, left.high.width, right.high.width]
                    bases = [period_base, period_base, half_base, half_base]
                    value = 0
                    for k, (observed, base) in enumerate(zip(bitcaps, bases)):
                        symbol, err, ok = _symbol(observed, base, interval, delta)
                        if not ok:
                            symbol_errors += 1
                        value |= symbol << (2 * k)
                    byte_values.append(value)
                    byte_spans.append((left.start, right.end))
                if len(data_pairs) % 2:
                    warnings.append(f"帧 {packet_index} 丢弃了末尾不成对的 1 个码元周期")
                    anns.append(Annotation(
                        start_s=data_pairs[-1].start, end_s=data_pairs[-1].end,
                        label="✗ 末尾码元不成对", kind="error", severity="danger",
                    ))

            # SOF / EOF 结构标注。缺 EOF 时用红标注顶到已解字节末尾。
            anns.append(Annotation(
                start_s=pairs[sof_abs].start, end_s=pairs[sof_abs].end,
                label="SOF", kind="start",
            ))
            if eof_pair is not None:
                anns.append(Annotation(
                    start_s=eof_pair.start, end_s=eof_pair.end,
                    label="EOF", kind="stop",
                ))
                frame_end = eof_pair.end
            else:
                frame_end = byte_spans[-1][1] if byte_spans else pairs[sof_abs].end
                anns.append(Annotation(
                    start_s=frame_end, end_s=frame_end,
                    label="✗ 缺EOF", kind="error", severity="danger",
                ))
                warnings.append(
                    f"帧 {packet_index} 未找到 EOF（PPS={pps_name}），跳过 {illegal_at or data_start} 号周期"
                )

            if len(byte_values) >= 2:
                payload = bytes(byte_values[:-1])
                checksum = byte_values[-1]
                calculated = sum(payload) & 0xFF
                checksum_ok = calculated == checksum
                payload_hex = payload.hex(' ').upper()
                # 整帧结果标注：成功绿色 "✓ payload"，失败红色说明缺啥
                anns.append(Annotation(
                    start_s=pairs[sof_abs].start, end_s=frame_end,
                    label=(f"✓ {payload_hex}" if checksum_ok
                           else f"✗ 校验错 算{calculated:02X}收{checksum:02X}"),
                    kind="frame",
                    severity="info" if checksum_ok else "danger",
                ))
                for i, value in enumerate(byte_values):
                    role = "checksum" if i == len(byte_values) - 1 else "payload"
                    # 字节标注带序号前缀，避免把值误读成字节序号：
                    # B1:12 = 第1个载荷字节值 0x12；CK:✓ = 校验通过。
                    if role == "payload":
                        ann_label, ann_kind, ann_sev = f"B{i + 1}:{value:02X}", "data", "info"
                    else:
                        ann_label = "CK:✓" if checksum_ok else f"CK:✗{value:02X}"
                        ann_kind = "crc"
                        ann_sev = "info" if checksum_ok else "danger"
                    anns.append(Annotation(
                        start_s=byte_spans[i][0], end_s=byte_spans[i][1],
                        label=ann_label, kind=ann_kind, severity=ann_sev,
                    ))
                    frames.append(DecodedFrame(
                        index=frame_index, protocol="lsulc", kind="byte",
                        start_s=byte_spans[i][0], end_s=byte_spans[i][1],
                        value=value,
                        status="ok" if (role == "payload" or checksum_ok) else "checksum_error",
                        fields={
                            "role": role,
                            "packet": packet_index,
                            "pps": pps_name,
                            "checksum_calculated": calculated,
                            "checksum_received": checksum,
                        },
                    ))
                    frame_index += 1
                if not checksum_ok:
                    errors.append(
                        f"帧 {packet_index} 累加和错误: 计算 {calculated:02X}, 接收 {checksum:02X}"
                    )
            else:
                # 字节不足：红色整帧标注，同时保留已解出的字节
                errors.append(f"帧 {packet_index} 数据字节不足 2 个（无校验字节）")
                anns.append(Annotation(
                    start_s=pairs[sof_abs].start, end_s=frame_end,
                    label=f"✗ 字节不足({len(byte_values)}字节)",
                    kind="error", severity="danger",
                ))
                for i, value in enumerate(byte_values):
                    anns.append(Annotation(
                        start_s=byte_spans[i][0], end_s=byte_spans[i][1],
                        label=f"B{i + 1}:{value:02X}", kind="data",
                    ))
            packet_index += 1

            scan = (eof_pair and pairs.index(eof_pair) + 1) or (illegal_at or data_start) + 1

        if symbol_errors:
            warnings.append(f"共 {symbol_errors} 个码元超出 ±Delta 容差，已按最近电平解码")
        if packet_index == 0 and not errors:
            warnings.append("未检测到完整的 LSULC SOF/EOF 帧")
            anns.append(Annotation(
                start_s=t0_s, end_s=t_end_s,
                label="✗ 未检出SOF(无完整帧)", kind="error", severity="danger",
            ))

        result.frames = frames
        result.annotations = anns
        result.errors = errors
        result.warnings = result.warnings + warnings
        result.params["pps_detected"] = _pps_config(
            str(p["pps"]), _find_sof(pairs, int(p["sof_tol"]))[1]
            if _find_sof(pairs, int(p["sof_tol"])) else None
        )[0]
        return result

    def annotations(self, result: DecoderResult) -> list[Annotation]:
        return list(result.annotations)

    def canonical_bytes(self, result: DecoderResult) -> bytes:
        """A11: payload bytes only (checksum byte removed)."""
        return bytes(
            int(f.value) & 0xFF
            for f in result.frames
            if f.fields.get("role") == "payload" and f.status == "ok"
        )

    def render_summary(self, result: DecoderResult) -> dict[str, Any]:
        checksum_frames = [f for f in result.frames if f.fields.get("role") == "checksum"]
        return {
            "packet_count": len(checksum_frames),
            "byte_count": len(result.frames),
            "checksum_error_count": sum(
                1 for f in checksum_frames if f.status != "ok"
            ),
            "pps": result.params.get("pps_detected", "?"),
        }


def create_decoder() -> LsulcDecoder:
    """Factory for ``decoder.toml`` and the ``dho_capture.decoders`` entry point."""
    return LsulcDecoder()
