from dho_capture.bus_decode import (
    BusEvent, configure_rs232, locate_in_table, parse_bus_table, parse_time,
    printable_ratio,
)
from dho_capture.utils.ieee488 import build_binary_block
from tests.fake_transport import FakeScope


def test_parse_time_units():
    assert parse_time("-2.47us") == -2.47e-6
    assert parse_time("1.2ms") == 1.2e-3
    assert abs(parse_time("500ns") - 500e-9) < 1e-15
    assert parse_time("0.5") == 0.5
    assert parse_time("3s") == 3.0


def test_parse_bus_table_from_binary_block():
    text = "RS232\r\n-2.47us,69\r\n-2.444us,79\r\n1.2ms,10\r\n"
    raw = build_binary_block(text.encode("ascii"))
    events = parse_bus_table(raw)
    assert len(events) == 3
    assert abs(events[0].t_s + 2.47e-6) < 1e-12
    assert events[0].value == 69
    assert events[2].value == 10


def test_parse_bus_table_plain_text():
    events = parse_bus_table(b"PARALLEL\n-1us,1\n0us,0\n")
    assert [e.value for e in events] == [1, 0]


def test_garbage_detector():
    good = [BusEvent(0, 69), BusEvent(1e-6, 79)]
    bad = [BusEvent(0, 0), BusEvent(1e-6, 255)]
    assert printable_ratio(good) == 1.0
    assert printable_ratio(bad) == 0.0


def test_configure_rs232_command_order():
    tr = FakeScope()
    cmds = configure_rs232(tr, bus=1, channel="CHANnel2", baudrate=115200)
    assert cmds[0] == ":BUS1:MODE RS232"
    assert cmds[1] == ":BUS1:RS232:TX CHANnel2"
    assert tr.writes == cmds
    assert all(";" not in c for c in cmds)
