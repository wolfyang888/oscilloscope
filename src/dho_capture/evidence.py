"""Append-only evidence chain for serial-sync events (doc/plan2.md §4.7).

Each record carries ``prev_hash`` == previous record's ``digest`` and a
``digest`` computed from the canonicalised record with ``digest`` removed.
Changing or reordering any history record breaks every later digest, and
verification pinpoints the first broken event.

This detects accidental/quiet modification; it is not cryptographic forgery
protection (an attacker can recompute the whole chain).  File-level integrity
for large waveform/image artifacts is recorded via sha256 fields instead.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

ZERO_HASH = "0" * 64


def event_digest(record: dict[str, Any]) -> str:
    """SHA-256 of a canonical record, excluding its own ``digest`` field."""
    payload = {k: v for k, v in record.items() if k != "digest"}
    blob = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def seal(record: dict[str, Any], prev_hash: str) -> dict[str, Any]:
    """Attach ``prev_hash`` and recompute ``digest`` in place."""
    record["prev_hash"] = prev_hash
    record["digest"] = event_digest(record)
    return record


class EvidenceChain:
    """In-memory helper that seals and appends jsonl records."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self.last_digest = ZERO_HASH

    def append(self, record: dict[str, Any]) -> dict[str, Any]:
        seal(record, self.last_digest)
        self.last_digest = record["digest"]
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    @staticmethod
    def load(path: str | Path) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        p = Path(path)
        if not p.exists():
            return records
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                obj = {"_invalid_json": line}
            if isinstance(obj, dict):
                records.append(obj)
        return records


def verify_chain(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify prev_hash linkage and digests.

    Returns a summary with ``ok``, ``count`` and, on failure,
    ``broken_event_id`` / ``broken_index`` / ``reason``.
    """
    prev = ZERO_HASH
    for i, rec in enumerate(records):
        if rec.get("prev_hash") != prev:
            return {
                "ok": False, "count": len(records), "index": i,
                "broken_event_id": rec.get("event_id", ""),
                "reason": "prev_hash mismatch",
            }
        expected = event_digest(rec)
        if rec.get("digest") != expected:
            return {
                "ok": False, "count": len(records), "index": i,
                "broken_event_id": rec.get("event_id", ""),
                "reason": "digest mismatch",
            }
        prev = rec["digest"]
    return {"ok": True, "count": len(records), "broken_event_id": ""}
