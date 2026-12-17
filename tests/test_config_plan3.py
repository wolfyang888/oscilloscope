"""plan3 v3 configuration sections and endpoint abstractions."""

import threading
from pathlib import Path

import pytest

from dho_capture.config import load_config
from dho_capture.endpoints import (
    CAP_READ_BYTES,
    CAP_READ_LINES,
    CAP_SEND_PATTERN,
    SenderEndpoint,
    ScopeTransportEndpoint,
)
from dho_capture.errors import ConfigError


def test_new_sender_receiver_sections(tmp_path):
    p = tmp_path / "plan3.toml"
    p.write_text(
        """
[sender]
mode = "network"
device_type = "generator"
golden_source = "downlink"
golden_file = "vectors/a1.hex"
sync_header = "AA 55 A6 5A"

[sender.network]
role = "client"
host = "192.168.1.50"
port = 9000
protocol = "tcp"
framing = "length_prefix"
encoding = "hex"
timeout_ms = 2500

[sender.logs]
kind = "status"
poll_cmd = ":SYSTem:STATus?"
poll_interval_ms = 50

[sender.events]
capture_mode = "rearm"
resume_after_capture = false
ignore_case = true
cooldown_ms = 500
rules = [{ name = "done", match = "contains", pattern = "COMPLETE", action = "trigger_capture" }]

[receiver]
mode = "vxi11"
ip = "192.168.1.100"
resource = "TCPIP0::192.168.1.100::inst0::INSTR"
vid = "0x1AB1"

[receiver.acquire]
waveform_mode = "RAW"
srate_hz = 0
points = 4096
waveform_channels = ["CHANnel3"]

[receiver.trigger]
source = "CHANnel3"
level_v = 0.5
""",
        encoding="utf-8",
    )
    cfg = load_config(p)

    assert cfg.sender.mode == "network"
    assert cfg.sender.device_type == "generator"
    assert cfg.sender.golden_source == "downlink"
    assert cfg.sender.network.host == "192.168.1.50"
    assert cfg.sender.network.encoding == "hex"
    assert cfg.sender.logs.kind == "status"
    assert cfg.sender.events.ignore_case is True
    assert cfg.sender.events.rules[0].cooldown_ms == 500

    assert cfg.receiver.mode == "vxi11"
    assert cfg.receiver.vid == 0x1AB1
    assert cfg.receiver.acquire.waveform_mode == "RAW"
    assert cfg.receiver.acquire.srate_hz == 0
    assert cfg.receiver.acquire.points == 4096
    assert cfg.receiver.trigger.source == "CHANnel3"
    assert cfg.receiver.trigger.level == 0.5

    # Legacy views see the effective values, so existing callers keep working.
    assert cfg.connection.mode == "vxi11"
    assert cfg.connection.resource == "TCPIP0::192.168.1.100::inst0::INSTR"
    assert cfg.trigger.source == "CHANnel3"
    assert cfg.trigger.level == 0.5
    assert cfg.record_screen.waveform_points == 4096
    assert cfg.serial.sync.capture_mode == "rearm"
    assert cfg.serial.sync.resume_after_capture is False
    assert cfg.serial.rules[0].name == "done"


def test_new_sections_win_over_legacy(tmp_path):
    p = tmp_path / "override.toml"
    p.write_text(
        """
[connection]
mode = "lan_socket"
ip = "10.0.0.1"

[serial]
port = "COM3"

[sender.serial]
port = "COM9"
baudrate = 921600

[receiver]
mode = "usb"
ip = "10.0.0.2"
""",
        encoding="utf-8",
    )
    cfg = load_config(p)
    assert cfg.connection.mode == "usb"
    assert cfg.connection.ip == "10.0.0.2"
    assert cfg.receiver.mode == "usb"
    assert cfg.sender.serial.port == "COM9"
    assert cfg.serial.port == "COM9"
    assert cfg.serial.baudrate == 921600


@pytest.mark.parametrize(
    "text, message",
    [
        ('[sender]\nmode = "bluetooth"\n', "sender.mode"),
        ('[sender.logs]\nkind = "audio"\n', "sender.logs.kind"),
        ('[receiver]\nmode = "spi"\n', "receiver.mode"),
        ('[receiver.acquire]\nwaveform_mode = "PEAK"\n', "waveform_mode"),
    ],
)
def test_invalid_plan3_choices(tmp_path, text, message):
    p = tmp_path / "bad.toml"
    p.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        load_config(p)


class FakeTransport:
    def __init__(self):
        self.commands = []
        self.closed = False

    def connect(self, descriptor):
        self.commands.append(("connect", descriptor))

    def close(self):
        self.closed = True

    def write(self, cmd):
        self.commands.append(("write", cmd))

    def query(self, cmd):
        self.commands.append(("query", cmd))
        return " 1.25E8 "

    def query_binary(self, cmd):
        self.commands.append(("binary", cmd))
        return b"#210abcd"


def test_sender_endpoint_is_abstract():
    with pytest.raises(TypeError):
        SenderEndpoint()  # type: ignore[abstract]


def test_scope_transport_endpoint_serializes_and_adapts():
    transport = FakeTransport()
    lock = threading.RLock()
    endpoint = ScopeTransportEndpoint(transport, lock=lock, descriptor="USB::123")
    assert endpoint.status()["connected"] is False
    endpoint.open()
    endpoint.open()  # idempotent
    assert endpoint.status()["connected"] is True
    assert endpoint.query(":ACQuire:SRATe?") == "1.25E8"
    endpoint.write(":STOP")
    assert endpoint.query_binary(":WAVeform:DATA?") == b"#210abcd"
    endpoint.close()
    endpoint.close()
    assert transport.closed is True
    assert transport.commands == [
        ("connect", "USB::123"),
        ("query", ":ACQuire:SRATe?"),
        ("write", ":STOP"),
        ("binary", ":WAVeform:DATA?"),
    ]
    assert CAP_READ_BYTES == "read_bytes"
    assert CAP_READ_LINES == "read_lines"
    assert CAP_SEND_PATTERN == "send_pattern"


def test_example_config_defaults_for_lsulc_realtime_record():
    cfg = load_config(
        Path(__file__).resolve().parents[1] / "examples" / "config.toml"
    )
    rs = cfg.record_screen
    assert rs.waveform_mode == "RAW"
    assert rs.waveform_points == 20000
    assert rs.waveform_read_format == "BYTE"
    assert rs.target_srate_hz == 5_000_000
    assert rs.decode_min_srate_hz == 2_000_000
    assert cfg.decode.decoder == "lsulc"
    assert cfg.decode.params["pps"] == "auto"
