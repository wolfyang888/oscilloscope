"""HTTP service: capture, trigger config, file access guards."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

import pytest

from dho_capture.config import Config, HttpConfig, StorageConfig
from dho_capture.errors import DhoCaptureError, ScopeTimeoutError
from dho_capture.server import Handler, ScopeService

from fake_transport import FakeScope


def _service(tmp_path, scope: FakeScope | None = None) -> ScopeService:
    scope = scope or FakeScope()
    config = Config(
        http=HttpConfig(output_root=str(tmp_path)),
        storage=StorageConfig(
            waveform_dir=str(tmp_path / "waveforms"),
            sample_dir=str(tmp_path / "samples"),
            format="csv",
        ),
    )
    service = ScopeService(lambda: (scope, "FAKE::SCOPE::INSTR"), config)
    service.connect()
    return service


def test_connect_reports_identity(tmp_path):
    info = _service(tmp_path).scope_info()
    assert info["connected"] is True
    assert info["model"] == "DHO924S"
    assert info["firmware"] == "00.01.04"


def test_scope_info_reports_sample_rate_and_bandwidth(tmp_path):
    scope = FakeScope()
    scope.state[":ACQUIRE:SRATE?"] = "6.250000E+6"
    service = _service(tmp_path, scope)
    info = service.scope_info()
    assert info["srate_hz"] == pytest.approx(6.25e6)
    assert info["srate"] == "6.25 MSa/s"
    assert info["bandwidth_bps"] >= 0
    assert info["bytes_total"] > 0  # *IDN? and :ACQuire:SRATe? are counted
    service.capture("PNG", "bw.png")
    assert service.scope_info()["bytes_total"] > info["bytes_total"]


def test_acquire_settings_and_sample_rate(tmp_path):
    scope = FakeScope()
    service = _service(tmp_path, scope)
    settings = service.acquire_settings()
    assert settings["mode"] == "NORMal"
    assert settings["srate_hz"] == pytest.approx(6.25e6)
    assert settings["timebase_s"] == pytest.approx(1e-2)

    out = service.set_sample_rate(1.25e6)
    assert out["requested_hz"] == pytest.approx(1.25e6)
    assert out["actual_hz"] == pytest.approx(1.25e6)
    assert out["clamped"] is False
    assert scope.wrote(":TIMebase:MAIN:SCALe 0.05")


def test_max_supported_srate_uses_interface_bandwidth_table(tmp_path):
    service = _service(tmp_path)
    default = service.max_supported_srate()
    assert default["srate_hz"] == 6_250_000
    assert default["recommended_hz"] == 5_000_000
    assert "待设备实测" in default["basis"]
    service.config.connection.mode = "lan_socket"
    lan = service.max_supported_srate()
    assert lan["srate_hz"] == 1_250_000
    assert lan["recommended_hz"] == 1_250_000
    assert "低于 LSULC 解码下限" in lan["warning"]


def test_sender_config_api_updates_live_config(tmp_path):
    service = _service(tmp_path)
    handler = type("Stub", (), {"service": service})()
    out = Handler._apply_sender_config(handler, {
        "mode": "network",
        "network": {"host": "192.168.1.50", "port": 9000, "encoding": "hex"},
        "logs": {"kind": "vector", "vector_file": "a1.hex"},
        "events": {
            "capture_mode": "rearm", "resume_after_capture": False,
            "rules": [{"name": "done", "match": "contains", "pattern": "DONE",
                       "action": "trigger_capture", "cooldown_ms": 100}],
        },
    })
    assert out == {"ok": True, "mode": "network", "rules": 1}
    assert service.config.sender.mode == "network"
    assert service.config.sender.logs.kind == "vector"
    assert service.config.serial.sync.capture_mode == "rearm"
    assert service.config.serial.rules[0].name == "done"


def test_record_screen_supports_raw_mode(tmp_path):
    scope = FakeScope()
    service = _service(tmp_path, scope)
    info = service.start_screen_recording({
        "mode": "RAW",
        "duration_s": 0.1,
        "interval_ms": 10,
        "waveform_points": 10,
        "capture_screen": False,
    })
    assert info["waveform_mode"] == "RAW"
    service.job.thread.join(timeout=10)
    assert service.job.result.waveform_mode == "RAW"
    assert scope.wrote(":STOP") and scope.wrote(":RUN")


def test_usb_reset_closes_and_reconnects(tmp_path, monkeypatch):
    scope = FakeScope()
    service = _service(tmp_path, scope)

    calls: list[str] = []

    class ResettableScope(FakeScope):
        def reset(self):
            calls.append("reset")

        def close(self):
            calls.append("close")
            super().close()

    service.transport = ResettableScope()
    # The USB short-circuit only applies to an active USB resource.
    service.state.resource = "USB::1AB1::044C::FAKE::INSTR"
    # Never touch real hardware from a unit test.
    monkeypatch.setattr(
        "dho_capture.usb_transport.UsbTmcTransport.diagnose",
        staticmethod(lambda vid=0, pid=0: [
            {"path": "fake", "ok": True, "win32_error": 0, "stage": "open"}
        ]),
    )
    out = service.reset_usb({"reconnect": True})
    assert calls == ["close"]  # no pipe/device reset on a live channel
    assert out["before"]["service_holds_handle"] is True
    assert out["after"]["service_holds_handle"] is False
    assert out["after"]["usable_here"] is True
    assert out["reconnected"] is True
    assert out["idn"].startswith("RIGOL TECHNOLOGIES,DHO924S")


def test_usb_diagnostics_reports_foreign_handle(tmp_path, monkeypatch):
    service = _service(tmp_path)
    service.transport = None
    monkeypatch.setattr(
        "dho_capture.usb_transport.UsbTmcTransport.diagnose",
        staticmethod(lambda vid=0, pid=0: [
            {"path": "fake", "ok": False, "win32_error": 5,
             "stage": "CreateFileW", "error": "ACCESS_DENIED"}
        ]),
    )
    diag = service.usb_diagnostics()
    assert diag["held_elsewhere"] is True
    assert "占用" in diag["holder_hint"]
    assert diag["usable_here"] is False


def test_usb_diagnostics_reports_leaked_orphan_handle(tmp_path, monkeypatch):
    """A handle leaked by a failed connect must be named as ours, not foreign."""
    service = _service(tmp_path)
    service.transport = None
    monkeypatch.setattr(
        "dho_capture.usb_transport.UsbTmcTransport.diagnose",
        staticmethod(lambda vid=0, pid=0: [
            {"path": "fake", "ok": False, "win32_error": 5,
             "stage": "CreateFileW", "error": "ACCESS_DENIED"}
        ]),
    )
    monkeypatch.setattr(
        "dho_capture.usb_transport.UsbTmcTransport.live_channel_count",
        classmethod(lambda cls: 1),
    )
    diag = service.usb_diagnostics()
    assert diag["service_holds_handle"] is True
    assert diag["held_elsewhere"] is False
    assert diag["live_channels"] == 1
    assert "未释放" in diag["holder_hint"]


def test_connect_retries_after_stale_usbtmc_response(tmp_path):
    """A message orphaned by an aborted query must not abort the connection."""

    class StaleScope(FakeScope):
        def __init__(self):
            super().__init__()
            self.idn_calls = 0

        def query(self, cmd: str, *, strip: bool = True) -> str:
            if cmd.strip().upper() == "*IDN?":
                self.idn_calls += 1
                if self.idn_calls == 1:
                    raise ScopeTimeoutError("Unexpected USBTMC response MsgID 0xBA")
            return super().query(cmd, strip=strip)

    scope = StaleScope()
    config = Config(
        http=HttpConfig(output_root=str(tmp_path)),
        storage=StorageConfig(
            waveform_dir=str(tmp_path / "waveforms"),
            sample_dir=str(tmp_path / "samples"),
            format="csv",
        ),
    )
    service = ScopeService(lambda: (scope, "FAKE::SCOPE::INSTR"), config)
    assert service.connect() is True
    assert scope.idn_calls == 2
    assert service.state.idn.startswith("RIGOL TECHNOLOGIES,DHO924S")


def test_usb_reset_without_transport_does_not_force_device_clear(tmp_path, monkeypatch):
    """A healthy device must not be CLEARed just because reset was clicked.

    The CLEAR is only issued by connect() when its own probe fails; forcing it
    here left the DHO924S accepting writes but never answering.
    """
    service = _service(tmp_path)
    service.transport = None
    calls: list[str] = []
    monkeypatch.setattr(
        "dho_capture.usb_transport.UsbTmcTransport.diagnose",
        staticmethod(lambda vid=0, pid=0: [
            {"path": "fake", "ok": True, "win32_error": 0, "stage": "open"}
        ]),
    )
    monkeypatch.setattr(
        "dho_capture.usb_transport.UsbTmcTransport.device_clear",
        classmethod(lambda cls, vid=0, pid=0, timeout_ms=2500: calls.append("clear") or True),
    )
    out = service.reset_usb({"reconnect": False})
    assert calls == []
    assert "no_active_handle" in out["steps"]
    assert out["after"]["usable_here"] is True


def test_configure_connection_closes_transport_on_failure(tmp_path, monkeypatch):
    """A failed re-connect must not leak the WinUSB handle."""
    closed: list[bool] = []

    class FailingScope(FakeScope):
        def connect(self, resource=""):
            raise RuntimeError("boom")

        def close(self):
            closed.append(True)
            super().close()

    service = _service(tmp_path)
    service.transport = None

    import dho_capture.cli as cli_mod

    def fake_make_transport(config):
        return FailingScope(), "FAKE::SCOPE::INSTR"

    monkeypatch.setattr(cli_mod, "make_transport", fake_make_transport)
    with pytest.raises(RuntimeError):
        service.configure_connection({"mode": "usb"})
    assert closed == [True]
    assert service.transport is None


def test_capture_writes_file_and_manifest(tmp_path):
    service = _service(tmp_path)
    out = service.capture("PNG", "shot.png")
    assert out["ok"] is True
    assert (tmp_path / "shot.png").stat().st_size > 0
    assert out["download_url"] == "/api/v1/files/shot.png"
    manifest = tmp_path / "manifest.json"
    assert manifest.exists()


def test_capture_rejects_path_traversal_in_filename(tmp_path):
    service = _service(tmp_path)
    out = service.capture("PNG", "../../evil.png")
    assert out["file"] == "evil.png"
    assert (tmp_path / "evil.png").exists()
    assert not (tmp_path.parent.parent / "evil.png").exists()


def test_set_trigger_writes_and_reads_back(tmp_path):
    scope = FakeScope()
    service = _service(tmp_path, scope)
    out = service.set_trigger({"source": "CHANnel2", "slope": "POSitive", "level": 0.5, "sweep": "SINGle"})
    assert out["ok"] is True
    assert scope.wrote(":TRIGger:EDGE:SOURce CHANnel2")
    assert scope.wrote(":TRIGger:EDGE:LEVel 0.5")
    assert out["state"]["sweep"] == "SINGle"


def test_set_trigger_updates_config_for_serial_prearm(tmp_path):
    """SerialSyncService pre-arms from config.trigger, so the GUI edit must
    land there as well (otherwise freeze mode keeps the stale trigger)."""
    service = _service(tmp_path)
    service.set_trigger({"source": "CHANnel3", "slope": "NEGative", "level": -1.5})
    assert service.config.trigger.source == "CHANnel3"
    assert service.config.trigger.slope == "NEGative"
    assert service.config.trigger.level == -1.5
    assert service.config.trigger is service.trigger_cfg


def test_fire_trigger_uses_tforce(tmp_path):
    scope = FakeScope()
    service = _service(tmp_path, scope)
    out = service.fire_trigger()
    assert out["ok"] is True
    assert scope.wrote(":TFORce")


def test_resolve_file_blocks_outside_root(tmp_path):
    service = _service(tmp_path)
    (tmp_path / "ok.png").write_bytes(b"x")
    assert service.resolve_file("ok.png").name == "ok.png"
    with pytest.raises(DhoCaptureError):
        service.resolve_file("../secret.txt")


def test_list_files_skips_manifest(tmp_path):
    service = _service(tmp_path)
    (tmp_path / "a.png").write_bytes(b"x")
    (tmp_path / "manifest.json").write_text("[]", encoding="utf-8")
    files = service.list_files()
    assert [f["name"] for f in files["files"]] == ["a.png"]


def test_recording_lifecycle(tmp_path):
    service = _service(tmp_path)
    started = service.start_screen_recording({"interval_ms": 10, "duration_s": 0.05, "session": "s1"})
    assert started["ok"] is True
    service.job.thread.join(timeout=10)
    status = service.recording_status()
    assert status["running"] is False
    assert status["frames"] >= 1


def test_stop_recording_and_reject_restart_while_running(tmp_path):
    service = _service(tmp_path)
    started = service.start_screen_recording(
        {"interval_ms": 20, "duration_s": 5, "session": "s_stop"}
    )
    assert started["ok"] is True
    with pytest.raises(DhoCaptureError, match="already running"):
        service.start_screen_recording({"session": "s_again"})
    stopped = service.stop_screen_recording()
    assert stopped["ok"] is True
    assert stopped["running"] is False
    assert stopped["session_dir"].endswith("s_stop")


def test_screen_recording_with_waveforms_via_service(tmp_path):
    service = _service(tmp_path)
    started = service.start_screen_recording(
        {
            "interval_ms": 10,
            "duration_s": 0.05,
            "session": "s_wave",
            "waveform_channels": ["CHANnel1", "CHANnel2"],
            "waveform_points": 128,
        }
    )
    assert started["ok"] is True
    assert started["waveform_channels"] == ["CHANnel1", "CHANnel2"]
    service.job.thread.join(timeout=10)
    status = service.recording_status()
    assert status["running"] is False

    # The session is under output_root, with waveform CSVs per frame.
    sessions = service.list_record_sessions()
    assert sessions["count"] >= 1
    s = next(x for x in sessions["sessions"] if x["name"] == "s_wave")
    assert s["frame_count"] >= 1
    first = s["frames"][0]
    assert len(first["waveforms"]) == 2
    for w in first["waveforms"]:
        assert (tmp_path / "s_wave" / w["file"]).exists()
        assert w["points"] == 128


def test_screen_recording_defaults_to_waveform_only(tmp_path):
    service = _service(tmp_path)
    started = service.start_screen_recording(
        {"interval_ms": 10, "duration_s": 0.05, "session": "s_default"}
    )
    assert started["capture_screen"] is False
    assert started["waveform_channels"] == ["CHANnel1"], "默认必须录波形 CH1"
    assert started["waveform_read_format"] == "BYTE"
    assert started["srate"]["requested_hz"] == 5_000_000
    service.job.thread.join(timeout=10)

    s = next(x for x in service.list_record_sessions()["sessions"] if x["name"] == "s_default")
    assert s["capture_screen"] is False
    first = s["frames"][0]
    assert first["file"] is None
    assert len(first["waveforms"]) == 1
    assert not list((tmp_path / "s_default").glob("frame_*.png"))


def test_screen_recording_opt_in_screenshot(tmp_path):
    service = _service(tmp_path)
    started = service.start_screen_recording(
        {
            "interval_ms": 10,
            "duration_s": 0.05,
            "session": "s_shot",
            "capture_screen": True,
            "waveform_channels": [],
        }
    )
    assert started["capture_screen"] is True
    assert started["waveform_channels"] == ["CHANnel1"]
    service.job.thread.join(timeout=10)
    s = next(x for x in service.list_record_sessions()["sessions"] if x["name"] == "s_shot")
    assert s["capture_screen"] is True
    assert s["frames"][0]["file"].endswith(".png")
    assert list((tmp_path / "s_shot").glob("frame_*.png"))


def test_waveform_preview_reads_samples(tmp_path):
    scope = FakeScope()
    service = _service(tmp_path, scope)
    data = service.waveform_preview({"channel": "CHANnel2", "points": 200})
    assert data["ok"] is True
    assert data["points"] == 200
    assert len(data["voltages"]) == 200
    assert len(data["times"]) == 200
    assert scope.wrote(":WAVeform:SOURce CHANnel2")
    assert scope.wrote(":WAVeform:MODE NORMal")


def test_external_stop_freezes_and_saves_raw_snapshot(tmp_path):
    scope = FakeScope()
    service = _service(tmp_path, scope)
    data = service.external_stop({"channel": "CHANnel1"})
    assert scope.wrote(":STOP")
    assert data["ok"] is True
    assert data["scope_stopped"] is True
    assert data["mode"] == "RAW"
    assert data["saved"] is True
    assert (tmp_path / "waveforms" / data["file"]).exists()
    assert service.list_snapshots()["count"] == 1


def test_snapshot_roundtrip(tmp_path):
    service = _service(tmp_path)
    saved = service.external_stop({"channel": "CHANnel1"})
    loaded = service.load_snapshot(saved["file"])
    assert loaded["points"] == saved["points"]
    assert loaded["voltages"][:3] == saved["voltages"][:3]
    assert loaded["file"] == saved["file"]


def test_multichannel_snapshots_share_group_id(tmp_path):
    service = _service(tmp_path)
    data = service.waveform_snapshot({"channels": ["CHANnel1", "CHANnel2"], "points": 100})
    entries = service.list_snapshots()["snapshots"]
    assert len(entries) == 2
    assert entries[0]["group"] == entries[1]["group"]
    assert {e["channel"] for e in entries} == {"CHANnel1", "CHANnel2"}
    # standalone snapshots still get their own group field
    single = service.waveform_snapshot({"channel": "CHANnel3", "points": 100})
    entries = service.list_snapshots()["snapshots"]
    assert entries[-1]["group"]
    assert entries[-1]["group"] != entries[0]["group"]


def test_console_overlays_snapshots_by_session_dropdown(tmp_path):
    """The console uses a session dropdown that overlays a batch's channels."""
    from dho_capture.server import CONSOLE_HTML

    assert 'id="sessionSel"' in CONSOLE_HTML
    assert "function snapKey(s)" in CONSOLE_HTML
    assert "function loadWaveFiles(files)" in CONSOLE_HTML
    assert "function loadSession()" in CONSOLE_HTML
    assert "SESSIONS[Number(sel.value)]" in CONSOLE_HTML
    assert "sel.selectedIndex=" in CONSOLE_HTML
    assert "loadWaveFiles(sess.files)" in CONSOLE_HTML
    # Selecting a session loads it automatically (onchange); no separate
    # "读取会话" button. First page load reads the newest via refreshSnaps(true).
    assert 'id="sessionSel" onchange="loadSession()"' in CONSOLE_HTML
    assert "读取会话</button>" not in CONSOLE_HTML
    assert "refreshSnaps(true);" in CONSOLE_HTML
    # The live "读取当前波形" button is preserved.
    assert "onclick=\"loadWavePreview()\">读取当前波形</button>" in CONSOLE_HTML
    # Top channel checkboxes filter session series (no re-acquisition).
    assert "function checkedChannels()" in CONSOLE_HTML
    assert "WAVE.source!=='snapshot'" in CONSOLE_HTML
    assert "WAVE.source==='snapshot'){drawBoth();return;}" in CONSOLE_HTML
    assert "CH_MAP.forEach(p=>{const el=document.getElementById(p[0]);if(el)el.checked=chans.has(p[1]);})" in CONSOLE_HTML
    # Old per-channel snapshot checkbox list must be gone.
    assert "overlaySelected" not in CONSOLE_HTML
    assert "clearSnapSel" not in CONSOLE_HTML
    assert "snapChip" not in CONSOLE_HTML


def test_waveform_preview_multiple_channels(tmp_path):
    scope = FakeScope()
    service = _service(tmp_path, scope)
    data = service.waveform_preview({"channels": ["CHANnel1", "CHANnel2"], "points": 100})
    assert data["ok"] is True
    assert data["multi"] is True
    assert [s["channel"] for s in data["series"]] == ["CHANnel1", "CHANnel2"]
    assert all(s["points"] == 100 for s in data["series"])
    assert scope.wrote(":WAVeform:SOURce CHANnel1")
    assert scope.wrote(":WAVeform:SOURce CHANnel2")


def test_external_stop_saves_each_channel(tmp_path):
    service = _service(tmp_path)
    data = service.external_stop({"channels": ["CHANnel1", "CHANnel2"]})
    assert data["multi"] is True
    assert len(data["series"]) == 2
    for series in data["series"]:
        assert (tmp_path / "waveforms" / series["file"]).exists()
    assert service.list_snapshots()["count"] == 2


def test_cursor_sample_saved_to_configured_dir(tmp_path):
    service = _service(tmp_path)
    result = service.save_cursor_sample(
        {"index": 12, "time_s": -0.000012, "voltage_v": 1.2345, "channel": "CHANnel1", "snapshot": "wave.csv"}
    )
    assert result["ok"] is True
    target = tmp_path / "samples" / result["file"]
    assert target.exists()
    assert "voltage_v" in target.read_text(encoding="utf-8")


def test_list_connections_is_fast_and_shape(tmp_path):
    """Connection panel must not enumerate hardware on every poll."""
    service = _service(tmp_path)
    info = service.list_connections()
    assert info["ok"] is True
    assert info["mode"] in ("auto", "usb", "lan", "socket")
    assert "usb_resources" not in info  # enum moved to scan_connections
    assert info["active"]["connected"] is True


def test_remote_control_url_uses_input_then_config(tmp_path):
    service = _service(tmp_path)
    service.config.connection.ip = "192.168.1.100"
    assert service.remote_control_url()["url"] == "http://192.168.1.100/"
    assert service.remote_control_url("10.0.0.2")["url"] == "http://10.0.0.2/"
    assert service.remote_control_url("dho924s.local")["url"] == "http://dho924s.local/"


def test_remote_control_url_rejects_bad_host(tmp_path):
    service = _service(tmp_path)
    with pytest.raises(DhoCaptureError, match="未配置示波器 IP"):
        service.remote_control_url()
    for bad in ("http://192.168.1.1", "192.168..1", "javascript:alert(1)", "1.2.3.4:80"):
        with pytest.raises(DhoCaptureError, match="非法示波器地址"):
            service.remote_control_url(bad)


def test_console_has_remote_control_button():
    from dho_capture.server import CONSOLE_HTML

    assert 'onclick="openRemoteControl()"' in CONSOLE_HTML
    assert "async function openRemoteControl()" in CONSOLE_HTML
    assert "/api/v1/remote-control" in CONSOLE_HTML


def test_configure_connection_rejects_bad_mode(tmp_path):
    service = _service(tmp_path)
    with pytest.raises(DhoCaptureError, match="invalid connection mode"):
        service.configure_connection({"mode": "bogus"})
    with pytest.raises(DhoCaptureError, match="requires an IP"):
        service.configure_connection({"mode": "socket"})


def test_configure_connection_lan_with_injected_transport(tmp_path, monkeypatch):
    """Applying LAN settings creates a fresh transport and re-identifies."""
    import dho_capture.cli as cli

    service = _service(tmp_path)
    scope = FakeScope()
    calls = {}

    def fake_make_transport(cfg):
        calls["ip"] = cfg.connection.ip
        calls["port"] = cfg.connection.port
        return scope, "1.2.3.4:5025"

    monkeypatch.setattr(cli, "make_transport", fake_make_transport)
    result = service.configure_connection({
        "mode": "socket", "ip": "1.2.3.4", "port": 5025,
    })
    assert result["ok"] is True
    assert result["model"] == "DHO924S"
    assert calls["ip"] == "1.2.3.4"
    assert service.state.connected is True


def test_console_renders_low_point_snapshots_and_marks_selection():
    """Snapshot files must draw and stay highlighted after loading.

    A 1000-point snapshot on a ~1000px canvas used to produce zero-length
    segments (i0 == i1 => mn == mx), which canvas drops silently.
    """
    from dho_capture.server import CONSOLE_HTML

    # Low point count: connect adjacent samples into a polyline (not dots).
    assert "polyline=(b-a+1)<=w" in CONSOLE_HTML
    assert "ctx.lineTo(x,y(vv[i]))" in CONSOLE_HTML
    # High point count: keep the min/max envelope so spikes survive.
    assert "minSpan=(hi-lo)/h" in CONSOLE_HTML
    assert "if(mx-mn<minSpan)mx=mn+minSpan" in CONSOLE_HTML
    assert "加载波形失败" in CONSOLE_HTML


# ----- USB watchdog: revive a device that went silent mid-transfer -------

def _usb_service(monkeypatch, tmp_path, **conn):
    """USB-mode service whose device_clear/force_close_all never touch hardware."""
    import dho_capture.usb_transport as usb_mod

    calls = {"clear": 0, "free": 0, "scopes": []}

    def factory():
        scope = FakeScope()
        calls["scopes"].append(scope)
        return scope, "USB::1AB1::044C::::INSTR"

    def fake_clear(vid=0, pid=0, timeout_ms=0):
        calls["clear"] += 1
        return True

    def fake_free():
        calls["free"] += 1
        return 0

    monkeypatch.setattr(usb_mod.UsbTmcTransport, "device_clear", staticmethod(fake_clear))
    monkeypatch.setattr(usb_mod.UsbTmcTransport, "force_close_all", staticmethod(fake_free))

    config = Config(
        http=HttpConfig(output_root=str(tmp_path)),
        storage=StorageConfig(waveform_dir=str(tmp_path / "w")),
    )
    config.connection.mode = conn.get("mode", "usb")
    service = ScopeService(factory, config)
    service.connect()
    return service, calls


def test_recover_revives_usb_session_after_timeout(monkeypatch, tmp_path):
    service, calls = _usb_service(monkeypatch, tmp_path)
    before = service.transport

    assert service.recover_if_wedged(ScopeTimeoutError("Timeout while waiting for USB TMC response")) is True

    assert calls["clear"] == 1          # USBTMC CLEAR ran on a throwaway handle
    assert calls["free"] == 1           # orphaned handles were reclaimed
    assert service.transport is not before
    assert service.state.connected is True
    assert service._recover_count == 1


def test_recover_skips_unrelated_errors(monkeypatch, tmp_path):
    service, calls = _usb_service(monkeypatch, tmp_path)
    assert service.recover_if_wedged(DhoCaptureError("bad parameter")) is False
    assert calls["clear"] == 0
    assert service.state.connected is True


def test_recover_is_disabled_for_lan_sessions(monkeypatch, tmp_path):
    service, calls = _usb_service(monkeypatch, tmp_path, mode="lan")
    assert service.recover_if_wedged(ScopeTimeoutError("Timeout while waiting for USB TMC response")) is False
    assert calls["clear"] == 0


def test_recover_respects_cooldown(monkeypatch, tmp_path):
    service, calls = _usb_service(monkeypatch, tmp_path)
    exc = ScopeTimeoutError("Timeout while waiting for USB TMC response")
    assert service.recover_if_wedged(exc) is True
    # Second timeout immediately after: no second CLEAR, still reports failure
    # so the caller surfaces the error instead of hiding a sick device.
    assert service.recover_if_wedged(exc) is False
    assert calls["clear"] == 1


# ----- USB watchdog: revive a device that went silent mid-transfer -------

def _usb_service(monkeypatch, tmp_path, **conn):
    """USB-mode service whose device_clear/force_close_all never touch hardware."""
    import dho_capture.usb_transport as usb_mod

    calls = {"clear": 0, "free": 0, "scopes": []}

    def factory():
        scope = FakeScope()
        calls["scopes"].append(scope)
        return scope, "USB::1AB1::044C::::INSTR"

    def fake_clear(vid=0, pid=0, timeout_ms=0):
        calls["clear"] += 1
        return True

    def fake_free():
        calls["free"] += 1
        return 0

    monkeypatch.setattr(usb_mod.UsbTmcTransport, "device_clear", staticmethod(fake_clear))
    monkeypatch.setattr(usb_mod.UsbTmcTransport, "force_close_all", staticmethod(fake_free))

    config = Config(
        http=HttpConfig(output_root=str(tmp_path)),
        storage=StorageConfig(waveform_dir=str(tmp_path / "w")),
    )
    config.connection.mode = conn.get("mode", "usb")
    service = ScopeService(factory, config)
    service.connect()
    return service, calls


def test_recover_revives_usb_session_after_timeout(monkeypatch, tmp_path):
    service, calls = _usb_service(monkeypatch, tmp_path)
    before = service.transport

    assert service.recover_if_wedged(ScopeTimeoutError("Timeout while waiting for USB TMC response")) is True

    assert calls["clear"] == 1          # USBTMC CLEAR ran on a throwaway handle
    assert calls["free"] == 1           # orphaned handles were reclaimed
    assert service.transport is not before
    assert service.state.connected is True
    assert service._recover_count == 1


def test_recover_skips_unrelated_errors(monkeypatch, tmp_path):
    service, calls = _usb_service(monkeypatch, tmp_path)
    assert service.recover_if_wedged(DhoCaptureError("bad parameter")) is False
    assert calls["clear"] == 0
    assert service.state.connected is True


def test_recover_is_disabled_for_lan_sessions(monkeypatch, tmp_path):
    service, calls = _usb_service(monkeypatch, tmp_path, mode="lan")
    assert service.recover_if_wedged(ScopeTimeoutError("Timeout while waiting for USB TMC response")) is False
    assert calls["clear"] == 0


def test_recover_respects_cooldown(monkeypatch, tmp_path):
    service, calls = _usb_service(monkeypatch, tmp_path)
    exc = ScopeTimeoutError("Timeout while waiting for USB TMC response")
    assert service.recover_if_wedged(exc) is True
    # Second timeout immediately after: no second CLEAR, still reports failure
    # so the caller surfaces the error instead of hiding a sick device.
    assert service.recover_if_wedged(exc) is False
    assert calls["clear"] == 1


# ----- waveform page can load frames recorded by the replay sessions -------

def test_recorded_session_frames_are_selectable_snapshots(tmp_path):
    """The waveform dropdown must expose recording-session CSVs too.

    record_screen() writes directly to captures/session_*/waveforms/ and never
    touches waveform_index.json, so those waveforms used to be invisible to
    the waveform page even though the replay panel listed the session.
    """
    import json
    import shutil
    from urllib.parse import quote

    service = _service(tmp_path)
    saved = service.waveform_snapshot({"channel": "CHANnel1", "points": 64})

    session_name = "session_20261210_193718"
    session_dir = tmp_path / session_name
    (session_dir / "waveforms").mkdir(parents=True)
    rel = "frame_000004_ch1.csv"
    shutil.copy(Path(service._waveform_root()) / saved["file"], session_dir / rel)
    (session_dir / "session.json").write_text(json.dumps({
        "name": session_name,
        "frame_count": 1,
        "frames": [{
            "seq": 4,
            "file": None,
            "saved_at": "2026-12-10T19:37:18+08:00",
            "waveform_mode": "NORMal",
            "waveforms": [{
                "channel": "CHANnel1",
                "file": rel,
                "points": 64,
                "xincrement": 1e-6,
            }],
        }],
    }, ensure_ascii=False), encoding="utf-8")

    entries = service.list_snapshots()["snapshots"]
    entry = next(e for e in entries if e.get("session") == session_name)
    assert entry["file"] == f"{session_name}/{rel}"
    assert entry["group"] == f"{session_name}/frame_000004"
    assert entry["frame"] == 4

    loaded = service.load_snapshot(entry["file"])
    assert loaded["points"] == 64
    assert loaded["file"] == entry["file"]

    # The browser sends encodeURIComponent(), which escapes '/' as %2F.
    assert service.load_snapshot(quote(entry["file"], safe=""))["points"] == 64

    # Plain snapshots keep working with their short names.
    assert service.load_snapshot(saved["file"])["points"] == 64


def test_list_snapshots_discovers_device_saved_csv(tmp_path):
    """A scope-saved session without session.json must still appear in 刷新列表."""
    service = _service(tmp_path)
    session = tmp_path / "session_20261222_150000"
    session.mkdir()
    csv_path = session / "dizhuxiaxing0.csv"
    csv_path.write_text(
        "CH1V,t0 =-3.160000e-03, tInc = 6.400000e-09,\n"
        "+4.663600e+01,,\n"
        "+4.675333e+01,,\n",
        encoding="utf-8",
    )
    (session / "notes.txt").write_text("ignored", encoding="utf-8")

    entries = service.list_snapshots()["snapshots"]
    entry = next(e for e in entries if e.get("source") == "device_csv")
    assert entry["file"] == "session_20261222_150000/dizhuxiaxing0.csv"
    assert entry["channel"] == "CHANnel1"
    assert entry["points"] == 2
    assert entry["xincrement"] == pytest.approx(6.4e-9)
    assert entry["group"] == "session_20261222_150000/dizhuxiaxing0"
    # The scope RTC is unset (mtime 2013), so ordering must follow the
    # session_YYYYMMDD_HHMMSS directory name, not the file mtime.
    assert entry["saved_at"].startswith("2026-12-22T15:00:00")

    loaded = service.load_snapshot(quote(entry["file"], safe=""))
    assert loaded["points"] == 2
    assert loaded["voltages"] == pytest.approx([46.636, 46.75333])
    assert loaded["times"][1] - loaded["times"][0] == pytest.approx(6.4e-9)

    # A second capture with a different t0 must get its own dropdown entry.
    (session / "dizhuxiaxing1.csv").write_text(
        "CH1V,t0 =-2.808000e-03, tInc = 6.400000e-09,\n"
        "+4.663600e+01,,\n"
        "+4.675333e+01,,\n",
        encoding="utf-8",
    )
    entries = service.list_snapshots()["snapshots"]
    device = [e for e in entries if e.get("source") == "device_csv"]
    assert len(device) == 2
    assert {e["group"] for e in device} == {
        "session_20261222_150000/dizhuxiaxing0",
        "session_20261222_150000/dizhuxiaxing1",
    }


def test_future_device_sessions_split_by_t0_not_merged(tmp_path):
    """New device sessions keep one dropdown entry per capture (by t0)."""
    service = _service(tmp_path)
    session = tmp_path / "session_20270115_093000"
    session.mkdir()
    for name, ch, t0 in [
        ("cap0.csv", "CH1", "-1.000000e-03"),
        ("cap0_ch2.csv", "CH2", "-1.000000e-03"),
        ("cap1.csv", "CH1", "-5.000000e-04"),
    ]:
        (session / name).write_text(
            f"{ch}V,t0 ={t0}, tInc = 8.000000e-09,\n+1.000000e+00,,\n",
            encoding="utf-8",
        )
    device = [e for e in service.list_snapshots()["snapshots"] if e.get("source") == "device_csv"]
    groups = {e["group"] for e in device}
    assert groups == {
        "session_20270115_093000/cap0",
        "session_20270115_093000/cap1",
    }
    same = [e for e in device if e["group"].endswith("/cap0")]
    assert {e["channel"] for e in same} == {"CHANnel1", "CHANnel2"}
    assert all(e["saved_at"].startswith("2027-01-15T09:30:00") for e in device)


def test_load_snapshot_rejects_paths_outside_captures(tmp_path):
    service = _service(tmp_path)
    with pytest.raises(DhoCaptureError):
        service.load_snapshot("../../etc/passwd")
