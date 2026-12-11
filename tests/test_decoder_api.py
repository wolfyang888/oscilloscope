"""v3.3 §8.8: decoder registry, built-in UART adapter and third-party plugin."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from dho_capture.decoder_api import (
    CAP_BYTE_COMPARE,
    CAP_SCOPE_BUS,
    CAP_STACKED,
    DecoderRegistry,
    DecoderResult,
    ParamSpec,
    validate_decoder,
    validate_params_against_schema,
)
from dho_capture.decoder_api import (
    DecoderRegistry as Registry,
    build_registry,
    register_builtins,
)
from dho_capture.decoder_api import DecoderValidationError


# ---- registry validation -------------------------------------------

class _Good:
    name = "good"; version = "1"; description = "ok"
    def capabilities(self): return set()
    def params_schema(self): return []
    def validate_params(self, p): return p
    def decode_logic(self, *a): return None
    def annotations(self, r): return []


def test_registry_rejects_duplicate_and_bad_plugins():
    reg = DecoderRegistry()
    reg.register(_Good(), source="a")
    reg.register(_Good(), source="b")
    assert reg.names() == ["good"]
    assert any("duplicate" in e for e in reg.errors)


def test_validate_decoder_checks_capability_methods():
    class Missing(_Good):
        def capabilities(self): return {CAP_SCOPE_BUS}
    with pytest.raises(DecoderValidationError, match="scope_bus"):
        validate_decoder(Missing(), "bad")

    class UnknownCap(_Good):
        def capabilities(self): return {"not_a_cap"}
    with pytest.raises(DecoderValidationError, match="unknown"):
        validate_decoder(UnknownCap(), "bad")


def test_disabled_plugin_never_imported(tmp_path):
    (tmp_path / "decoder.toml").write_text(
        '[decoder]\nname="x"\nmodule="definitely_missing_module_xyz"\n', encoding="utf-8"
    )
    reg = Registry()
    reg.discover(plugin_dirs=[str(tmp_path)], enabled_plugins=[])
    assert reg.names() == []
    assert reg.errors == []


def test_local_directory_plugin_discovery(tmp_path):
    src = Path(__file__).resolve().parents[1] / "examples" / "decoders"
    sys.path.insert(0, str(src))
    try:
        reg = build_registry()
        reg.discover(plugin_dirs=[str(src)], enabled_plugins=["modbus_rtu"])
        assert "modbus_rtu" in reg.names()
        assert reg.source_of("modbus_rtu").startswith("dir:")
        assert "modbus_rtu" in [d["name"] for d in reg.list_info()]
    finally:
        sys.path.remove(str(src))


def test_param_schema_validation():
    schema = [ParamSpec("baud", "波特率", "int", 9600, minimum=1)]
    assert validate_params_against_schema(schema, {"baud": "19200"}) == {"baud": 19200}
    with pytest.raises(ValueError, match="baud"):
        validate_params_against_schema(schema, {"baud": 0})
    with pytest.raises(ValueError, match="未知参数"):
        validate_params_against_schema(schema, {"nope": 1})


# ---- builtin UART adapter ------------------------------------------

def test_builtin_uart_decoder_works_and_exposes_capabilities():
    reg = register_builtins()
    uart = reg.get("uart")
    assert "byte_compare" in uart.capabilities()
    assert "scope_bus" in uart.capabilities()
    params = uart.validate_params({"baudrate": 115200})
    assert params["baudrate"] == 115200
    assert uart.canonical_bytes(DecoderResult(frames=[])) == b""


# ---- Modbus plugin behaviour ---------------------------------------

def _uart_levels(data: bytes):
    out = []
    for byte in data:
        bits = [0] + [(byte >> b) & 1 for b in range(8)] + [1]
        for bit in bits:
            out.extend([bit] * 16)
    out.extend([1] * 16)
    return out


def test_modbus_plugin_decodes_and_checks_crc():
    import sys
    from pathlib import Path

    plugin_dir = str(Path(__file__).resolve().parents[1] / "examples" / "decoders")
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)
    try:
        import modbus_rtu
        dec = modbus_rtu.create_decoder()
    finally:
        sys.path.remove(plugin_dir)

    # Build a valid Modbus RTU read-holding-register response:
    # addr=1 func=3 bytecount=2 data=00 10 + CRC.
    payload = bytes([0x01, 0x03, 0x02, 0x00, 0x10])
    frame = payload + modbus_rtu._crc16(payload).to_bytes(2, "little")
    levels = _uart_levels(frame)
    result = dec.decode_logic(levels, 0.0, 1.0 / (16 * 9600), {"baudrate": 9600})
    assert not result.errors
    assert len(result.frames) == 1
    fr = result.frames[0]
    assert fr.protocol == "modbus_rtu" and fr.status == "ok"
    assert fr.value == payload
    assert fr.fields["func_name"] == "读保持寄存器"
    assert dec.canonical_bytes(result) == payload
    assert len(dec.annotations(result)) == 1
    assert dec.render_summary(result)["frame_count"] == 1
    assert len(dec.children_of(fr)) >= 1

def test_modbus_plugin_detects_bad_crc():
    import sys
    from pathlib import Path

    plugin_dir = str(Path(__file__).resolve().parents[1] / "examples" / "decoders")
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)
    try:
        import modbus_rtu
        dec = modbus_rtu.create_decoder()
    finally:
        sys.path.remove(plugin_dir)

    frame = bytes([0x01, 0x03, 0x02, 0x00, 0x10, 0x00, 0x00])  # wrong CRC
    result = dec.decode_logic(_uart_levels(frame), 0.0, 1.0 / (16 * 9600), {"baudrate": 9600})
    assert result.frames and result.frames[0].status == "crc_error"
    assert result.errors
