"""Offline result.json / report.html for consistency runs (plan3 §6.6)."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any


def write_result(session_dir: str | Path, result: dict[str, Any]) -> Path:
    target = Path(session_dir) / "result.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return target


def load_result(session_dir: str | Path) -> dict[str, Any]:
    path = Path(session_dir) / "result.json"
    if not path.is_file():
        raise FileNotFoundError(f"result.json not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"invalid result.json: {path}")
    return data


def render_report(result: dict[str, Any]) -> str:
    verdict = str(result.get("verdict", "INCONCLUSIVE"))
    reason = str(result.get("reason", ""))
    capture = result.get("capture") or {}
    decode = result.get("decode") or {}
    compare = result.get("compare") or {}
    differences = compare.get("differences") or []
    rows = []
    for diff in differences:
        rows.append(
            "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                html.escape(str(diff.get("kind", ""))),
                html.escape(str(diff.get("index", ""))),
                html.escape(str(diff.get("value_a", ""))),
                html.escape(str(diff.get("value_b", ""))),
                html.escape(", ".join(str(b) for b in diff.get("bits", []))),
                html.escape(str(diff.get("t_start_s", ""))),
            )
        )
    table = (
        "<table><thead><tr><th>类型</th><th>A1 序号</th><th>A1</th><th>A11</th>"
        "<th>差异位</th><th>起始时间 (s)</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
        if rows else "<p>无差异。</p>"
    )
    template = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>一致性验证报告</title><style>
body{font-family:system-ui,"Segoe UI",sans-serif;margin:24px;color:#e6edf3;background:#0f1419;line-height:1.6}
h1{font-size:22px}h2{font-size:15px;color:#8b949e;border-bottom:1px solid #30363d;padding-bottom:6px}
code,pre,table{font-family:ui-monospace,Consolas,monospace;font-size:12px}
table{border-collapse:collapse;width:100%}td,th{border:1px solid #30363d;padding:6px;text-align:left}
.pass{color:#3fb950}.fail{color:#f85149}.inconclusive{color:#d29922}
</style></head><body>
<h1>一致性验证报告 — <span class="__CLS__">__VERDICT__</span></h1>
<p>__REASON__</p>
<h2>采集参数</h2><pre>__CAPTURE__</pre>
<h2>解码与双引擎</h2><pre>__DECODE__</pre>
<h2>比对结果</h2><pre>__STATS__</pre>__TABLE__
<h2>文件哈希</h2><pre>__HASHES__</pre>
</body></html>
"""
    cls = verdict.lower() if verdict.lower() in ("pass", "fail", "inconclusive") else "inconclusive"
    return (template
            .replace("__CLS__", cls)
            .replace("__VERDICT__", html.escape(verdict))
            .replace("__REASON__", html.escape(reason))
            .replace("__CAPTURE__", html.escape(json.dumps(capture, ensure_ascii=False, indent=2)))
            .replace("__DECODE__", html.escape(json.dumps(decode, ensure_ascii=False, indent=2)))
            .replace("__STATS__", html.escape(json.dumps(
                {k: v for k, v in compare.items() if k != "differences"},
                ensure_ascii=False, indent=2,
            )))
            .replace("__TABLE__", table)
            .replace("__HASHES__", html.escape(
                json.dumps(result.get("sha256", {}), ensure_ascii=False, indent=2)
            )))


def write_report(session_dir: str | Path, result: dict[str, Any] | None = None) -> Path:
    data = result if result is not None else load_result(session_dir)
    target = Path(session_dir) / "report.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_report(data), encoding="utf-8")
    return target
