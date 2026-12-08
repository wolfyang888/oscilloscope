"""Command-line interface (argparse, stdlib only)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import Config, load_config
from .errors import DhoCaptureError
from .scope import ensure_supported, identify
from .transport import ScopeTransport


def _default_config_path() -> Path:
    return Path(__file__).resolve().parents[2] / "examples" / "config.toml"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dho-capture", description="DHO924S remote capture tool")
    parser.add_argument("--config", default=str(_default_config_path()), help="TOML config path")
    parser.add_argument("--resource", default="", help="Override VISA resource")
    parser.add_argument("--ip", default="", help="Override scope IP")
    parser.add_argument("--timeout-ms", type=int, default=0, help="Override timeout")
    parser.add_argument("--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("probe", help="Enumerate resources and read *IDN?")
    return parser


def run(args: argparse.Namespace) -> dict:
    config: Config = load_config(args.config)
    if args.resource:
        config.connection.resource = args.resource
    if args.ip:
        config.connection.ip = args.ip
    if args.timeout_ms:
        config.connection.timeout_ms = args.timeout_ms

    if args.command == "probe":
        resource = ScopeTransport.detect_resource(
            mode=config.connection.mode,
            ip=config.connection.ip,
            resource=config.connection.resource,
        )
        transport = ScopeTransport(timeout_ms=config.connection.timeout_ms)
        try:
            transport.connect(resource)
            info = identify(transport)
            ensure_supported(info)
            return {
                "ok": True,
                "resource": resource,
                "idn": info.raw,
                "model": info.model,
                "firmware": info.firmware,
            }
        finally:
            transport.close()
    raise DhoCaptureError(f"Unknown command: {args.command}")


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
