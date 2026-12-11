"""plan3 §6.7: all three log sources feed the same RuleEngine."""

from dho_capture.log_source import (
    Event,
    StatusLogSource,
    TextLogSource,
    VectorLogSource,
    create_log_source,
)
from dho_capture.models import SerialRule
from dho_capture.rules import RuleEngine


def _engine():
    return RuleEngine([SerialRule("done", "contains", "COMPLETE", "trigger_capture",
                                  cooldown_ms=0)])


def test_text_log_source_strips_timestamp_and_triggers_rule():
    source = TextLogSource(strip_timestamp=True)
    source.open()
    source.feed("2026-12-11T10:20:30.123Z COMPLETE send=42")
    source.feed("[12:20:30.456] no match here")
    iterator = iter(source.events())
    first = next(iterator)
    assert first.kind == "line"
    assert first.text == "COMPLETE send=42"
    assert _engine().evaluate(first.text)
    second = next(iterator)
    assert second.text == "no match here"
    source.close()


def test_text_log_source_without_timestamp():
    source = TextLogSource()
    source.open()
    event = source.feed("2026-12-11T10:20:30Z COMPLETE")
    source.close()
    assert event is not None
    assert event.text.startswith("2026-12-11")


def test_vector_log_source_hex_and_engine(tmp_path):
    path = tmp_path / "a1.hex"
    path.write_text("# golden\nAA 55 A6 5A\n010203\n", encoding="utf-8")
    source = VectorLogSource(path, vector_format="hex")
    source.open()
    events = list(source.events())
    assert [e.payload for e in events] == [
        bytes.fromhex("AA55A65A"), bytes.fromhex("010203")
    ]
    assert events[0].text == "AA 55 A6 5A"
    source.close()


def test_status_log_source_detects_busy_to_done():
    values = iter([False, False, "DONE", "DONE", "IDLE"])

    def poll():
        return next(values)

    source = StatusLogSource(poll, poll_interval_ms=1)
    events = list(source.events())
    assert len(events) == 1
    assert events[0].kind == "status"
    assert events[0].text == "SEND_COMPLETE"
    engine = RuleEngine([SerialRule("status", "equals", "SEND_COMPLETE",
                                    "trigger_capture", cooldown_ms=0)])
    assert engine.evaluate(events[0].text)


def test_create_log_source_from_config(tmp_path):
    from dho_capture.config import load_config

    p = tmp_path / "c.toml"
    p.write_text(
        """
[sender.logs]
kind = "vector"
vector_file = "%s"
vector_format = "hex"
frame_interval_ms = 0
""" % (tmp_path / "a1.hex").as_posix(),
        encoding="utf-8",
    )
    (tmp_path / "a1.hex").write_text("AA 55\n", encoding="utf-8")
    cfg = load_config(p)
    source = create_log_source(cfg.sender)
    assert isinstance(source, VectorLogSource)
    source.open()
    assert [e.payload for e in source.events()] == [bytes.fromhex("AA55")]


def test_event_alias_and_defaults():
    ev = Event(kind="line", text="x")
    assert ev.mono_ns == ev.ts
    assert ev.payload == b""
