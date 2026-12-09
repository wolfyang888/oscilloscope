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


def _event(seq=1):
    line = LogLine(seq, 1000, "ERROR: uart timeout", "COM9")
    return HitEvent(
        event_id=make_event_id(Clock(), seq),
        line=line, hit=RuleHit("err", "trigger_capture"),
        created_ns=2000, seq=seq, line_no=seq,
    )


def test_command_order_no_run_no_compound(tmp_path):
    worker, store, tr = _worker(tmp_path)
    ev = _event()
    worker.handle(ev)

    writes = [w.upper() for w in tr.writes]
    idx_single = next(i for i, w in enumerate(writes) if w == ":SINGLE")
    idx_wave = next(i for i, w in enumerate(writes) if ":WAVEFORM:SOURCE" in w)
    assert idx_single < idx_wave
    assert ":RUN" not in writes
    assert all(";" not in w for w in writes)
    assert ev.trigger_status in ("TD", "STOP")
    assert ev.error == ""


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
