"""Decoder-facing service used by the Web console (plan3 v3.3 §6.9).

Everything here is offline-capable: ``preview`` and ``run`` accept a waveform
payload loaded from a saved snapshot, so protocol decoding can be demonstrated
and verified with no oscilloscope connected.
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Any

from .config import Config
from .consistency import CompareResult, compare_bytes
from .consistency_report import write_report, write_result
from .decoder_api import CAP_BYTE_COMPARE, DecoderRegistry, build_registry
from .golden import parse_hex
from .logic import infer_logic_params, samples_to_logic
from .uart_replay import ByteRecord


class DecoderService:
    """Owns the decoder registry and offline decode/preview/run operations."""

    def __init__(self, config: Config, registry: DecoderRegistry | None = None):
        self.config = config
        self.registry = registry or build_registry(config)

    # ---- metadata ----------------------------------------------------
    def list_decoders(self) -> dict[str, Any]:
        return {
            "ok": True,
            "decoders": self.registry.list_info(),
            "errors": list(self.registry.errors),
            "selected": self.config.decode.decoder,
        }

    def decode_config(self) -> dict[str, Any]:
        d = self.config.decode
        return {
            "ok": True, "protocol": d.protocol, "decoder": d.decoder,
            "params": dict(d.params), "plugin_dirs": list(d.plugin_dirs),
            "enabled_plugins": list(d.enabled_plugins),
        }

    def reload_registry(self) -> dict[str, Any]:
        """Rebuild the registry after plugin_dirs / enabled_plugins change."""
        self.registry = build_registry(self.config)
        return self.list_decoders()

    def _decoder(self, name: str) -> Any:
        return self.registry.get(name or self.config.decode.decoder or "uart")

    @staticmethod
    def _levels_from(waveform: dict[str, Any], params: dict[str, Any] | None = None):
        volts = [float(v) for v in (waveform.get("voltages") or [])]
        if not volts:
            raise ValueError("波形为空，无法解码")
        lp = infer_logic_params(volts, invert=bool((params or {}).get("invert", False)))
        levels = samples_to_logic(volts, lp)
        times = [float(t) for t in (waveform.get("times") or [])]
        t0 = times[0] if times else 0.0
        preamble = waveform.get("preamble") or {}
        dt = float(preamble.get("xincrement", 0.0) or 0.0)
        if dt <= 0 and len(times) > 1:
            dt = times[1] - times[0]
        if dt <= 0:
            raise ValueError("波形时间间隔无效")
        return levels, t0, dt, lp

    def decode_waveform(self, waveform: dict[str, Any], *, decoder: str = "",
                        params: dict[str, Any] | None = None,
                        engine: str = "R") -> dict[str, Any]:
        """Decode one waveform payload; never touches the device."""
        dec = self._decoder(decoder)
        schema = {p.key for p in dec.params_schema()}
        supplied = dict(self.config.decode.params or {})
        supplied.update(params or {})
        supplied = {k: v for k, v in supplied.items() if k in schema}
        levels, t0, dt, lp = self._levels_from(waveform, supplied)
        result = dec.decode_logic(levels, t0, dt, supplied)
        return {
            "ok": not result.errors,
            "decoder": dec.name,
            "version": dec.version,
            "source": self.registry.source_of(dec.name),
            "capabilities": sorted(dec.capabilities()),
            "engine": engine,
            "params": result.params,
            "logic": {"threshold_v": lp.threshold_v, "hysteresis_v": lp.hysteresis_v,
                      "invert": lp.invert},
            "frames": [f.as_dict() for f in result.frames],
            "annotations": [a.as_dict() for a in dec.annotations(result)],
            "warnings": list(result.warnings),
            "errors": list(result.errors),
            "points": len(levels),
        }

    def run_offline(self, waveform: dict[str, Any], *, a1_hex: str = "",
                    decoder: str = "", params: dict[str, Any] | None = None,
                    sync_header: str = "AA 55 A6 5A", alignment: str = "sync",
                    session: str = "", session_root: str | Path = "") -> dict[str, Any]:
        """Decode + strict compare a saved waveform and persist a report."""
        dec = self._decoder(decoder)
        preview = self.decode_waveform(waveform, decoder=dec.name, params=params)
        if preview["errors"]:
            return {"ok": False, "error": "；".join(preview["errors"])}

        a1 = parse_hex(a1_hex)
        if not a1:
            return {"ok": False, "error": "A1（Golden）为空"}

        records = []
        for frame in preview["frames"]:
            # Keep status and timing so DECODE_ERROR diffs still work.
            records.append(ByteRecord(
                index=int(frame.get("index", 0)),
                value=int(frame.get("value", 0)) & 0xFF,
                t_start_s=float(frame.get("start_s", 0.0)),
                t_end_s=float(frame.get("end_s", 0.0)),
                status=str(frame.get("status", "ok")), bits=(),
            ))

        caps = dec.capabilities()
        if CAP_BYTE_COMPARE not in caps:
            compared = CompareResult(
                verdict="INCONCLUSIVE",
                reason="该协议未提供规范化 A11（byte_compare 能力未声明）",
                a1_len=len(a1), a11_len=len(records),
            )
        else:
            compared = compare_bytes(
                a1, records, sync_header=parse_hex(sync_header),
                alignment=alignment, capture_complete=True,
            )

        name = session or time.strftime("decode_%Y%m%d_%H%M%S")
        root = Path(session_root or (Path(self.config.http.output_root) / "consistency"))
        session_dir = root / name
        result: dict[str, Any] = {
            "ok": True,
            "protocol": dec.name,
            "session": session_dir.name,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "verdict": compared.verdict,
            "reason": compared.reason,
            "capture": {"source": waveform.get("source", "snapshot"),
                        "file": waveform.get("file", ""),
                        "points": preview["points"],
                        "mode": waveform.get("mode", "")},
            "decode": {
                "params": preview["params"],
                "engine_s": {"status": "skipped", "bytes": 0},
                "engine_r": {"status": "ok", "bytes": len(records)},
                "engines_agree": True, "disagreement": "",
            },
            "compare": compared.as_dict(),
            "sha256": {"golden": hashlib.sha256(a1).hexdigest(), "waveform": ""},
            "decoder": {
                "name": dec.name, "version": dec.version,
                "description": dec.description,
                "source": self.registry.source_of(dec.name),
                "capabilities": sorted(caps),
                "params": preview["params"],
                "frames": preview["frames"],
                "annotations": preview["annotations"],
                "warnings": preview["warnings"],
                "errors": preview["errors"],
            },
        }
        write_result(session_dir, result)
        write_report(session_dir, result)
        return {**result, "report_url": f"/api/v1/decode/sessions/{session_dir.name}/report"}

    def list_sessions(self) -> dict[str, Any]:
        root = Path(self.config.http.output_root) / "consistency"
        items = []
        if root.is_dir():
            for manifest in sorted(root.glob("*/result.json")):
                try:
                    import json
                    data = json.loads(manifest.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                items.append({
                    "id": manifest.parent.name,
                    "verdict": data.get("verdict", ""),
                    "protocol": data.get("decoder", {}).get("name", data.get("protocol", "")),
                    "created_at": data.get("created_at", ""),
                    "report_url": f"/api/v1/decode/sessions/{manifest.parent.name}/report",
                })
        return {"ok": True, "sessions": items}
