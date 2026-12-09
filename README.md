# DHO924S Remote Capture

PC-side tool to control a RIGOL DHO924S oscilloscope over USB TMC or LAN, capture
screenshots, handle triggers, record screens/waveforms, and expose everything through
a local HTTP server with a Web UI. Serial-log rules can auto-fire triggers or captures.

Status: early implementation. See [doc/plan.md](doc/plan.md) for the full plan.

## Requirements

- Python 3.10+
- RIGOL DHO924S connected by USB DEVICE or LAN
- USB on **Windows**: either bind the USB DEVICE interface to WinUSB (e.g. with
  Zadig) for the zero-dependency native channel, or install PyVISA + PyUSB +
  libusb. **USB on Linux/macOS** goes through PyVISA (`pyvisa-py` + `PyUSB` +
  `libusb-1.0`); the native WinUSB channel is Windows-only.

## Install

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[test]"
```

For USB, also install the PyVISA USB stack and a libusb backend:

```bash
pip install pyvisa pyvisa-py pyusb libusb-package   # libusb-package ships the DLL on Windows
# Linux: sudo apt install libusb-1.0-0   (macOS: brew install libusb)
```

## Quick start

```bash
# List USB TMC devices and check the driver (no connection needed)
PYTHONPATH=src python -m dho_capture list-usb

# Probe / capture over USB TMC (no external dependencies on Windows)
PYTHONPATH=src python -m dho_capture --mode usb probe
PYTHONPATH=src python -m dho_capture --mode usb capture --format PNG --output shot.png

# Explicit VISA-style resource, VID/PID or serial filter
PYTHONPATH=src python -m dho_capture --resource USB::0x1AB1::0x044C::DS1A000001::INSTR probe
PYTHONPATH=src python -m dho_capture --mode usb --vid 0x1AB1 --pid 0x044C probe

# Probe over LAN socket without PyVISA (no external dependencies)
PYTHONPATH=src python -m dho_capture --ip 192.168.1.100 probe
PYTHONPATH=src python -m dho_capture --ip 192.168.1.100 capture --format PNG

# Or with a config file
PYTHONPATH=src python -m dho_capture --config examples/config.toml probe
```

Connection modes:

| Mode | Implementation | Notes |
|---|---|---|
| `usb` | PyVISA first, native WinUSB fallback (Windows) | PyVISA needs `pyvisa-py` + `PyUSB` + libusb; WinUSB is Windows-only, zero dependency |
| `socket` / `lan` | stdlib TCP SCPI client | Port 5025; override with `--port` |
| `auto` | USB (PyVISA → native WinUSB) → LAN socket | USB is tried first; VXI-11/NI-VISA need PyVISA |

USB is resolved per platform: PyVISA (pyvisa-py + PyUSB + libusb) runs on
Windows, Linux and macOS and is preferred; the dependency-free native WinUSB
channel is used only as a Windows fallback when PyVISA cannot find a USB
resource. `list-usb` reports `platform`/`native_usb` and merges both sources.
Without a matching USB device or IP, `--mode usb` fails with a platform-specific
driver hint rather than silently falling back to LAN.

## USB quick start (step by step)

1. Connect the oscilloscope's rear-panel **USB DEVICE** port to the PC with a
   USB cable. Do not use the USB Host port.
2. Install the driver for your platform:
   - **Windows (native channel, optional):** open Zadig → `Options > List All
     Devices`, select the DHO924S USB TMC interface (VID `1AB1`, PID `044C`),
     choose `WinUSB` and click `Install Driver`. This replaces the vendor driver;
     RIGOL's own utility software may stop seeing the device until it is switched
     back.
   - **Windows / Linux / macOS (PyVISA channel, preferred):** install
     `pyvisa`, `pyvisa-py`, `pyusb` and a libusb backend (`libusb-package` on
     Windows, `libusb-1.0-0` on Linux, `brew install libusb` on macOS). On
     Linux, add a udev rule if you want non-root access.
3. Verify discovery:

   ```bash
   PYTHONPATH=src python -m dho_capture list-usb
   ```

   The output lists `platform`, `native_usb`, and any matching resources
   (PyVISA names like `USB0::0x1AB1::0x044C::...::0::INSTR`, plus the native
   `USB::1AB1::044C::...::INSTR` form on Windows). An empty list means the
   driver/backend is missing, the cable is bad, or the device is not plugged in.
4. Check identity:

   ```bash
   PYTHONPATH=src python -m dho_capture --mode usb probe
   ```

   A successful run prints JSON with `"model": "DHO924S"` and the `*IDN?` string.
5. Capture a screenshot:

   ```bash
   PYTHONPATH=src python -m dho_capture --mode usb capture --format PNG --output shot.png
   ```

   This writes `shot.png` plus `manifest.json` into the output directory.

If several instruments are connected, select one with `--serial`, `--vid`/`--pid`,
or a full `--resource` name. If `probe` times out, close other software that may
have opened the instrument and re-run `list-usb`.

To use USB from a config file:

```toml
[connection]
mode = "usb"
vid = 0x1AB1
pid = 0x044C
serial = ""          # fill in the serial when multiple devices are connected
timeout_ms = 10000
```

More commands (trigger, record, waveform, HTTP server, Web UI, serial rules) are
being implemented following the plan in `doc/plan.md`.

## Config

Copy `examples/config.toml` and edit connection/trigger/capture sections. All sections
are optional; defaults apply when omitted.

## Tests

```bash
pytest
```
