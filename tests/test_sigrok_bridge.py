"""Tests for the sigrok bridge plugin (route D, plan3 v3.3 §8.8)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from dho_capture.decoder_api import DecoderRegistry, build_registry
from dho_capture.config import Config, DecodeConfig

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "decoders"


def _load_bridge():
    sys.path.insert(0, str(EXAMPLES))
    try:
        import sigrok_bridge
        return sigrok_bridge
    finally:
        sys.path.pop(0)


def test_build_vcd_header_timescale_and_signal():
    bridge = _load_bridge()
    levels = [1, 1, 0, 0, 1, 0, 1, 1]
    vcd, tick = bridge.build_vcd(levels, 1e-6, signal="RX", samples_per_tick=10)
    assert "$timescale 100 ns $end" in vcd or "$timescale 1 us $end" in vcd
    assert "$var wire 1 ! RX $end" in vcd
    assert "$enddefinitions $end" in vcd
    assert "#0" in vcd
    assert "0!" in vcd and "1!" in vcd
    assert tick > 0


def test_vcd_tick_keeps_sample_resolution():
    """dt=6.51us must not collapse to fewer than one tick per sample."""
    bridge = _load_bridge()
    vcd, tick = bridge.build_vcd([0, 1] * 20, 6.51e-6, samples_per_tick=10)
    assert tick <= 6.51e-6
    # ticks_per_sample = round(dt/tick) >= 1
    assert round(6.51e-6 / tick) >= 1
    stamps = [int(line[1:]) for line in vcd.splitlines() if line.startswith("#")]
    assert stamps and stamps[-1] > 0


def test_parse_sigrok_output_timing_and_severity():
    bridge = _load_bridge()
    text = "\n".join([
        "1104-1938 uart-1: 52",
        "2048-2100 i2c-1: NACK error",
        "garbage line",
    ])
    frames = bridge.parse_sigrok_output(text, t0_s=0.5, tick_s=1e-6, protocol="uart")
    assert len(frames) == 2
    assert frames[0].start_s == pytest.approx(0.5 + 1104e-6)
    assert frames[0].end_s == pytest.approx(0.5 + 1938e-6)
    assert frames[0].status == "ok"
    assert frames[1].status == "error"
    assert frames[0].fields["decoder"] == "uart-1"


def test_missing_cli_degrades_with_actionable_error():
    bridge = _load_bridge()
    dec = bridge.create_decoder()
    result = dec.decode_logic([0, 1] * 100, 0.0, 1e-6, {"cli": "__definitely_missing__"})
    assert result.frames == []
    assert result.errors
    assert "sigrok-cli" in result.errors[0]
    assert result.warnings


def test_plugin_discovered_from_local_directory():
    cfg = Config(decode=DecodeConfig(
        plugin_dirs=[str(EXAMPLES)],
        enabled_plugins=["sigrok_bridge"],
    ))
    reg = build_registry(cfg)
    assert "sigrok_bridge" in reg.names()
    info = {d["name"]: d for d in reg.list_info()}["sigrok_bridge"]
    assert "subprocess" in info["description"] or "sigrok" in info["description"]
    assert "custom_report" in info["capabilities"]
    assert "byte_compare" not in info["capabilities"]
    assert source_has_sigrok(reg)


def source_has_sigrok(reg: DecoderRegistry) -> bool:
    return "dir:" in reg.source_of("sigrok_bridge")


def test_whitelist_empty_does_not_load_plugin():
    cfg = Config(decode=DecodeConfig(plugin_dirs=[str(EXAMPLES)], enabled_plugins=[]))
    reg = build_registry(cfg)
    assert "sigrok_bridge" not in reg.names()


def test_end_to_end_with_fake_cli(tmp_path):
    """Fake sigrok-cli proves the subprocess + parsing chain works offline."""
    import sys

    bridge = _load_bridge()
    fake = tmp_path / "fake_sigrok.py"
    fake.write_text(
        "import sys\n"
        "open(sys.argv[-1] + '.args', 'w').write(' '.join(sys.argv))\n"
        "print('10-20 uart-1: 65 A')\n"
        "print('30-40 uart-1: 66 B')\n",
        encoding="utf-8",
    )
    dec = bridge.create_decoder()
    # cli supports executable + prefix args, so a Python shim works on
    # Windows too (a bare shebang script is not executable there).
    cli_cmd = f'"{sys.executable}" "{fake}"'
    result = dec.decode_logic(
        [1, 0, 1, 1] * 50, 0.0, 1e-6,
        {"cli": cli_cmd, "protocol": "uart", "options": "baudrate=9600",
         "signal": "RX", "timeout_s": 10, "max_lines": 100,
         "samples_per_tick": 10},
    )
    assert not result.errors, result.errors
    assert len(result.frames) == 2
    assert result.frames[0].value.startswith("65")
    # dt=1e-6, samples_per_tick=10 -> tick=100ns; sample 10 -> 1us.
    assert result.frames[0].start_s == pytest.approx(10 * 1e-7)
    summary = dec.render_summary(result)
    assert summary["annotation_count"] == 2
    assert summary["engine"].startswith("sigrok-cli")


def test_local_plugin_loads_without_manual_sys_path(tmp_path, monkeypatch):
    """Regression: local decoder.toml modules must load via search_dir."""
    import shutil as _shutil
    dest = tmp_path / "plugins"
    dest.mkdir()
    src = EXAMPLES / "sigrok_bridge.py"
    _shutil.copy(src, dest / "sigrok_bridge.py")
    (dest / "sigrok_bridge.toml").write_text(
        '[decoder]\nname = "sigrok_bridge"\nmodule = "sigrok_bridge"\n'
        'factory = "create_decoder"\nenabled = true\n',
        encoding="utf-8",
    )
    monkeypatch.delitem(sys.modules, "sigrok_bridge", raising=False)
    cfg = Config(decode=DecodeConfig(
        plugin_dirs=[str(dest)], enabled_plugins=["sigrok_bridge"]))
    reg = build_registry(cfg)
    assert "sigrok_bridge" in reg.names(), reg.errors
    assert reg.errors == []
