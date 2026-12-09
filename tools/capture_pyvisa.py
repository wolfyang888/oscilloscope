"""一次到位的真机截图：只用 pyvisa（libusb 后端），不碰自研 WinUSB 通道。

背景：DHO924S 固件在收到「未被读走的应答」后会把 Bulk-OUT 卡住，此时只能断电重启。
自研通道连接时的 drain 会多发一次 Bulk-IN 请求，是这次卡住的诱因。本脚本改用
pyvisa 的标准 USBTMC 流程：open -> query("*IDN?") -> write(:DISPlay:DATA? PNM) -> read_raw()。

用法：
    python tools/capture_pyvisa.py            # 等设备就绪后自动截图
    python tools/capture_pyvisa.py 10         # 最多等 10 分钟
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pyvisa

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dho_capture.utils.ieee488 import parse_binary_block  # noqa: E402

RESOURCE = "USB0::0x1AB1::0x044C::DHO9S274906715::0::INSTR"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
IEND = b"IEND\xaeB`\x82"
OUT = Path(__file__).resolve().parents[1] / "captures" / "dho924s_pyvisa.png"


def read_full_block(inst) -> tuple[bytes, int]:
    """读完整个 IEEE 488.2 二进制块。

    pyvisa 的 read_raw() 单次最多给 20480 字节（Bulk-IN 分片），大截图会被截断，
    必须按块头声明的长度继续 read_raw() 直到收满。
    """
    raw = inst.read_raw()
    declared = None
    offset = 0
    if raw[:1] == b"#":
        digits = int(raw[1:2])
        try:
            declared = int(raw[2 : 2 + digits])
            offset = 2 + digits
        except ValueError:
            declared = None
    body = raw[offset:]
    # 按块头长度收满；若块头不可解析，则退化为「收到 IEND 为止」
    while True:
        done = (declared is not None and len(body) >= declared) or (declared is None and IEND in body)
        if done:
            break
        try:
            body += inst.read_raw()
        except Exception:  # noqa: BLE001  设备已发完，多读会超时
            break
    return body, len(raw)


def open_ready(rm: pyvisa.ResourceManager):
    inst = rm.open_resource(RESOURCE)
    inst.timeout = 15000
    idn = inst.query("*IDN?").strip()
    return inst, idn


def main() -> int:
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 10.0
    rm = pyvisa.ResourceManager("@py")
    deadline = time.time() + minutes * 60
    inst = None
    idn = ""
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        stamp = time.strftime("%H:%M:%S")
        try:
            inst, idn = open_ready(rm)
            print(f"[{stamp}] 第 {attempt} 次：设备就绪 IDN={idn}", flush=True)
            break
        except Exception as exc:  # noqa: BLE001
            print(f"[{stamp}] 第 {attempt} 次未就绪：{type(exc).__name__}: {str(exc)[:80]}", flush=True)
            time.sleep(3)
    if inst is None:
        print("等待超时，设备始终未就绪", flush=True)
        return 1

    try:
        print("发送截图命令 :DISPlay:DATA? PNG", flush=True)
        inst.write(":DISPlay:DATA? PNG")
        t0 = time.time()
        body, first_len = read_full_block(inst)
        print(f"首片 {first_len} 字节，累计 {len(body)} 字节，耗时 {time.time() - t0:.1f}s", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"截图命令失败：{type(exc).__name__}: {str(exc)[:200]}", flush=True)
        inst.close()
        return 2

    payload = b""
    idx = body.find(PNG_MAGIC)
    if idx >= 0:
        payload = body[idx:]
    else:
        try:
            payload = parse_binary_block(body)
        except Exception as exc:  # noqa: BLE001
            print(f"IEEE 块解析失败（{type(exc).__name__}），且无 PNG 魔数", flush=True)
            print(f"前 16 字节={body[:16].hex()}", flush=True)
            inst.close()
            return 3

    # 裁掉 IEND 之后的填充字节（USBTMC 按 512 包对齐，尾部常有垃圾）
    end = payload.find(IEND)
    if end >= 0:
        payload = payload[: end + len(IEND)]
    else:
        print("警告：未找到 IEND，PNG 可能不完整", flush=True)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_bytes(payload)
    print(f"已保存 {OUT}（{len(payload)} 字节）", flush=True)
    inst.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
