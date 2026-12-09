"""Zero-dependency PNG tEXt metadata injection (doc/plan2.md §4.5).

A PNG ``tEXt`` chunk is ``len + "tEXt" + key\\0value + CRC32``.  We insert it
right after ``IHDR`` so any standard decoder can read it, and remove any
previous chunk with the same key so re-injection replaces rather than piles
up.  The image pixels are never touched.
"""

from __future__ import annotations

import struct
import zlib


def _chunk(ctype: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + ctype
        + payload
        + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)
    )


def inject_text(png: bytes, key: str, value: str) -> bytes:
    """Insert/replace a tEXt chunk in *png* and return the new bytes."""
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    key_bytes = key.encode("latin-1")
    payload = key_bytes + b"\x00" + value.encode("latin-1")
    new_chunk = _chunk(b"tEXt", payload)
    out: list[bytes] = [png[:8]]
    i = 8
    inserted = False
    while i < len(png):
        (length,) = struct.unpack(">I", png[i : i + 4])
        ctype = png[i + 4 : i + 8]
        end = i + 12 + length
        if end > len(png):
            raise ValueError("truncated PNG chunk")
        body = png[i + 8 : i + 8 + length]
        replace = ctype == b"tEXt" and body.split(b"\x00", 1)[0] == key_bytes
        if not replace:
            out.append(png[i:end])
        if ctype == b"IHDR":
            if not inserted:
                out.append(new_chunk)
                inserted = True
        i = end
    if not inserted:
        # No IHDR seen (malformed) — append before IEND if possible.
        out.append(new_chunk)
    return b"".join(out)


def read_text(png: bytes, key: str) -> str | None:
    """Return the value of a tEXt chunk, or None if absent."""
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    key_bytes = key.encode("latin-1")
    i = 8
    while i < len(png):
        (length,) = struct.unpack(">I", png[i : i + 4])
        ctype = png[i + 4 : i + 8]
        body = png[i + 8 : i + 8 + length]
        if ctype == b"tEXt" and body.split(b"\x00", 1)[0] == key_bytes:
            return body.split(b"\x00", 1)[1].decode("latin-1")
        i += 12 + length
    return None
