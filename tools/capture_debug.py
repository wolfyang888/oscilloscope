"""对比 pyvisa 与自研 WinUSB 通道读取 :DISPlay:DATA? PNG 的原始字节。"""
import sys

sys.path.insert(0, "src")

CMD = ":DISPlay:DATA? PNG"

print("=" * 20, "A) pyvisa USBTMC", "=" * 20)
try:
    import pyvisa

    rm = pyvisa.ResourceManager("@py")
    res = [r for r in rm.list_resources() if r.upper().startswith("USB")][0]
    inst = rm.open_resource(res)
    inst.timeout = 10000
    inst.write(CMD)
    raw = inst.read_raw()
    print("pyvisa raw len:", len(raw))
    print("pyvisa first 48:", raw[:48].hex())
    print("pyvisa head repr:", raw[:16])
    inst.close()
except Exception as exc:
    print("pyvisa FAIL:", type(exc).__name__, str(exc)[:300])

print("=" * 20, "B) native WinUsbChannel", "=" * 20)
try:
    from dho_capture import usbtmc as u

    channels = u.WinUsbChannel.discover(0x1AB1, 0x044C, "", 10000)
    print("discovered:", len(channels))
    ch = channels[0]
    sess = u.UsbTmcSession(ch, timeout_ms=10000)
    sess.send(b"*IDN?\n")
    print("idn:", sess.receive(4096))
    ch.flush()
    sess.send(CMD.encode() + b"\n")
    tag = sess._next_tag()
    ch.bulk_write(u.build_bulk_in_request(tag, 300000))
    first = ch.bulk_read(512)
    print("first read len:", len(first))
    print("first 48 hex:", first[:48].hex())
    print("head repr:", first[:16])
    ch.close()
except Exception as exc:
    print("native FAIL:", type(exc).__name__, str(exc)[:300])
