"""Case-insensitive rules + Web-UI rule plumbing (no hardware required)."""

from __future__ import annotations

from dho_capture.config import load_config
from dho_capture.models import SerialRule
from dho_capture.rules import RuleEngine
from dho_capture.serial_service import SerialSyncService
from tests.test_serial_service import _config


def _hits(rules, text):
    return RuleEngine(rules).evaluate(text)


def test_contains_case_sensitive_by_default():
    rule = SerialRule("r", "contains", "error=0x0001", "capture", cooldown_ms=0)
    assert _hits([rule], "[12:00] ERROR=0x0001 code=5") == []
    assert len(_hits([rule], "[12:00] error=0x0001 code=5")) == 1


def test_contains_ignore_case():
    rule = SerialRule("r", "contains", "error=0x0001", "capture",
                      cooldown_ms=0, case_sensitive=False)
    assert len(_hits([rule], "[12:00] ERROR=0x0001 code=5")) == 1
    assert len(_hits([rule], "Error=0x0001")) == 1
    assert len(_hits([rule], "error=0x0001")) == 1
    assert _hits([rule], "all good") == []


def test_pipe_alternatives_honour_case_flag():
    rule = SerialRule("r", "contains", "ERROR|FAULT", "capture",
                      cooldown_ms=0, case_sensitive=False)
    assert len(_hits([rule], "fault detected")) == 1
    assert len(_hits([rule], "ERROR: timeout")) == 1


def test_equals_startswith_and_regex_ignore_case():
    eq = SerialRule("eq", "equals", "ERROR", "capture", cooldown_ms=0,
                    case_sensitive=False)
    sw = SerialRule("sw", "startswith", "[warn]", "capture", cooldown_ms=0,
                    case_sensitive=False)
    rx = SerialRule("rx", "regex", r"error=0x([0-9a-f]+)", "capture",
                    cooldown_ms=0, case_sensitive=False)
    assert len(_hits([eq], "error")) == 1
    assert len(_hits([sw], "[WARN] low voltage")) == 1
    hits = _hits([rx], "ERROR=0xABCD")
    assert len(hits) == 1 and hits[0].groups == ("ABCD",)


def test_params_case_sensitive_alias():
    """TOML rules may put the flag inside [serial.rules.params]."""
    rule = SerialRule("r", "contains", "ERROR", "capture", cooldown_ms=0,
                      params={"case_sensitive": False})
    assert len(_hits([rule], "error")) == 1


def test_toml_rule_case_sensitive(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[serial]\nenable = true\n'
        '[[serial.rules]]\nname="r"\nmatch="contains"\n'
        'pattern="error=0x0001"\naction="capture"\n'
        'cooldown_ms=0\ncase_sensitive=false\n', encoding="utf-8")
    cfg = load_config(p)
    rule = cfg.serial.rules[0]
    assert rule.case_sensitive is False
    assert len(_hits([rule], "ERROR=0x0001")) == 1


def test_set_rules_and_test_rule_plumb_the_flag(tmp_path):
    """Web UI: set_rules() -> start() must not silently drop case_sensitive."""
    sync = SerialSyncService(_config(tmp_path), lambda: (None, "FAKE"))

    assert sync.test_rule("error=0x0001", "contains", "ERROR=0x0001")["matched"] is False
    assert sync.test_rule("error=0x0001", "contains", "ERROR=0x0001",
                          case_sensitive=False)["matched"] is True

    res = sync.set_rules([{
        "name": "err", "match": "contains", "pattern": "error=0x0001",
        "action": "trigger_capture", "cooldown_ms": 0,
        "case_sensitive": False,
    }])
    assert res["ok"] is True
    assert res["rules"][0]["case_sensitive"] is False
    # The engine built by start() must honour the same flag.
    assert len(sync.rule_engine.evaluate("[12:00] ERROR=0x0001")) == 1


def _no_hardware(monkeypatch):
    from types import SimpleNamespace
    from dho_capture import serial_link
    from tests.test_serial_service import FakeSerial

    monkeypatch.setattr(serial_link, "_serial", SimpleNamespace(Serial=FakeSerial))


def test_start_preserves_case_sensitive(tmp_path, monkeypatch):
    _no_hardware(monkeypatch)
    sync = SerialSyncService(_config(tmp_path), lambda: (None, "FAKE"))
    sync.set_rules([{
        "name": "err", "match": "contains", "pattern": "error=0x0001",
        "action": "trigger_capture", "cooldown_ms": 0,
        "case_sensitive": False,
    }])
    res = sync.start({"session": "S-case", "capture_mode": "freeze"})
    assert res["ok"] is True
    assert sync.rule_engine.rules[0].case_sensitive is False
    sync.stop()


def test_freeze_mode_prearms_trigger_at_session_start(tmp_path, monkeypatch):
    """Trigger must be configured BEFORE any log line can hit."""
    from tests.test_serial_service import FakeScope

    _no_hardware(monkeypatch)
    scope = FakeScope()
    sync = SerialSyncService(_config(tmp_path), lambda: (scope, "FAKE"))
    res = sync.start({"session": "S-pre", "capture_mode": "freeze"})
    assert res["ok"] is True
    assert res["capture_mode"] == "freeze"
    writes = [w.upper() for w in scope.writes]
    assert ":RUN" in writes
    assert any(":TRIGGER:EDGE:SOURCE" in w for w in writes)
    assert ":SINGLE" not in writes
    sync.stop()


def test_rearm_mode_does_not_prearm(tmp_path, monkeypatch):
    from tests.test_serial_service import FakeScope

    _no_hardware(monkeypatch)
    scope = FakeScope()
    sync = SerialSyncService(_config(tmp_path), lambda: (scope, "FAKE"))
    res = sync.start({"session": "S-rearm", "capture_mode": "rearm"})
    assert res["capture_mode"] == "rearm"
    assert ":RUN" not in [w.upper() for w in scope.writes]
    sync.stop()
