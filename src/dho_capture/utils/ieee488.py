"""IEEE 488.2 definite-length binary block parsing.

Rigol scopes return screenshot / waveform data as:

    #<N><N-digit length><payload>

e.g. ``#9000387356`` followed by 387356 bytes of image data.
"""

from __future__ import annotations

from ..errors import ScreenshotParseError


def parse_binary_block(raw: bytes) -> bytes:
    """Parse a definite-length IEEE 488.2 binary block.

    Args:
        raw: Full response bytes starting with ``#``.

    Returns:
        The payload bytes.

    Raises:
        ScreenshotParseError: On malformed header, indefinite length, or truncation.
    """
    if not raw or raw[0:1] != b"#":
        raise ScreenshotParseError("Binary block must start with '#'")
    if len(raw) < 2:
        raise ScreenshotParseError("Missing length-digit in binary block header")

    width_byte = raw[1:2]
    if width_byte == b"0":
        raise ScreenshotParseError("Indefinite-length blocks are not supported")
    if not width_byte.isdigit():
        raise ScreenshotParseError(f"Invalid length-digit: {width_byte!r}")

    width = int(width_byte)
    header_len = 2 + width
    if len(raw) < header_len:
        raise ScreenshotParseError("Truncated binary block length field")

    length_field = raw[2:header_len]
    if not length_field.isdigit():
        raise ScreenshotParseError(f"Invalid length field: {length_field!r}")
    payload_len = int(length_field)

    payload = raw[header_len : header_len + payload_len]
    if len(payload) < payload_len:
        raise ScreenshotParseError(
            f"Truncated payload: expected {payload_len}, got {len(payload)}"
        )
    return payload


def find_binary_block(raw: bytes) -> tuple[bytes, int] | None:
    """Locate a complete binary block in a byte stream.

    Returns ``(block, consumed_bytes)`` or ``None`` when more data is needed.
    This is useful for transports (USB TMC, TCP socket) that may deliver the
    header and payload in several USB/USB transfers.
    """
    if not raw or raw[0:1] != b"#":
        return None
    if len(raw) < 2:
        return None
    width_byte = raw[1:2]
    if width_byte == b"0":
        raise ScreenshotParseError("Indefinite-length blocks are not supported")
    if not width_byte.isdigit():
        raise ScreenshotParseError(f"Invalid length-digit: {width_byte!r}")
    header_len = 2 + int(width_byte)
    if len(raw) < header_len:
        return None
    length_field = raw[2:header_len]
    if not length_field.isdigit():
        raise ScreenshotParseError(f"Invalid length field: {length_field!r}")
    total = header_len + int(length_field)
    if len(raw) < total:
        return None
    return raw[:total], total


def build_binary_block(payload: bytes) -> bytes:
    """Build an IEEE 488.2 definite-length block (useful for mock servers)."""
    length = str(len(payload)).encode("ascii")
    return b"#" + str(len(length)).encode("ascii") + length + payload
