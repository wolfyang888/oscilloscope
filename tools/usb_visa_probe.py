"""用 pyvisa-py 的 USBTMC 后端枚举并探测 DHO924S（只读，不发控制命令）。

运行：python tools/usb_visa_probe.py
"""
import sys

import pyvisa

print("pyvisa:", pyvisa.__version__)
try:
    rm = pyvisa.ResourceManager("@py")
except Exception as exc:
    print("ResourceManager 创建失败:", type(exc).__name__, exc)
    sys.exit(1)
print("backend:", rm)

try:
    resources = rm.list_resources()
except Exception as exc:
    print("list_resources 失败:", type(exc).__name__, exc)
    sys.exit(1)
print("resources:", resources)

usb = [r for r in resources if r.upper().startswith("USB")]
print("USB resources:", usb)
if not usb:
    print("没有 USB 资源 —— 说明 pyvisa-py 仍无法识别设备。")
    sys.exit(0)

for res in usb:
    print("\n尝试打开:", res)
    inst = None
    try:
        inst = rm.open_resource(res)
        inst.timeout = 3000
        idn = inst.query("*IDN?").strip()
        print("  *IDN? =>", idn)
    except Exception as exc:
        print("  失败:", type(exc).__name__, str(exc)[:300])
    finally:
        if inst is not None:
            try:
                inst.close()
            except Exception:
                pass
