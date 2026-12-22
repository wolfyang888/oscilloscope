"""Tests for waveform acquisition and candlestick conversion."""

from __future__ import annotations

import pytest

from dho_capture.waveform import (
    Candle,
    Preamble,
    Waveform,
    candles_to_csv,
    read_waveform,
    read_waveform_file,
    samples_to_candles,
)
from dho_capture.utils.ieee488 import build_binary_block


PREAMBLE_TEXT = "0,0,1000,1,1.000000E-8,-5.000000E-6,0.000000E-12,4.000000E-03,0,128"


class FakeTransport:
    def __init__(self, payload: bytes, preamble: str = PREAMBLE_TEXT):
        self.payload = payload
        self.preamble = preamble
        self.writes: list[str] = []
        self.queries: list[str] = []

    def write(self, cmd: str) -> None:
        self.writes.append(cmd)

    def query(self, cmd: str) -> str:
        self.queries.append(cmd)
        if "PREamble" in cmd:
            return self.preamble
        return ""

    def query_binary(self, cmd: str) -> bytes:
        self.queries.append(cmd)
        return self.payload


def test_preamble_parse():
    p = Preamble.parse(PREAMBLE_TEXT)
    assert p.format == 0
    assert p.type == 0
    assert p.points == 1000
    assert p.count == 1
    assert p.xincrement == 1e-8
    assert p.yincrement == 4e-3
    assert p.yreference == 128


def test_preamble_parse_bad_field_count():
    with pytest.raises(ValueError, match="10 fields"):
        Preamble.parse("0,0,100")


def test_read_waveform_byte():
    # BYTE codes around yorigin=128, yincrement=0.004 -> volts = (code-128)*0.004
    payload = build_binary_block(bytes([128, 138, 128, 118]))
    t = FakeTransport(payload)
    wf = read_waveform(t, channel="CHANnel2", mode="RAW", fmt="BYTE", points=4)
    assert wf.channel == "CHANnel2"
    assert len(wf) == 4
    assert wf.voltages_v == pytest.approx([0.0, 0.04, 0.0, -0.04])
    assert ":WAVeform:SOURce CHANnel2" in t.writes
    assert ":WAVeform:MODE RAW" in t.writes
    assert ":WAVeform:POINts 4" in t.writes
    assert any("DATA?" in q for q in t.queries)


def test_read_waveform_word_little_endian():
    codes = [128, 1000, 128, 60]
    payload = build_binary_block(b"".join(c.to_bytes(2, "little") for c in codes))
    t = FakeTransport(payload)
    wf = read_waveform(t, fmt="WORD")
    assert wf.voltages_v == pytest.approx([0.0, 3.488, 0.0, -0.272])


def test_samples_to_candles_basic():
    # window=4, two candles
    values = [0.0, 1.0, 2.0, 3.0, 3.0, 2.0, 1.0, 0.0]
    candles = samples_to_candles(values, window=4, xincrement=0.01)
    assert len(candles) == 2
    c0, c1 = candles
    assert (c0.open, c0.high, c0.low, c0.close) == (0.0, 3.0, 0.0, 3.0)
    assert c0.is_up
    assert (c1.open, c1.high, c1.low, c1.close) == (3.0, 3.0, 0.0, 0.0)
    assert not c1.is_up
    assert c0.t_end == pytest.approx(0.03)


def test_candle_zero_crossings_as_volume():
    # signal crosses zero twice in this window
    values = [-1.0, -0.5, 0.5, 1.0, 0.5, -0.5, -1.0]
    c = samples_to_candles(values, window=7)[0]
    assert c.zero_crossings == 2


def test_candles_from_waveform_uses_preamble_dt():
    pre = Preamble.parse(PREAMBLE_TEXT)
    wf = Waveform(
        channel="CHANnel1", mode="NORMal", fmt="BYTE",
        times_s=[], voltages_v=[0.0, 1.0, 2.0, 3.0], preamble=pre,
    )
    c = samples_to_candles(wf, window=4)[0]
    assert c.t_end - c.t_start == pytest.approx(3e-8)


def test_candles_to_csv():
    candles = samples_to_candles([0.0, 1.0, 2.0, 3.0], window=4)
    csv = candles_to_csv(candles)
    lines = csv.strip().splitlines()
    assert lines[0].startswith("index,t_start_s")
    assert "up" in lines[1]


def test_window_validation():
    with pytest.raises(ValueError, match="window"):
        samples_to_candles([1.0, 2.0], window=1)


def test_read_rigol_native_csv(tmp_path):
    p = tmp_path / "dizhuxiaxing0.csv"
    p.write_text(
        "CH1V,t0 =-3.160000e-03, tInc = 6.400000e-09,\n"
        "+4.663600e+01,,\n"
        "+4.675333e+01,,\n",
        encoding="utf-8",
    )
    wf = read_waveform_file(p)
    assert wf.channel == "CHANnel1"
    assert wf.mode == "RAW"
    assert wf.voltages_v == pytest.approx([46.636, 46.75333])
    assert wf.times_s == pytest.approx([-3.16e-3, -3.16e-3 + 6.4e-9])
    assert wf.preamble.xincrement == pytest.approx(6.4e-9)
    assert wf.preamble.xorigin == pytest.approx(-3.16e-3)


def test_invalid_mode_and_format():
    t = FakeTransport(build_binary_block(b"\x80"))
    with pytest.raises(ValueError, match="mode"):
        read_waveform(t, mode="BOGUS")
    with pytest.raises(ValueError, match="fmt"):
        read_waveform(t, fmt="BOGUS")
