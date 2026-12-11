"""Third-party waveform decoder plugin API (plan3 v3.3 §4.8 / §6.9, P0).

The rest of the program only talks to :class:`WaveformDecoder` — UART is just
the first built-in implementation.  Plugins are in-process trusted code; only
plugins explicitly enabled in ``[decode].enabled_plugins`` are imported.

Discovery order:

1. built-in decoders registered by :func:`register_builtins`;
2. local directories from ``[decode].plugin_dirs`` scanning ``decoder.toml``;
3. Python entry points in the ``dho_capture.decoders`` group.

Any plugin that fails validation is skipped with an entry in
``DecoderRegistry.errors``; one bad plugin never breaks the others.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import logging
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

_LOG = logging.getLogger(__name__)

# Capability names — a decoder must declare these in capabilities() before the
# UI or the main flow is allowed to call the corresponding optional methods.
CAP_SCOPE_BUS = "scope_bus"          # configure_scope + parse_bus_table (engine S)
CAP_BYTE_COMPARE = "byte_compare"    # canonical_bytes (A11 for strict comparison)
CAP_STACKED = "stacked"              # children_of (protocol stacking)
CAP_CUSTOM_REPORT = "custom_report"  # render_summary (extra report section)
ALL_CAPABILITIES = frozenset({
    CAP_SCOPE_BUS, CAP_BYTE_COMPARE, CAP_STACKED, CAP_CUSTOM_REPORT,
})

_ENTRY_GROUP = "dho_capture.decoders"

# Required members of every decoder (attributes or methods).
_REQUIRED_ATTRS = ("name", "version", "description")
_REQUIRED_METHODS = (
    "capabilities", "params_schema", "validate_params", "decode_logic", "annotations",
)
# capability -> methods that must exist when the capability is declared
_CAP_METHODS = {
    CAP_SCOPE_BUS: ("configure_scope", "parse_bus_table"),
    CAP_BYTE_COMPARE: ("canonical_bytes",),
    CAP_STACKED: ("children_of",),
    CAP_CUSTOM_REPORT: ("render_summary",),
}


@dataclass(frozen=True)
class ParamSpec:
    """One parameter shown in the Web form / validated by the CLI."""

    key: str
    label: str
    type: str                      # int | float | str | bool | enum | bytes
    default: object
    options: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    help: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key, "label": self.label, "type": self.type,
            "default": self.default, "options": list(self.options),
            "minimum": self.minimum, "maximum": self.maximum, "help": self.help,
        }


@dataclass(frozen=True)
class DecodedFrame:
    """One decoded item (byte / frame / event / error)."""

    index: int
    protocol: str
    kind: str                      # byte | frame | event | error
    start_s: float
    end_s: float
    value: int | bytes | dict
    status: str = "ok"             # ok | framing_error | parity_error | crc_error | ...
    bits: tuple[int, ...] = ()
    fields: dict = field(default_factory=dict)
    children: tuple["DecodedFrame", ...] = ()
    # Optional hook used by the built-in adapters to keep the legacy
    # ByteRecord bit timing intact.  Not serialized into result.json.
    legacy: Any = field(default=None, repr=False, compare=False)

    def as_dict(self) -> dict[str, Any]:
        def enc(value: Any) -> Any:
            if isinstance(value, bytes):
                return value.hex().upper()
            if isinstance(value, dict):
                return {k: enc(v) for k, v in value.items()}
            if isinstance(value, (list, tuple)):
                return [enc(v) for v in value]
            return value

        return {
            "index": self.index, "protocol": self.protocol, "kind": self.kind,
            "start_s": self.start_s, "end_s": self.end_s,
            "value": enc(self.value), "status": self.status,
            "bits": list(self.bits), "fields": enc(self.fields),
            "children": [c.as_dict() for c in self.children],
        }

    def to_byte_record(self) -> Any:
        """Convert to the legacy ``ByteRecord`` (plan3 §6.9.2 compatibility)."""
        from .uart_replay import BitSample, ByteRecord

        if self.legacy is not None:
            return self.legacy
        span = max(self.end_s - self.start_s, 0.0)
        total = len(self.bits) or 1
        bit_samples = tuple(
            BitSample(i, int(v), self.start_s + (i + 0.5) * span / total)
            for i, v in enumerate(self.bits)
        )
        value = self.value if isinstance(self.value, int) else 0
        return ByteRecord(
            index=self.index, value=value & 0xFF,
            t_start_s=self.start_s, t_end_s=self.end_s,
            status=self.status, bits=bit_samples,
        )


@dataclass(frozen=True)
class Annotation:
    """A labeled time interval drawn on the waveform's annotation track."""

    start_s: float
    end_s: float
    label: str
    kind: str = "data"             # address | data | crc | start | stop | error | ...
    severity: str = "info"         # info | warning | danger

    def as_dict(self) -> dict[str, Any]:
        return {
            "start_s": self.start_s, "end_s": self.end_s,
            "label": self.label, "kind": self.kind, "severity": self.severity,
        }


@dataclass
class DecoderResult:
    """Output of one ``decode_logic`` / ``parse_bus_table`` call."""

    frames: list[DecodedFrame] = field(default_factory=list)
    annotations: list[Annotation] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)
    engine: str = "R"              # R = waveform replay, S = scope BUS, G = external
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "frames": [f.as_dict() for f in self.frames],
            "annotations": [a.as_dict() for a in self.annotations],
            "params": self.params,
            "engine": self.engine,
            "warnings": list(self.warnings),
            "errors": list(self.errors),
        }


@runtime_checkable
class WaveformDecoder(Protocol):
    """Contract every built-in or third-party decoder must satisfy."""

    name: str
    version: str
    description: str

    def capabilities(self) -> set[str]: ...
    def params_schema(self) -> list[ParamSpec]: ...
    def validate_params(self, params: dict[str, Any]) -> dict[str, Any]: ...
    def decode_logic(self, levels: list[int], t0_s: float, dt_s: float,
                     params: dict[str, Any]) -> DecoderResult: ...
    def annotations(self, result: DecoderResult) -> list[Annotation]: ...


class DecoderValidationError(ValueError):
    """Raised when a plugin does not satisfy the WaveformDecoder contract."""


def validate_decoder(obj: Any, source: str = "") -> None:
    """Fail fast with a field-level message when a plugin is incomplete."""
    for attr in _REQUIRED_ATTRS:
        if not isinstance(getattr(obj, attr, None), str) or not getattr(obj, attr):
            raise DecoderValidationError(f"{source}: missing/invalid attribute {attr!r}")
    for method in _REQUIRED_METHODS:
        if not callable(getattr(obj, method, None)):
            raise DecoderValidationError(f"{source}: missing method {method}()")
    caps = obj.capabilities()
    if not isinstance(caps, (set, frozenset)):
        raise DecoderValidationError(f"{source}: capabilities() must return a set")
    unknown = set(caps) - ALL_CAPABILITIES
    if unknown:
        raise DecoderValidationError(
            f"{source}: unknown capabilities {sorted(unknown)}"
        )
    for cap in caps:
        for method in _CAP_METHODS.get(cap, ()):
            if not callable(getattr(obj, method, None)):
                raise DecoderValidationError(
                    f"{source}: capability {cap!r} declared but method {method}() missing"
                )


def validate_params_against_schema(schema: list[ParamSpec],
                                   params: dict[str, Any] | None) -> dict[str, Any]:
    """Coerce/validate params using a schema; raise ValueError with field name.

    Decoders can call this from ``validate_params`` so CLI and Web share the
    same rules (plan3 §6.9.3: no NaN / empty strings passed to a decoder).
    """
    source = dict(params or {})
    unknown = set(source) - {p.key for p in schema}
    if unknown:
        raise ValueError(f"未知参数: {', '.join(sorted(unknown))}")
    out: dict[str, Any] = {}
    for spec in schema:
        raw = source.get(spec.key, spec.default)
        try:
            if spec.type == "int":
                value = int(raw)
            elif spec.type == "float":
                value = float(raw)
                if value != value or value in (float("inf"), -float("inf")):
                    raise ValueError("not finite")
            elif spec.type == "bool":
                value = raw if isinstance(raw, bool) else str(raw).lower() in ("1", "true", "yes", "on")
            elif spec.type == "enum":
                value = str(raw)
                if spec.options and value not in spec.options:
                    raise ValueError(f"必须是 {', '.join(spec.options)} 之一")
            elif spec.type == "bytes":
                value = bytes.fromhex(str(raw).replace(" ", "")) if isinstance(raw, str) else bytes(raw)
            else:
                value = str(raw)
            if spec.minimum is not None and value < spec.minimum:
                raise ValueError(f"不能小于 {spec.minimum}")
            if spec.maximum is not None and value > spec.maximum:
                raise ValueError(f"不能大于 {spec.maximum}")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{spec.key} ({spec.label}): {exc}") from exc
        out[spec.key] = value
    return out


class DecoderRegistry:
    """Name -> decoder map with validation, discovery and error reporting."""

    def __init__(self) -> None:
        self._decoders: dict[str, WaveformDecoder] = {}
        self._sources: dict[str, str] = {}
        self.errors: list[str] = []

    def register(self, decoder: WaveformDecoder, *, source: str = "builtin",
                 replace: bool = False) -> None:
        """Register one decoder; duplicates and invalid plugins are rejected."""
        try:
            validate_decoder(decoder, source)
        except DecoderValidationError as exc:
            self.errors.append(str(exc))
            _LOG.warning("decoder rejected: %s", exc)
            return
        name = decoder.name
        if name in self._decoders and not replace:
            msg = (
                f"duplicate decoder name {name!r}: "
                f"{self._sources.get(name, '?')} vs {source}"
            )
            self.errors.append(msg)
            _LOG.warning(msg)
            return
        self._decoders[name] = decoder
        self._sources[name] = source

    def get(self, name: str) -> WaveformDecoder:
        if name not in self._decoders:
            raise KeyError(
                f"unknown decoder {name!r}; available: {', '.join(self.names()) or '(none)'}"
            )
        return self._decoders[name]

    def names(self) -> list[str]:
        return sorted(self._decoders)

    def source_of(self, name: str) -> str:
        return self._sources.get(name, "")

    def list_info(self) -> list[dict[str, Any]]:
        """Metadata consumed by ``GET /api/v1/decoders``."""
        items = []
        for name in self.names():
            dec = self._decoders[name]
            items.append({
                "name": name,
                "version": dec.version,
                "description": dec.description,
                "source": self._sources.get(name, ""),
                "capabilities": sorted(dec.capabilities()),
                "params": [p.as_dict() for p in dec.params_schema()],
            })
        return items

    def clear_plugins(self) -> None:
        """Drop non-builtin decoders (used by tests and config reloads)."""
        for name in [n for n, s in self._sources.items() if s != "builtin"]:
            del self._decoders[name]
            del self._sources[name]

    def discover(self, *, plugin_dirs: list[str] | tuple[str, ...] = (),
                 enabled_plugins: list[str] | tuple[str, ...] = (),
                 include_entrypoints: bool = True) -> None:
        """Load local-directory and entry-point plugins that are explicitly enabled.

        ``enabled_plugins`` is a whitelist.  Empty means built-ins only — no
        third-party module is imported, so an unknown directory cannot execute
        code just by being configured.  The special value ``"*"`` enables all.
        """
        enabled = set(enabled_plugins or ())
        if not enabled:
            return

        def allowed(name: str) -> bool:
            return "*" in enabled or name in enabled

        # ---- local directories: decoder.toml or <name>.toml -------------
        for directory in plugin_dirs:
            root = Path(directory)
            if not root.is_dir():
                self.errors.append(f"plugin_dir not found: {directory}")
                continue
            for manifest in sorted(root.rglob("*.toml")):
                try:
                    data = tomllib.loads(manifest.read_text(encoding="utf-8"))
                except (OSError, tomllib.TOMLDecodeError) as exc:
                    self.errors.append(f"{manifest}: {exc}")
                    continue
                entry = data.get("decoder", data)
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or manifest.parent.name)
                if not allowed(name):
                    continue
                if entry.get("enabled") is False:
                    continue
                module_name = str(entry.get("module") or "")
                factory = str(entry.get("factory") or "create_decoder")
                if not module_name:
                    self.errors.append(f"{manifest}: missing module")
                    continue
                self._load_factory(module_name, factory,
                                   f"dir:{manifest.parent.name}/{name}",
                                   search_dir=str(manifest.parent.resolve()))

        # ---- installed packages via entry points -----------------------
        if include_entrypoints:
            try:
                eps = importlib.metadata.entry_points(group=_ENTRY_GROUP)
            except TypeError:  # pragma: no cover - older Python
                eps = importlib.metadata.entry_points().get(_ENTRY_GROUP, [])
            for ep in eps:
                if not allowed(ep.name):
                    continue
                self._load_factory(ep.value, "create_decoder", f"entrypoint:{ep.name}")

    def _load_factory(self, target: str, factory_name: str, source: str,
                      search_dir: str = "") -> None:
        """Import ``module:factory`` and register its decoder instance.

        ``search_dir`` is the manifest's directory for local-directory plugins;
        it is temporarily prepended to ``sys.path`` so a plain module name in
        ``decoder.toml`` resolves without requiring an installed package.
        """
        module_name, _, attr = target.partition(":")
        module_name = module_name.strip()
        if not attr and factory_name:
            attr = factory_name
        import sys

        added = ""
        if search_dir and search_dir not in sys.path:
            sys.path.insert(0, search_dir)
            added = search_dir
        try:
            module = importlib.import_module(module_name)
            factory = getattr(module, attr)
            decoder = factory() if callable(factory) else factory
            self.register(decoder, source=source)
        except Exception as exc:  # noqa: BLE001 - a bad plugin must not crash the app
            msg = f"{source} ({target}): {type(exc).__name__}: {exc}"
            self.errors.append(msg)
            _LOG.warning("decoder load failed: %s", msg)
        finally:
            if added and added in sys.path:
                sys.path.remove(added)


def register_builtins(registry: DecoderRegistry | None = None) -> DecoderRegistry:
    """Create (or fill) a registry with the built-in UART decoder."""
    reg = registry or DecoderRegistry()
    from .uart_decoder import UartDecoder

    reg.register(UartDecoder(), source="builtin", replace=True)
    return reg


def build_registry(config: Any | None = None) -> DecoderRegistry:
    """Convenience: built-ins + enabled plugins from ``[decode]`` config."""
    reg = register_builtins()
    decode = getattr(config, "decode", None) if config is not None else None
    if decode is None:
        return reg
    reg.discover(
        plugin_dirs=list(getattr(decode, "plugin_dirs", []) or []),
        enabled_plugins=list(getattr(decode, "enabled_plugins", []) or []),
    )
    return reg


# Module-level default registry: built-ins are always available without config.
DEFAULT_REGISTRY = register_builtins()


def get_decoder(name: str, registry: DecoderRegistry | None = None) -> WaveformDecoder:
    return (registry or DEFAULT_REGISTRY).get(name)
