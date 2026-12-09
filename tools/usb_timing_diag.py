"""只读探测：对比不同收包时序，判断设备为何不返回新命令的结果。

仍然不发送 INITIATE_CLEAR / Device Clear 之类的控制请求。
"""
from __future__ import annotations

import sys
import time

sys.path.insert(0, "src")

from dho_capture import usbtmc as u  # noqa: E402


def drain_passive(ch, label: str, limit: int = 200) -> int:
    """不发 Bulk-IN 请求，只把管道里已有的数据读掉。"""
    total = 0
    for _ in range(limit):
        try:
            d = ch.bulk_read(ch.max_packet_size)
        except Exception:  # noqa: BLE001
            break
        if not d:
            break
        total += len(d)
    if total:
        print(f"  [{label}] 清掉残留 {total} 字节")
    return total


def collect(ch, label: str, rounds: int = 6) -> bytes:
    out = bytearray()
    for i in range(rounds):
        try:
            d = ch.bulk_read(ch.max_packet_size)
        except Exception as exc:  # noqa: BLE001
            print(f"  [{label}] read[{i}] {type(exc).__name__}")
            break
        if not d:
            print(f"  [{label}] read[{i}] 空")
            break
        out.extend(d)
        print(f"  [{label}] read[{i}] len={len(d)} head={d[:12].hex()}")
    return bytes(out)


def run(name: str, payload: bytes, use_request: bool, wait: float) -> None:
    print(f"=== {name} ===")
    chans = u.WinUsbChannel.discover(0x1AB1, 0x044C, timeout_ms=1200)
    if not chans:
        print("  未发现设备")
        return
    ch = chans[0]
    try:
        drain_passive(ch, name)
        ch.bulk_write(u.build_bulk_out(1, payload))
        print(f"  已写入 {payload!r}")
        time.sleep(wait)
        if use_request:
            ch.bulk_write(u.build_bulk_in_request(2, 512))
            print("  已发 Bulk-IN 请求 512")
        raw = collect(ch, name)
        if raw:
            print("  尾部:", repr(raw[-40:]))
        print("  RIGOL in raw:", b"RIGOL" in raw)
    except Exception as exc:  # noqa: BLE001
        print(f"  异常 {type(exc).__name__}: {exc}")
    finally:
        ch.close()


def main() -> int:
    run("A 写入后被动读", b"*IDN?\n", use_request=False, wait=0.6)
    run("B 写入+请求512", b"*IDN?\n", use_request=True, wait=0.2)
    run("C CRLF+请求512", b"*IDN?\r\n", use_request=True, wait=0.3)
    run("D 无结束符+请求", b"*IDN?", use_request=True, wait=0.3)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
