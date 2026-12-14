"""Local recording: arm, trigger, scope-save, chunked copy, unified stop."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from dho_capture.config import Config, HttpConfig, StorageConfig
from dho_capture.local_record import file_a_name
from dho_capture.server import ScopeService
from dho_capture.utils.ieee488 import build_binary_block

from fake_transport import FakeScope

PREAMBLE = "1,2,1000,1,1.000000E-8,0,0,1.000000E-3,0,32768"


class LocalScope(FakeScope):
    """FakeScope that reports trigger hits, save-done, and honours RAW windows."""

    def __init__(self, total_points=25000):
        super().__init__()
        self.total_points = total_points
        self.state[":ACQUIRE:MDEPTH?"] = f"{float(total_points):.6E}"
        self.state[":SAVE:STATUS?"] = "1"
        self.wave_start = 1
        self.wave_stop = total_points

    def write(self, cmd):
        super().write(cmd)
        u = cmd.upper()
        if u.startswith(":WAVEFORM:START "):
            self.wave_start = int(cmd.split()[1])
        elif u.startswith(":WAVEFORM:STOP "):
            self.wave_stop = int(cmd.split()[1])

    def query_binary(self, cmd):
        if "WAVEFORM:DATA" in cmd.upper() and self.state.get(":WAVEFORM:MODE?", "NORM").upper().startswith("RAW"):
            payload = bytes(i % 256 for i in range(self.wave_start, self.wave_stop + 1))
            return build_binary_block(payload)
        return super().query_binary(cmd)


def _service(tmp_path, scope):
    cfg = Config(
        http=HttpConfig(output_root=str(tmp_path)),
        storage=StorageConfig(
            waveform_dir=str(tmp_path / "w"), sample_dir=str(tmp_path / "s"), format="csv"
        ),
    )
    svc = ScopeService(lambda: (scope, "FAKE::SCOPE::INSTR"), cfg)
    svc.connect()
    return svc


def _wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_file_a_naming():
    assert file_a_name("session_x", 3, ["CHANnel1", "CHANnel2"]) == \
        "session_x_local_000003_ch1_ch2.wfm"


def test_local_record_end_to_end(tmp_path):
    """Arm with a pre-registered sender hit -> save -> copy -> DONE + meta."""
    scope = LocalScope(total_points=25000)
    svc = _service(tmp_path, scope)

    result = svc.local_record_start({
        "trigger_source": "sender", "channels": ["CHANnel1"],
        "chunk_points": 10000, "source": "memory",
        "session": "session_test_local",
    })
    assert result["ok"] and result["state"] == "ARMED"
    # A sender rule firing registers the hit; the worker then proceeds.
    assert svc.on_sender_hit() is True
    # Second hit must be ignored (first-hit-wins).
    assert svc.on_sender_hit() is False

    assert _wait(lambda: svc.local_record_status()["state"] == "DONE", timeout=10)
    status = svc.local_record_status()
    assert status["file_a"] == "session_test_local_local_000001_ch1.wfm"
    assert status["hit_source"] == "sender"
    assert status["total_points"] == 25000
    assert status["transfer"]["done"] is True
    # Scope got the STOP + SAVE sequence.
    assert scope.wrote(":STOP")
    assert scope.wrote("SAVE:MEMORY:WAVEFORM")
    assert scope.wrote(":SAVE:OVERLAP OFF")
    # PC file A exists, byte-exact.
    target = Path(status["target_path"])
    assert target.exists()
    assert target.read_bytes() == bytes(i % 256 for i in range(1, 25001))
    assert not target.with_name(target.name + ".part").exists()
    # session.json has the local_record section.
    meta = json.loads((target.parent.parent / "session.json").read_text(encoding="utf-8"))
    assert meta["local_record"]["status"] == "done"
    assert meta["local_record"]["file_a"] == status["file_a"]


def test_receiver_hit_from_trigger_status(tmp_path):
    scope = LocalScope(total_points=1000)
    scope.set_status_sequence("RUN", "TD")
    svc = _service(tmp_path, scope)
    svc.local_record_start({"trigger_source": "receiver", "chunk_points": 1000,
                            "session": "session_recv"})
    assert _wait(lambda: svc.local_record_status()["state"] == "DONE", timeout=10)
    assert svc.local_record_status()["hit_source"] == "receiver"


def test_unified_stop_and_mode(tmp_path):
    scope = LocalScope(total_points=1000)
    svc = _service(tmp_path, scope)
    assert svc.record_mode()["mode"] == "none"
    assert svc.stop_recording()["stopped"] == "none"

    svc.local_record_start({"trigger_source": "sender", "session": "s",
                            "timeout_s": 30})
    assert svc.record_mode()["mode"] == "local"
    stopped = svc.stop_recording()
    assert stopped["stopped"] == "local"
    assert svc.record_mode()["mode"] == "none"


def test_mutual_exclusion_with_remote(tmp_path):
    """Starting local while remote recording runs must be rejected."""
    scope = LocalScope(total_points=1000)
    svc = _service(tmp_path, scope)
    svc.job.running = True
    svc.job.thread = threading.Thread(target=lambda: time.sleep(30), daemon=True)
    svc.job.thread.start()
    with pytest.raises(Exception, match="already running"):
        svc.local_record_start({"trigger_source": "sender"})
    svc.job.stop_event.set()


def test_retry_resumes_interrupted_transfer(tmp_path):
    """Cancel mid-copy, then retry completes from the journal."""
    class PausingScope(LocalScope):
        def __init__(self):
            super().__init__(total_points=50000)  # 5 chunks of 10000
            self.gate = threading.Event()
            self.data_calls = 0
            self.paused_once = threading.Event()

        def query_binary(self, cmd):
            if "WAVEFORM:DATA" in cmd.upper():
                self.data_calls += 1
                if self.data_calls == 3:  # after 2 chunks committed, pause
                    self.paused_once.set()
                    self.gate.wait(5)
            return super().query_binary(cmd)

    scope = PausingScope()
    svc = _service(tmp_path, scope)
    svc.local_record_start({"trigger_source": "sender", "channels": ["CHANnel1"],
                            "chunk_points": 10000, "session": "session_retry"})
    svc.on_sender_hit()
    # Worker is blocked on the 3rd data call; 2 chunks (20000 pts) are journaled.
    assert _wait(lambda: scope.paused_once.is_set(), timeout=10)
    status_before = svc.local_record_status()
    assert status_before["state"] == "COPYING"
    assert status_before["transfer"]["next_point"] == 20001
    target = Path(status_before["target_path"])
    assert target.with_name(target.name + ".part").stat().st_size == 20000

    # Mark cancellation first, then unblock: the in-flight 3rd chunk commits,
    # the loop sees stop_event and exits with COPYING state + part intact.
    svc.local_record.job.stop_event.set()
    scope.gate.set()
    svc.local_record.job.thread.join(timeout=10)
    assert svc.local_record_status()["state"] == "COPYING"
    assert target.with_name(target.name + ".part").stat().st_size == 30000

    done = svc.local_record_retry()
    assert done["state"] == "DONE"
    assert target.exists()
    assert target.read_bytes() == bytes(i % 256 for i in range(1, 50001))
