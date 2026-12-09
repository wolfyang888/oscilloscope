import json

from dho_capture.correlate import SessionStore
from dho_capture.evidence import ZERO_HASH, EvidenceChain, event_digest, verify_chain


def test_chain_append_links_prev_hash(tmp_path):
    chain = EvidenceChain(tmp_path / "events.jsonl")
    r1 = chain.append({"type": "session_start", "sid": "S1"})
    r2 = chain.append({"type": "hit", "event_id": "EVT-1"})
    r3 = chain.append({"type": "hit", "event_id": "EVT-2"})
    assert r1["prev_hash"] == ZERO_HASH
    assert r2["prev_hash"] == r1["digest"]
    assert r3["prev_hash"] == r2["digest"]
    assert verify_chain([r1, r2, r3])["ok"] is True


def _three_records():
    chain = EvidenceChain()
    return [
        chain.append({"type": "session_start", "sid": "S1"}),
        chain.append({"type": "hit", "event_id": "EVT-1"}),
        chain.append({"type": "hit", "event_id": "EVT-2"}),
    ]


def test_verify_detects_content_change():
    recs = _three_records()
    recs[1]["error"] = "tampered"
    result = verify_chain(recs)
    assert result["ok"] is False and result["index"] == 1
    assert result["broken_event_id"] == "EVT-1"


def test_verify_detects_reorder():
    recs = _three_records()
    recs[0], recs[1] = recs[1], recs[0]
    result = verify_chain(recs)
    assert result["ok"] is False and result["index"] == 0


def test_verify_detects_deletion():
    recs = _three_records()
    del recs[1]
    result = verify_chain(recs)
    assert result["ok"] is False and result["index"] == 1
    assert result["broken_event_id"] == "EVT-2"


def test_event_digest_excludes_own_digest():
    rec = {"type": "hit", "event_id": "EVT-1", "digest": "junk"}
    assert event_digest(rec) == event_digest({k: v for k, v in rec.items() if k != "digest"})


def test_session_store_persists_and_reloads(tmp_path):
    from dho_capture.clock import Clock
    from dho_capture.correlate import HitEvent, make_event_id
    from dho_capture.models import SerialRule
    from dho_capture.rules import RuleHit
    from dho_capture.serial_link import LogLine
    from dho_capture.evidence import verify_chain

    store = SessionStore(tmp_path, "S1", Clock())
    line = LogLine(1, 1000, "ERROR", "COM9")
    ev = HitEvent(make_event_id(Clock(), 1), line, RuleHit("r", "capture"), 1000)
    rec = store.append(ev)
    assert rec["digest"] and rec["prev_hash"]
    loaded = store.records()
    assert len(loaded) == 1
    assert loaded[0]["event_id"] == ev.event_id
    assert verify_chain(loaded)["ok"] is True
