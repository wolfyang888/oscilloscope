"""Trigger controller: command generation, wait logic, false-positive guards."""

from __future__ import annotations

import pytest

from dho_capture.errors import TriggerTimeoutError
from dho_capture.models import TriggerConfig
from dho_capture.trigger import TriggerController

from fake_transport import FakeScope


def _ctrl(scope: FakeScope, poll_ms: int = 10) -> TriggerController:
    return TriggerController(scope, poll_interval_ms=poll_ms)


def test_apply_sends_full_edge_trigger_sequence():
    scope = FakeScope()
    cmds = _ctrl(scope).apply(
        TriggerConfig(source="CHANnel3", slope="POSitive", level=-0.7, sweep="SINGle")
    )
    assert cmds == [
        ":TRIGger:MODE EDGE",
        ":TRIGger:EDGE:SOURce CHANnel3",
        ":TRIGger:EDGE:SLOPe POSitive",
        ":TRIGger:EDGE:LEVel -0.7",
        ":TRIGger:SWEep SINGle",
    ]
    assert scope.wrote(":TRIGger:EDGE:LEVel -0.7")
    assert scope.state[":TRIGGER:SWEEP?"] == "SINGle"


def test_read_state_parses_level_as_float():
    state = _ctrl(FakeScope()).read_state()
    assert state.level == pytest.approx(14.8)
    assert state.slope == "NEG"
    assert state.status == "AUTO"


def test_wait_returns_immediately_on_td():
    scope = FakeScope()
    scope.set_status_sequence("TD")
    assert _ctrl(scope).wait_trigger(timeout_ms=200) == "TD"


def test_wait_returns_stop_only_after_seeing_armed_state():
    """A single sweep that fires goes WAIT -> STOP; that counts as triggered."""
    scope = FakeScope()
    scope.set_status_sequence("WAIT", "WAIT", "STOP")
    assert _ctrl(scope).wait_trigger(timeout_ms=500) == "STOP"


def test_wait_rejects_stop_when_never_armed():
    """Guards against a false success when the scope was simply halted."""
    scope = FakeScope()
    scope.set_status_sequence("STOP")
    with pytest.raises(TriggerTimeoutError, match="STOP before any acquisition"):
        _ctrl(scope).wait_trigger(timeout_ms=200)


def test_wait_times_out_with_actionable_message():
    scope = FakeScope()
    scope.set_status_sequence("WAIT")
    with pytest.raises(TriggerTimeoutError, match="No trigger within"):
        _ctrl(scope).wait_trigger(timeout_ms=60)


def test_arm_and_wait_sends_single_then_waits():
    scope = FakeScope()
    scope.set_status_sequence("WAIT", "TD")
    status = _ctrl(scope).arm_and_wait(timeout_ms=300)
    assert status == "TD"
    assert scope.writes[0].upper() == ":SINGLE"


def test_force_and_run_control():
    scope = FakeScope()
    ctrl = _ctrl(scope)
    ctrl.force()
    ctrl.run()
    ctrl.stop()
    assert scope.writes == [":TFORce", ":RUN", ":STOP"]


def test_on_poll_callback_receives_statuses():
    scope = FakeScope()
    scope.set_status_sequence("WAIT", "TD")
    seen: list[str] = []
    _ctrl(scope).wait_trigger(timeout_ms=300, on_poll=lambda s, _e: seen.append(s))
    assert seen == ["WAIT", "TD"]
