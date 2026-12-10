"""Integration test for the serial-triggered evidence pipeline (no hardware)."""

from __future__ import annotations

import time
from types import SimpleNamespace

from dho_capture.config import Config, HttpConfig, SerialConfig, SerialSyncConfig, StorageConfig
from dho_capture.models import SerialRule
from dho_capture.serial_service import SerialSyncService
from tests.fake_transport import FakeScope


def _config(tmp_path, **serial_over):
    sync = SerialSyncConfig(session_root=str(tmp_path / "sessions"),
                            poll_interval_ms=10, waveform_points=20)
    serial = SerialConfig(enable=True, port="COM9", baudrate=115200,
                          rules=[
                              SerialRule("err", "contains", "ERROR", "trigger_capture",
                                         cooldown_ms=0),
                          ], sync=sync)
    for k, v in serial_over.items():
        setattr(serial, k, v)
    return Config(
        http=HttpConfig(output_root=str(tmp_path)),
        storage=StorageConfig(waveform_dir=str(tmp_path / "waveforms"),
                              sample_dir=str(tmp_path / "samples")),
        serial=serial,
    )


class FakeSerial:
    def __init__(self, **kwargs):
        self.lines = [b"boot ok\n", b"ERROR: timeout\n"]
        self.in_waiting = 0
        self._delay = 0

    def read(self, n):
        if self.lines:
            return self.lines.pop(0)
        time.sleep(0.005)
        return b""

    def close(self):
        pass


def _sync(tmp_path, scope=None, **serial_over):
    config = _config(tmp_path, **serial_over)
    scope = scope or FakeScope()
    scope.set_status_sequence("WAIT", "TD")
    sync = SerialSyncService(config, lambda: (scope, "FAKE"))
    return sync, scope, config


def test_start_captures_hit_and_writes_evidence(tmp_path, monkeypatch):
    # Patch SerialReader._default_factory globally for this test.
    from dho_capture import serial_link

    monkeypatch.setattr(serial_link, "_serial", SimpleNamespace(Serial=FakeSerial))

    sync, scope, config = _sync(tmp_path)
    # Avoid real scope binary image issues: worker uses capture_image which
    # FakeScope serves as a binary block with PNG-like magic.
    result = sync.start({"session": "S1"})
    assert result["ok"] is True, result
    assert result["scope"] is True

    # Wait for the hit to be processed and evidence written.
    deadline = time.time() + 8
    while time.time() < deadline:
        st = sync.status()
        if st["hits"] >= 1 and st["events"] >= 2:
            break
        time.sleep(0.05)

    st = sync.status()
    assert st["hits"] >= 1, st
    assert st["events"] >= 2, st  # session_start + hit
    stop = sync.stop()
    assert stop["ok"] is True
    assert (config.serial.sync.session_root + "/S1/report.html")
    # Verify evidence files exist on disk.
    from pathlib import Path
    sdir = Path(config.serial.sync.session_root) / "S1"
    assert (sdir / "events.jsonl").exists()
    assert (sdir / "report.html").exists()
    assert (sdir / "correlation.csv").exists()
    assert (sdir / "verify-report.json").exists()
    assert list((sdir / "waveforms").glob("*.csv"))


def test_set_rules_and_test_rule(tmp_path):
    sync, _, _ = _sync(tmp_path)
    out = sync.set_rules([
        {"name": "fault", "match": "contains", "pattern": "FAULT",
         "action": "capture", "enabled": True, "cooldown_ms": 100},
    ])
    assert out["ok"] is True and out["count"] == 1
    assert sync.test_rule("FAULT|ERR", "contains", "got FAULT here")["matched"] is True
    assert sync.test_rule("FAULT", "contains", "all good")["matched"] is False
    assert sync.test_rule(r"code=(\d+)", "regex", "code=42")["groups"] == ["42"]


def test_resume_scope_wired_only_for_freeze(tmp_path):
    """freeze + resume_after_capture must hand the worker a resume hook."""
    sync, scope, config = _sync(tmp_path)
    sync._transport = scope
    sync.store = None
    sync_cfg = config.serial.sync

    assert sync_cfg.resume_after_capture is True
    assert sync._build_deps(sync_cfg).resume_scope is not None

    sync_cfg.resume_after_capture = False
    assert sync._build_deps(sync_cfg).resume_scope is None

    sync_cfg.resume_after_capture = True
    sync_cfg.capture_mode = "rearm"
    assert sync._build_deps(sync_cfg).resume_scope is None


def test_apply_trigger_and_run_coerces_single_sweep(tmp_path):
    """A SINGle sweep left armed would keep the screen frozen; freeze needs AUTO."""
    sync, scope, config = _sync(tmp_path)
    sync._transport = scope
    config.trigger.sweep = "SINGle"
    cmds = sync._apply_trigger_and_run()
    assert cmds[-1] == ":RUN"
    assert ":TRIGger:SWEep AUTO" in cmds
    assert ":RUN" in [w.upper() for w in scope.writes]
    assert all(";" not in c for c in cmds)


def test_resume_scope_wired_only_for_freeze(tmp_path):
    """freeze + resume_after_capture must hand the worker a resume hook."""
    sync, scope, config = _sync(tmp_path)
    sync._transport = scope
    sync.store = None
    sync_cfg = config.serial.sync

    assert sync_cfg.resume_after_capture is True
    assert sync._build_deps(sync_cfg).resume_scope is not None

    sync_cfg.resume_after_capture = False
    assert sync._build_deps(sync_cfg).resume_scope is None

    sync_cfg.resume_after_capture = True
    sync_cfg.capture_mode = "rearm"
    assert sync._build_deps(sync_cfg).resume_scope is None


def test_apply_trigger_and_run_coerces_single_sweep(tmp_path):
    """A SINGle sweep left armed would keep the screen frozen; freeze needs AUTO."""
    sync, scope, config = _sync(tmp_path)
    sync._transport = scope
    config.trigger.sweep = "SINGle"
    cmds = sync._apply_trigger_and_run()
    assert cmds[-1] == ":RUN"
    assert ":TRIGger:SWEep AUTO" in cmds
    assert ":RUN" in [w.upper() for w in scope.writes]
    assert all(";" not in c for c in cmds)
