"""Screen recording loop and scope-internal waveform recorder."""

from __future__ import annotations

import json

from dho_capture.record import (
    record_screen,
    start_waveform_recording,
    stop_waveform_recording,
    waveform_record_state,
)

from fake_transport import FakeScope


def test_record_screen_writes_frames_and_session(tmp_path):
    scope = FakeScope()
    result = record_screen(
        scope,
        tmp_path / "s1",
        interval_ms=10,
        duration_s=5.0,
        fmt="PNG",
        max_frames=3,
    )
    assert result.frame_count == 3
    session = tmp_path / "s1"
    frames = sorted(p.name for p in session.glob("frame_*.png"))
    assert frames == ["frame_000001.png", "frame_000002.png", "frame_000003.png"]
    assert all((session / f).stat().st_size > 0 for f in frames)

    data = json.loads((session / "session.json").read_text(encoding="utf-8"))
    assert data["frame_count"] == 3
    assert len(data["frames"]) == 3
    assert data["frames"][0]["trigger_status"] in ("", "AUTO")


def test_record_screen_continues_seq_in_existing_session(tmp_path):
    scope = FakeScope()
    session = tmp_path / "s2"
    record_screen(scope, session, interval_ms=10, duration_s=5.0, max_frames=2)
    record_screen(scope, session, interval_ms=10, duration_s=5.0, max_frames=2)
    assert len(list(session.glob("frame_*.png"))) == 4


def test_record_screen_waits_for_trigger_per_frame(tmp_path):
    from dho_capture.trigger import TriggerController

    scope = FakeScope()
    scope.set_status_sequence("WAIT", "TD")
    result = record_screen(
        scope,
        tmp_path / "s3",
        interval_ms=10,
        duration_s=5.0,
        wait_trigger=True,
        trigger=TriggerController(scope, poll_interval_ms=10),
        max_frames=1,
    )
    assert result.frame_count == 1
    assert scope.wrote(":SINGle")


def test_waveform_recording_clamps_to_device_max():
    scope = FakeScope()
    out = start_waveform_recording(scope, frames=500, interval_s=0.01)
    assert out["frames"] == 30
    assert out["clamped"] is True
    assert scope.wrote(":RECord:WRECord:ENABle ON")
    assert scope.wrote(":RECord:WRECord:FRAMes 30")
    assert scope.wrote(":RECord:WRECord:FINTerval 0.01")
    assert scope.wrote(":RECord:WRECord:OPERate RUN")


def test_waveform_stop_reports_state():
    scope = FakeScope()
    out = stop_waveform_recording(scope)
    assert out["ok"] is True
    assert "frame_max" in out
    assert scope.wrote(":RECord:WRECord:OPERate STOP")


def test_waveform_state_reads_all_fields():
    state = waveform_record_state(FakeScope())
    assert state.frame_max == 30
    assert state.operate == "STOP"
    assert state.enabled is False
