"""逐包跟踪 :DISPlay:DATA? PNG 的 USBTMC 原始字节。"""
import sys

sys.path.insert(0, "src")
from dho_capture import usbtmc as u

print("discover...")
channels = u.WinUsbChannel.discover(0x1AB1, 0x044C, "", 10000)
ch = channels[0]
print("max_packet_size:", ch.max_packet_size)
print("bulk_in:", ch._bulk_in, "bulk_out:", ch._bulk_out)

sess = u.UsbTmcSession(ch, timeout_ms=5000)

# 情况1：只发截图命令，不发 IDN，排除残留
print("\n=== 只发 :DISPlay:DATA? PNG ===")
sess.send(b":DISPlay:DATA? PNG\n")
tag = sess._next_tag()
ch.bulk_write(u.build_bulk_in_request(tag, 300000))
print("sent request tag", tag, "inverse", (~tag) & 0xFF)
for i in range(8):
    try:
        data = ch.bulk_read(ch.max_packet_size)
    except Exception as e:
        print(i, "READ ERR", type(e).__name__, str(e)[:100])
        break
    if not data:
        print(i, "empty")
        break
    print(f"{i}: len={len(data)} head={data[:16].hex()}")

ch.close()
