"""尝试用 libusb 做一次 USB 设备级 reset，再重连读 IDN。

只调用标准的 libusb_reset_device / 重新枚举，不发任何 SCPI 或 USBTMC 控制请求。
"""
from __future__ import annotations

import sys
import time

import libusb_package
import usb.core
import usb.util

sys.path.insert(0, "src")

VID = 0x1AB1
PID = 0x044C


def main() -> int:
    backend = libusb_package.get_libusb1_backend()
    dev = usb.core.find(idVendor=VID, idProduct=PID, backend=backend)
    if dev is None:
        print("未找到设备")
        return 1
    print("找到设备:", dev)

    try:
        dev.reset()
        print("usb reset ok")
    except Exception as exc:  # noqa: BLE001
        print(f"reset 失败: {type(exc).__name__}: {exc}")

    try:
        usb.util.dispose_resources(dev)
    except Exception:  # noqa: BLE001
        pass

    time.sleep(1.5)

    from dho_capture import usbtmc as u

    chans = u.WinUsbChannel.discover(VID, PID, timeout_ms=1500)
    print("重新枚举接口:", len(chans))
    if not chans:
        return 2
    ch = chans[0]
    try:
        # 先清管道里任何残留
        for _ in range(20):
            try:
                d = ch.bulk_read(ch.max_packet_size)
            except Exception:  # noqa: BLE001
                break
            if not d:
                break
        ch.bulk_write(u.build_bulk_out(1, b"*IDN?\n"))
        ch.bulk_write(u.build_bulk_in_request(2, 512))
        raw = bytearray()
        for _ in range(6):
            try:
                d = ch.bulk_read(ch.max_packet_size)
            except Exception as exc:  # noqa: BLE001
                print("read 超时:", type(exc).__name__)
                break
            if not d:
                break
            raw.extend(d)
            print("read len=", len(d), d[:12].hex())
        print("总字节:", len(raw))
        if b"RIGOL" in raw:
            print("==> 设备已恢复响应")
            return 0
        print("==> 仍无 IDN 应答")
        return 3
    finally:
        ch.close()


if __name__ == "__main__":
    raise SystemExit(main())
