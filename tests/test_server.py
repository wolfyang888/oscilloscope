"""HTTP service: capture, trigger config, file access guards."""

from __future__ import annotations

import pytest

from dho_capture.config import Config, HttpConfig, StorageConfig
from dho_capture.errors import DhoCaptureError
from dho_capture.server import ScopeService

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
