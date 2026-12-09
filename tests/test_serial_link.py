import threading
import time
from types import SimpleNamespace

from dho_capture.clock import Clock
from dho_capture.serial_link import SerialReader


class FakeSerial:
    """Deterministic serial stub: feeds queued chunks, honours stop."""

    instances: list["FakeSerial"] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.chunks: list[bytes] = []
        self.in_waiting = 0
        self.closed = False
        self.fail_when_empty = False
        FakeSerial.instances.append(self)

    def read(self, n):
        if self.chunks:
            chunk = self.chunks.pop(0)
            self.in_waiting = 0
            return chunk
        if self.fail_when_empty:
            raise OSError("device unplugged")
        time.sleep(0.005)
        return b""

    def close(self):
        self.closed = True

    @classmethod
    def factory(cls, **kwargs):
        return cls(**kwargs)


def cfg(**over):
    base = dict(port="COM9", baudrate=115200, bytesize=8, parity="N",
                stopbits=1, buffer_lines=100, max_line_bytes=16, reconnect_ms=10)
    base.update(over)
    return SimpleNamespace(**base)


def test_lines_are_timestamps_and_stripped():
    FakeSerial.instances.clear()
    lines = []
    reader = SerialReader(cfg(), Clock(), lines.append, serial_factory=FakeSerial.factory)
    handle_holder = {}

    def factory(**kwargs):
        handle = FakeSerial.factory(**kwargs)
        handle_holder["h"] = handle
        handle.chunks = [b"ERROR: uart timeout\r\n", b"TEST DONE 42\n"]
        return handle

    reader._factory = factory
    reader.start()
    # wait until both lines arrive
    for _ in range(200):
        if len(lines) >= 2:
            break
        time.sleep(0.01)
    reader.stop()

    assert len(lines) == 2
    assert lines[0].text == "ERROR: uart timeout"
    assert lines[0].seq == 1 and lines[1].seq == 2
    assert lines[0].mono_ns < lines[1].mono_ns
    assert lines[0].port == "COM9"
    assert handle_holder["h"].kwargs["timeout"] == 0.05
    assert handle_holder["h"].closed


def test_overlong_line_is_truncated_and_flagged():
    events = []
    lines = []
    reader = SerialReader(cfg(max_line_bytes=8), Clock(), lines.append,
                          on_event=events.append, serial_factory=FakeSerial.factory)
    holder = {}

    def factory(**kwargs):
        h = FakeSerial.factory(**kwargs)
        holder["h"] = h
        h.chunks = [b"ABCDEFGHIJKLMNOPQRST"]  # no newline at all
        return h

    reader._factory = factory
    reader.start()
    for _ in range(200):
        if len(lines) >= 2:
            break
        time.sleep(0.01)
    reader.stop()

    assert len(lines) == 2
    assert lines[0].text == "ABCDEFGH"
    assert lines[0].truncated is True
    assert reader.stats()["truncated"] == 2
    assert any(e["type"] == "truncate" for e in events)


def test_reconnect_after_failure_and_recovery():
    lines = []
    events = []
    state = {"attempt": 0}

    def factory(**kwargs):
        state["attempt"] += 1
        if state["attempt"] == 1:
            h = FakeSerial.factory(**kwargs)
            h.chunks = [b"first\n"]
            h.fail_when_empty = True  # simulate cable pull after first line
            return h
        h = FakeSerial.factory(**kwargs)
        h.chunks = [b"recovered\n"]
        return h

    reader = SerialReader(cfg(reconnect_ms=10), Clock(), lines.append,
                          on_event=events.append, serial_factory=factory)
    reader.start()
    for _ in range(400):
        if any(line.text == "recovered" for line in lines):
            break
        time.sleep(0.01)
    reader.stop()

    assert [line.text for line in lines] == ["first", "recovered"]
    assert any(e["type"] == "reconnect" and "OSError" in e.get("error", "") for e in events)
    assert reader.stats()["reconnects"] >= 1


def test_drop_counter_is_exposed():
    reader = SerialReader(cfg(), Clock(), lambda _l: None, serial_factory=FakeSerial.factory)
    reader.drop(3, "raw_queue_full")
    stats = reader.stats()
    assert stats["dropped"] == 3
