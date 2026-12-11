"""plan3 §3.4: SenderService replaces SerialSyncService without regressions."""

from dho_capture.serial_service import SerialSyncService
from dho_capture.sender_adapters import SerialEndpoint
from dho_capture.sender_service import SenderService


def test_old_name_is_alias_of_new_service():
    assert SerialSyncService is SenderService


def test_serial_endpoint_exposes_capabilities_and_writes(tmp_path):
    from dho_capture.config import SerialConfig
    from dho_capture.clock import Clock

    cfg = SerialConfig(port="COM9", baudrate=115200)
    endpoint = SerialEndpoint(cfg, Clock())
    caps = endpoint.capabilities()
    assert {"read_bytes", "read_lines", "send_pattern", "status"} <= caps
    assert endpoint.status()["endpoint"] == "serial"

    class FakeSerial:
        in_waiting = 0

        def __init__(self, **kwargs):
            self.written = []

        def read(self, n):
            return b""

        def write(self, data):
            self.written.append(data)
            return len(data)

        def close(self):
            pass

    handle = FakeSerial()
    endpoint.reader._handle = handle
    assert endpoint.send_pattern(b"AA") == 2
    assert handle.written == [b"AA"]


def test_serial_endpoint_preserves_recent_lines():
    from dho_capture.config import SerialConfig
    from dho_capture.clock import Clock
    endpoint = SerialEndpoint(SerialConfig(), Clock())
    endpoint.reader._emit("ERROR", False)
    assert endpoint.read_lines() == ["ERROR"]
    assert endpoint.read_bytes() == b"ERROR"
    assert [line.text for line in endpoint.recent_lines()] == ["ERROR"]
