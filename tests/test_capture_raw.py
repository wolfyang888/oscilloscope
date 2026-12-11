"""plan3 step 1: RAW capture and its precondition checks."""

from dho_capture.capture_raw import capture_raw
from dho_capture.logic import export_logic_csv, infer_logic_params, samples_to_logic
from dho_capture.waveform import Waveform, Preamble


def test_capture_raw_writes_stop_raw_run_and_succeeds(tmp_path):
    from fake_transport import FakeScope

    scope = FakeScope()
    result = capture_raw(scope, baudrate=115200, points=100,
                         output_dir=tmp_path / "session")
    assert result.ok, result.reasons
    assert result.srate_hz == 6.25e6
    assert result.points == 100
    assert scope.wrote(":STOP") and scope.wrote(":WAVeform:MODE RAW")
    assert scope.wrote(":RUN")
    assert result.waveform_path and result.waveform_path.is_file()
    assert result.logic_path and result.logic_path.is_file()
    assert abs(result.as_dict()["threshold"]["threshold_v"]) > 0


def test_low_sample_rate_is_reported_not_decoded():
    from fake_transport import FakeScope

    scope = FakeScope()
    scope.state[":ACQUIRE:SRATE?"] = "1.0E+6"  # < 16 * 115200
    result = capture_raw(scope, baudrate=115200, points=100)
    assert result.ok is False
    assert any("16×波特率" in reason for reason in result.reasons)
    assert scope.wrote(":RUN")  # never leave the scope frozen


def test_logic_threshold_and_hysteresis_from_signal():
    samples = [0.0] * 20 + [0.03] * 20
    params = infer_logic_params(samples)
    assert params.threshold_v == 0.015
    assert params.hysteresis_v > 0
    levels = samples_to_logic(samples, params)
    assert levels[:20] == [0] * 20
    assert levels[20:] == [1] * 20


def test_logic_csv_is_stable():
    pre = Preamble(1, 2, 3, 1, 1e-6, 0, 0, 1e-3, 0, 0)
    wf = Waveform("CHANnel1", "RAW", "WORD", [0.0, 1e-6], [0.0, 1.0], pre)
    text = export_logic_csv(wf, [0, 1])
    assert "index,time_s,logic" in text
    assert text.endswith("1,1e-06,1\n")
