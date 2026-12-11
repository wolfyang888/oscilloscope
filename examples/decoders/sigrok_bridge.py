"""sigrok bridge — third-party decoder plugin (plan3 v3.3 route D).

This decoder does NOT import libsigrokdecode.  It converts the logic levels
supplied by the main flow into a temporary VCD, runs ``sigrok-cli`` as a
separate process, and parses its annotation output back into the project's
``DecodedFrame`` / ``Annotation`` types.  The C runtime stays outside our
process, so there is no GPL linking and no Python-version coupling.

Design notes
------------
* VCD timescale is derived from ``dt_s`` (the real sample interval) with a
  capped ``samples_per_tick`` ratio, so UART bit widths are not distorted.
* ``sigrok-cli`` is resolved at decode time, not at import time.  If it is
  missing the decoder still registers (it stays visible in the Web selector)
  and returns an explicit, actionable error instead of crashing the service.
* Output is bounded (line count, byte count, timeout) so a bad decoder or a
  huge capture cannot hang the HTTP worker.

Register like the other example plugins: local ``decoder.toml`` directory or
the ``dho_capture.decoders`` entry point group.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from dho_capture.decoder_api import (
    Annotation,
    CAP_CUSTOM_REPORT,
    DecodedFrame,
    DecoderResult,
    ParamSpec,
    validate_params_against_schema,
)

# sigrok-cli annotation lines look like:
#   1104-1938 uart-1: 52
#   2048-2100 i2c-1: Address 0x50 write
_ANNOT_RE = re.compile(
    r"^\s*(\d+)\s*-\s*(\d+)\s+([^\s:]+)\s*:\s*(.+?)\s*$"
)
_ERR_WORDS = ("error", "framing", "parity", "crc", "invalid", "nack", "fail")


def build_vcd(levels: list[int], dt_s: float, *, signal: str = "RX",
              samples_per_tick: int = 10) -> tuple[str, float]:
    """Build a VCD whose time axis matches ``dt_s``.

    Returns ``(vcd_text, seconds_per_tick)``.  sigrok derives its sample rate
    from the VCD ``$timescale``, so we pick a tick small enough that one real
    sample spans at most ``samples_per_tick`` ticks.  Every real sample then
    occupies an exact integer number of ticks, which keeps UART/I2C bit
    widths correct.
    """
    if not levels:
        raise ValueError("逻辑电平为空，无法生成 VCD")
    if dt_s <= 0:
        raise ValueError("采样间隔 dt 必须为正数")

    # (seconds, multiplier, VCD unit).  VCD syntax is "$timescale N unit",
    # so 10ns must be emitted as "10 ns", never "1 10ns".
    units = (
        (1e-15, 1, "fs"), (1e-12, 1, "ps"), (1e-11, 10, "ps"),
        (1e-10, 100, "ps"), (1e-9, 1, "ns"), (1e-8, 10, "ns"),
        (1e-7, 100, "ns"), (1e-6, 1, "us"), (1e-5, 10, "us"),
        (1e-4, 100, "us"), (1e-3, 1, "ms"), (1e-2, 10, "ms"),
        (1e-1, 100, "ms"), (1.0, 1, "s"),
    )
    # Pick the finest tick that still keeps one real sample within
    # ``samples_per_tick`` ticks: tick >= dt / samples_per_tick.
    tick_s, mult, tick_name = 1e-9, 1, "ns"
    floor_tick = dt_s / samples_per_tick
    for value, multiplier, name in units:
        if value >= floor_tick:
            tick_s, mult, tick_name = value, multiplier, name
            break

    ticks_per_sample = max(1, int(round(dt_s / tick_s)))
    lines = [
        "$date today $end",
        "$version dho_capture sigrok bridge $end",
        f"$timescale {mult} {tick_name} $end",
        "$scope module logic $end",
        f"$var wire 1 ! {signal} $end",
        "$upscope $end",
        "$enddefinitions $end",
        "#0",
        f"{int(bool(levels[0]))}!",
    ]
    prev = int(bool(levels[0]))
    for i, level in enumerate(levels[1:], start=1):
        value = int(bool(level))
        stamp = i * ticks_per_sample
        if value != prev:
            lines.append(f"#{stamp}")
            lines.append(f"{value}!")
            prev = value
    lines.append(f"#{(len(levels) - 1) * ticks_per_sample}")
    return "\n".join(lines) + "\n", tick_s


def parse_sigrok_output(text: str, *, t0_s: float, tick_s: float,
                        protocol: str) -> list[DecodedFrame]:
    """Turn ``start-end pd: text`` annotation lines into frames."""
    frames: list[DecodedFrame] = []
    for line in (text or "").splitlines():
        m = _ANNOT_RE.match(line)
        if not m:
            continue
        start_sample, end_sample = int(m.group(1)), int(m.group(2))
        pd_name, label = m.group(3), m.group(4).strip()
        if end_sample < start_sample:
            end_sample = start_sample
        low = label.lower()
        status = "error" if any(word in low for word in _ERR_WORDS) else "ok"
        frames.append(DecodedFrame(
            index=len(frames), protocol=f"sigrok:{pd_name}", kind="event",
            start_s=t0_s + start_sample * tick_s,
            end_s=t0_s + end_sample * tick_s,
            value=label[:200], status=status,
            fields={"decoder": pd_name, "signal": protocol, "raw": label},
        ))
    return frames


class SigrokBridgeDecoder:
    """Wrap sigrok-cli as a WaveformDecoder (route D)."""

    name = "sigrok_bridge"
    version = "1.0.0"
    description = "sigrok 解码器桥接（子进程调用 sigrok-cli，支持 I2C/SPI/CAN 等 131 种协议）"

    _SCHEMA = [
        ParamSpec("protocol", "sigrok 协议", "str", "uart",
                  help="sigrok 解码器 id，如 uart / i2c / spi / can；可用 sigrok-cli -L 查询"),
        ParamSpec("cli", "sigrok-cli 路径", "str", "sigrok-cli",
                  help="可执行文件绝对路径，或 PATH 中的名字"),
        ParamSpec("signal", "VCD 信号名", "str", "RX",
                  help="写入 VCD 的逻辑通道名，需和解码器通道映射一致"),
        ParamSpec("options", "解码器选项", "str", "baudrate=115200",
                  help="附加到 -P 的冒号分隔选项，如 baudrate=9600:rx=RX"),
        ParamSpec("annotations", "注解选择", "str", "",
                  help="可选 -A 参数，如 uart=rx-data；留空输出全部注解"),
        ParamSpec("timeout_s", "超时（秒）", "int", 30, minimum=1, maximum=600),
        ParamSpec("max_lines", "输出行数上限", "int", 2000, minimum=10, maximum=100000),
        ParamSpec("samples_per_tick", "每采样刻度数", "int", 10, minimum=1, maximum=1000,
                  help="VCD 时间精度；越小越精确但文件越大"),
    ]

    def capabilities(self) -> set[str]:
        # Deliberately no byte_compare: sigrok annotation text is display
        # oriented, not a lossless canonical byte stream for A1/A11.
        return {CAP_CUSTOM_REPORT}

    def params_schema(self) -> list[ParamSpec]:
        return list(self._SCHEMA)

    def validate_params(self, params: dict[str, Any]) -> dict[str, Any]:
        return validate_params_against_schema(self._SCHEMA, params)

    def decode_logic(self, levels: list[int], t0_s: float, dt_s: float,
                     params: dict[str, Any]) -> DecoderResult:
        p = self.validate_params(params)
        cli, prefix = self._resolve_cli(p["cli"])
        if not cli:
            return DecoderResult(
                params=p, engine="G",
                warnings=["sigrok-cli 未安装；桥接插件保持可用但不产出解码结果"],
                errors=[f"找不到 sigrok-cli（{p['cli']!r}）。请安装 sigrok-cli 并在参数中给出绝对路径，"
                        "或在 [decode].enabled_plugins 中移除 sigrok_bridge。"],
            )
        try:
            vcd_text, tick_s = build_vcd(
                levels, dt_s, signal=p["signal"],
                samples_per_tick=p["samples_per_tick"],
            )
        except ValueError as exc:
            return DecoderResult(params=p, engine="G", errors=[str(exc)])

        spec = p["protocol"].strip()
        if not spec:
            return DecoderResult(params=p, engine="G", errors=["sigrok 协议不能为空"])
        if p["options"]:
            spec = f"{spec}:{p['options']}"

        cmd = [cli, *prefix, "-I", "vcd", "-P", spec]
        if p["annotations"]:
            cmd += ["-A", p["annotations"]]

        try:
            stdout, stderr = self._run_cli(cmd, vcd_text, p)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            return DecoderResult(params=p, engine="G",
                                 errors=[f"sigrok-cli 执行失败：{type(exc).__name__}: {exc}"])

        frames = parse_sigrok_output(
            stdout, t0_s=t0_s, tick_s=tick_s, protocol=p["protocol"],
        )
        anns = [
            Annotation(
                start_s=f.start_s, end_s=f.end_s,
                label=str(f.value), kind=str(f.fields.get("decoder", "sigrok")),
                severity="danger" if f.status == "error" else "info",
            )
            for f in frames
        ]
        warnings: list[str] = []
        if not frames:
            warnings.append("sigrok-cli 未产出注解；检查协议/通道映射/波特率是否匹配")
        if stderr.strip():
            warnings.append(f"sigrok-cli stderr: {stderr.strip()[:400]}")
        return DecoderResult(frames=frames, annotations=anns, params=p,
                             engine="G", warnings=warnings)

    @staticmethod
    def _resolve_cli(configured: str) -> tuple[str, list[str]]:
        """Resolve ``cli`` into (executable, prefix args).

        Supports a bare name/path as well as a wrapper such as
        ``"C:/python/python.exe C:/tools/sigrok_wrapper.py"`` — useful when
        sigrok-cli is launched through a small shim on Windows.
        """
        import shlex

        candidate = str(configured or "").strip()
        if not candidate:
            return "", []
        try:
            parts = shlex.split(candidate, posix=True)
        except ValueError:
            parts = candidate.split()
        if not parts:
            return "", []
        exe = parts[0]
        if os.path.isfile(exe) and os.access(exe, os.X_OK):
            return exe, parts[1:]
        found = shutil.which(exe)
        return (found, parts[1:]) if found else ("", [])

    @staticmethod
    def _run_cli(cmd: list[str], vcd_text: str,
                 params: dict[str, Any]) -> tuple[str, str]:
        """Write VCD to a temp dir, run sigrok-cli, capture bounded output."""
        with tempfile.TemporaryDirectory(prefix="dho_sigrok_") as tmp:
            vcd = Path(tmp) / "capture.vcd"
            vcd.write_text(vcd_text, encoding="ascii")
            proc = subprocess.run(
                cmd + ["-i", str(vcd)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=int(params["timeout_s"]), check=False,
            )
        out = "\n".join(proc.stdout.splitlines()[:int(params["max_lines"])])
        err = "\n".join(proc.stderr.splitlines()[:50])
        if proc.returncode != 0 and not out and not err:
            raise ValueError(f"退出码 {proc.returncode}")
        return out, err

    def annotations(self, result: DecoderResult) -> list[Annotation]:
        return list(result.annotations)

    def render_summary(self, result: DecoderResult) -> dict[str, Any]:
        protocols: dict[str, int] = {}
        for f in result.frames:
            key = str(f.fields.get("decoder", "?"))
            protocols[key] = protocols.get(key, 0) + 1
        span = 0.0
        if result.frames:
            span = max(f.end_s for f in result.frames) - min(f.start_s for f in result.frames)
        return {
            "engine": "sigrok-cli (subprocess)",
            "protocol": result.params.get("protocol", ""),
            "annotation_count": len(result.frames),
            "error_count": sum(1 for f in result.frames if f.status == "error"),
            "time_span_s": round(span, 9),
            "by_decoder": protocols,
        }


def create_decoder() -> SigrokBridgeDecoder:
    """Entry-point factory for ``dho_capture.decoders``."""
    return SigrokBridgeDecoder()
