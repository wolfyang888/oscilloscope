"""Command-line interface (argparse, stdlib only)."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import Config, load_config
from .errors import DhoCaptureError, ScopeNotConnectedError
from .models import TriggerConfig
from .platforms import os_name, summary as platform_summary, usb_driver_hint
from .record import (
    record_screen,
    start_waveform_recording,
    stop_waveform_recording,
    waveform_record_state,
)
from .screenshot import capture_image, save_capture
from .scope import ensure_supported, identify
from .socket_transport import SocketTransport, parse_resource_ip
from .transport import ScopeTransport
from .trigger import TriggerController
from .usb_transport import (
    DEFAULT_PID,
    DEFAULT_VID,
    UsbTmcTransport,
    parse_usb_resource,
    to_visa_usb_resource,
)


def _default_config_path() -> Path:
    return Path(__file__).resolve().parents[2] / "examples" / "config.toml"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dho-capture", description="DHO924S remote capture tool")
    parser.add_argument("--config", default=str(_default_config_path()), help="TOML config path")
    parser.add_argument("--mode", default="", choices=["auto", "usb", "lan", "socket"],
                        help="Override connection mode")
    parser.add_argument("--resource", default="", help="Override VISA resource")
    parser.add_argument("--ip", default="", help="Override scope IP")
    parser.add_argument("--port", type=int, default=0, help="Override SCPI socket port (default 5025)")
    parser.add_argument("--vid", type=lambda s: int(s, 0), default=0,
                        help="USB vendor ID, e.g. 0x1AB1")
    parser.add_argument("--pid", type=lambda s: int(s, 0), default=0,
                        help="USB product ID, e.g. 0x044C")
    parser.add_argument("--serial", default="", help="USB device serial number")
    parser.add_argument("--timeout-ms", type=int, default=0, help="Override timeout")
    parser.add_argument("--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list-usb", help="List USB TMC devices without connecting")
    sub.add_parser("probe", help="Enumerate resources and read *IDN?")

    cap = sub.add_parser("capture", help="Capture a screenshot (:DISPlay:DATA?)")
    cap.add_argument("--format", default="", help="PNG | BMP | JPG (default from config)")
    cap.add_argument("--output", default="", help="Output file path or directory")
    cap.add_argument("--filename", default="", help="Filename when --output is a directory")
    cap.add_argument("--trigger", action="store_true",
                     help="Arm a single sweep and wait for the trigger before capturing")
    cap.add_argument("--force", action="store_true",
                     help="With --trigger: fire :TFORce instead of waiting")
    cap.add_argument("--trigger-timeout-ms", type=int, default=0,
                     help="Override the trigger wait timeout")

    trig = sub.add_parser("trigger", help="Inspect and control the trigger")
    trig_sub = trig.add_subparsers(dest="trigger_action", required=True)
    trig_sub.add_parser("show", help="Read trigger mode/source/slope/level/sweep/status")
    tset = trig_sub.add_parser("set", help="Write edge trigger settings")
    tset.add_argument("--source", default="", help="CHANnel1..4, e.g. CHANnel3")
    tset.add_argument("--slope", default="", help="POSitive | NEGative | RFALl")
    tset.add_argument("--level", type=float, default=None, help="Trigger level in volts")
    tset.add_argument("--sweep", default="", help="AUTO | NORMal | SINGle")
    twait = trig_sub.add_parser("wait", help="Poll :TRIGger:STATus? until triggered")
    twait.add_argument("--timeout-ms", type=int, default=0)
    twait.add_argument("--arm", action="store_true", help="Send :SINGle before waiting")
    twait.add_argument("--capture", default="", help="Save a screenshot once triggered")
    trig_sub.add_parser("fire", help="Force a trigger (:TFORce)")
    trig_sub.add_parser("run", help="Resume acquisitions (:RUN)")
    trig_sub.add_parser("stop", help="Halt acquisitions (:STOP)")

    rec = sub.add_parser("record-screen", help="Record PC-side screenshot frames")
    rec.add_argument("--interval-ms", type=int, default=0, help="Delay between frames")
    rec.add_argument("--duration-s", type=float, default=0.0, help="Recording length")
    rec.add_argument("--session", default="", help="Session directory name under output dir")
    rec.add_argument("--format", default="", help="PNG | BMP | JPG")
    rec.add_argument("--wait-trigger", action="store_true",
                     help="Re-arm the trigger and record one frame per trigger event")
    rec.add_argument("--max-frames", type=int, default=0, help="Stop after N frames")

    wrec = sub.add_parser("record-waveform", help="Scope-internal frame recording (:RECord:WRECord)")
    wrec_sub = wrec.add_subparsers(dest="wrec_action", required=True)
    wstart = wrec_sub.add_parser("start", help="Enable and start waveform recording")
    wstart.add_argument("--frames", type=int, default=0, help="Frame count (clamped to FMAX)")
    wstart.add_argument("--interval", type=float, default=0.0, help="Frame interval in seconds")
    wrec_sub.add_parser("stop", help="Stop waveform recording")
    wrec_sub.add_parser("show", help="Show recorder state")

    svc = sub.add_parser("serve", help="Start the local HTTP service and Web console")
    svc.add_argument("--host", default="", help="Bind address (default from config: 127.0.0.1)")
    svc.add_argument("--port", type=int, default=0, help="Bind port (default from config: 8765)")

    # --- plan2.md stages 14-18: serial-sync evidence chain ---------------
    ss = sub.add_parser("serial-sync", help="Serial-log ↔ waveform evidence chain")
    ss_sub = ss.add_subparsers(dest="sync_action", required=True)
    ss_run = ss_sub.add_parser("run", help="Run a serial-triggered capture session")
    ss_run.add_argument("--port", default="", help="Serial port (overrides config)")
    ss_run.add_argument("--baudrate", type=int, default=0, help="Baud rate (overrides config)")
    ss_run.add_argument("--session", default="", help="Session directory name")
    ss_run.add_argument("--duration", type=float, default=0.0,
                        help="Auto-stop after N seconds (0 = until Ctrl+C)")
    ss_run.add_argument("--no-scope", action="store_true", help="Log only; skip scope capture")
    ss_sub.add_parser("report", help="Regenerate report + csv for the last session")
    ss_sub.add_parser("verify", help="Verify the evidence chain of the last session")

    bus = sub.add_parser("bus", help="Oscilloscope RS232 BUS decoding")
    bus_sub = bus.add_subparsers(dest="bus_action", required=True)
    ben = bus_sub.add_parser("enable", help="Configure an RS232 decoder")
    ben.add_argument("--bus", type=int, default=1)
    ben.add_argument("--tx", default="CHANnel2")
    ben.add_argument("--baud", type=int, default=115200)
    ben.add_argument("--threshold", type=float, default=1.65)
    bdump = bus_sub.add_parser("dump", help="Export the decoded event table")
    bdump.add_argument("--bus", type=int, default=1)
    bdump.add_argument("--output", default="", help="CSV output path")

    # --- plan3: byte-level consistency verification -------------------
    cs = sub.add_parser("consistency", help="RAW capture -> dual decode -> byte comparison")
    cs_sub = cs.add_subparsers(dest="consistency_action", required=True)
    cs_run = cs_sub.add_parser("run", help="Run a full consistency verification")
    cs_run.add_argument("--protocol", default="", choices=["uart", ""],
                        help="Legacy alias for --decoder uart")
    cs_run.add_argument("--decoder", default="", help="Registered decoder name (default: uart)")
    cs_run.add_argument("--decoder-param", action="append", default=[], metavar="KEY=VALUE",
                        help="Decoder-specific parameter; repeatable")
    cs_run.add_argument("--channel", default="CHANnel1")
    cs_run.add_argument("--baudrate", type=int, default=115200)
    cs_run.add_argument("--golden", required=True, help="A1 vector file (hex/bin/ascii)")
    cs_run.add_argument("--golden-format", default="hex", choices=["hex", "bin", "ascii"])
    cs_run.add_argument("--sync-header", default="AA 55 A6 5A")
    cs_run.add_argument("--alignment", default="sync", choices=["sync", "start"])
    cs_run.add_argument("--parity", default="N", choices=["N", "EVEN", "ODD"])
    cs_run.add_argument("--points", type=int, default=0, help="RAW points; 0 = scope default")
    cs_run.add_argument("--bus", type=int, default=1, help="Scope BUS index; 0 disables engine S")
    cs_run.add_argument("--session", default="", help="Session directory under captures/consistency")
    cs_run.add_argument("--output", default="", help="Override the session output directory")
    cs_report = cs_sub.add_parser("report", help="Regenerate report.html for a session")
    cs_report.add_argument("--session", required=True, help="Session directory or path")

    al = sub.add_parser("align", help="Clock calibration")
    al_sub = al.add_subparsers(dest="align_action", required=True)
    alc = al_sub.add_parser("calibrate", help="Measure calibration and write calibration.json")
    alc.add_argument("--method", default="rtt", choices=["rtt", "gpio"])
    alc.add_argument("--samples", type=int, default=20)
    alc.add_argument("--output", default="", help="calibration.json path")
    return parser


def _pyvisa_available() -> bool:
    try:
        import pyvisa  # noqa: F401

        return True
    except ImportError:
        return False


def _native_usb_transport(config: Config, resource: str) -> tuple[UsbTmcTransport, str]:
    conn = config.connection
    vid, pid, serial = conn.vid or DEFAULT_VID, conn.pid or DEFAULT_PID, conn.serial
    if resource.upper().startswith("USB::"):
        vid, pid, serial = parse_usb_resource(resource)
    transport = UsbTmcTransport(
        vid=vid, pid=pid, serial=serial, timeout_ms=conn.timeout_ms
    )
    return transport, transport.resource_name


def _pyvisa_usb_transport(config: Config, resource: str) -> tuple[ScopeTransport, str]:
    """Resolve a USB VISA resource (standard ``USB0::...::INSTR`` name)."""
    conn = config.connection
    if resource:
        res = to_visa_usb_resource(resource)
    else:
        res = ScopeTransport.detect_resource(mode="usb")
    return ScopeTransport(timeout_ms=conn.timeout_ms), res


def _usb_transport(config: Config, resource: str) -> tuple[Any, str]:
    """Pick a USB transport: PyVISA first (Windows/Linux/macOS), native WinUSB fallback.

    PyVISA (``pyvisa-py`` + ``PyUSB`` + ``libusb``) works on all platforms and is
    preferred. The dependency-free WinUSB channel is Windows-only and is used
    only when PyVISA cannot provide a USB resource.
    """
    conn = config.connection
    pyvisa_error = ""
    if _pyvisa_available():
        try:
            return _pyvisa_usb_transport(config, resource)
        except ScopeNotConnectedError as exc:
            pyvisa_error = str(exc)

    native_error = ""
    if os_name() == "windows":
        try:
            return _native_usb_transport(config, resource)
        except ScopeNotConnectedError as exc:
            native_error = str(exc)

    details = "; ".join(e for e in (pyvisa_error, native_error) if e)
    raise ScopeNotConnectedError(
        "No USB TMC device found"
        + (f" ({details})" if details else "")
        + ". "
        + usb_driver_hint()
    )


def _lan_transport(config: Config, resource: str) -> tuple[SocketTransport, str]:
    conn = config.connection
    ip = conn.ip
    port = conn.port or 5025
    if not ip and resource:
        ip, port = parse_resource_ip(resource)
    if not ip:
        raise ScopeNotConnectedError("LAN/socket mode requires --ip or connection.ip")
    return SocketTransport(ip, port=port, timeout_ms=conn.timeout_ms), f"{ip}:{port}"


def _visa_lan_transport(config: Config, resource: str) -> tuple[Any, str] | None:
    """Build a PyVISA VXI-11/HiSLIP transport for ``TCPIP::<ip>::INSTR``.

    Many RIGOL scopes (e.g. DHO924S) expose VXI-11 on port 111 but leave the
    raw SCPI socket on 5025 disabled. This path works with just an IP and no
    extra port configuration. Returns ``None`` when PyVISA is unavailable.
    """
    if not _pyvisa_available():
        return None
    conn = config.connection
    if resource:
        visa_res = resource
    else:
        if not conn.ip:
            return None
        visa_res = f"TCPIP::{conn.ip}::INSTR"
    return ScopeTransport(timeout_ms=conn.timeout_ms), visa_res


def make_transport(config: Config) -> tuple[Any, str]:
    """Create a transport based on connection mode, platform and installed backends.

    USB priority: PyVISA (all platforms) > native WinUSB TMC (Windows only).
    LAN priority: PyVISA VXI-11 (``lan``) > stdlib raw socket (``socket``).
    ``auto`` tries USB first, then VXI-11/raw socket when an IP is set.
    """
    conn = config.connection
    mode = conn.mode.lower()
    resource = conn.resource
    ip = conn.ip

    if mode == "usb" or resource.upper().startswith("USB::"):
        return _usb_transport(config, resource)
    if mode == "socket" or resource.upper().endswith("::SOCKET"):
        return _lan_transport(config, resource)
    if mode == "lan":
        # Prefer VXI-11; fall back to raw socket only when PyVISA is missing.
        visa = _visa_lan_transport(config, resource)
        if visa is not None:
            return visa
        return _lan_transport(config, resource)

    # auto: USB (PyVISA, then native WinUSB), then LAN (VXI-11, then socket).
    try:
        return _usb_transport(config, "")
    except ScopeNotConnectedError:
        pass

    if ip:
        visa = _visa_lan_transport(config, "")
        if visa is not None:
            return visa
        return _lan_transport(config, resource)
    raise ScopeNotConnectedError(
        "No USB TMC device, PyVISA backend or IP configured. "
        "Connect USB, or set --ip to use LAN socket mode. " + usb_driver_hint()
    )


def _list_usb(config: Config) -> dict:
    """List USB TMC devices: native WinUSB (Windows) plus PyVISA (all platforms)."""
    conn = config.connection
    native: list[str] = []
    if os_name() == "windows":
        try:
            native = UsbTmcTransport.list_resources(
                conn.vid, conn.pid, conn.serial, conn.timeout_ms
            )
        except ScopeNotConnectedError:
            native = []

    visa: list[str] = []
    if _pyvisa_available():
        try:
            visa = [r for r in ScopeTransport.list_resources()
                    if r.upper().startswith("USB")]
        except Exception:  # noqa: BLE001 - enumeration must never crash the CLI
            visa = []

    resources: list[str] = list(native)
    for res in visa:
        if res not in resources:
            resources.append(res)
        # Native names use USB::VID::PID::SERIAL, VISA uses USB0::0xVID::...
        # Keep both but de-duplicate on serial when possible.
    merged = _dedupe_by_serial(resources)
    return {
        "ok": True,
        "platform": os_name(),
        "native_usb": os_name() == "windows",
        "resources": merged,
        "count": len(merged),
    }


def _dedupe_by_serial(resources: list[str]) -> list[str]:
    """Collapse duplicate entries that refer to the same physical device."""
    seen: set[str] = set()
    out: list[str] = []
    for res in resources:
        parts = res.split("::")
        serial = parts[3] if len(parts) > 3 else ""
        key = serial or res
        if key in seen:
            continue
        seen.add(key)
        out.append(res)
    return out


def _write_manifest(out_dir: Path, entry: dict[str, Any]) -> None:
    manifest = out_dir / "manifest.json"
    records: list[dict[str, Any]] = []
    if manifest.exists():
        try:
            loaded = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                records = loaded
        except (json.JSONDecodeError, OSError):
            records = []
    records.append(entry)
    manifest.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")


def _prepare_config(args: argparse.Namespace) -> Config:
    """Load the config file and apply CLI overrides."""
    config: Config = load_config(args.config)
    if args.mode:
        config.connection.mode = args.mode
    if args.resource:
        config.connection.resource = args.resource
    if args.ip:
        config.connection.ip = args.ip
    if args.port:
        config.connection.port = args.port
    if args.vid:
        config.connection.vid = args.vid
    if args.pid:
        config.connection.pid = args.pid
    if args.serial:
        config.connection.serial = args.serial
    if args.timeout_ms:
        config.connection.timeout_ms = args.timeout_ms
    return config


def run(args: argparse.Namespace) -> dict:
    config = _prepare_config(args)

    if args.command == "list-usb":
        return _list_usb(config)

    transport, resource_desc = make_transport(config)
    try:
        # connect() must receive the resolved resource (e.g. TCPIP::<ip>::INSTR),
        # not the raw config field, which is empty when --ip/--mode are used.
        transport.connect(resource_desc)

        if args.command == "probe":
            info = identify(transport)
            ensure_supported(info)
            return {
                "ok": True,
                "resource": resource_desc,
                "transport": type(transport).__name__,
                "idn": info.raw,
                "model": info.model,
                "firmware": info.firmware,
            }

        if args.command == "trigger":
            return _run_trigger(args, config, transport, resource_desc)

        if args.command == "record-waveform":
            return _run_record_waveform(args, config, transport, resource_desc)

        if args.command == "record-screen":
            return _run_record_screen(args, config, transport, resource_desc)

        if args.command == "capture":
            info = identify(transport)
            ensure_supported(info)
            fmt = (args.format or config.capture.format).upper()
            trigger_status = ""
            if args.trigger:
                ctrl = TriggerController(transport, config.trigger.poll_interval_ms)
                if args.force:
                    ctrl.force()
                    time.sleep(0.3)
                    trigger_status = ctrl.status()
                else:
                    timeout = args.trigger_timeout_ms or config.trigger.timeout_ms
                    trigger_status = ctrl.arm_and_wait(timeout_ms=timeout)
            payload = capture_image(transport, fmt)
            now = datetime.now().astimezone().isoformat(timespec="seconds")

            # Explicit file path takes precedence over output directory.
            suffix = f".{fmt.lower()}"
            out_arg = args.output
            if out_arg and Path(out_arg).suffix.lower() in (".png", ".bmp", ".jpg", ".jpeg"):
                target = Path(out_arg)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload)
                out_dir = target.parent
                filename = target.name
            else:
                out_dir = Path(out_arg) if out_arg else Path(config.capture.output_dir)
                out_dir.mkdir(parents=True, exist_ok=True)
                filename = args.filename
                if not filename:
                    seq = len(list(out_dir.glob(f"*{suffix}"))) + 1
                    filename = f"dho924s_{seq:06d}{suffix}"
                (out_dir / filename).write_bytes(payload)

            entry = {
                "file": filename,
                "format": fmt,
                "trigger_status": trigger_status,
                "saved_at": now,
                "idn": info.raw,
            }
            _write_manifest(out_dir, entry)
            return {
                "ok": True,
                "resource": resource_desc,
                "transport": type(transport).__name__,
                "bytes": len(payload),
                **entry,
                "path": str(out_dir / filename),
            }

        raise DhoCaptureError(f"Unknown command: {args.command}")
    finally:
        transport.close()


def _run_trigger(args: argparse.Namespace, config: Config, transport, resource_desc: str) -> dict:
    ctrl = TriggerController(transport, config.trigger.poll_interval_ms)
    action = args.trigger_action

    if action == "show":
        return {"ok": True, "resource": resource_desc, "state": ctrl.read_state().as_dict()}

    if action == "set":
        cfg = TriggerConfig(
            type=config.trigger.type,
            mode=config.trigger.mode,
            source=args.source or config.trigger.source,
            slope=args.slope or config.trigger.slope,
            level=args.level if args.level is not None else config.trigger.level,
            sweep=args.sweep or config.trigger.sweep,
            poll_interval_ms=config.trigger.poll_interval_ms,
            timeout_ms=config.trigger.timeout_ms,
        )
        cmds = ctrl.apply(cfg)
        return {
            "ok": True,
            "commands": cmds,
            "state": ctrl.read_state().as_dict(),
        }

    if action == "wait":
        timeout = args.timeout_ms or config.trigger.timeout_ms
        status = ctrl.arm_and_wait(timeout_ms=timeout) if args.arm else ctrl.wait_trigger(timeout_ms=timeout)
        out: dict = {"ok": True, "status": status}
        if args.capture:
            fmt = config.capture.format.upper()
            payload = capture_image(transport, fmt)
            target = Path(args.capture)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            out.update({"file": target.name, "path": str(target), "bytes": len(payload)})
        return out

    if action == "fire":
        ctrl.force()
        time.sleep(0.3)
        return {"ok": True, "status": ctrl.status()}

    if action == "run":
        ctrl.run()
        time.sleep(0.3)
        return {"ok": True, "status": ctrl.status()}

    if action == "stop":
        ctrl.stop()
        time.sleep(0.3)
        return {"ok": True, "status": ctrl.status()}

    raise DhoCaptureError(f"Unknown trigger action: {action}")


def _run_record_waveform(args: argparse.Namespace, config: Config, transport, resource_desc: str) -> dict:
    action = args.wrec_action
    if action == "show":
        return {"ok": True, **waveform_record_state(transport).as_dict()}
    if action == "start":
        frames = args.frames or config.record_waveform.frames
        interval = args.interval or config.record_waveform.interval
        return {**start_waveform_recording(transport, frames=frames, interval_s=interval),
                "resource": resource_desc}
    if action == "stop":
        return stop_waveform_recording(transport)
    raise DhoCaptureError(f"Unknown record-waveform action: {action}")


def _run_record_screen(args: argparse.Namespace, config: Config, transport, resource_desc: str) -> dict:
    session = args.session or f"session_{time.strftime('%Y%m%d_%H%M%S')}"
    out_dir = Path(config.capture.output_dir) / session
    fmt = (args.format or config.capture.format).upper()
    ctrl = TriggerController(transport, config.trigger.poll_interval_ms)
    result = record_screen(
        transport,
        out_dir,
        interval_ms=args.interval_ms or config.record_screen.interval_ms,
        duration_s=args.duration_s or config.record_screen.duration_s,
        fmt=fmt,
        wait_trigger=args.wait_trigger,
        trigger=ctrl,
        max_frames=args.max_frames or None,
    )
    return {"ok": True, "resource": resource_desc, **result.as_dict()}



def _run_sync_commands(args: argparse.Namespace) -> int:
    """Handle serial-sync / bus / align subcommands (plan2.md stages 14-18)."""
    config = _prepare_config(args)

    if args.command == "bus":
        transport, desc = make_transport(config)
        try:
            transport.connect(desc)
            from .bus_decode import configure_rs232, parse_bus_table

            if args.bus_action == "enable":
                cmds = configure_rs232(
                    transport, bus=args.bus, channel=args.tx,
                    baudrate=args.baud, threshold_v=args.threshold,
                )
                print(json.dumps({"ok": True, "resource": desc, "commands": cmds},
                                 ensure_ascii=False, indent=2))
                return 0
            if args.bus_action == "dump":
                raw = transport.query_binary(f":BUS{args.bus}:DATA?")
                events = parse_bus_table(raw)
                rows = ["t_s,value"] + [f"{e.t_s:.9g},{e.value}" for e in events]
                text = "\n".join(rows) + "\n"
                if args.output:
                    Path(args.output).write_text(text, encoding="utf-8")
                    print(json.dumps({"ok": True, "rows": len(events),
                                      "file": args.output}, ensure_ascii=False))
                else:
                    print(text)
                return 0
        finally:
            transport.close()
        return 1

    if args.command == "align":
        transport, desc = make_transport(config)
        try:
            transport.connect(desc)
            from .calibrate import calibrate_rtt, save_calibration
            from .clock import Clock

            if args.align_action == "calibrate":
                if args.method == "rtt":
                    cal = calibrate_rtt(transport, Clock(), samples=args.samples)
                else:
                    raise DhoCaptureError(
                        "gpio calibration requires measured deltas; use the Web console "
                        "or calibrate_gpio_anchor() with firmware SYNC samples"
                    )
                out = args.output or str(Path(config.capture.output_dir) / "calibration.json")
                save_calibration(cal, out)
                print(json.dumps({"ok": True, "file": out, **cal.as_dict()},
                                 ensure_ascii=False, indent=2, default=str))
                return 0
        finally:
            transport.close()
        return 1

    # serial-sync
    from .serial_service import SerialSyncService

    no_scope = getattr(args, "no_scope", False)
    factory = (lambda: (None, "")) if no_scope else (lambda: make_transport(config))
    if no_scope:
        # Run log-only: reuse a transport factory that raises so sync records
        # "scope unavailable" and still writes the evidence chain.
        def factory():  # type: ignore[no-redef]
            raise ScopeNotConnectedError("--no-scope: scope capture disabled")

    sync = SerialSyncService(config, factory)
    action = args.sync_action

    if action == "run":
        payload = {}
        if args.port:
            payload["port"] = args.port
        if args.baudrate:
            payload["baudrate"] = args.baudrate
        if args.session:
            payload["session"] = args.session
        result = sync.start(payload)
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
        if not result["ok"]:
            return 1
        try:
            if args.duration > 0:
                time.sleep(args.duration)
            else:
                while sync.state.running:
                    time.sleep(0.5)
        except KeyboardInterrupt:
            print("\n[serial-sync] 停止中…", flush=True)
        finally:
            stop = sync.stop()
            print(json.dumps(stop, ensure_ascii=False, indent=2), flush=True)
        return 0

    if action in ("report", "verify"):
        from .correlate import SessionStore
        from .clock import Clock
        from .report import write_report
        from .verify import verify_session, write_report_artifacts, write_verify_report

        root = Path(config.serial.sync.session_root)
        sessions = sorted(p for p in root.glob("*") if p.is_dir()) if root.exists() else []
        if not sessions:
            print(json.dumps({"ok": False, "error": "no sessions found"}, ensure_ascii=False))
            return 1
        store = SessionStore(root, sessions[-1].name, Clock())
        if action == "report":
            write_report_artifacts(store)
            path = write_report(store)
            print(json.dumps({"ok": True, "session": sessions[-1].name,
                              "file": str(path)}, ensure_ascii=False, indent=2))
            return 0
        result = verify_session(store)
        write_verify_report(result, store)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 2

    return 1


def _run_consistency_command(args: argparse.Namespace) -> int:
    """plan3 step 4: consistency run / report subcommands."""
    from .consistency import run_consistency
    from .consistency_report import load_result, write_report
    from .decoder_api import build_registry
    from .golden import load_golden, parse_sync_header

    config = _prepare_config(args)
    root = Path(args.output) if getattr(args, "output", "") else (
        Path(config.http.output_root) / "consistency"
    )

    if args.consistency_action == "report":
        candidate = Path(args.session)
        session_dir = candidate if (candidate / "result.json").is_file() else root / candidate
        result = load_result(session_dir)
        path = write_report(session_dir, result)
        print(json.dumps({"ok": True, "report": str(path),
                          "verdict": result.get("verdict")}, ensure_ascii=False, indent=2))
        return 0

    if args.consistency_action != "run":
        return 1
    a1 = load_golden(args.golden, fmt=args.golden_format)
    session = args.session or time.strftime("session_%Y%m%d_%H%M%S")
    session_dir = root / session
    # v3.3: explicit --decoder wins; --protocol uart is a legacy alias.
    decoder_name = args.decoder or args.protocol or config.decode.decoder or "uart"
    decoder_params: dict[str, object] = {}
    for item in getattr(args, "decoder_param", []) or []:
        if "=" not in item:
            print(f"invalid --decoder-param {item!r}, expected KEY=VALUE", file=sys.stderr)
            return 1
        key, value = item.split("=", 1)
        decoder_params[key.strip()] = value.strip()
    decoder_params.update(config.decode.params or {})
    registry = build_registry(config)
    transport, desc = make_transport(config)
    try:
        transport.connect(desc)
        result = run_consistency(
            transport, a1=a1, baudrate=args.baudrate, channel=args.channel,
            bus=args.bus, sync_header=parse_sync_header(args.sync_header),
            points=args.points or None, output_dir=session_dir,
            parity=args.parity, alignment=args.alignment,
            golden_path=Path(args.golden), decoder=decoder_name,
            decoder_params=decoder_params, registry=registry,
        )
    finally:
        transport.close()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "serve":
        from .server import serve

        config = _prepare_config(args)
        return serve(
            config,
            lambda: make_transport(config),
            host=args.host,
            port=args.port,
        )

    if args.command in ("serial-sync", "bus", "align"):
        return _run_sync_commands(args)

    if args.command == "consistency":
        return _run_consistency_command(args)

    try:
        result = run(args)
    except DhoCaptureError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
