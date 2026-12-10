import struct
import threading
import zlib

from dho_capture.clock import Clock
from dho_capture.correlate import HitEvent, SessionStore, make_event_id
from dho_capture.capture_worker import CaptureDeps, CaptureWorker
from dho_capture.png_meta import read_text
from dho_capture.rules import RuleHit
from dho_capture.serial_link import LogLine
from dho_capture.models import TriggerConfig
from tests.fake_transport import FakeScope

from types import SimpleNamespace


def _chunk(ctype, payload):
    return (struct.pack(">I", len(payload)) + ctype + payload
            + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF))


PNG = (b"\x89PNG\r\n\x1a\n"
       + _chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
       + _chunk(b"IDAT", b"\x00" * 8)
       + _chunk(b"IEND", b""))


def _worker(tmp_path, transport=None, **over):
    clock = Clock()
    transport = transport or FakeScope()
    transport.set_status_sequence("WAIT", "TD")
    store = SessionStore(tmp_path, "S1", clock)
    kwargs = dict(
        transport=transport,
        lock=threading.RLock(),
        store=store,
        clock=clock,
        trigger_cfg=TriggerConfig(),
        capture_png=lambda tr, fmt: PNG,
        waveform_points=20,
    )
    kwargs.update(over)
    deps = CaptureDeps(**kwargs)
    return CaptureWorker(deps), store, transport


def _event(seq=1, action="trigger_capture"):
    line = LogLine(seq, 1000, "ERROR: uart timeout", "COM9")
    return HitEvent(
        event_id=make_event_id(Clock(), seq),
        line=line, hit=RuleHit("err", action),
        created_ns=2000, seq=seq, line_no=seq,
    )


def test_freeze_mode_stops_immediately(tmp_path):
    """Default mode: the FIRST command on a hit is :STOP, never :SINGle/:RUN.

    Re-configuring or re-arming after the log line has already printed would
    capture a later, unrelated event -- that was the old behaviour.
    """
    worker, store, tr = _worker(tmp_path)
    ev = _event()
    worker.handle(ev)

    writes = [w.upper() for w in tr.writes]
    assert writes[0] == ":STOP"
    assert ":SINGLE" not in writes
    assert ":RUN" not in writes
    assert not any(w.startswith(":TRIGger:EDGE") for w in writes)
    assert all(";" not in w for w in writes)
    assert ev.capture_mode == "freeze"
    assert ev.trigger_status == "STOP"
    assert ev.scope["freeze"] == "immediate_on_hit"
    assert ev.error == ""


def test_rearm_mode_keeps_legacy_sequence(tmp_path):
    """Explicit rearm still configures + arms a single sweep after the hit."""
    worker, store, tr = _worker(tmp_path, capture_mode="rearm")
    ev = _event()
    worker.handle(ev)

    writes = [w.upper() for w in tr.writes]
    idx_single = next(i for i, w in enumerate(writes) if w == ":SINGLE")
    idx_wave = next(i for i, w in enumerate(writes) if ":WAVEFORM:SOURCE" in w)
    assert idx_single < idx_wave
    assert ":RUN" not in writes
    assert all(";" not in w for w in writes)
    assert ev.capture_mode == "rearm"
    assert ev.trigger_status in ("TD", "STOP")
    assert ev.scope["freeze"] == "rearm_after_hit"


def test_freeze_before_capture_false_aliases_rearm(tmp_path):
    worker, store, tr = _worker(tmp_path, freeze_before_capture=False)
    ev = _event()
    worker.handle(ev)
    assert ev.capture_mode == "rearm"
    assert ":SINGLE" in [w.upper() for w in tr.writes]


def test_waveform_and_image_are_self_describing(tmp_path):
    worker, store, _ = _worker(tmp_path)
    ev = _event(7)
    worker.handle(ev)

    wave = (store.dir / ev.waveform).read_bytes().decode()
    assert f"event_id={ev.event_id}" in wave
    assert ev.waveform_points == 20
    png = (store.dir / ev.image).read_bytes()
    assert read_text(png, "event_id") == ev.event_id
    assert read_text(png, "waveform_sha256") == ev.waveform_sha256
    records = store.records()
    assert len(records) == 1
    assert records[0]["waveform_sha256"] == ev.waveform_sha256
    assert records[0]["digest"] == ev.digest


def test_scope_busy_records_error(tmp_path):
    state = {"busy": True}
    worker, store, tr = _worker(
        tmp_path,
        acquire_scope=lambda: not state["busy"],
        release_scope=lambda: None,
    )
    ev = _event()
    worker.handle(ev)
    assert ev.error == "scope_busy"
    assert tr.writes == []  # never touched the device
    assert store.records()[0]["error"] == "scope_busy"


def test_bus_then_wave_then_image_order(tmp_path):
    order = []
    worker, store, tr = _worker(
        tmp_path,
        apply_bus=lambda: order.append("bus_apply"),
        query_bus=lambda: [SimpleNamespace(t_s=-1e-4, value=69)],
        capture_png=lambda tr, fmt: order.append("image") or PNG,
        read_wave=lambda *a, **k: order.append("wave") or SimpleNamespace(
            preamble=SimpleNamespace(xorigin=0.0, xincrement=1e-7),
            times_s=[0.0, 1e-7], voltages_v=[0.0, 1.0],
        ),
    )
    ev = _event()
    worker.handle(ev)
    assert order == ["bus_apply", "wave", "image"]
    assert ev.align_method in ("causal", "bus")


def test_capture_action_is_screenshot_only(tmp_path):
    """``capture`` skips waveform/BUS; it is a lightweight screenshot."""
    order = []
    worker, store, tr = _worker(
        tmp_path,
        apply_bus=lambda: order.append("bus"),
        query_bus=lambda: order.append("bus_query") or [],
        capture_png=lambda t, f: order.append("image") or PNG,
    )
    ev = _event(action="capture")
    worker.handle(ev)

    assert order == ["image"]
    assert ev.waveform == "" and ev.waveform_sha256 == ""
    assert ev.image.endswith(".png")
    assert ev.scope["freeze"] == "immediate_on_hit"
    assert ev.error == ""


def test_record_screen_action_captures_numbered_frames(tmp_path):
    worker, store, tr = _worker(
        tmp_path,
        record_frames=3,
        record_interval_ms=0,
        sleep=lambda s: None,
    )
    ev = _event(action="record_screen")
    worker.handle(ev)

    assert len(ev.frames) == 3
    assert len(ev.frame_sha256s) == 3
    assert ev.image == ev.frames[0]
    assert ev.image_sha256 == ev.frame_sha256s[0]
    for i, rel in enumerate(ev.frames):
        data = (store.dir / rel).read_bytes()
        assert read_text(data, "event_id") == ev.event_id
        assert read_text(data, "frame") == str(i)
    assert ev.waveform == ""  # burst action does not read waveform data
    assert store.records()[0]["frames"] == ev.frames


def test_freeze_resumes_only_after_evidence_is_on_disk(tmp_path):
    """Consecutive hits must see a fresh memory.

    :STOP freezes the screen; if the worker never resumes, the second hit
    stops an already-frozen memory and files the *same* picture under a new
    event_id.  Resume must happen last, with every artefact already written.
    """
    seen = {}

    def resume():
        assert ev.waveform and (store.dir / ev.waveform).is_file()
        assert ev.image and (store.dir / ev.image).is_file()
        assert ev.image_sha256  # hashed, so the file content is final
        seen["order"] = [w.upper() for w in tr.writes]
        return [":RUN"]

    worker, store, tr = _worker(tmp_path)
    ev = _event()
    worker.deps.resume_scope = resume
    worker.handle(ev)

    assert seen["order"][0] == ":STOP"
    assert ev.scope["resumed"] is True
    assert ev.commands[-1] == ":RUN"
    assert ev.error == ""
    assert store.records()[0]["digest"] == ev.digest


def test_freeze_resume_failure_does_not_lose_evidence(tmp_path):
    def boom():
        raise RuntimeError("usb unplugged")

    worker, store, _ = _worker(tmp_path)
    ev = _event()
    worker.deps.resume_scope = boom
    worker.handle(ev)

    assert ev.error == ""
    assert ev.scope["resumed"] is False
    assert "usb unplugged" in ev.scope["resume_error"]
    assert (store.dir / ev.waveform).is_file()
    assert store.records()[0]["digest"] == ev.digest


def test_rearm_never_resumes(tmp_path):
    calls = []
    worker, store, tr = _worker(tmp_path, capture_mode="rearm")
    worker.deps.resume_scope = lambda: calls.append(1) or [":RUN"]
    worker.handle(_event())
    assert calls == []


def test_freeze_resumes_even_when_a_read_fails(tmp_path):
    """A half-failed capture must not leave the scope frozen.

    The 2026-12-10 smoke run produced two :STOP and one :RUN because the PNG
    read raised before the resume line; the second hit then filed the first
    frozen screen as new evidence.
    """
    calls = []

    def bad_png(transport, fmt):
        raise ValueError("truncated PNG chunk")

    worker, store, tr = _worker(tmp_path, capture_png=bad_png)
    worker.deps.resume_scope = lambda: calls.append(1) or [":RUN"]
    ev = _event()
    worker.handle(ev)

    assert "truncated PNG chunk" in ev.error
    assert calls == [1]                     # resumed anyway
    assert ev.scope["resumed"] is True
    assert ev.commands[-1] == ":RUN"
    assert store.records()[0]["error"].startswith("ValueError")


def test_freeze_resumes_even_when_a_read_fails(tmp_path):
    """A half-failed capture must not leave the scope frozen.

    The 2026-12-10 smoke run produced two :STOP and one :RUN because the PNG
    read raised before the resume line; the second hit then filed the first
    frozen screen as new evidence.
    """
    calls = []

    def bad_png(transport, fmt):
        raise ValueError("truncated PNG chunk")

    worker, store, tr = _worker(tmp_path, capture_png=bad_png)
    worker.deps.resume_scope = lambda: calls.append(1) or [":RUN"]
    ev = _event()
    worker.handle(ev)

    assert "truncated PNG chunk" in ev.error
    assert calls == [1]                     # resumed anyway
    assert ev.scope["resumed"] is True
    assert ev.commands[-1] == ":RUN"
    assert store.records()[0]["error"].startswith("ValueError")
