"""plan3 step 4: one-command pipeline, report and CLI surface."""

from dho_capture import consistency
from dho_capture.cli import build_parser
from dho_capture.consistency import run_consistency
from dho_capture.consistency_report import load_result, render_report, write_report
from dho_capture.capture_raw import RawCapture
from dho_capture.golden import DEFAULT_SYNC_HEADER
from dho_capture.logic import infer_logic_params
from dho_capture.uart_replay import bus_events_to_records
from dho_capture.waveform import Preamble, Waveform

A1 = DEFAULT_SYNC_HEADER + bytes.fromhex("010203")
BAUD = 115200
SRATE = BAUD * 16


def _waveform(levels):
    dt = 1.0 / SRATE
    pre = Preamble(1, 2, len(levels), 1, dt, 0, 0, 1e-3, 0, 0)
    return Waveform("CHANnel1", "RAW", "WORD",
                    [i * dt for i in range(len(levels))],
                    [float(v) for v in levels], pre)


def _uart_levels(data):
    out = []
    for byte in data:
        bits = [0] + [(byte >> b) & 1 for b in range(8)] + [1]
        for bit in bits:
            out.extend([bit] * 16)
    out.extend([1] * 16)
    return out


def _patch_capture(monkeypatch, session_dir, levels, *, ok=True):
    wf = _waveform(levels)

    def fake_capture(transport, **kwargs):
        waveform_path = session_dir / "waveform_raw.csv"
        waveform_path.parent.mkdir(parents=True, exist_ok=True)
        waveform_path.write_text("index,time_s,voltage_v\n", encoding="utf-8")
        return RawCapture(
            waveform=wf, srate_hz=SRATE, mdepth=len(levels), acq_type="NORM",
            points=len(levels), logic_params=infer_logic_params(wf.voltages_v),
            levels=levels, ok=ok,
            reasons=[] if ok else ["采样率不足"],
            waveform_path=waveform_path,
        )

    monkeypatch.setattr(consistency, "capture_raw", fake_capture)


def test_run_consistency_passes_with_two_engines(tmp_path, monkeypatch):
    session_dir = tmp_path / "S1"
    levels = _uart_levels(A1)
    _patch_capture(monkeypatch, session_dir, levels)
    bus_records = bus_events_to_records(
        [type("E", (), {"t_s": i * 10 / SRATE, "value": b})() for i, b in enumerate(A1)],
        baudrate=BAUD,
    )
    result = run_consistency(
        object(), a1=A1, baudrate=BAUD, bus=0, sync_header=DEFAULT_SYNC_HEADER,
        output_dir=session_dir, bus_events=bus_records,
    )
    assert result["verdict"] == "PASS"
    assert result["decode"]["engines_agree"] is True
    assert result["compare"]["differences"] == []
    assert (session_dir / "result.json").is_file()
    assert (session_dir / "report.html").is_file()
    assert load_result(session_dir)["verdict"] == "PASS"
    assert "PASS" in render_report(result)


def test_run_consistency_is_inconclusive_on_bad_capture(tmp_path, monkeypatch):
    session_dir = tmp_path / "S2"
    _patch_capture(monkeypatch, session_dir, _uart_levels(A1), ok=False)
    result = run_consistency(
        object(), a1=A1, baudrate=BAUD, bus=0,
        sync_header=DEFAULT_SYNC_HEADER, output_dir=session_dir,
    )
    assert result["verdict"] == "INCONCLUSIVE"
    assert "采样率不足" in result["reason"]


def test_consistency_cli_parser_and_report_regeneration(tmp_path):
    parser = build_parser()
    args = parser.parse_args([
        "--config", "examples/config.toml", "consistency", "run",
        "--protocol", "uart", "--channel", "CHANnel3", "--baudrate", "921600",
        "--golden", "vectors/a1.hex", "--sync-header", "AA 55 A6 5A",
    ])
    assert args.command == "consistency"
    assert args.consistency_action == "run"
    assert args.baudrate == 921600 and args.channel == "CHANnel3"

    args2 = parser.parse_args([
        "consistency", "report", "--session", "session_1",
    ])
    assert args2.consistency_action == "report"

    result = {"verdict": "FAIL", "reason": "test", "compare": {"differences": [
        {"kind": "VALUE", "index": 2, "value_a": 1, "value_b": 2,
         "bits": [0], "t_start_s": 0.0}
    ]}}
    session = tmp_path / "S3"
    write_report(session, result)
    text = (session / "report.html").read_text(encoding="utf-8")
    assert "FAIL" in text and "VALUE" in text
