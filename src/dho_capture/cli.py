"""Command-line interface (argparse, stdlib only)."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import Config, load_config
from .errors import DhoCaptureError, ScopeNotConnectedError
from .screenshot import capture_image, save_capture
from .scope import ensure_supported, identify
from .socket_transport import SocketTransport, parse_resource_ip
from .transport import ScopeTransport


def _default_config_path() -> Path:
    return Path(__file__).resolve().parents[2] / "examples" / "config.toml"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dho-capture", description="DHO924S remote capture tool")
    parser.add_argument("--config", default=str(_default_config_path()), help="TOML config path")
    parser.add_argument("--resource", default="", help="Override VISA resource")
    parser.add_argument("--ip", default="", help="Override scope IP")
    parser.add_argument("--port", type=int, default=0, help="Override SCPI socket port (default 5025)")
    parser.add_argument("--timeout-ms", type=int, default=0, help="Override timeout")
    parser.add_argument("--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("probe", help="Enumerate resources and read *IDN?")

    cap = sub.add_parser("capture", help="Capture a screenshot (:DISPlay:DATA?)")
    cap.add_argument("--format", default="", help="PNG | BMP | JPG (default from config)")
    cap.add_argument("--output", default="", help="Output file path or directory")
    cap.add_argument("--filename", default="", help="Filename when --output is a directory")
    return parser


def _pyvisa_available() -> bool:
    try:
        import pyvisa  # noqa: F401

        return True
    except ImportError:
        return False


def make_transport(config: Config) -> tuple[Any, str]:
    """Create a transport based on connection mode and installed backends.

    Returns:
        (transport, resource_description)
    """
    conn = config.connection
    mode = conn.mode.lower()
    resource = conn.resource
    ip = conn.ip
    port = conn.port or 5025

    # Socket mode: always use the dependency-free transport.
    if mode == "socket" or resource.upper().endswith("::SOCKET"):
        if not ip and resource:
            ip, port = parse_resource_ip(resource)
        if not ip:
            raise ScopeNotConnectedError("socket mode requires --ip or connection.ip")
        return SocketTransport(ip, port=port, timeout_ms=conn.timeout_ms), f"{ip}:{port}"

    # Explicit USB requires PyVISA.
    if mode == "usb":
        if not _pyvisa_available():
            raise ScopeNotConnectedError(
                "USB mode requires pyvisa. Use --ip with socket mode instead."
            )
        res = ScopeTransport.detect_resource(mode="usb", resource=resource)
        return ScopeTransport(timeout_ms=conn.timeout_ms), res

    # LAN mode: prefer stdlib socket when PyVISA is unavailable.
    if mode == "lan" or (ip and not _pyvisa_available()):
        if not ip:
            raise ScopeNotConnectedError("lan mode requires --ip or connection.ip")
        return SocketTransport(ip, port=port, timeout_ms=conn.timeout_ms), f"{ip}:{port}"

    # auto: PyVISA if present, else socket with configured IP.
    if _pyvisa_available():
        res = ScopeTransport.detect_resource(mode="auto", ip=ip, resource=resource)
        return ScopeTransport(timeout_ms=conn.timeout_ms), res
    if ip:
        return SocketTransport(ip, port=port, timeout_ms=conn.timeout_ms), f"{ip}:{port}"
    raise ScopeNotConnectedError(
        "No PyVISA backend and no IP configured. Set --ip to use LAN socket mode."
    )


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


def run(args: argparse.Namespace) -> dict:
    config: Config = load_config(args.config)
    if args.resource:
        config.connection.resource = args.resource
    if args.ip:
        config.connection.ip = args.ip
    if args.port:
        config.connection.port = args.port
    if args.timeout_ms:
        config.connection.timeout_ms = args.timeout_ms

    transport, resource_desc = make_transport(config)
    try:
        transport.connect(config.connection.resource)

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

        if args.command == "capture":
            info = identify(transport)
            ensure_supported(info)
            fmt = (args.format or config.capture.format).upper()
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
                "trigger_status": "",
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


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = run(args)
    except DhoCaptureError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
