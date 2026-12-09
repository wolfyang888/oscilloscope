import struct
import zlib

from dho_capture.png_meta import inject_text, read_text


def _chunk(ctype: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + ctype
        + payload
        + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)
    )


PNG = (
    b"\x89PNG\r\n\x1a\n"
    + _chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
    + _chunk(b"IDAT", b"\x00" * 8)
    + _chunk(b"IEND", b"")
)


def test_inject_and_read_roundtrip():
    out = inject_text(PNG, "event_id", "EVT-1234")
    assert read_text(out, "event_id") == "EVT-1234"
    assert read_text(PNG, "event_id") is None
    # Original chunks all still present verbatim, pixels untouched.
    for chunk in (b"IHDR", b"IDAT", b"IEND"):
        assert chunk in out
    assert out.startswith(b"\x89PNG\r\n\x1a\n")


def test_reinject_replaces_not_stacks():
    out = inject_text(PNG, "event_id", "A")
    out = inject_text(out, "event_id", "B")
    assert read_text(out, "event_id") == "B"
    assert out.count(b"event_id\x00") == 1


def test_crc_is_valid():
    out = inject_text(PNG, "k", "v")
    i = 8
    while i < len(out):
        (length,) = struct.unpack(">I", out[i : i + 4])
        ctype = out[i + 4 : i + 8]
        body = out[i + 8 : i + 8 + length]
        (crc,) = struct.unpack(">I", out[i + 8 + length : i + 12 + length])
        assert crc == zlib.crc32(ctype + body) & 0xFFFFFFFF
        i += 12 + length


def test_non_png_rejected():
    try:
        inject_text(b"not a png", "k", "v")
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")
