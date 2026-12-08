"""Screenshot capture: :DISPlay:DATA? -> IEEE 488.2 block -> image file."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from .errors import ScreenshotParseError
from .models import CaptureResult
from .utils.ieee488 import parse_binary_block

VALID_FORMATS = ("PNG", "BMP", "JPG")


class BinaryTransport(Protocol):
    resource_name: str

    def query_binary(self, cmd: str) -> bytes: ...
    def query(self, cmd: str) -> str: ...


_MAGIC: dict[str, bytes] = {
    "PNG": b"\x89PNG\r\n\x1a\n",
    "BMP": b"BM",
    "JPG": b"\xff\xd8\xff",
}


def validate_image(payload: bytes, fmt: str) -> None:
    """Check that the payload starts with the expected image magic bytes."""
    magic = _MAGIC.get(fmt.upper())
    if magic is None:
        raise ScreenshotParseError(f"Unsupported image format: {fmt}")
    if not payload.startswith(magic):
        raise ScreenshotParseError(
            f"Image data does not look like {fmt} (got {payload[:8]!r})"
        )


def capture_image(transport: BinaryTransport, fmt: str = "PNG") -> bytes:
    """Send the screenshot command and return validated image bytes."""
    fmt = fmt.upper()
    if fmt not in VALID_FORMATS:
        raise ScreenshotParseError(f"Unsupported format {fmt}; use one of {VALID_FORMATS}")
    raw = transport.query_binary(f":DISPlay:DATA? {fmt}")
    payload = parse_binary_block(raw)
    validate_image(payload, fmt)
    return payload


def save_capture(
    payload: bytes,
    fmt: str,
    output_dir: str | Path,
    filename: str | None = None,
    idn: str = "",
    trigger_status: str = "",
    extra: dict[str, Any] | None = None,
) -> CaptureResult:
    """Write the image and append an entry to manifest.json."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    if filename is None:
        seq = len(list(out.glob(f"*.{fmt.lower()}"))) + 1
        filename = f"dho924s_{seq:06d}.{fmt.lower()}"
    target = out / filename
    target.write_bytes(payload)

    now = datetime.now().astimezone().isoformat(timespec="seconds")
    result = CaptureResult(
        file=str(target),
        format=fmt.upper(),
        trigger_status=trigger_status,
        saved_at=now,
        idn=idn,
    )
    entry = {
        "file": target.name,
        "format": fmt.upper(),
        "trigger_status": trigger_status,
        "saved_at": now,
        "idn": idn,
    }
    if extra:
        entry.update(extra)

    manifest = out / "manifest.json"
    records: list[dict[str, Any]] = []
    if manifest.exists():
        try:
            records = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(records, list):
                records = []
        except (json.JSONDecodeError, OSError):
            records = []
    records.append(entry)
    manifest.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    return result
