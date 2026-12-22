"""生成 LSULC 1IN2 仿真会话，用于验证解码器与控制台标注的对接。

警告：这是按 LSULC.c 编码规则合成的"教科书式"帧，不是真实示波器采集。
仅用于验证解码算法与 UI 标注叠加是否落在正确的时间位置。

用法：
    python tools/gen_simulate_lsulc.py                      # 默认 payload 12 34
    python tools/gen_simulate_lsulc.py --payload 12 34 56    # 自定义 payload
    python tools/gen_simulate_lsulc.py --rate 10e6 --name session_simulate

产物：captures/<name>/
    session.json
    waveforms/wave_000001_ch1.csv   (10 MSa/s, 0/3.3V 逻辑电平)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 固件常量（LSULC.c，PPS_CH_2 200K 档，13.56 MHz 定时器）
# 按 DHO924S 真实采集校准：SOF/EOF 表值是完整周期（含高脉冲），不是低相位时间。
TIMER_HZ = 13_560_000.0
PULSE = 96          # 固定高脉冲基准
DATA0 = 282         # SOF 完整周期（低相位 = DATA0 - PULSE = 186 tick）
INTERVAL = 30       # 2-bit 码元间隔
EOF_LOW = 402       # EOF 完整周期（低相位 = EOF_LOW - PULSE = 306 tick）


def _checksum(data: list[int]) -> int:
    return sum(data) & 0xFF


def _tick_pairs(payload: list[int]) -> list[tuple[int, int]]:
    """按 PWMDataEncode1IN2_Normal 规则构造 (high_tick, low_tick) 序列。"""
    body = payload + [_checksum(payload)]
    sof_high = PULSE + 2 * INTERVAL  # 真实帧的 2×SOF 高脉冲为 156 tick
    pairs = [
        (PULSE, PULSE),                       # 初始同步沿，周期 192
        *[(PULSE, DATA0 - PULSE)] * 4,        # 前导 282 tick 周期（真实采集可见）
        (sof_high, 2 * DATA0 - sof_high),     # SOF，完整周期 2×282 = 564
    ]
    for byte in body:
        # DecodeCapData 的 4 个观测量对应字节 bit0..7：
        #   pair0.period -> bit0..1, pair1.period -> bit2..3
        #   pair0.high   -> bit4..5, pair1.high   -> bit6..7
        for k in range(2):
            j_period = (byte >> (2 * k)) & 0x03
            j_high = (byte >> (2 * (k + 2))) & 0x03
            period = DATA0 + INTERVAL * j_period
            high = PULSE + INTERVAL * j_high
            pairs.append((high, period - high))
    pairs.append((PULSE, EOF_LOW - PULSE))  # EOF，完整周期 402
    return pairs


def _make_samples(payload: list[int], rate_hz: float, v_lo: float,
                  v_hi: float) -> tuple[list[float], list[float]]:
    """把 tick 域电平重采样到目标采样率，返回 (times, voltages)。"""
    dt = 1.0 / rate_hz
    ticks_per_sample = TIMER_HZ * dt
    times: list[float] = []
    volts: list[float] = []
    idx = 0
    for high, low in _tick_pairs(payload):
        for level, ticks in ((1, high), (0, low)):
            n = max(1, round(ticks / ticks_per_sample))
            v = v_hi if level else v_lo
            for _ in range(n):
                times.append(idx * dt)
                volts.append(v)
                idx += 1
    return times, volts


def _csv_text(times: list[float], volts: list[float], rate_hz: float,
              v_lo: float, v_hi: float) -> str:
    dt = 1.0 / rate_hz
    span = v_hi - v_lo
    yincrement = span / 4095.0
    lines = [
        "# channel=CHANnel1",
        "# mode=RAW",
        "# fmt=WORD",
        "# format=1",
        "# type=1",
        f"# points={len(times)}",
        "# count=1",
        f"# xincrement={dt:.12g}",
        "# xorigin=0.0",
        "# xreference=0.0",
        f"# yincrement={yincrement:.12g}",
        f"# yorigin={v_lo:.6g}",
        "# yreference=0.0",
        "index,time_s,voltage_v",
    ]
    for i, (t, v) in enumerate(zip(times, volts)):
        lines.append(f"{i},{t:.12g},{v:.6g}")
    return "\n".join(lines) + "\n"


def _selfcheck(payload: list[int], rate_hz: float) -> None:
    """构建完立刻跑一次解码，确认仿真帧能被正确还原。"""
    repo = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo / "src"))
    sys.path.insert(0, str(repo / "examples" / "decoders"))
    from dho_capture.decoder_api import build_registry
    from dho_capture.decoder_service import DecoderService
    from dho_capture.config import load_config

    times, volts = _make_samples(payload, rate_hz, 0.0, 3.3)
    wf = {"times": times, "voltages": volts,
          "preamble": {"xincrement": 1.0 / rate_hz}}
    cfg = load_config(str(repo / "examples" / "config.toml"))
    cfg.decode.plugin_dirs = [str(repo / "examples" / "decoders")]
    cfg.decode.enabled_plugins = ["lsulc"]
    cfg.decode.decoder = "lsulc"
    svc = DecoderService(cfg)
    out = svc.decode_waveform(wf, decoder="lsulc",
                              params={"pps": "200K", "timer_hz": TIMER_HZ})
    values = [f["value"] for f in out["frames"]]
    expected = payload + [_checksum(payload)]
    print(f"[自检] 采样点 {len(times)}  时长 {times[-1]*1e6:.1f}us")
    print(f"[自检] 解码 {[hex(v) for v in values]}  期望 {[hex(v) for v in expected]}")
    print(f"[自检] 标注 {[a['label'] for a in out['annotations']]}")
    print(f"[自检] warnings={out['warnings']}  errors={out['errors']}")
    if values != expected:
        raise SystemExit("自检失败：解码结果与 payload 不符，请检查 tick/采样率换算")
    print("[自检] 通过\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--payload", nargs="+", default=["12", "34"],
                    help="payload 字节，十六进制，如 12 34")
    ap.add_argument("--rate", type=float, default=10e6, help="采样率 Hz，默认 10 MSa/s")
    ap.add_argument("--name", default="session_simulate", help="会话目录名")
    ap.add_argument("--vlo", type=float, default=0.0, help="逻辑低电压")
    ap.add_argument("--vhi", type=float, default=3.3, help="逻辑高电压")
    ap.add_argument("--skip-selfcheck", action="store_true")
    args = ap.parse_args()

    payload = [int(x, 16) for x in args.payload]
    repo = Path(__file__).resolve().parents[1]
    session_dir = repo / "captures" / args.name
    wave_dir = session_dir / "waveforms"
    csv_path = wave_dir / "wave_000001_ch1.csv"

    if not args.skip_selfcheck:
        _selfcheck(payload, args.rate)

    times, volts = _make_samples(payload, args.rate, args.vlo, args.vhi)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text(_csv_text(times, volts, args.rate, args.vlo, args.vhi),
                        encoding="utf-8")

    body = payload + [_checksum(payload)]
    meta = {
        "session_dir": f"captures\\{args.name}",
        "frame_count": 1,
        "started_at": "2026-12-17T00:00:00+08:00",
        "finished_at": "2026-12-17T00:00:01+08:00",
        "requested_interval_ms": 0,
        "requested_duration_s": round(times[-1], 9),
        "effective_fps": 0,
        "wait_trigger": False,
        "capture_screen": False,
        "stopped_early": False,
        "errors": [],
        "format": "RAW",
        "source": "simulated",
        "note": ("LSULC 1IN2 合成帧（非真实采集），payload "
                 + " ".join(f"{v:02X}" for v in body)
                 + f"，{args.rate/1e6:g} MSa/s，仅用于验证解码与标注对接"),
        "frames": [
            {
                "seq": 1,
                "file": None,
                "bytes": 0,
                "trigger_status": "SIM",
                "elapsed_ms": 0,
                "saved_at": "2026-12-17T00:00:00+08:00",
                "waveform_mode": "RAW",
                "waveforms": [
                    {
                        "channel": "CHANnel1",
                        "file": "waveforms/wave_000001_ch1.csv",
                        "points": len(times),
                        "xincrement": 1.0 / args.rate,
                    }
                ],
            }
        ],
    }
    (session_dir / "session.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"已生成：{session_dir.relative_to(repo)}")
    print(f"  CSV: {csv_path.relative_to(repo)}  ({len(times)} 点, "
          f"{args.rate/1e6:g} MSa/s, {args.vlo:g}/{args.vhi:g}V)")
    print(f"  帧: {[hex(v) for v in body]}")
    print("控制台「历史波形快照」下拉中选择 "
          f"{args.name}/waveforms/wave_000001_ch1.csv，解析器选 LSULC，点「预览解析」。")


if __name__ == "__main__":
    main()
