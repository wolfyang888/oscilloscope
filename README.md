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
# Probe over LAN socket without PyVISA (no external dependencies)
PYTHONPATH=src python -m dho_capture --ip 192.168.1.100 probe
PYTHONPATH=src python -m dho_capture --ip 192.168.1.100 capture --format PNG

# Or with a config file
PYTHONPATH=src python -m dho_capture --config examples/config.toml probe
```

`--mode socket` (or `connection.mode = "socket"`) uses a pure-standard-library SCPI
client over TCP. Default port is 5025; override with `--port` or `connection.port`.
USB TMC and VXI-11 require PyVISA plus a backend (`pyvisa-py` or NI-VISA); when
PyVISA is available it is selected automatically in `auto` mode.

More commands (trigger, record, waveform, HTTP server, Web UI, serial rules) are
being implemented following the plan in `doc/plan.md`.

## Config

Copy `examples/config.toml` and edit connection/trigger/capture sections. All sections
are optional; defaults apply when omitted.

## Tests

```bash
pytest
```
