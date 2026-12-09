"""HTTP service: capture, trigger config, file access guards."""

from __future__ import annotations

import pytest

from dho_capture.config import Config, HttpConfig
from dho_capture.errors import DhoCaptureError
from dho_capture.server import ScopeService

from fake_transport import FakeScope


def _service(tmp_path, scope: FakeScope | None = None) -> ScopeService:
    scope = scope or FakeScope()
    config = Config(http=HttpConfig(output_root=str(tmp_path)))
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
