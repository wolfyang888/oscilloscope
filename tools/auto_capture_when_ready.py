"""等待示波器恢复后自动执行 probe + capture。

用途：设备固件假死需断电重启时，先挂起本脚本；示波器上电后脚本会自动完成
枚举 -> 读 IDN -> 截屏，并把结果打印出来，无需人工盯守。

用法：python tools/auto_capture_when_ready.py [超时分钟数]
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src"))
PY = sys.executable


def run(args: list[str], timeout: int) -> str:
    try:
        proc = subprocess.run(
            [PY, "-m", "dho_capture", *args],
            capture_output=True, text=True, env=ENV, cwd=ROOT, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return '{"ok": false, "error": "subprocess timeout"}'
    return (proc.stdout or "").strip() or (proc.stderr or "").strip()


def main() -> int:
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 20.0
    deadline = time.time() + minutes * 60
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        stamp = time.strftime("%H:%M:%S")
        out = run(["--mode", "usb", "probe"], timeout=60)
        print(f"[{stamp}] 第 {attempt} 次 probe: {out[:200]}", flush=True)
        if '"ok": true' in out:
            print(f"[{stamp}] 设备已响应，开始截图", flush=True)
            cap = run(["--mode", "usb", "capture", "--format", "PNG"], timeout=300)
            print(f"[{stamp}] capture: {cap[:500]}", flush=True)
            return 0
        time.sleep(2)
    print("等待超时，设备仍未响应", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
