"""Data models shared across modules."""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ScopeInfo:
    """Identity information returned by *IDN?."""

    manufacturer: str
    model: str
    serial: str
    firmware: str
    raw: str
    resource: str = ""

    @property
    def is_dho924s(self) -> bool:
        return self.model.strip().upper() == "DHO924S"


@dataclass
class CaptureResult:
    """Result of a single screenshot capture."""

    file: str
    format: str
    trigger_status: str = ""
    saved_at: str = ""
    idn: str = ""


@dataclass
class TriggerConfig:
    """Edge trigger configuration.

    ``type`` comes from config.toml; ``mode`` is the equivalent field used by
    the HTTP request schema. Both default to EDGE.
    """

    type: str = "EDGE"
    mode: str = "EDGE"
    source: str = "CHANnel1"
    slope: str = "POSitive"
    level: float = 1.0
    sweep: str = "SINGle"
    poll_interval_ms: int = 50
    timeout_ms: int = 10000


@dataclass
class SerialRule:
    """A serial-log capture rule and its bound action."""

    name: str
    match: str
    pattern: str
    action: str
    enabled: bool = True
    cooldown_ms: int = 2000
    #: False = ignore case (Web UI "不区分大小写" checkbox).
    #: Also accepted inside ``params`` for config-file rules.
    case_sensitive: bool = True
    params: dict[str, Any] = field(default_factory=dict)
