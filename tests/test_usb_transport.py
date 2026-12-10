"""Unit tests for the dependency-free USB TMC transport (no hardware needed)."""

from __future__ import annotations

import json
import struct
from collections import deque
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest

from dho_capture import cli
from dho_capture.config import load_config
from dho_capture.errors import ScopeNotConnectedError, ScopeTimeoutError
from dho_capture.transport import ScopeTransport
from dho_capture.usbtmc import (
    MSG_DEV_DEP_MSG_IN,
    UsbTmcSession,
    build_bulk_in_request,
    build_bulk_out,
    parse_bulk_in_header,
)
from dho_capture.usb_transport import (
    UsbTmcTransport,
    parse_usb_resource,
    to_visa_usb_resource,
)
from dho_capture.utils.ieee488 import build_binary_block, find_binary_block, parse_binary_block

IDN = "RIGOL TECHNOLOGIES,DHO924S,DS1A000000001,00.01.05"
PNG = b"\x89PNG\r\n\x1a\n" + b"fake-image" * 30


class FakeTmcChannel:
    """Replies to Bulk-IN requests with pre-queued payloads."""

    def __init__(self, payloads: list[bytes], max_packet_size: int = 64):
        self.payloads = deque(payloads)
        self.max_packet_size = max_packet_size
        self.writes: list[bytes] = []
        self.pending = bytearray()
        self.closed = False

    def bulk_write(self, data: bytes) -> None:
        self.writes.append(data)
        if data[0] != 0x02:  # only Bulk-IN requests trigger a response
            return
        tag = data[1]
        payload = self.payloads.popleft()
        header = (
            struct.pack("<BBBx", MSG_DEV_DEP_MSG_IN, tag, (~tag) & 0xFF)
            + struct.pack("<LBxxx", len(payload), 1)
        )
        self.pending.extend(header + payload)

    def bulk_read(self, size: int) -> bytes:
        chunk = bytes(self.pending[: min(size, self.max_packet_size)])
        del self.pending[: len(chunk)]
        return chunk

    def control_out(self, request: int, value: int, index: int, data: bytes) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def make_transport_with_fake(payloads: list[bytes]) -> tuple[UsbTmcTransport, FakeTmcChannel]:
    transport = UsbTmcTransport(vid=0x1AB1, pid=0x044C)
    channel = FakeTmcChannel(payloads)
    transport._channel = channel
    transport._session = UsbTmcSession(channel)
    return transport, channel


def test_bulk_out_header_and_padding():
    frame = build_bulk_out(5, b"*IDN?\n")
    assert frame[:4] == bytes([0x01, 5, 0xFA, 0])
    assert struct.unpack_from("<I", frame, 4)[0] == 6
    assert frame[8] == 1
    assert frame[12:] == b"*IDN?\n\x00\x00"


def test_bulk_in_request_header():
    frame = build_bulk_in_request(7, 1024)
    assert frame[:4] == bytes([0x02, 7, 0xF8, 0])
    assert struct.unpack_from("<I", frame, 4)[0] == 1024
    assert frame[8:12] == b"\x00" * 4


def test_bulk_in_header_valid_and_invalid():
    raw = struct.pack("<BBBx", 0x02, 9, 0xF6) + struct.pack("<LBxxx", 32, 1)
    header = parse_bulk_in_header(raw)
    assert header.tag == 9 and header.transfer_size == 32 and header.eom
    with pytest.raises(ScopeTimeoutError, match="MsgID"):
        parse_bulk_in_header(struct.pack("<BBBx", 0x99, 1, 0xFE) + struct.pack("<LBxxx", 1, 1))
    with pytest.raises(ScopeTimeoutError, match="inverse"):
        parse_bulk_in_header(struct.pack("<BBBx", 0x02, 1, 0x00) + struct.pack("<LBxxx", 1, 1))
    with pytest.raises(ScopeTimeoutError, match="Truncated"):
        parse_bulk_in_header(b"\x02\x01")


def test_session_splits_long_commands_by_packet_size():
    channel = FakeTmcChannel([b"ok\n"], max_packet_size=16)
    session = UsbTmcSession(channel)
    session.send(b"A" * 40)
    assert len(channel.writes) == 3
    assert all(w[0] == 0x01 for w in channel.writes)
    assert [w[1] for w in channel.writes] == [1, 2, 3]
    assert channel.writes[-1][8] == 1  # EOM only on the last chunk
    assert channel.writes[0][8] == 0


def test_session_reassembles_multi_transfer_message():
    payload = b"X" * 200
    channel = FakeTmcChannel([payload], max_packet_size=64)
    session = UsbTmcSession(channel)
    assert session.receive(200) == payload


def test_session_accepts_device_assigned_tag():
    """DHO-series firmware answers with its own bTag counter, not the host one."""

    class OwnTagChannel(FakeTmcChannel):
        def bulk_write(self, data: bytes) -> None:
            self.writes.append(data)
            if data[0] == 0x02:
                self.pending.extend(
                    struct.pack("<BBBx", 0x02, 99, (~99) & 0xFF)
                    + struct.pack("<LBxxx", 3, 1)
                    + b"ok\n"
                )

    session = UsbTmcSession(OwnTagChannel([]))
    assert session.receive(16) == b"ok\n"


def test_session_drains_stale_responses():
    """Queued answers from an aborted session are discarded by drain()."""

    class StaleChannel(FakeTmcChannel):
        def bulk_write(self, data: bytes) -> None:
            self.writes.append(data)
            if data[0] == 0x02 and self.payloads:
                payload = self.payloads.popleft()
                self.pending.extend(
                    struct.pack("<BBBx", 0x02, 7, (~7) & 0xFF)
                    + struct.pack("<LBxxx", len(payload), 1)
                    + payload
                )

    channel = StaleChannel([b"leftover-image-bytes"])
    session = UsbTmcSession(channel)
    assert session.drain(quiet_ms=20) > 0
    session.channel.payloads.append(b"fresh\n")
    assert session.receive(16) == b"fresh\n"


def test_query_and_query_binary_over_fake_usbtmc():
    transport, channel = make_transport_with_fake(
        [(IDN + "\n").encode(), build_binary_block(PNG) + b"\n"]
    )
    assert transport.query("*IDN?") == IDN
    raw = transport.query_binary(":DISPlay:DATA? PNG")
    assert parse_binary_block(raw) == PNG
    assert channel.writes[0][12:] == b"*IDN?\n\x00\x00"
    transport.close()
    assert channel.closed


def test_binary_query_waits_for_full_block():
    transport, _ = make_transport_with_fake(
        [build_binary_block(PNG)[:20], build_binary_block(PNG)[20:]]
    )
    assert parse_binary_block(transport.query_binary(":DISP:DATA? PNG")) == PNG


def test_find_binary_block_partial_and_complete():
    block = build_binary_block(b"abc")
    assert find_binary_block(block[:4]) is None
    assert find_binary_block(block) == (block, len(block))
    assert find_binary_block(b"garbage") is None


def test_parse_usb_resource():
    assert parse_usb_resource("USB::0x1AB1::0x044C::DS1A0001::INSTR") == (
        0x1AB1, 0x044C, "DS1A0001"
    )
    assert parse_usb_resource("USB::1AB1::044C::INSTR") == (0x1AB1, 0x044C, "")
    with pytest.raises(Exception):
        parse_usb_resource("TCPIP::192.168.1.1::INSTR")


def test_to_visa_usb_resource():
    assert to_visa_usb_resource("USB::0x1AB1::0x044C::S1::INSTR") == (
        "USB0::0x1AB1::0x044C::S1::0::INSTR"
    )
    # Standard VISA name passes through unchanged.
    assert to_visa_usb_resource("USB0::0x1AB1::0x044C::S1::0::INSTR") == (
        "USB0::0x1AB1::0x044C::S1::0::INSTR"
    )


def test_config_usb_defaults():
    cfg = load_config(Path(__file__).resolve().parents[1] / "examples" / "config.toml")
    assert cfg.connection.vid == 0x1AB1
    assert cfg.connection.pid == 0x044C
    assert cfg.connection.serial == ""


def test_cli_make_transport_usb_mode_prefers_pyvisa(monkeypatch):
    """When PyVISA is available it wins, and USB:: shorthand becomes a VISA name."""
    monkeypatch.setattr(cli, "_pyvisa_available", lambda: True)
    cfg = load_config(Path(__file__).resolve().parents[1] / "examples" / "config.toml")
    cfg.connection.mode = "usb"
    cfg.connection.resource = "USB::0x1AB1::0x044C::SERIAL42::INSTR"
    transport, desc = cli.make_transport(cfg)
    assert isinstance(transport, ScopeTransport)
    assert desc == "USB0::0x1AB1::0x044C::SERIAL42::0::INSTR"


def test_cli_make_transport_usb_mode_native_fallback(monkeypatch):
    """Without PyVISA on Windows the native WinUSB channel is used."""
    monkeypatch.setattr(cli, "_pyvisa_available", lambda: False)
    monkeypatch.setattr(cli, "os_name", lambda: "windows")
    cfg = load_config(Path(__file__).resolve().parents[1] / "examples" / "config.toml")
    cfg.connection.mode = "usb"
    cfg.connection.resource = "USB::0x1AB1::0x044C::SERIAL42::INSTR"
    transport, desc = cli.make_transport(cfg)
    assert isinstance(transport, UsbTmcTransport)
    assert transport.vid == 0x1AB1 and transport.serial == "SERIAL42"
    assert desc.endswith("SERIAL42::INSTR")


def test_cli_make_transport_usb_non_windows_without_pyvisa(monkeypatch):
    """On Linux/macOS without PyVISA USB must fail with a driver hint, not crash."""
    monkeypatch.setattr(cli, "_pyvisa_available", lambda: False)
    monkeypatch.setattr(cli, "os_name", lambda: "linux")
    cfg = load_config(Path(__file__).resolve().parents[1] / "examples" / "config.toml")
    cfg.connection.mode = "usb"
    with pytest.raises(ScopeNotConnectedError, match="No USB TMC device found"):
        cli.make_transport(cfg)


def test_cli_list_usb(monkeypatch):
    monkeypatch.setattr(cli, "_pyvisa_available", lambda: False)
    monkeypatch.setattr(cli, "os_name", lambda: "windows")
    monkeypatch.setattr(
        UsbTmcTransport, "list_resources",
        staticmethod(lambda *a, **k: ["USB::1AB1::044C::S1::INSTR"]),
    )
    buf = StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["list-usb"])
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["resources"] == ["USB::1AB1::044C::S1::INSTR"]
    assert payload["platform"] == "windows"
    assert payload["native_usb"] is True


def test_cli_list_usb_uses_pyvisa_on_linux(monkeypatch):
    monkeypatch.setattr(cli, "os_name", lambda: "linux")
    monkeypatch.setattr(cli, "_pyvisa_available", lambda: True)
    monkeypatch.setattr(
        ScopeTransport, "list_resources",
        staticmethod(lambda: ["USB0::0x1AB1::0x044C::S1::0::INSTR", "ASRL::/dev/ttyS0::INSTR"]),
    )
    buf = StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["list-usb"])
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["resources"] == ["USB0::0x1AB1::0x044C::S1::0::INSTR"]
    assert payload["platform"] == "linux"
    assert payload["native_usb"] is False


def test_cli_make_transport_lan_prefers_vxi11(monkeypatch):
    """LAN mode uses PyVISA VXI-11 (TCPIP::ip::INSTR), not raw socket 5025."""
    monkeypatch.setattr(cli, "_pyvisa_available", lambda: True)
    cfg = load_config(Path(__file__).resolve().parents[1] / "examples" / "config.toml")
    cfg.connection.mode = "lan"
    cfg.connection.ip = "192.168.17.114"
    cfg.connection.resource = ""
    transport, desc = cli.make_transport(cfg)
    assert isinstance(transport, ScopeTransport)
    assert desc == "TCPIP::192.168.17.114::INSTR"


def test_cli_make_transport_lan_falls_back_to_socket_without_pyvisa(monkeypatch):
    """Without PyVISA, LAN mode falls back to the stdlib raw socket transport."""
    from dho_capture.socket_transport import SocketTransport

    monkeypatch.setattr(cli, "_pyvisa_available", lambda: False)
    cfg = load_config(Path(__file__).resolve().parents[1] / "examples" / "config.toml")
    cfg.connection.mode = "lan"
    cfg.connection.ip = "192.168.17.114"
    cfg.connection.resource = ""
    transport, desc = cli.make_transport(cfg)
    assert isinstance(transport, SocketTransport)
    assert desc == "192.168.17.114:5025"


def test_cli_make_transport_lan_with_explicit_socket_resource(monkeypatch):
    """An explicit ::SOCKET resource forces raw socket even in LAN mode."""
    from dho_capture.socket_transport import SocketTransport

    monkeypatch.setattr(cli, "_pyvisa_available", lambda: True)
    cfg = load_config(Path(__file__).resolve().parents[1] / "examples" / "config.toml")
    cfg.connection.mode = "lan"
    cfg.connection.resource = "TCPIP::192.168.17.114::5025::SOCKET"
    transport, desc = cli.make_transport(cfg)
    assert isinstance(transport, SocketTransport)
    assert desc == "192.168.17.114:5025"


def test_cli_make_transport_lan_prefers_vxi11(monkeypatch):
    """LAN mode uses PyVISA VXI-11 (TCPIP::ip::INSTR), not raw socket 5025."""
    monkeypatch.setattr(cli, "_pyvisa_available", lambda: True)
    cfg = load_config(Path(__file__).resolve().parents[1] / "examples" / "config.toml")
    cfg.connection.mode = "lan"
    cfg.connection.ip = "192.168.17.114"
    cfg.connection.resource = ""
    transport, desc = cli.make_transport(cfg)
    assert isinstance(transport, ScopeTransport)
    assert desc == "TCPIP::192.168.17.114::INSTR"


def test_cli_make_transport_lan_falls_back_to_socket_without_pyvisa(monkeypatch):
    """Without PyVISA, LAN mode falls back to the stdlib raw socket transport."""
    from dho_capture.socket_transport import SocketTransport

    monkeypatch.setattr(cli, "_pyvisa_available", lambda: False)
    cfg = load_config(Path(__file__).resolve().parents[1] / "examples" / "config.toml")
    cfg.connection.mode = "lan"
    cfg.connection.ip = "192.168.17.114"
    cfg.connection.resource = ""
    transport, desc = cli.make_transport(cfg)
    assert isinstance(transport, SocketTransport)
    assert desc == "192.168.17.114:5025"


def test_cli_make_transport_lan_with_explicit_socket_resource(monkeypatch):
    """An explicit ::SOCKET resource forces raw socket even in LAN mode."""
    from dho_capture.socket_transport import SocketTransport

    monkeypatch.setattr(cli, "_pyvisa_available", lambda: True)
    cfg = load_config(Path(__file__).resolve().parents[1] / "examples" / "config.toml")
    cfg.connection.mode = "lan"
    cfg.connection.resource = "TCPIP::192.168.17.114::5025::SOCKET"
    transport, desc = cli.make_transport(cfg)
    assert isinstance(transport, SocketTransport)
    assert desc == "192.168.17.114:5025"
