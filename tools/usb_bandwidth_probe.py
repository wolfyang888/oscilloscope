"""被动测量 DHO924S 的 USBTMC Bulk 带宽（不打开设备、不发 SCPI 命令）。

原理
----
使用 Windows ETW 的 ``Microsoft-Windows-USB-UCX`` 提供程序，订阅
Headers/Partial/FullDataBusTrace 关键字。事件 26/27 分别是
``URB_FUNCTION_BULK_OR_INTERRUPT_TRANSFER`` 的发起与完成，携带
``fid_URB_TransferBufferLength``（实际传输字节数）与时间戳。
整个探针只读取内核事件，不向设备发送任何请求，因此不会干扰正在进行的采集。

识别示波器
----------
事件 6（UCX Endpoint Information）会给出每个设备的端点描述符。
DHO924S 的 USBTMC 接口特征：Bulk-OUT 0x01 / Bulk-IN 0x81（MPS 512）
+ Interrupt-IN 0x82（MPS 64）。按此特征自动锁定设备指针。

用法
----
    python tools/usb_bandwidth_probe.py --seconds 15
    python tools/usb_bandwidth_probe.py --seconds 15 --json result.json

注意：统计的是 URB 载荷字节，不含 USB 帧/令牌/CRC 等线上开销。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

PROVIDER_GUID = "{36DA592D-E43A-4E28-AF6F-4BC57C5A11E8}"
NS = {"e": "http://schemas.microsoft.com/win/2004/08/events/event"}


def _run(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(cmd, capture_output=True, shell=False)


def capture_etw(seconds: float, workdir: Path) -> Path:
    """启动 → 等待 → 停止一段 ETW 跟踪，返回导出的 XML 路径。"""
    session = f"dho_bw_{os.getpid()}"
    etl = workdir / f"{session}.etl"
    xml = workdir / f"{session}.xml"

    # 清理可能残留的同名会话
    _run(["logman", "stop", session, "-ets"])
    _run(["logman", "delete", session])

    cp = _run([
        "logman", "create", "trace", session,
        "-p", PROVIDER_GUID, "0xffffffff",
        "-o", str(etl), "-ets",
    ])
    if cp.returncode != 0:
        raise RuntimeError(f"无法启动 ETW 跟踪: {cp.stdout.decode(errors='replace')[:300]}")
    try:
        time.sleep(seconds)
    finally:
        _run(["logman", "stop", session, "-ets"])
        time.sleep(0.3)
        _run(["logman", "delete", session])

    if not etl.exists() or etl.stat().st_size == 0:
        raise RuntimeError("ETW 未产生事件文件")
    cp = _run(["tracerpt", str(etl), "-o", str(xml), "-of", "XML", "-y"])
    if cp.returncode != 0:
        raise RuntimeError(f"tracerpt 导出失败: {cp.stdout.decode(errors='replace')[:300]}")
    return xml


def _event_fields(ev: ET.Element) -> dict[str, str]:
    return {
        node.get("Name", ""): (node.text or "")
        for node in ev.findall(".//e:Data", NS)
        if node.get("Name")
    }


def _as_int(value: str) -> int:
    try:
        return int(value.strip(), 0)
    except (ValueError, TypeError):
        return 0


def _parse_time(value: str) -> datetime:
    # tracerpt 输出的时区偏移可能有误，但相对时间差是准确的
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse(xml_path: Path) -> dict[str, Any]:
    root = ET.parse(xml_path).getroot()
    endpoints: dict[str, list[dict[str, int]]] = defaultdict(list)
    transfers: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for ev in root.findall("e:Event", NS):
        eid_node = ev.find("e:System/e:EventID", NS)
        if eid_node is None:
            continue
        eid = eid_node.text
        if eid == "6":
            d = _event_fields(ev)
            dev = d.get("fid_UsbDevice", "")
            if dev:
                endpoints[dev].append({
                    "addr": _as_int(d.get("fid_bEndpointAddress", "0")),
                    "attr": _as_int(d.get("fid_bmAttributes", "0")),
                    "mps": _as_int(d.get("fid_wMaxPacketSize", "0")),
                    "pipe": d.get("fid_PipeHandle", ""),
                })
        elif eid in ("26", "27"):
            d = _event_fields(ev)
            dev = d.get("fid_UsbDevice", "")
            if not dev:
                continue
            t_node = ev.find("e:System/e:TimeCreated", NS)
            if t_node is None:
                continue
            transfers[dev].append({
                "event": int(eid),
                "time": _parse_time(t_node.get("SystemTime", "")),
                "urb": d.get("fid_URB_Ptr", ""),
                "pipe": d.get("fid_PipeHandle", ""),
                "len": _as_int(d.get("fid_URB_TransferBufferLength", "0")),
                "flags": _as_int(d.get("fid_URB_TransferFlags", "0")),
                "status": _as_int(d.get("fid_IRP_NtStatus", "0")),
            })

    # USBTMC 接口特征评分：Bulk IN/OUT MPS=512 + Interrupt IN MPS=64
    def usbtmc_score(eps: list[dict[str, int]]) -> int:
        bulk_in = any(e["attr"] == 2 and e["addr"] & 0x80 and e["mps"] >= 512 for e in eps)
        bulk_out = any(e["attr"] == 2 and not e["addr"] & 0x80 and e["mps"] >= 512 for e in eps)
        intr_in = any(e["attr"] == 3 and e["addr"] & 0x80 for e in eps)
        return int(bulk_in) + int(bulk_out) + int(intr_in)

    ranked = sorted(
        ((usbtmc_score(v), k) for k, v in endpoints.items()),
        key=lambda item: (-item[0], item[1]),
    )
    target = ranked[0][1] if ranked and ranked[0][0] >= 3 else None

    def stats(dev: str) -> dict[str, Any]:
        rows = transfers.get(dev, [])
        # URB 指针会被复用：按时间顺序配对，只取完成之前最近的发起事件
        ordered = sorted(rows, key=lambda r: r["time"])
        pending: dict[str, dict[str, Any]] = {}
        starts: dict[str, dict[str, Any]] = {}
        for r in ordered:
            if r["event"] == 26:
                pending[r["urb"]] = r
                continue
            start = pending.pop(r["urb"], None)
            if start is not None:
                starts[r["urb"]] = start

        # 方向以端点描述符为准（URB 指针会被复用，flags 也会被清零）
        in_pipes = {
            e["pipe"] for e in endpoints.get(dev, [])
            if e["addr"] & 0x80 and e["pipe"]
        }
        incomings: list[float] = []
        outgoings: list[float] = []
        sizes: list[int] = []
        completions: list[tuple[float, int]] = []
        latencies: list[float] = []
        errors = 0
        for r in ordered:
            if r["event"] != 27:
                continue
            start = starts.get(r["urb"])
            direction_in = r["pipe"] in in_pipes if in_pipes else bool(start and start["flags"] & 1)
            t = r["time"].timestamp()
            (incomings if direction_in else outgoings).append(t)
            sizes.append(r["len"])
            completions.append((t, r["len"]))
            if r["status"]:
                errors += 1
            if start:
                latencies.append(max(0.0, (r["time"] - start["time"]).total_seconds()))
        all_times = sorted(incomings + outgoings)
        duration = (all_times[-1] - all_times[0]) if len(all_times) > 1 else 0.0
        # 用 pipe 精确统计上下行字节
        in_bytes = sum(r["len"] for r in ordered if r["event"] == 27 and
                       (r["pipe"] in in_pipes if in_pipes else
                        bool((starts.get(r["urb"]) or {}).get("flags", 0) & 1)))
        out_bytes = sum(r["len"] for r in ordered if r["event"] == 27 and not
                        (r["pipe"] in in_pipes if in_pipes else
                         bool((starts.get(r["urb"]) or {}).get("flags", 0) & 1)))
        # 1 秒滑动窗口内的峰值载荷速率
        peak = 0.0
        points = sorted(completions)
        j = 0
        for i, (t0, _) in enumerate(points):
            total = 0
            j = i
            while j < len(points) and points[j][0] - t0 < 1.0:
                total += points[j][1]
                j += 1
            peak = max(peak, total)
        t_base = points[0][0] if points else 0.0
        size_hist: dict[int, int] = defaultdict(int)
        for t, length in completions:
            size_hist[length] += 1

        # 每秒上下行字节（按 pipe 判定方向）
        per_second: dict[int, list[int]] = defaultdict(lambda: [0, 0])
        for r in ordered:
            if r["event"] != 27:
                continue
            sec = int(r["time"].timestamp() - t_base)
            is_in = r["pipe"] in in_pipes if in_pipes else bool(
                (starts.get(r["urb"]) or {}).get("flags", 0) & 1)
            per_second[sec][0 if is_in else 1] += r["len"]

        return {
            "device": dev,
            "transfers": len(all_times),
            "in_transfers": len(incomings),
            "out_transfers": len(outgoings),
            "in_bytes": in_bytes,
            "out_bytes": out_bytes,
            "total_bytes": in_bytes + out_bytes,
            "duration_s": round(duration, 3),
            "avg_bps": round((in_bytes + out_bytes) / duration, 1) if duration else 0,
            "in_bps": round(in_bytes / duration, 1) if duration else 0,
            "out_bps": round(out_bytes / duration, 1) if duration else 0,
            "peak_bps_1s": round(peak, 1),
            "avg_urb_bytes": round(sum(sizes) / len(sizes), 1) if sizes else 0,
            "max_urb_bytes": max(sizes) if sizes else 0,
            "avg_latency_us": round(sum(latencies) / len(latencies) * 1e6, 1) if latencies else 0,
            "max_latency_us": round(max(latencies) * 1e6, 1) if latencies else 0,
            "errors": errors,
            "per_second_in_out": [[k, v[0], v[1]] for k, v in sorted(per_second.items())],
            "size_histogram": dict(sorted(size_hist.items(), key=lambda kv: -kv[1])[:10]),
        }

    devices = [stats(dev) for dev in sorted(transfers)]
    return {
        "target_device": target,
        "target_score": ranked[0][0] if ranked else 0,
        "target": stats(target) if target else None,
        "devices": devices,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seconds", type=float, default=15.0, help="被动监听时长（秒）")
    ap.add_argument("--json", type=str, default="", help="将结果写入 JSON 文件")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory(prefix="dho_usb_bw_") as tmp:
        xml = capture_etw(args.seconds, Path(tmp))
        result = parse(xml)

    result["probe"] = "passive ETW (Microsoft-Windows-USB-UCX), no USB traffic generated"
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
