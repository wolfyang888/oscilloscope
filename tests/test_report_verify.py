import hashlib
import json
import struct
import zlib

from dho_capture.clock import Clock
from dho_capture.correlate import HitEvent, SessionStore, make_event_id
from dho_capture.evidence import EvidenceChain
from dho_capture.png_meta import inject_text
from dho_capture.report import write_report
from dho_capture.rules import RuleHit
from dho_capture.serial_link import LogLine
from dho_capture.verify import (
    build_correlation_csv, verify_session, write_report_artifacts,
)


def _chunk(c, p):
    return struct.pack(">I", len(p)) + c + p + struct.pack(">I", zlib.crc32(c + p) & 0xFFFFFFFF)


PNG = (b"\x89PNG\r\n\x1a\n"
       + _chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
       + _chunk(b"IDAT", b"\0" * 8)
       + _chunk(b"IEND", b""))


def _make_full_session(tmp_path):
    """Build a minimal but internally consistent session with real files."""
    store = SessionStore(tmp_path, "S1", Clock())
    store.append({"type": "session_start", "sid": "S1"})

    ev = HitEvent(
        event_id=make_event_id(Clock(), 1),
        line=LogLine(1, 1000, "ERROR: uart timeout", "COM9"),
        hit=RuleHit("err", "trigger_capture", groups=("x",)),
        created_ns=2000, seq=1, line_no=1,
    )
    ev.waveform = "waveforms/EVT-test.csv"
    wf = f"# event_id={ev.event_id}\nt_s,voltage_v\n0,0\n1e-7,1\n".encode()
    (store.dir / ev.waveform).write_bytes(wf)
    ev.waveform_sha256 = hashlib.sha256(wf).hexdigest()
    ev.waveform_points = 2

    ev.image = "images/EVT-test.png"
    png = inject_text(PNG, "event_id", ev.event_id)
    (store.dir / ev.image).write_bytes(png)
    ev.image_sha256 = hashlib.sha256(png).hexdigest()
    ev.cross_check = "ok"

    store.append(ev)
    return store, ev


def test_verify_clean_session(tmp_path):
    store, ev = _make_full_session(tmp_path)
    result = verify_session(store)
    assert result["ok"] is True, result["issues"]
    assert result["event_count"] == 1


def test_verify_detects_tampered_image(tmp_path):
    store, ev = _make_full_session(tmp_path)
    p = store.dir / ev.image
    p.write_bytes(p.read_bytes() + b"garbage")
    result = verify_session(store)
    assert result["ok"] is False
    assert any(i["kind"] == "image_sha256" for i in result["issues"])


def test_verify_detects_chain_break(tmp_path):
    store, ev = _make_full_session(tmp_path)
    recs = store.records()
    recs[1]["line"]["text"] = "TAMPERED"
    store.events_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n",
        encoding="utf-8",
    )
    result = verify_session(store)
    assert result["ok"] is False
    assert any(i["kind"] == "chain" for i in result["issues"])


def test_correlation_csv_columns(tmp_path):
    store, ev = _make_full_session(tmp_path)
    csv = build_correlation_csv(store.records())
    head = csv.splitlines()[0]
    for col in ("event_id", "waveform_sha256", "cross_check", "digest"):
        assert col in head
    assert ev.event_id in csv


def test_report_is_self_contained(tmp_path):
    store, ev = _make_full_session(tmp_path)
    path = write_report(store)
    text = path.read_text(encoding="utf-8")
    assert text.startswith("<!doctype html>")
    assert "http://" not in text and "https://" not in text
    assert ev.event_id in text
    assert "svg" in text and "<script>" in text
    csv_path, vr = write_report_artifacts(store)
    assert csv_path.is_file() and vr.is_file()
