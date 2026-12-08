# DHO924S Remote Capture

PC-side tool to control a RIGOL DHO924S oscilloscope over USB TMC or LAN, capture
screenshots, handle triggers, record screens/waveforms, and expose everything through
a local HTTP server with a Web UI. Serial-log rules can auto-fire triggers or captures.

Status: early implementation. See [doc/plan.md](doc/plan.md) for the full plan.

## Requirements

- Python 3.10+
- RIGOL DHO924S connected by USB DEVICE or LAN
- USB TMC driver on Windows (Zadig/WinUSB if not auto-detected)

## Install

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[test]"
```

## Quick start

```bash
# Probe the connection and read *IDN?
dho-capture probe

# Probe with explicit config
dho-capture probe --config examples/config.toml
```

More commands (screenshot, trigger, record, waveform, serve) are being implemented
following the plan in `doc/plan.md`.

## Config

Copy `examples/config.toml` and edit connection/trigger/capture sections. All sections
are optional; defaults apply when omitted.

## Tests

```bash
pytest
```
