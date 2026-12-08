"""Scope-level operations: identity and device checks."""

from __future__ import annotations

from .errors import UnsupportedModelError
from .models import ScopeInfo
from .transport import ScopeTransport


def identify(transport: ScopeTransport) -> ScopeInfo:
    """Query *IDN? and parse the four-field response."""
    raw = transport.query("*IDN?")
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) < 4:
        raise UnsupportedModelError(f"Unexpected *IDN? response: {raw!r}")
    return ScopeInfo(
        manufacturer=parts[0],
        model=parts[1],
        serial=parts[2],
        firmware=parts[3],
        raw=raw,
        resource=transport.resource_name,
    )


def ensure_supported(info: ScopeInfo, expected: str = "DHO924S") -> None:
    """Raise if the identified model does not match the expected model."""
    if info.model.strip().upper() != expected.upper():
        raise UnsupportedModelError(
            f"Expected {expected}, got {info.model}. Refusing to control other devices."
        )
