"""Minimal SCPI-over-TCP mock scope for offline CLI testing.

Run:
    python examples/mock_scope.py --port 5025

Then in another terminal:
    dho-capture --ip 127.0.0.1 --config examples/config.toml probe
    dho-capture --ip 127.0.0.1 --config examples/config.toml capture --format PNG
"""

from __future__ import annotations

import argparse
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dho_capture.utils.ieee488 import build_binary_block  # noqa: E402

IDN = "RIGOL TECHNOLOGIES,DHO924S,DS1A000000001,00.01.05"
# Minimal valid 1x1 PNG.
PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89"
    b"\x00\x00\x00\rIDATx\x9cc\xf8\xcf\xc0\xf0\x1f\x00\x05\x05\x02\x00\x8a\xe6\xf0\xca"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def handle(conn: socket.socket) -> None:
    buf = b""
    conn.settimeout(5.0)
    try:
        while True:
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                cmd = line.decode("ascii", errors="replace").strip()
                upper = cmd.upper()
                print(f"  <- {cmd}")
                if upper == "*IDN?":
                    conn.sendall(IDN.encode() + b"\n")
                elif "DISP" in upper and "DATA?" in upper:
                    print("  -> PNG block")
                    conn.sendall(build_binary_block(PNG_1X1) + b"\n")
                elif upper.endswith("?"):
                    conn.sendall(b"TD\n")
                else:
                    conn.sendall(b"\n")
    except OSError:
        pass
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=5025)
    args = parser.parse_args()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", args.port))
    srv.listen(4)
    print(f"Mock SCPI scope listening on 127.0.0.1:{args.port}")
    try:
        while True:
            conn, addr = srv.accept()
            print(f"Connection from {addr}")
            import threading

            threading.Thread(target=handle, args=(conn,), daemon=True).start()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        srv.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
