"""分析 :DISPlay:DATA? PNG 的原始返回：搜索图片魔数、看数据是否稳定。"""
import sys

import pyvisa

rm = pyvisa.ResourceManager("@py")
res = [r for r in rm.list_resources() if r.upper().startswith("USB")][0]
inst = rm.open_resource(res)
inst.timeout = 8000

MAGICS = {
    "PNG": bytes.fromhex("89504e47"),
    "JPEG": bytes.fromhex("ffd8ff"),
    "BMP": bytes.fromhex("424d"),
}

for attempt in range(3):
    inst.write(":DISPlay:DATA? PNG")
    raw = inst.read_raw()
    print(f"\n--- attempt {attempt}: len={len(raw)} first8={raw[:8].hex()}")
    for name, m in MAGICS.items():
        idx = raw.find(m)
        print(f"   {name} magic at: {idx}")
    print("   head32:", raw[:32].hex())
    print("   tail16:", raw[-16:].hex())

# 对比：*IDN? 是否稳定正确
print("\n=== *IDN? x3 ===")
for _ in range(3):
    print("  ", inst.query("*IDN?").strip())

# 试试 Bmp / JPG 看是否格式不同
for fmt in ("BMP", "JPG"):
    try:
        inst.write(f":DISPlay:DATA? {fmt}")
        raw = inst.read_raw()
        print(f"\n--- {fmt}: len={len(raw)} first8={raw[:8].hex()}")
        for name, m in MAGICS.items():
            print(f"   {name} magic at: {raw.find(m)}")
    except Exception as e:
        print(f"{fmt} FAIL:", type(e).__name__, str(e)[:150])

inst.close()
