"""LSULC 1IN2 插件：按 LSULC.c 的码元/SOF/EOF/校验规则解码。"""

from __future__ import annotations

import sys
from pathlib import Path

from dho_capture.decoder_api import build_registry

TIMER_HZ = 13_560_000.0
PULSE = 96
DATA0 = 282          # SOF 完整周期（含高脉冲），DHO924S 真实采集实测
INTERVAL = 30
EOF_LOW = 402        # EOF 完整周期（含高脉冲）


def _load_decoder():
    plugin_dir = str(Path(__file__).resolve().parents[1] / "examples" / "decoders")
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)
    try:
        import lsulc
    finally:
        if plugin_dir in sys.path:
            sys.path.remove(plugin_dir)
    return lsulc.create_decoder()


def _levels_from_pairs(pairs: list[tuple[int, int]]) -> list[int]:
    """把 (high_ticks, low_ticks) 对展开成逻辑电平（每 tick 一个采样点）。"""
    out: list[int] = []
    for high, low in pairs:
        out.extend([1] * high)
        out.extend([0] * low)
    return out


def _frame(byte_values: list[int]) -> list[int]:
    """构造 LSULC.c PWMDataEncode1IN2_Normal 风格的一帧逻辑电平。"""
    sof_high = PULSE + 2 * INTERVAL
    pairs: list[tuple[int, int]] = [
        (PULSE, PULSE),                       # 初始同步沿；周期 192
        *[(PULSE, DATA0 - PULSE)] * 4,        # 前导 282 tick 周期
        (sof_high, 2 * DATA0 - sof_high),     # SOF，完整周期 2×282 = 564
    ]
    for byte in byte_values:
        # 固件 DecodeCapData 的 4 个观测值：
        #   [pair0.period, pair1.period, pair0.high, pair1.high]
        # 分别对应字节的 bit0..1、bit2..3、bit4..5、bit6..7。
        for k in range(2):
            j_period = (byte >> (2 * k)) & 0x03
            j_high = (byte >> (2 * (k + 2))) & 0x03
            period = DATA0 + INTERVAL * j_period
            high = PULSE + INTERVAL * j_high
            pairs.append((high, period - high))
    pairs.append((PULSE, EOF_LOW - PULSE))  # EOF，完整周期 402
    return _levels_from_pairs(pairs)


def _checksum(data: list[int]) -> int:
    return sum(data) & 0xFF


def test_lsulc_decodes_bytes_and_checksum():
    dec = _load_decoder()
    payload = [0x12, 0x34]
    levels = _frame(payload + [_checksum(payload)])
    result = dec.decode_logic(
        levels, 0.0, 1.0 / TIMER_HZ,
        {"pps": "200K", "timer_hz": TIMER_HZ},
    )

    assert not result.errors
    assert [f.value for f in result.frames] == [0x12, 0x34, 0x46]
    assert [f.fields["role"] for f in result.frames] == ["payload", "payload", "checksum"]
    assert all(f.status == "ok" for f in result.frames)
    assert dec.canonical_bytes(result) == bytes(payload)
    assert dec.render_summary(result)["packet_count"] == 1

    anns = dec.annotations(result)
    labels = [a.label for a in anns]
    # 成功：整帧绿色结果标注 "✓ payload"，不再罗列 [校验字节]
    assert "✓ 12 34" in labels
    assert "SOF" in labels and "EOF" in labels
    # 字节标注带序号前缀，值不会被误读成字节序号
    assert "B1:12" in labels and "B2:34" in labels
    # 校验字节单独标 "CK:✓"，且整帧/校验标注都是 info（前端映射为绿色）
    frame_an = [a for a in anns if a.kind == "frame"][0]
    assert frame_an.severity == "info"
    ck_an = [a for a in anns if a.kind == "crc"][0]
    assert ck_an.label == "CK:✓" and ck_an.severity == "info"


def test_lsulc_detects_bad_checksum():
    dec = _load_decoder()
    levels = _frame([0x01, 0x00])  # 校验应为 01，实际为 00
    result = dec.decode_logic(
        levels, 0.0, 1.0 / TIMER_HZ,
        {"pps": "200K", "timer_hz": TIMER_HZ},
    )

    assert result.frames[-1].status == "checksum_error"
    assert result.errors and "累加和错误" in result.errors[0]
    assert dec.render_summary(result)["checksum_error_count"] == 1


def test_lsulc_warns_on_too_coarse_sample_rate():
    dec = _load_decoder()
    levels = _frame([0x12, 0x46])
    result = dec.decode_logic(
        levels, 0.0, 1.0e-4,  # 当前 100us/点的捕获
        {"pps": "200K", "timer_hz": TIMER_HZ},
    )
    assert any("无法可靠解码" in warning for warning in result.warnings)


def _red_anns(result):
    """返回红色（severity=danger）标注的 label 列表。"""
    return [a.label for a in result.annotations if a.severity == "danger"]


def test_lsulc_bad_checksum_shows_red_reason_and_keeps_bytes():
    dec = _load_decoder()
    levels = _frame([0x01, 0x00])  # 校验应为 01，实际 00
    result = dec.decode_logic(levels, 0.0, 1.0 / TIMER_HZ,
                              {"pps": "200K", "timer_hz": TIMER_HZ})
    reds = _red_anns(result)
    # 红色整帧标注写明"算/收"，校验字节标 "✗"
    assert any("校验错" in s and "算01" in s and "收00" in s for s in reds)
    assert "CK:✗00" in reds
    # 已解出的 payload 字节仍显示（绿色），不因校验失败而丢失；
    # 字节标注带序号前缀 B1:xx，校验字节值在 CK:✗xx 与整帧红标里体现。
    payload_labels = [a.label for a in result.annotations if a.kind == "data"]
    assert "B1:01" in payload_labels


def test_lsulc_missing_eof_shows_red_reason():
    dec = _load_decoder()
    full = _frame([0x12, 0x34, 0x46])
    # 掐掉尾部 EOF 周期（最后 402 tick，真实 EOF 完整周期）
    eof_ticks = EOF_LOW
    levels = full[:-eof_ticks]
    result = dec.decode_logic(levels, 0.0, 1.0 / TIMER_HZ,
                              {"pps": "200K", "timer_hz": TIMER_HZ})
    assert any("缺EOF" in s for s in _red_anns(result))


def test_lsulc_missing_sof_shows_red_reason():
    dec = _load_decoder()
    # 只有连续数据周期，没有 2*SOF 倍周期头
    pairs = [(PULSE, DATA0 + INTERVAL * 3 - PULSE)] * 6
    levels = _levels_from_pairs(pairs)
    result = dec.decode_logic(levels, 0.0, 1.0 / TIMER_HZ,
                              {"pps": "200K", "timer_hz": TIMER_HZ})
    assert any("未检出SOF" in s for s in _red_anns(result))


def test_lsulc_coarse_rate_shows_red_reason():
    dec = _load_decoder()
    levels = _frame([0x12, 0x46])
    result = dec.decode_logic(levels, 0.0, 1.0e-4,
                              {"pps": "200K", "timer_hz": TIMER_HZ})
    assert any("采样率不足" in s for s in _red_anns(result))


def test_lsulc_decodes_real_device_three_level_capture():
    """Regression for DHO924S native 156.25 MSa/s CSV (A0 00 01 02 + A3).

    The real capture has ~46.6 V idle, ~21.7 V burst high and ~11.3 V burst
    low; its 200K SOF/EOF full periods are 564 / 402 ticks at 13.56 MHz.
    """
    from dho_capture.logic import infer_logic_params, samples_to_logic

    dec = _load_decoder()
    dt = 6.4e-9
    samples_per_tick = TIMER_HZ * dt
    # (high_ticks, low_ticks) measured from captures/session_20261222_150000
    pairs = [
        (97, 185), (97, 185), (97, 185), (97, 185),   # idle 282-tick carrier
        (157, 407),                                    # SOF = 2 × 282 = 564
        (157, 125), (157, 125),                        # A0
        (97, 185),  (97, 185),                         # 00
        (97, 215),  (97, 185),                         # 01
        (97, 245),  (97, 185),                         # 02
        (157, 215), (157, 125),                        # A3 (checksum)
        (97, 305),                                     # EOF = 402
    ]
    volts = [46.6] * 8000
    for high, low in pairs:
        volts.extend([21.7] * max(1, round(high / samples_per_tick)))
        volts.extend([11.3] * max(1, round(low / samples_per_tick)))
    volts.extend([46.6] * 1000)

    lp = infer_logic_params(volts)
    assert 14.0 < lp.threshold_v < 19.0
    levels = samples_to_logic(volts, lp)
    result = dec.decode_logic(levels, 0.0, dt, {"pps": "auto", "timer_hz": TIMER_HZ})
    assert not result.errors and not result.warnings
    assert result.params["pps_detected"] == "200K"
    assert [f.value for f in result.frames] == [0xA0, 0x00, 0x01, 0x02, 0xA3]
    assert [f.fields["role"] for f in result.frames] == [
        "payload", "payload", "payload", "payload", "checksum",
    ]
    assert all(f.status == "ok" for f in result.frames)
    assert dec.canonical_bytes(result) == bytes.fromhex("A0 00 01 02")


def test_lsulc_plugin_is_discoverable():
    src = Path(__file__).resolve().parents[1] / "examples" / "decoders"
    sys.path.insert(0, str(src))
    try:
        reg = build_registry()
        reg.discover(plugin_dirs=[str(src)], enabled_plugins=["lsulc"])
        assert "lsulc" in reg.names()
        assert reg.source_of("lsulc").startswith("dir:")
        assert not reg.errors
    finally:
        sys.path.remove(str(src))
