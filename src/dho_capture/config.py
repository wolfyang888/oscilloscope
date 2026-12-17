"""Configuration loading and validation from TOML files.

plan3 v3 adds ``[sender]`` / ``[receiver]`` sections.  The legacy ``[serial]``,
``[connection]`` and ``[trigger]`` sections remain readable; new sections win
when both are present.  The legacy ``Config`` fields are still populated from
the effective values so existing callers do not need to change.
"""

from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from .errors import ConfigError
from .models import SerialRule, TriggerConfig

_LOG = logging.getLogger(__name__)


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
    # SCPI waveform transfer format. BYTE halves the bandwidth of WORD and is
    # the default for real-time LSULC capture; output files stay csv/json/tsv
    # as selected by [storage].format.
    waveform_read_format: str = "BYTE"
    # Preferred scope sample rate for remote recording. 5 MHz satisfies the
    # LSULC 1IN2 timing with margin while staying inside the USB BYTE budget.
    target_srate_hz: int = 5_000_000
    # Below this rate LSULC symbols cannot be resolved reliably.
    decode_min_srate_hz: int = 2_000_000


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
class SenderSerialConfig:
    """``[sender.serial]``: CDC-USB uses the same parameters as a serial port."""

    port: str = "COM3"
    baudrate: int = 115200
    bytesize: int = 8
    parity: str = "N"
    stopbits: int = 1


@dataclass
class SenderNetworkConfig:
    """``[sender.network]``: sender-side data / event channel, independent of the scope LAN."""

    role: str = "server"
    host: str = ""
    port: int = 9000
    protocol: str = "tcp"
    framing: str = "length_prefix"
    encoding: str = "raw"
    timeout_ms: int = 2000


@dataclass
class SenderUsbConfig:
    """``[sender.usb]``: CDC is a COM port; USBTMC/vendor use SCPI commands."""

    interface: str = "cdc"
    port: str = "COM7"
    baudrate: int = 115200
    vid: int = 0x1AB1
    pid: int = 0x044C
    serial: str = ""
    scpi_pattern_cmd: str = ""


@dataclass
class SenderLogsConfig:
    """``[sender.logs]``: the single event-source entry point (plan3 §3.4)."""

    kind: str = "text"
    line_encoding: str = "utf-8"
    strip_timestamp: bool = False
    vector_file: str = ""
    vector_format: str = "hex"
    frame_interval_ms: int = 0
    poll_cmd: str = ""
    poll_interval_ms: int = 50


@dataclass
class SenderEventsConfig:
    """``[sender.events]``: sender-side event trigger (not the scope trigger)."""

    capture_mode: str = "freeze"
    resume_after_capture: bool = True
    action: str = "trigger_capture"
    ignore_case: bool = False
    cooldown_ms: int = 2000
    rules: list[SerialRule] = field(default_factory=list)


@dataclass
class SenderConfig:
    """``[sender]`` and its sub-tables (plan3 §4.4)."""

    device_type: str = "embedded"
    mode: str = "serial"
    golden_source: str = "file"
    golden_file: str = ""
    sync_header: str = "AA 55 A6 5A"
    serial: SenderSerialConfig = field(default_factory=SenderSerialConfig)
    network: SenderNetworkConfig = field(default_factory=SenderNetworkConfig)
    usb: SenderUsbConfig = field(default_factory=SenderUsbConfig)
    logs: SenderLogsConfig = field(default_factory=SenderLogsConfig)
    events: SenderEventsConfig = field(default_factory=SenderEventsConfig)


@dataclass
class ReceiverAcquireConfig:
    """``[receiver.acquire]``: screen/record acquisition (plan3 §4.4)."""

    interval_ms: int = 500
    duration_s: int = 10
    waveform_mode: str = "NORMal"
    # 0 = fill in DHO924S SDK's highest supported rate at runtime (plan3 §6.1).
    srate_hz: int = 0
    points: int = 1000
    waveform_read_format: str = "BYTE"
    target_srate_hz: int = 5_000_000
    decode_min_srate_hz: int = 2_000_000
    waveform_channels: list[str] = field(default_factory=lambda: ["CHANnel1"])
    record_screen: bool = False


@dataclass
class ReceiverConfig:
    """``[receiver]``: the scope control endpoint (plan3 §4.4)."""

    mode: str = "auto"
    ip: str = ""
    port: int = 5025
    vid: int = 0x1AB1
    pid: int = 0x044C
    resource: str = ""
    serial: str = ""
    timeout_ms: int = 10000
    acquire: ReceiverAcquireConfig = field(default_factory=ReceiverAcquireConfig)
    trigger: TriggerConfig = field(default_factory=TriggerConfig)


@dataclass
class DecodeConfig:
    """``[decode]``: protocol decoder selection and plugin discovery (plan3 §6.9.3)."""

    protocol: str = "uart"          # legacy alias kept for old config files
    decoder: str = "uart"           # primary field (v3.3)
    params: dict[str, Any] = field(default_factory=dict)
    plugin_dirs: list[str] = field(default_factory=list)
    enabled_plugins: list[str] = field(default_factory=list)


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
    sender: SenderConfig = field(default_factory=SenderConfig)
    receiver: ReceiverConfig = field(default_factory=ReceiverConfig)
    decode: DecodeConfig = field(default_factory=DecodeConfig)


def _build(cls, data: dict[str, Any], section: str):
    """Build a dataclass from a dict, type-checking known keys."""
    try:
        return cls(**data)
    except TypeError as exc:
        raise ConfigError(f"Invalid keys in [{section}]: {exc}") from exc


def _parse_id(value: Any, label: str) -> int:
    """Accept ``0x1AB1`` strings as well as TOML integers for VID/PID."""
    try:
        return int(value, 0) if isinstance(value, str) else int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{label} must be an integer (e.g. 0x1AB1)") from exc


def _choice(value: Any, allowed: tuple[str, ...], label: str) -> str:
    text = str(value)
    if text.lower() not in allowed:
        raise ConfigError(f"{label} must be one of {', '.join(allowed)}, got {text!r}")
    return text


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

    def sub(parent: dict[str, Any], name: str, label: str) -> dict[str, Any]:
        value = parent.get(name, {})
        if not isinstance(value, dict):
            raise ConfigError(f"[{label}] must be a table")
        return dict(value)

    def parse_rules(entries: Any, label: str) -> list[SerialRule]:
        out: list[SerialRule] = []
        if entries is None:
            return out
        if not isinstance(entries, list):
            raise ConfigError(f"[{label}] must be an array of tables")
        for entry in entries:
            if not isinstance(entry, dict):
                raise ConfigError(f"[{label}] entries must be tables")
            for required in ("name", "match", "pattern", "action"):
                if required not in entry:
                    raise ConfigError(f"[{label}] missing required field: {required}")
            out.append(SerialRule(**entry))
        return out

    # ---- legacy serial section -------------------------------------
    serial_raw = section("serial")
    serial_data = {k: v for k, v in serial_raw.items() if k not in ("rules", "sync")}
    legacy_rules = parse_rules(serial_raw.get("rules", []), "serial.rules")
    serial_data["rules"] = legacy_rules
    sync_data = sub(serial_raw, "sync", "serial.sync")

    # ---- plan3 [sender] -------------------------------------------
    sender_raw = section("sender")
    events_raw = sub(sender_raw, "events", "sender.events")
    event_default_cooldown = int(events_raw.get("cooldown_ms", 2000))
    event_entries = events_raw.get("rules") or []
    event_entries = [
        {**entry, "cooldown_ms": entry.get("cooldown_ms", event_default_cooldown)}
        if isinstance(entry, dict) else entry
        for entry in event_entries
    ]
    event_rules = parse_rules(event_entries, "sender.events.rules")
    if event_rules:
        serial_data["rules"] = event_rules
    for key in ("capture_mode", "resume_after_capture"):
        if key in events_raw:
            sync_data[key] = events_raw[key]
    sender_serial_raw = sub(sender_raw, "serial", "sender.serial")
    # A serial/c CDC endpoint overrides the legacy serial port parameters.
    for key in ("port", "baudrate", "bytesize", "parity", "stopbits"):
        if key in sender_serial_raw:
            serial_data[key] = sender_serial_raw[key]

    sender = SenderConfig(
        device_type=_choice(sender_raw.get("device_type", "embedded"),
                            ("embedded", "generator"), "sender.device_type"),
        mode=_choice(sender_raw.get("mode", "serial"),
                     ("serial", "network", "usb"), "sender.mode"),
        golden_source=_choice(sender_raw.get("golden_source", "file"),
                              ("file", "downlink", "tap"), "sender.golden_source"),
        golden_file=str(sender_raw.get("golden_file", "")),
        sync_header=str(sender_raw.get("sync_header", "AA 55 A6 5A")),
        serial=_build(SenderSerialConfig, sender_serial_raw, "sender.serial"),
        network=_build(SenderNetworkConfig,
                       sub(sender_raw, "network", "sender.network"), "sender.network"),
        usb=_build(SenderUsbConfig, sub(sender_raw, "usb", "sender.usb"), "sender.usb"),
        logs=_build(SenderLogsConfig, sub(sender_raw, "logs", "sender.logs"), "sender.logs"),
        events=_build(SenderEventsConfig,
                      {**events_raw, "rules": event_rules or legacy_rules},
                      "sender.events"),
    )
    _choice(sender.mode, ("serial", "network", "usb"), "sender.mode")
    _choice(sender.logs.kind, ("text", "vector", "status"), "sender.logs.kind")
    _choice(sender.usb.interface, ("cdc", "usbtmc", "vendor"), "sender.usb.interface")
    _choice(sender.network.protocol, ("tcp", "udp"), "sender.network.protocol")
    _choice(sender.network.framing, ("raw", "line", "length_prefix"),
            "sender.network.framing")
    _choice(sender.network.encoding, ("raw", "hex"), "sender.network.encoding")
    serial_data["sync"] = _build(SerialSyncConfig, sync_data, "serial.sync")

    # ---- plan3 [receiver] -----------------------------------------
    receiver_raw = section("receiver")
    conn_data = dict(section("connection"))
    receiver_conn = {k: v for k, v in receiver_raw.items()
                     if k not in ("acquire", "trigger")}
    if receiver_conn:
        _LOG.info("[receiver] overrides legacy [connection]")
    conn_data.update(receiver_conn)
    for key in ("vid", "pid"):
        if key in conn_data:
            conn_data[key] = _parse_id(conn_data[key], f"receiver.{key}")

    trigger_data = dict(section("trigger"))
    receiver_trigger_raw = sub(receiver_raw, "trigger", "receiver.trigger")
    if receiver_trigger_raw:
        _LOG.info("[receiver.trigger] overrides legacy [trigger]")
        if "level_v" in receiver_trigger_raw:
            receiver_trigger_raw["level"] = receiver_trigger_raw.pop("level_v")
        trigger_data.update(receiver_trigger_raw)

    record_data = dict(section("record_screen"))
    acquire_raw = sub(receiver_raw, "acquire", "receiver.acquire")
    if acquire_raw:
        _LOG.info("[receiver.acquire] overrides legacy [record_screen]")
        legacy_names = {f.name for f in fields(RecordScreenConfig)}
        legacy_acquire = {}
        for key, value in acquire_raw.items():
            legacy_key = "waveform_points" if key == "points" else key
            if legacy_key in legacy_names:
                legacy_acquire[legacy_key] = value
        record_data.update(legacy_acquire)
    for key in ("vid", "pid"):
        if key in receiver_conn:
            receiver_conn[key] = conn_data[key]

    trigger = _build(TriggerConfig, trigger_data, "trigger")
    receiver = ReceiverConfig(
        **{**receiver_conn,
           "acquire": _build(ReceiverAcquireConfig, acquire_raw, "receiver.acquire"),
           "trigger": trigger},
    )
    # Fill missing receiver keys (e.g. resource/serial) from the legacy section
    # for callers that read cfg.receiver directly.
    for f in fields(ReceiverConfig):
        if f.name in ("acquire", "trigger") or f.name in receiver_conn:
            continue
        if f.name in conn_data:
            setattr(receiver, f.name, conn_data[f.name])
    # ``lan`` / ``socket`` are legacy aliases still used by old config.toml.
    _choice(receiver.mode, ("auto", "usb", "vxi11", "lan_socket", "lan", "socket"),
            "receiver.mode")
    _choice(receiver.acquire.waveform_mode, ("normal", "raw"),
            "receiver.acquire.waveform_mode")
    if receiver.acquire.waveform_read_format.upper() not in ("BYTE", "WORD"):
        raise ConfigError(
            "[receiver.acquire] waveform_read_format must be BYTE or WORD, got "
            f"{receiver.acquire.waveform_read_format!r}"
        )
    receiver.acquire.waveform_read_format = receiver.acquire.waveform_read_format.upper()

    storage = _build(StorageConfig, section("storage"), "storage")
    if storage.format.lower() not in ("csv", "json", "tsv"):
        raise ConfigError(f"[storage] format must be csv, json or tsv, got {storage.format!r}")

    record_screen = _build(RecordScreenConfig, record_data, "record_screen")
    if record_screen.waveform_read_format.upper() not in ("BYTE", "WORD"):
        raise ConfigError(
            "[record_screen] waveform_read_format must be BYTE or WORD, got "
            f"{record_screen.waveform_read_format!r}"
        )
    record_screen.waveform_read_format = record_screen.waveform_read_format.upper()

    # ---- plan3 v3.3 [decode] ---------------------------------------
    decode_raw = section("decode")
    decode_data = dict(decode_raw)
    # Legacy ``protocol`` from older configs acts as the decoder name unless
    # the explicit ``decoder`` key is present.
    if "decoder" not in decode_data and "protocol" in decode_data:
        decode_data["decoder"] = decode_data["protocol"]
    decode = _build(DecodeConfig, decode_data, "decode")

    return Config(
        connection=_build(ConnectionConfig, conn_data, "connection"),
        trigger=trigger,
        capture=_build(CaptureConfig, section("capture"), "capture"),
        record_screen=record_screen,
        record_waveform=_build(RecordWaveformConfig, section("record_waveform"), "record_waveform"),
        waveform=_build(WaveformConfig, section("waveform"), "waveform"),
        storage=storage,
        http=_build(HttpConfig, section("http"), "http"),
        webui=_build(WebuiConfig, section("webui"), "webui"),
        serial=_build(SerialConfig, serial_data, "serial"),
        sender=sender,
        receiver=receiver,
        decode=decode,
    )
