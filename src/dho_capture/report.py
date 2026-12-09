"""Single-file offline evidence report (doc/plan2.md step 18.2).

No external JS/CSS/fonts: opens from ``file://`` and survives being copied to
another machine.  Waveform is drawn as an inline SVG polyline (decimated),
with the aligned ``t_s`` marker overlaid.  A chain badge shows verify status.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from .correlate import SessionStore
from .verify import verify_session

_CSS = """
:root{--bg:#0f1419;--card:#161b22;--bd:#30363d;--fg:#e6edf3;--mut:#8b949e;
--ok:#3fb950;--warn:#d29922;--bad:#f85149;--acc:#58a6ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:13px/1.5 system-ui,"Segoe UI",sans-serif}
header{padding:12px 18px;background:var(--card);border-bottom:1px solid var(--bd);
display:flex;gap:14px;align-items:center;flex-wrap:wrap}
header h1{font-size:15px;margin:0} .meta{color:var(--mut);font-size:12px}
.badge{padding:3px 9px;border-radius:12px;font-size:11px;font-weight:600}
.badge.ok{background:#1a3a24;color:var(--ok)}.badge.bad{background:#3d1a1a;color:var(--bad)}
main{display:grid;grid-template-columns:250px 1fr 300px;gap:12px;padding:12px;height:calc(100vh - 52px)}
.card{background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:10px;overflow:auto}
.card h2{font-size:11px;color:var(--mut);margin:0 0 8px;text-transform:uppercase;letter-spacing:.5px}
.evt{padding:6px 8px;border-radius:5px;cursor:pointer;border:1px solid transparent}
.evt:hover{background:#21262d}.evt.sel{border-color:var(--acc);background:#13233b}
.evt small{color:var(--mut);display:block}
img{width:100%;border-radius:5px;background:#000;display:block;margin-top:8px}
svg{width:100%;height:260px;background:#0d1117;border-radius:5px}
pre{font-size:11px;white-space:pre-wrap;word-break:break-all;color:var(--mut)}
.hit{background:#3d2e00;color:#ffe08a;border-radius:3px;padding:0 2px}
.tag{display:inline-block;padding:1px 6px;border-radius:9px;font-size:10px;margin-right:4px}
.tag.ok{background:#1a3a24;color:var(--ok)}.tag.warn{background:#3d2e00;color:var(--warn)}
.tag.bad{background:#3d1a1a;color:var(--bad)}.tag.skip{background:#21262d;color:var(--mut)}
"""


def _esc(value: Any) -> str:
    return html.escape(str(value))


def _wave_svg(points: list[tuple[float, float]], t_marker: float | None) -> str:
    if not points:
        return "<svg viewBox='0 0 800 260'><text x='20' y='40' fill='#8b949e'>无波形数据</text></svg>"
    # Decimate to <= 800 points for a light single-file report.
    step = max(1, len(points) // 800)
    pts = points[::step]
    ts = [p[0] for p in pts]
    vs = [p[1] for p in pts]
    lo, hi = min(vs), max(vs)
    if hi - lo < 1e-12:
        hi += 1e-3; lo -= 1e-3
    t0, t1 = ts[0], ts[-1]
    if t1 - t0 < 1e-15:
        t1 = t0 + 1
    w, h = 800, 260
    xy = [
        (12 + (t - t0) / (t1 - t0) * (w - 24), h - 16 - (v - lo) / (hi - lo) * (h - 32))
        for t, v in pts
    ]
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in xy)
    marker = ""
    if t_marker is not None and t0 <= t_marker <= t1:
        mx = 12 + (t_marker - t0) / (t1 - t0) * (w - 24)
        marker = (
            f"<line x1='{mx:.1f}' y1='8' x2='{mx:.1f}' y2='{h-8}' "
            f"stroke='#f85149' stroke-width='1' stroke-dasharray='4 3'/>"
            f"<text x='{mx+4:.1f}' y='18' fill='#f85149' font-size='11'>t_s</text>"
        )
    return (
        f"<svg viewBox='0 0 {w} {h}' preserveAspectRatio='none'>"
        f"<polyline points='{poly}' fill='none' stroke='#58a6ff' stroke-width='1'/>"
        f"{marker}</svg>"
    )


def _read_wave_points(store: SessionStore, rel: str) -> list[tuple[float, float]]:
    path = store.dir / rel
    if not path.is_file():
        return []
    out: list[tuple[float, float]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("#") or line.startswith("t_s"):
            continue
        parts = line.split(",")
        if len(parts) >= 2:
            try:
                out.append((float(parts[0]), float(parts[1])))
            except ValueError:
                continue
    return out


def build_report(store: SessionStore) -> str:
    records = store.records()
    events = [r for r in records if r.get("type") in (None, "hit")]
    verify = verify_session(store)

    badge_cls = "ok" if verify["ok"] else "bad"
    badge_txt = "链校验通过" if verify["ok"] else f"链断裂：{verify['first_broken_event_id'] or '见问题列表'}"

    items = []
    for rec in events:
        eid = _esc(rec.get("event_id", ""))
        line = _esc((rec.get("line") or {}).get("text", ""))
        rule = _esc((rec.get("hit") or {}).get("rule", ""))
        items.append(
            f"<div class='evt' data-id='{eid}' onclick='sel(\"{eid}\")'>"
            f"<b>{eid}</b><small>{rule} · {line[:36]}</small></div>"
        )

    detail: dict[str, dict[str, Any]] = {}
    for rec in events:
        eid = rec.get("event_id", "")
        pts = _read_wave_points(store, rec.get("waveform", "")) if rec.get("waveform") else []
        svg = _wave_svg(pts, rec.get("t_trig_rel_us") / 1e6 if rec.get("t_trig_rel_us") is not None else None)
        cross = rec.get("cross_check") or "skipped"
        ccls = {"ok": "ok", "ok_with_warning": "warn", "mismatch": "bad"}.get(cross, "skip")
        detail[eid] = {
            "svg": svg,
            "image": f"<img src='{_esc(rec.get('image',''))}' alt='scope'>" if rec.get("image") else "",
            "line": _esc((rec.get("line") or {}).get("text", "")),
            "rule": _esc((rec.get("hit") or {}).get("rule", "")),
            "align": _esc(rec.get("align_method", "")),
            "cross": cross,
            "ccls": ccls,
            "error": _esc(rec.get("error", "")),
            "mono": rec.get("mono_ns", ""),
            "wall": _esc(rec.get("wall", "")),
        }

    detail_json = json.dumps(detail, ensure_ascii=False).replace("</", "<\\/")
    json_events = json.dumps(
        [{"id": r.get("event_id", ""), "line": (r.get("line") or {}).get("text", "")}
         for r in events], ensure_ascii=False
    ).replace("</", "<\\/")

    empty = "<svg viewBox='0 0 800 260'><text x='20' y='40' fill='#8b949e'>选择左侧事件</text></svg>"
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>串口-波形证据链报告</title><style>{_CSS}</style></head><body>
<header><h1>串口日志 ↔ 波形证据链</h1>
<span class="badge {badge_cls}">{badge_txt}</span>
<span class="meta">事件 {len(events)} · 交叉验证 {json.dumps(verify['cross_check'], ensure_ascii=False)} · 丢弃 {verify['drops']} · scope_busy {verify['scope_busy']}</span></header>
<main>
<div class="card"><h2>事件列表</h2>{''.join(items) or '<pre>无事件</pre>'}</div>
<div class="card"><h2>波形（主证据）与截图（辅助）</h2>
<div id="wave">{empty}</div><div id="image"></div>
<pre id="info"></pre></div>
<div class="card"><h2>命中日志行</h2><pre id="log"></pre></div>
</main>
<script>
const D={detail_json};const EV={json_events};
function sel(id){{document.querySelectorAll('.evt').forEach(e=>e.classList.toggle('sel',e.dataset.id===id));
 const d=D[id]||{{}};document.getElementById('wave').innerHTML=d.svg||'';
 document.getElementById('image').innerHTML=d.image||'';
 document.getElementById('log').innerHTML='<span class="hit">'+d.line+'</span>\\n\\n规则: '+d.rule;
 document.getElementById('info').textContent='event_id: '+id+'\\nmono_ns: '+d.mono+'\\nwall: '+d.wall+
  '\\nalign: '+d.align+'\\ncross_check: '+d.cross+'\\nerror: '+(d.error||'无');}}
if(EV.length)sel(EV[0].id);
</script></body></html>"""


def write_report(store: SessionStore) -> Path:
    path = store.dir / "report.html"
    path.write_text(build_report(store), encoding="utf-8")
    return path
