"""A1 golden data sources (plan3 §1.3, §7)."""

from __future__ import annotations

import random
import re
import zlib
from pathlib import Path

DEFAULT_SYNC_HEADER = bytes.fromhex("AA55A65A")


def parse_hex(text: str) -> bytes:
    """Parse hex text as contiguous bytes, 0x-prefixed or delimited tokens."""
    cleaned = re.sub(r"(?i)0x", "", text)
    tokens = [t for t in re.split(r"[\s,;]+", cleaned) if t]
    out = bytearray()
    for token in tokens:
        token = re.sub(r"[^0-9A-Fa-f]", "", token)
        if not token:
            continue
        if len(token) % 2:
            token = "0" + token
        out.extend(bytes.fromhex(token))
    return bytes(out)


def parse_sync_header(text: str) -> bytes:
    """Accept 'AA 55 A6 5A', '0xAA55A65A' or an empty string."""
    if not text or not text.strip():
        return b""
    return parse_hex(text)


def load_golden(path: str | Path, *, fmt: str = "hex") -> bytes:
    """Load A1 from a hex/bin/ascii vector file."""
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"golden file not found: {source}")
    kind = fmt.lower() or source.suffix.lstrip(".").lower()
    if kind == "bin":
        return source.read_bytes()
    text = source.read_text(encoding="utf-8", errors="replace")
    if kind == "ascii":
        return text.strip().encode("utf-8")
    if kind == "hex":
        return parse_hex(text)
    raise ValueError(f"unsupported golden format: {fmt!r}")


def build_test_vector(seed: int = 20261211, *, with_sync: bool = True) -> bytes:
    """Reproducible regression vector from plan3 §7."""
    parts: list[bytes] = []
    if with_sync:
        parts.append(DEFAULT_SYNC_HEADER)
    parts.append(bytes(range(256)))
    for value in (0x00, 0xFF, 0x55):
        parts.append(bytes([value]) * 16)
    rng = random.Random(seed)
    parts.append(bytes(rng.randrange(256) for _ in range(256)))
    payload = b"".join(parts)
    return payload + zlib.crc32(payload).to_bytes(4, "big")
