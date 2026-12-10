"""Configuration loading and validation from TOML files."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ConfigError
from .models import SerialRule, TriggerConfig


@dataclass
class ConnectionConfig:
    mode: str = "auto"
    resource: str = ""
    ip: str = ""
    port: int = 5025
    vid: int = 0x1AB1
    pid: int = 0x044C
    serial: str = ""
    timeout_ms: int = 10000


@dataclass
class CaptureConfig:
    format: str = "PNG"
    output_dir: str = "captures"
    filename_pattern: str = "dho924s_{seq:06d}.png"


@dataclass
class RecordScreenConfig:
    interval_ms: int = 200
    duration_s: int = 10
    wait_trigger: bool = False
    # Channels whose waveform samples are recorded every frame. The HTTP
    # console defaults to waveform-only recording and falls back to CH1 when
    # this list is empty; the CLI record-screen keeps its screenshot behavior.
    waveform_channels: list[str] = field(default_factory=list)
    waveform_points: int = 1000
    waveform_mode: str = "NORMal"  # NORMal | RAW


@dataclass
class RecordWaveformConfig:
    frames: int = 100
    interval: float = 0.01
    enable: bool = True


@dataclass
class WaveformConfig:
    channel: str = "CHANnel1"
    mode: str = "NORMal"
    format: str = "WORD"


@dataclass
class HttpConfig:
    enable: bool = True
    host: str = "127.0.0.1"
    port: int = 8765
    api_key: str = ""
    cors_origins: list[str] = field(default_factory=list)
    task_ttl_s: int = 3600
    output_root: str = "captures"


@dataclass
class StorageConfig:
    """Local storage for waveform snapshots and cursor-selected samples."""

    waveform_dir: str = "captures/waveforms"
    sample_dir: str = "captures/samples"
    format: str = "csv"          # csv | json | tsv
    snapshot_points: int = 20000  # RAW points fetched on external stop
    preview_points: int = 4000    # NORMal points fetched for the live preview


@dataclass
class WebuiConfig:
    enable: bool = True
    route: str = "/"
    dev_port: int = 5173


@dataclass
class SerialSyncConfig:
    """Evidence-chain sync options (doc/plan2.md §4)."""

    session_root: str = "captures/sessions"
    queue_max: int = 50000
    hit_queue_max: int = 2000
    freeze_before_capture: bool = True
    #: "freeze" = pre-configure the trigger at session start, keep the scope
    #: running, and issue :STOP the instant a rule hits (waveform memory then
    #: still contains the log event).  "rearm" = legacy behaviour: configure
    #: the trigger and arm :SINGle *after* the hit (captures a later event).
    capture_mode: str = "freeze"
    prearm: bool = True                 # apply trigger + :RUN at session start
    #: After a freeze capture is fully written and hashed, put the scope back
    #: into RUN so the *next* hit sees a fresh memory instead of the previous
    #: frozen screen (without this, consecutive hits file duplicate evidence).
    resume_after_capture: bool = True
    record_frames: int = 5             # frames for the record_screen action
    record_interval_ms: int = 200
    png_metadata: bool = True
    max_line_bytes: int = 4096
    reconnect_ms: int = 1000
    poll_interval_ms: int = 5
    waveform_channels: list[str] = field(default_factory=lambda: ["CHANnel1"])
    waveform_mode: str = "RAW"
    waveform_points: int = 20000
    waveform_format: str = "WORD"
    align_bus: int | None = None       # 0/None disables BUS reconstruction
    align_channel: str = "CHANnel2"
    align_baudrate: int = 115200
    align_threshold_v: float = 1.65
    tolerance_s: float = 0.2
    enabled: bool = False              # runtime start on service boot


@dataclass
class SerialConfig:
    enable: bool = False
    port: str = "COM3"
    baudrate: int = 115200
    bytesize: int = 8
    parity: str = "N"
    stopbits: int = 1
    log_dir: str = "logs/serial"
    buffer_lines: int = 2000
    max_line_bytes: int = 4096
    reconnect_ms: int = 1000
    rules: list[SerialRule] = field(default_factory=list)
    sync: SerialSyncConfig = field(default_factory=SerialSyncConfig)


@dataclass
class Config:
    connection: ConnectionConfig = field(default_factory=ConnectionConfig)
    trigger: TriggerConfig = field(default_factory=TriggerConfig)
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    record_screen: RecordScreenConfig = field(default_factory=RecordScreenConfig)
    record_waveform: RecordWaveformConfig = field(default_factory=RecordWaveformConfig)
    waveform: WaveformConfig = field(default_factory=WaveformConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    http: HttpConfig = field(default_factory=HttpConfig)
    webui: WebuiConfig = field(default_factory=WebuiConfig)
    serial: SerialConfig = field(default_factory=SerialConfig)


def _build(cls, data: dict[str, Any], section: str):
    """Build a dataclass from a dict, ignoring unknown keys but type-checking known ones."""
    try:
        return cls(**data)
    except TypeError as exc:
        raise ConfigError(f"Invalid keys in [{section}]: {exc}") from exc


def load_config(path: str | Path) -> Config:
    """Load and validate a TOML configuration file."""
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"Config file not found: {p}")
    try:
        with p.open("rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Failed to parse TOML: {exc}") from exc

    def section(name: str) -> dict[str, Any]:
        value = raw.get(name, {})
        if not isinstance(value, dict):
            raise ConfigError(f"[{name}] must be a table")
        return value

    # Serial rules: array-of-tables with optional nested params table.
    serial_raw = section("serial")
    serial_data = {k: v for k, v in serial_raw.items() if k not in ("rules", "sync")}
    rules: list[SerialRule] = []
    for entry in serial_raw.get("rules", []):
        if not isinstance(entry, dict):
            raise ConfigError("[serial.rules] entries must be tables")
        for required in ("name", "match", "pattern", "action"):
            if required not in entry:
                raise ConfigError(f"[serial.rules] missing required field: {required}")
        rules.append(SerialRule(**entry))
    serial_data["rules"] = rules
    sync_raw = serial_raw.get("sync", {})
    if not isinstance(sync_raw, dict):
        raise ConfigError("[serial.sync] must be a table")
    serial_data["sync"] = _build(SerialSyncConfig, sync_raw, "serial.sync")

    storage = _build(StorageConfig, section("storage"), "storage")
    if storage.format.lower() not in ("csv", "json", "tsv"):
        raise ConfigError(f"[storage] format must be csv, json or tsv, got {storage.format!r}")

    return Config(
        connection=_build(ConnectionConfig, section("connection"), "connection"),
        trigger=_build(TriggerConfig, section("trigger"), "trigger"),
        capture=_build(CaptureConfig, section("capture"), "capture"),
        record_screen=_build(RecordScreenConfig, section("record_screen"), "record_screen"),
        record_waveform=_build(RecordWaveformConfig, section("record_waveform"), "record_waveform"),
        waveform=_build(WaveformConfig, section("waveform"), "waveform"),
        storage=storage,
        http=_build(HttpConfig, section("http"), "http"),
        webui=_build(WebuiConfig, section("webui"), "webui"),
        serial=_build(SerialConfig, serial_data, "serial"),
    )
