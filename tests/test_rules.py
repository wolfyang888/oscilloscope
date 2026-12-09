from dho_capture.clock import Clock
from dho_capture.models import SerialRule
from dho_capture.rules import RuleEngine


def engine(*rules, now=None):
    return RuleEngine(list(rules), Clock(), now=now)


def test_contains_split_by_pipe():
    e = engine(SerialRule("err", "contains", "ERROR|FAULT", "capture", cooldown_ms=0))
    assert e.evaluate("boot ok") == []
    assert [h.rule for h in e.evaluate("ERROR: timeout")] == ["err"]
    assert [h.rule for h in e.evaluate("FAULT detected")] == ["err"]
    assert e.evaluate("all good") == []


def test_regex_captures_groups():
    e = engine(SerialRule("done", "regex", r"TEST\s+DONE\s+(\d+)", "capture"))
    hits = e.evaluate("TEST  DONE 42")
    assert len(hits) == 1
    assert hits[0].groups == ("42",)


def test_equals_startswith_threshold():
    e = engine(
        SerialRule("eq", "equals", "READY", "capture"),
        SerialRule("sw", "startswith", "BOOT", "capture"),
        SerialRule("th", "threshold", r"temp=(\d+)", "capture",
                   params={"op": ">", "value": 80}),
    )
    assert [h.rule for h in e.evaluate("READY")] == ["eq"]
    assert [h.rule for h in e.evaluate("BOOTING")] == ["sw"]
    assert [h.rule for h in e.evaluate("temp=85")] == ["th"]
    assert e.evaluate("temp=50") == []


def test_cooldown_uses_supplied_clock():
    ticks = iter([0, 1_000_000, 2_000_000_000])
    e = engine(SerialRule("err", "contains", "ERROR", "capture", cooldown_ms=2000),
               now=lambda: next(ticks))
    assert len(e.evaluate("ERROR")) == 1
    assert e.evaluate("ERROR") == []      # 1 ms later, still cooling
    assert len(e.evaluate("ERROR")) == 1  # 2 s later, fired again


def test_disabled_rule_skipped():
    e = engine(SerialRule("off", "contains", "ERROR", "capture", enabled=False))
    assert e.evaluate("ERROR") == []
