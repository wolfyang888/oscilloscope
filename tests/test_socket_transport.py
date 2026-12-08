"""End-to-end tests of the stdlib socket SCPI transport against a mock server."""

from __future__ import annotations

import socket
import threading
from pathlib import Path

import pytest

from dho_capture.errors import ScopeNotConnectedError, ScopeTimeoutError
from dho_capture.utils.ieee488 import build_binary_block

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"mock-png-data" * 20
IDN = "RIGOL TECHNOLOGIES,DHO924S,DS1A000000001,00.01.05"


class MockScpiServer:
    """Minimal TCP SCPI server on an ephemeral port."""

    def __init__(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.commands: list[str] = []

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                pass
        except OSError:
            pass
        self._sock.close()
        self._thread.join(timeout=1)

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket):
        buf = b""
        conn.settimeout(2.0)
        try:
            while not self._stop.is_set():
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
                    if not cmd:
                        continue
                    self.commands.append(cmd)
                    upper = cmd.upper()
                    if upper == "*IDN?":
                        conn.sendall(IDN.encode() + b"\n")
                    elif "DISP" in upper and "DATA?" in upper:
                        conn.sendall(build_binary_block(PNG_BYTES) + b"\n")
                    elif upper.endswith("?"):
                        conn.sendall(b"TD\n")
                    else:
                        conn.sendall(b"\n")
        except OSError:
            pass
        finally:
            conn.close()


@pytest.fixture
def mock_server():
    server = MockScpiServer().start()
    yield server
    server.stop()


def test_query_and_query_binary(mock_server):
    from dho_capture.socket_transport import SocketTransport

    t = SocketTransport("127.0.0.1", port=mock_server.port, timeout_ms=2000)
    t.connect()
    assert t.query("*IDN?") == IDN
    raw = t.query_binary(":DISPlay:DATA? PNG")
    assert raw.startswith(b"#")
    from dho_capture.utils.ieee488 import parse_binary_block

    assert parse_binary_block(raw) == PNG_BYTES
    t.close()


def test_binary_trailing_newline_does_not_pollute_next_query(mock_server):
    from dho_capture.socket_transport import SocketTransport

    t = SocketTransport("127.0.0.1", port=mock_server.port, timeout_ms=2000)
    t.connect()
    t.query_binary(":DISPlay:DATA? PNG")
    assert t.query("*IDN?") == IDN
    t.close()


def test_capture_image_and_save(mock_server, tmp_path):
    from dho_capture.socket_transport import SocketTransport
    from dho_capture.screenshot import capture_image, save_capture

    t = SocketTransport("127.0.0.1", port=mock_server.port, timeout_ms=2000)
    t.connect()
    payload = capture_image(t, "PNG")
    assert payload == PNG_BYTES
    result = save_capture(payload, "PNG", tmp_path, idn=IDN)
    assert Path(result.file).exists()
    assert (tmp_path / "manifest.json").exists()
    t.close()


def test_parse_resource_ip():
    from dho_capture.socket_transport import parse_resource_ip

    assert parse_resource_ip("TCPIP::192.168.1.100::5025::SOCKET") == ("192.168.1.100", 5025)
    assert parse_resource_ip("TCPIP::10.0.0.1::INSTR") == ("10.0.0.1", 5025)


def test_connection_refused():
    from dho_capture.socket_transport import SocketTransport

    # Find a port that is almost certainly closed.
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    closed_port = s.getsockname()[1]
    s.close()
    t = SocketTransport("127.0.0.1", port=closed_port, timeout_ms=500)
    with pytest.raises(ScopeNotConnectedError):
        t.connect()


def test_cli_probe_and_capture(mock_server, tmp_path):
    import json
    from dho_capture import cli

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[connection]\nmode = \"socket\"\nip = \"127.0.0.1\"\ntimeout_ms = 2000\n",
        encoding="utf-8",
    )
    # Inject port by monkeypatching the transport factory target.
    orig = cli.SocketTransport

    def patched(host, port=5025, timeout_ms=2000):
        return orig(host, port=mock_server.port, timeout_ms=timeout_ms)

    cli.SocketTransport = patched
    try:
        out = tmp_path / "probe.json"
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["--config", str(cfg), "probe"])
        assert rc == 0
        data = json.loads(buf.getvalue())
        assert data["ok"] is True
        assert data["model"] == "DHO924S"

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(
                ["--config", str(cfg), "capture", "--format", "PNG", "--output", str(tmp_path / "shots")]
            )
        assert rc == 0
        data = json.loads(buf.getvalue())
        assert data["ok"] is True
        assert data["bytes"] == len(PNG_BYTES)
        assert Path(data["path"]).exists()
    finally:
        cli.SocketTransport = orig
