"""Mock VISA resource implementing write/query/read_raw for offline tests."""

from dho_capture.utils.ieee488 import build_binary_block


class FakeVisaResource:
    def __init__(self, idn: str = "RIGOL TECHNOLOGIES,DHO924S,DS1A000000001,00.01.05"):
        self.resource_name = "USB::0x1AB1::0x044C::DS1A000000001::INSTR"
        self.idn = idn
        self.timeout = None
        self.last_query = ""
        self.closed = False
        self._read_buf = b""

    def write(self, cmd: str):
        self.last_query = cmd.strip()
        if "DATA?" in cmd.upper():
            self._read_buf = build_binary_block(b"\x89PNG\r\n\x1a\n" + b"fake-image-data")
        else:
            self._read_buf = b""

    def query(self, cmd: str) -> str:
        self.last_query = cmd.strip()
        if cmd.strip().upper() == "*IDN?":
            return self.idn + "\n"
        if cmd.strip().upper() == ":TRIGger:STATus?".upper():
            return "TD\n"
        return "\n"

    def read_raw(self, size: int | None = None) -> bytes:
        if size is None:
            data, self._read_buf = self._read_buf, b""
            return data
        data = self._read_buf[:size]
        self._read_buf = self._read_buf[size:]
        return data

    def close(self):
        self.closed = True
