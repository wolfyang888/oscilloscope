from pathlib import Path

import pytest

from dho_capture.config import load_config
from dho_capture.errors import ConfigError

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "config.toml"


def test_load_example_config():
    cfg = load_config(EXAMPLE)
    assert cfg.connection.mode == "auto"
    assert cfg.capture.format == "PNG"
    assert cfg.http.port == 8765
    assert cfg.http.host == "127.0.0.1"
    assert cfg.serial.enable is False
    assert len(cfg.serial.rules) == 3


def test_serial_rules_params(tmp_path):
    cfg = load_config(EXAMPLE)
    long_run = [r for r in cfg.serial.rules if r.name == "long_run"][0]
    assert long_run.params["record_duration_s"] == 10
    assert long_run.action == "record_screen"


def test_defaults_for_empty_config(tmp_path):
    p = tmp_path / "empty.toml"
    p.write_text("", encoding="utf-8")
    cfg = load_config(p)
    assert cfg.connection.mode == "auto"
    assert cfg.trigger.level == 1.0
    assert cfg.serial.rules == []


def test_missing_file():
    with pytest.raises(ConfigError, match="not found"):
        load_config("/no/such/config.toml")


def test_invalid_toml(tmp_path):
    p = tmp_path / "bad.toml"
    p.write_text("[broken\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="parse TOML"):
        load_config(p)


def test_invalid_section_key(tmp_path):
    p = tmp_path / "bad.toml"
    p.write_text("[capture]\nunknown_key = 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid keys"):
        load_config(p)


def test_serial_sync_capture_defaults():
    """freeze + prearm + resume is the safe trio; resume must be on by default."""
    cfg = load_config(EXAMPLE)
    sync = cfg.serial.sync
    assert sync.capture_mode == "freeze"
    assert sync.prearm is True
    assert sync.resume_after_capture is True


def test_serial_sync_resume_can_be_disabled(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[serial.sync]\nresume_after_capture = false\n", encoding="utf-8")
    assert load_config(p).serial.sync.resume_after_capture is False


def test_serial_sync_capture_defaults():
    """freeze + prearm + resume is the safe trio; resume must be on by default."""
    cfg = load_config(EXAMPLE)
    sync = cfg.serial.sync
    assert sync.capture_mode == "freeze"
    assert sync.prearm is True
    assert sync.resume_after_capture is True


def test_serial_sync_resume_can_be_disabled(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[serial.sync]\nresume_after_capture = false\n", encoding="utf-8")
    assert load_config(p).serial.sync.resume_after_capture is False
