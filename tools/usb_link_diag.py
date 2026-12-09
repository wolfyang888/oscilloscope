"""只读诊断：观察 DHO924S 的 USBTMC 链路当前是否还能收发。

不发送任何清除/复位类的控制请求（INITIATE_CLEAR 会把 DHO924S 卡死）。
用法：python tools/usb_link_diag.py
"""
from __future__ import annotations

import sys
import time

sys.path.insert(0, "src")

from dho_capture import usbtmc as u  # noqa: E402


def main() -> int:
    chans = u.WinUsbChannel.discover(0x1AB1, 0x044C, timeout_ms=1500)
    print(f"发现接口: {len(chans)}")
    if not chans:
        print("未枚举到 USBTMC 接口，检查 USB 线/接口选择")
        return 1

    ch = chans[0]
    print(f"打开: {ch.resource_name} iface={ch.interface_number} "
          f"in=0x{ch._bulk_in:02X} out=0x{ch._bulk_out:02X} mps={ch.max_packet_size}")
    try:
        print("--- 被动读取（不发命令），看是否有残留数据 ---")
        for i in range(3):
            try:
                d = ch.bulk_read(ch.max_packet_size)
                print(f"  passive[{i}] len={len(d)} hex={d[:16].hex()}")
            except Exception as exc:  # noqa: BLE001
                print(f"  passive[{i}] {type(exc).__name__}: {exc}")

        print("--- 发送 *IDN? ---")
        tag = 1
        try:
            ch.bulk_write(u.build_bulk_out(tag, b"*IDN?\n"))
            print("  bulk_write ok")
        except Exception as exc:  # noqa: BLE001
            print(f"  bulk_write FAILED {type(exc).__name__}: {exc}")
            return 2

        print("--- 请求并读取响应 ---")
        try:
            ch.bulk_write(u.build_bulk_in_request(2, 4096))
        except Exception as exc:  # noqa: BLE001
            print(f"  bulk-in request FAILED {type(exc).__name__}: {exc}")
            return 3

        total = 0
        raw = bytearray()
        for i in range(8):
            try:
                d = ch.bulk_read(ch.max_packet_size)
            except Exception as exc:  # noqa: BLE001
                print(f"  read[{i}] {type(exc).__name__}: {exc}")
                break
            if not d:
                print(f"  read[{i}] 空包（超时）")
                break
            total += len(d)
            raw.extend(d)
            print(f"  read[{i}] len={len(d)} head={d[:16].hex()}")

        print(f"累计 {total} 字节")
        if raw:
            print("原始字节:", raw[:80].hex())
            print("可读片段:", repr(bytes(raw[:80])))
        if b"RIGOL" in raw:
            print("==> 设备正常响应 IDN")
            return 0
        print("==> 未看到 RIGOL 字样")
        return 4
    finally:
        ch.close()


if __name__ == "__main__":
    raise SystemExit(main())
