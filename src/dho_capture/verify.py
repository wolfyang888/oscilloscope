"""Offline evidence-chain verification (doc/plan2.md step 18.3).

Checks, in order: file integrity (sha256), self-description (event_id in PNG
tEXt / waveform CSV header), hash-chain linkage, alignment self-consistency,
cross-check distribution and drop accounting.  On any failure the first
broken event_id is reported.  Writes ``verify-report.json`` + terminal summary.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from .correlate import SessionStore
from .evidence import verify_chain
from .png_meta import read_text

CORRELATION_COLUMNS = [
    "event_id", "seq", "mono_ns", "wall_iso", "line_no", "rule", "action", "line",
    "waveform", "waveform_sha256", "waveform_points", "image", "image_sha256",
    "trigger_status", "capture_mode", "t_trig_rel_us", "align_method", "align_error_us",
    "frame_count", "cross_check", "digest", "error",
]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_correlation_csv(records: list[dict[str, Any]]) -> str:
    lines = [",".join(CORRELATION_COLUMNS)]
    for rec in records:
        if rec.get("type") not in (None, "hit"):
            continue
        row = {
            "event_id": rec.get("event_id", ""),
            "seq": rec.get("seq", ""),
            "mono_ns": rec.get("mono_ns", ""),
            "wall_iso": rec.get("wall", ""),
            "line_no": rec.get("line_no", ""),
            "rule": (rec.get("hit") or {}).get("rule", ""),
            "action": (rec.get("hit") or {}).get("action", ""),
            "line": (rec.get("line") or {}).get("text", ""),
            "waveform": rec.get("waveform", ""),
            "waveform_sha256": rec.get("waveform_sha256", ""),
            "waveform_points": rec.get("waveform_points", ""),
            "image": rec.get("image", ""),
            "image_sha256": rec.get("image_sha256", ""),
            "trigger_status": rec.get("trigger_status", ""),
            "capture_mode": rec.get("capture_mode", ""),
            "frame_count": len(rec.get("frames") or []),
            "t_trig_rel_us": rec.get("t_trig_rel_us", ""),
            "align_method": rec.get("align_method", ""),
            "align_error_us": rec.get("align_error_us", ""),
            "cross_check": rec.get("cross_check", ""),
            "digest": rec.get("digest", ""),
            "error": rec.get("error", ""),
        }
        # CSV-safe: quote any field containing comma/quote/newline.
        cells = []
        for key in CORRELATION_COLUMNS:
            value = str(row[key]).replace('"', '""')
            if any(c in value for c in (",", '"', "\n", "\r")):
                value = f'"{value}"'
            cells.append(value)
        lines.append(",".join(cells))
    return "\n".join(lines) + "\n"


def verify_session(store: SessionStore) -> dict[str, Any]:
    records = store.records()
    issues: list[dict[str, Any]] = []
    events = [r for r in records if r.get("type") in (None, "hit")]

    chain = verify_chain(records)
    if not chain["ok"]:
        issues.append({
            "kind": "chain", "event_id": chain.get("broken_event_id", ""),
            "reason": chain.get("reason", ""), "index": chain.get("index"),
        })

    cross = Counter()
    for rec in events:
        eid = rec.get("event_id", "")
        # File integrity + self-description
        wf_rel = rec.get("waveform", "")
        if wf_rel:
            wf_path = store.dir / wf_rel
            if not wf_path.is_file():
                issues.append({"kind": "missing_waveform", "event_id": eid})
            else:
                if rec.get("waveform_sha256") and _sha256(wf_path) != rec["waveform_sha256"]:
                    issues.append({"kind": "waveform_sha256", "event_id": eid})
                head = wf_path.read_bytes()[:512].decode("utf-8", errors="replace")
                if eid and eid not in head:
                    issues.append({"kind": "waveform_self_desc", "event_id": eid})

        img_rel = rec.get("image", "")
        if img_rel:
            img_path = store.dir / img_rel
            if not img_path.is_file():
                issues.append({"kind": "missing_image", "event_id": eid})
            else:
                if rec.get("image_sha256") and _sha256(img_path) != rec["image_sha256"]:
                    issues.append({"kind": "image_sha256", "event_id": eid})
                if eid and img_path.suffix.lower() == ".png":
                    if read_text(img_path.read_bytes(), "event_id") != eid:
                        issues.append({"kind": "image_self_desc", "event_id": eid})

        # record_screen burst: every frame must exist, hash-match and carry
        # the parent event_id.
        frames = rec.get("frames") or []
        hashes = rec.get("frame_sha256s") or []
        if len(frames) != len(hashes):
            issues.append({"kind": "frame_hash_count", "event_id": eid})
        for rel, digest in zip(frames, hashes):
            fp = store.dir / rel
            if not fp.is_file():
                issues.append({"kind": "missing_frame", "event_id": eid, "frame": rel})
                continue
            if digest and _sha256(fp) != digest:
                issues.append({"kind": "frame_sha256", "event_id": eid, "frame": rel})
            if eid and fp.suffix.lower() == ".png":
                if read_text(fp.read_bytes(), "event_id") != eid:
                    issues.append({"kind": "frame_self_desc", "event_id": eid, "frame": rel})

        # Alignment self-consistency
        if rec.get("t_trig_rel_us") is not None:
            if rec.get("align_method") not in ("bus", "bus_no_window", "causal"):
                issues.append({"kind": "align", "event_id": eid,
                               "reason": "t_trig_rel_us present but align_method invalid"})
        cross[rec.get("cross_check") or "skipped"] += 1

    mismatch = cross.get("mismatch", 0)
    if mismatch:
        issues.append({"kind": "cross_check_mismatch", "count": mismatch})

    drops = sum(r.get("dropped", 0) for r in records if r.get("type") == "drop")
    busy = sum(1 for r in events if r.get("error") == "scope_busy")

    return {
        "ok": not issues,
        "event_count": len(events),
        "record_count": len(records),
        "chain": chain,
        "cross_check": dict(cross),
        "drops": drops,
        "scope_busy": busy,
        "issues": issues,
        "first_broken_event_id": (issues[0].get("event_id", "") if issues else ""),
    }


def write_verify_report(result: dict[str, Any], store: SessionStore) -> Path:
    path = store.dir / "verify-report.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_report_artifacts(store: SessionStore) -> tuple[Path, Path]:
    """Write correlation.csv and verify-report.json; return their paths."""
    csv_path = store.dir / "correlation.csv"
    csv_path.write_text(build_correlation_csv(store.records()), encoding="utf-8")
    return csv_path, write_verify_report(verify_session(store), store)
