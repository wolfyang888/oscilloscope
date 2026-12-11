"""plan3 steps 0.4/0.5: network and USB sender adapters."""

import socket
import time

from dho_capture.config import SenderNetworkConfig, SenderUsbConfig, load_config
from dho_capture.sender_adapters import (
    SerialEndpoint,
    SocketEndpoint,
    UsbEndpoint,
    create_sender_endpoint,
)


def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_tcp_length_prefix_frames_no_coalescing():
    cfg = SenderNetworkConfig(role="server", host="127.0.0.1", port=0,
                              framing="length_prefix", encoding="raw")
    endpoint = SocketEndpoint(cfg)
    endpoint.open()
    assert _wait(lambda: endpoint.status()["port"] > 0)
    port = endpoint.status()["port"]
    client = socket.create_connection(("127.0.0.1", port), timeout=2)
    try:
        client.sendall((2).to_bytes(4, "big") + b"AA" + (1).to_bytes(4, "big") + b"B")
        assert _wait(lambda: endpoint.read_bytes() == b"AAB")
        assert endpoint.read_lines() == ["AA", "B"]
        assert endpoint.send_pattern(b"XYZ") == 7
        assert client.recv(7) == (3).to_bytes(4, "big") + b"XYZ"
    finally:
        client.close()
        endpoint.close()


def test_tcp_line_framing_hex_encoding():
    cfg = SenderNetworkConfig(role="server", host="127.0.0.1", port=0,
                              framing="line", encoding="hex")
    endpoint = SocketEndpoint(cfg)
    endpoint.open()
    assert _wait(lambda: endpoint.status()["port"] > 0)
    client = socket.create_connection(("127.0.0.1", endpoint.status()["port"]), timeout=2)
    try:
        # Two frames in one write must not be coalesced into one event.
        client.sendall(b"AA 55\nA65A\n")
        assert _wait(lambda: endpoint.read_bytes() == bytes.fromhex("AA55A65A"))
        assert endpoint.read_lines() == ["AA 55", "A65A"]
    finally:
        client.close()
        endpoint.close()


def test_usb_endpoint_scpi_download_and_status():
    class FakeUsb:
        def __init__(self):
            self.writes = []
            self.connected = False

        def connect(self):
            self.connected = True

        def write(self, cmd):
            self.writes.append(cmd)

        def query(self, cmd):
            return "DONE"

        def close(self):
            self.connected = False

    cfg = SenderUsbConfig(interface="usbtmc", scpi_pattern_cmd=":DATA {hex}")
    usb = FakeUsb()
    endpoint = UsbEndpoint(cfg, transport=usb, poll_cmd=":STAT?")
    endpoint.open()
    endpoint.send_pattern(bytes.fromhex("AA55"))
    assert usb.writes == [":DATA AA55"]
    st = endpoint.status()
    assert st["connected"] is True and st["done"] is True
    assert endpoint.read_lines() == [] and endpoint.read_bytes() == b""
    assert "send_pattern" in endpoint.capabilities()
    endpoint.close()
    assert usb.connected is False


def test_factory_selects_adapter_from_config(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        """
[sender]
mode = "network"
[sender.network]
role = "client"
host = "127.0.0.1"
port = 9001
""",
        encoding="utf-8",
    )
    cfg = load_config(p)
    assert isinstance(create_sender_endpoint(cfg), SocketEndpoint)

    p.write_text(
        """
[sender]
mode = "usb"
[sender.usb]
interface = "cdc"
""",
        encoding="utf-8",
    )
    cfg = load_config(p)
    assert isinstance(create_sender_endpoint(cfg), SerialEndpoint)

    p.write_text(
        """
[sender]
mode = "usb"
[sender.usb]
interface = "usbtmc"
scpi_pattern_cmd = ":DATA {hex}"
[sender.logs]
kind = "status"
poll_cmd = ":STAT?"
""",
        encoding="utf-8",
    )
    cfg = load_config(p)
    assert isinstance(create_sender_endpoint(cfg), UsbEndpoint)
