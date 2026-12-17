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


def test_record_screen_captures_waveforms_alongside_frames(tmp_path):
    scope = FakeScope()
    session = tmp_path / "s_wave"
    result = record_screen(
        scope,
        session,
        interval_ms=10,
        duration_s=5.0,
        max_frames=2,
        waveform_channels=["CHANnel1", "CHANnel2"],
        waveform_points=64,
    )
    assert result.frame_count == 2

    data = json.loads((session / "session.json").read_text(encoding="utf-8"))
    assert len(data["frames"]) == 2
    for frame in data["frames"]:
        waves = frame["waveforms"]
        assert len(waves) == 2
        assert {w["channel"] for w in waves} == {"CHANnel1", "CHANnel2"}
        for w in waves:
            assert (session / w["file"]).exists()
            assert (session / w["file"]).stat().st_size > 0
            assert w["points"] == 64

    csvs = sorted(p.name for p in session.glob("frame_*.csv"))
    assert len(csvs) == 4
    assert csvs[0] == "frame_000001_ch1.csv"
    # Screenshot and waveform of a frame share the same number and directory.
    assert (session / "frame_000001.png").exists()
    assert (session / "frame_000001_ch1.csv").exists()


def test_record_screen_waveform_only_without_screenshot(tmp_path):
    """capture_screen=False: only waveform CSVs are written, no PNG frames."""
    scope = FakeScope()
    session = tmp_path / "s_wave_only"
    result = record_screen(
        scope,
        session,
        interval_ms=10,
        duration_s=5.0,
        max_frames=3,
        waveform_channels=["CHANnel1", "CHANnel2"],
        waveform_points=32,
        capture_screen=False,
    )
    assert result.frame_count == 3
    assert result.capture_screen is False
    assert not list(session.glob("frame_*.png")), "不应产生截图帧"
    data = json.loads((session / "session.json").read_text(encoding="utf-8"))
    assert data["capture_screen"] is False
    assert len(data["frames"]) == 3
    for frame in data["frames"]:
        assert frame["file"] is None
        assert len(frame["waveforms"]) == 2
        for w in frame["waveforms"]:
            assert (session / w["file"]).exists()
    csvs = sorted(p.name for p in session.glob("frame_*.csv"))
    assert len(csvs) == 6
    assert csvs[0].startswith("frame_000001_")


def test_record_screen_waveform_only_continues_seq(tmp_path):
    """无截图会话续录时，波形文件序号不能从 1 重新开始覆盖旧文件。"""
    scope = FakeScope()
    session = tmp_path / "s_wave_seq"
    kwargs = dict(interval_ms=10, duration_s=5.0, waveform_channels=["CHANnel1"],
                  waveform_points=16, capture_screen=False)
    record_screen(scope, session, max_frames=2, **kwargs)
    record_screen(scope, session, max_frames=2, **kwargs)
    csvs = sorted(p.name for p in session.glob("frame_*.csv"))
    assert len(csvs) == 4
    assert csvs[0] == "frame_000001_ch1.csv"
    assert csvs[-1] == "frame_000004_ch1.csv"


def test_record_screen_waveform_failure_keeps_screenshot(tmp_path):
    class WaveFailScope(FakeScope):
        def query_binary(self, cmd: str) -> bytes:
            if "WAVEFORM:DATA" in cmd.upper():
                raise RuntimeError("wave read failed")
            return super().query_binary(cmd)

    session = tmp_path / "s_wave_fail"
    result = record_screen(
        WaveFailScope(),
        session,
        interval_ms=10,
        duration_s=5.0,
        max_frames=1,
        waveform_channels=["CHANnel1"],
    )
    assert result.frame_count == 1
    assert (session / "frame_000001.png").exists()
    data = json.loads((session / "session.json").read_text(encoding="utf-8"))
    assert data["frames"][0]["waveforms"] == []
    assert any("wave read failed" in e for e in data["errors"])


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


def test_record_screen_uses_supplied_lock(tmp_path):
    """录屏每帧必须持锁访问设备，防止与 HTTP 轮询并发导致底层崩溃。"""

    class CountingLock:
        def __init__(self):
            self.enters = 0
            self.exits = 0
            self._real = __import__("threading").RLock()

        def __enter__(self):
            self._real.acquire()
            self.enters += 1
            return self

        def __exit__(self, *args):
            self.exits += 1
            self._real.release()

    lock = CountingLock()
    result = record_screen(
        FakeScope(),
        tmp_path / "s_lock",
        interval_ms=10,
        duration_s=5.0,
        max_frames=3,
        lock=lock,
    )
    assert result.frame_count == 3
    assert lock.enters >= 3, "每帧都应进入设备锁"
    assert lock.enters == lock.exits, "锁必须成对释放"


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


def test_record_screen_keeps_waveform_when_screenshot_fails(tmp_path):
    """A timed-out PNG read must not throw away the frame's samples.

    On USB the screen grab is the first transfer to stall, while the waveform
    read still works.  Recording has to keep the CSVs and just note the error.
    """
    from dho_capture.errors import ScopeTimeoutError

    class ShotFailsScope(FakeScope):
        def query_binary(self, cmd: str) -> bytes:
            # Only the screen grab fails; waveform blocks still come back.
            if "DISPlay" in cmd:
                raise ScopeTimeoutError("Timeout while waiting for binary block (got b'')")
            return super().query_binary(cmd)

    scope = ShotFailsScope()
    session = tmp_path / "s_shotfail"
    result = record_screen(
        scope,
        session,
        interval_ms=10,
        duration_s=2.0,
        fmt="PNG",
        max_frames=2,
        waveform_channels=["CHANnel1"],
        waveform_points=64,
    )
    data = json.loads((session / "session.json").read_text(encoding="utf-8"))
    assert result.frame_count == 2
    assert all(f["file"] is None for f in data["frames"])
    assert all(f["waveforms"] for f in data["frames"])
    assert any("screen" in e for e in data["errors"])
    assert sorted(p.name for p in session.glob("frame_*.csv"))


def test_record_screen_uses_configured_scpi_read_format(tmp_path):
    scope = FakeScope()
    record_screen(
        scope,
        tmp_path / "s_byte",
        interval_ms=10,
        duration_s=2.0,
        max_frames=1,
        waveform_channels=["CHANnel1"],
        waveform_points=32,
        waveform_read_format="BYTE",
    )
    assert ":WAVeform:FORMat BYTE" in scope.writes
    data = json.loads((tmp_path / "s_byte" / "session.json").read_text(encoding="utf-8"))
    assert data["waveform_read_format"] == "BYTE"
