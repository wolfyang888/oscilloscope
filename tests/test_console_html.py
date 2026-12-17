"""Guard the inline console script against Python-string escaping accidents.

``CONSOLE_HTML`` is a plain Python string.  A JS ``"\\n"`` written in the source
therefore reaches the browser as a *real* newline, splitting a string literal
across lines.  That is a fatal ``SyntaxError`` for the whole ``<script>`` block:
every onclick handler silently stops working (the "波形数据 tab does nothing"
bug of 2026-12-10).  pytest never executes the JS, so keep an explicit guard.
"""

from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from dho_capture.server import CONSOLE_HTML


def _script() -> str:
    match = re.search(r"<script>(.*)</script>", CONSOLE_HTML, re.S)
    assert match, "console HTML has no inline <script> block"
    return match.group(1)


def test_inline_script_has_no_raw_control_chars():
    """A raw CR/tab in the JS means a Python escape leaked through."""
    js = _script()
    assert "\r" not in js, "raw carriage return in inline JS"
    assert "\t" not in js, "raw tab in inline JS (Python '\\t' leaked into the script)"


def test_inline_script_parses():
    """Parse with node when available; otherwise fall back to a quote check."""
    js = _script()
    node = shutil.which("node")
    if node:
        import pathlib
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "console.js"
            path.write_text(js, encoding="utf-8")
            proc = subprocess.run(
                [node, "--check", str(path)], capture_output=True, text=True
            )
        assert proc.returncode == 0, f"node --check failed:\n{proc.stderr[-2000:]}"
        return

    # No node: a string literal split across lines leaves an odd quote count.
    for lineno, line in enumerate(js.split("\n"), 1):
        stripped = line.strip()
        if stripped.startswith("//"):
            continue
        if line.count("'") % 2 or line.count('"') % 2:
            pytest.fail(
                f"unbalanced quote at script line {lineno}: {stripped[:120]}"
            )


def test_required_console_functions_exist():
    """The tabs and panels depend on these; a broken block removes them all."""
    js = _script()
    for name in (
        "function switchTab",
        "function refreshSnaps",
        "function loadSession",
        "function addRule",
        "function collectRules",
        "function testRules",
        "function syncStart",
        "function applyConnection",
    ):
        assert name in js, f"missing {name}() in console script"


def test_record_buttons_track_backend_state():
    """Start/stop must never both be enabled; replay errors go to their own box."""
    assert 'id="btnStartRec"' in CONSOLE_HTML
    assert 'id="btnStopRec" disabled' in CONSOLE_HTML
    assert 'id="replayOut"' in CONSOLE_HTML
    js = _script()
    assert "function setRecordButtons" in js
    assert "async function syncRecordState" in js
    assert "/api/v1/record/status" in js
    tick = js.split("async function tick", 1)[1]
    assert "syncRecordState()" in tick
    start = js.split("async function startRec", 1)[1]
    # setRecordButtons(mode, busy): busy=true freezes buttons while starting.
    assert "setRecordButtons('none',true)" in start
    stop = js.split("async function stopRec", 1)[1]
    assert "setRecordButtons(recMode,true)" in stop


def test_serial_panel_has_mode_and_resume_controls():
    """The two switches that decide capture semantics must stay reachable."""
    assert 'id="syMode"' in CONSOLE_HTML
    assert 'id="syResume"' in CONSOLE_HTML
    # syncStart must actually send both; a control that is not read is a lie.
    start = CONSOLE_HTML.split("function syncStart", 1)[1]
    start = start.split("function syncStop", 1)[0]
    assert "syMode" in start
    assert "syResume" in start


def test_serial_rules_use_global_action_case_and_cooldown():
    """Per-rule duplicate dropdowns were the source of the UI ambiguity."""
    for control in ("syAction", "syIgnoreCase", "syCool"):
        assert f'id="{control}"' in CONSOLE_HTML, f"missing global {control}"
    assert "多条规则是「或」关系" in CONSOLE_HTML

    js = _script()
    assert 'class="rPattern"' in js
    assert "关键字/正则" in CONSOLE_HTML
    collect = js.split("function collectRules", 1)[1]
    collect = collect.split("async function testRules", 1)[0]
    for control in ("syAction", "syIgnoreCase", "syCool"):
        assert control in collect, f"collectRules ignores {control}"
    assert "rAction" not in collect
    assert "rCase" not in collect


def test_replay_draws_polyline_not_zero_length_segments():
    """Replay must join columns into a polyline.

    A 999-sample frame on a ~1030px canvas puts at most one sample per column,
    so the old per-column ``moveTo(x,y);lineTo(x,y)`` painted zero-length
    segments and the canvas looked empty even though the CSV was complete.
    """
    from dho_capture.server import CONSOLE_HTML

    assert "const per=vv.length/cv.width;" in CONSOLE_HTML
    assert "cx.lineTo(x+0.5,y(mn))" in CONSOLE_HTML
    assert "cx.moveTo(x+0.5,y(mn));cx.lineTo(x+0.5,y(mx))" not in CONSOLE_HTML


def test_session_dropdown_uses_replay_session_names():
    """Waveform-page labels must reuse the replay panel's session name."""
    from dho_capture.server import CONSOLE_HTML

    assert "session_[^/]+" in CONSOLE_HTML
    assert "m[1]+' 帧'" in CONSOLE_HTML
    assert "含快照与录屏会话的波形" in CONSOLE_HTML


def test_plan3_sender_and_receiver_panels():
    """plan3 §4.5: sender panel plus a single merged receiver panel."""
    assert 'id="senderCard"' in CONSOLE_HTML
    assert 'id="receiverCard"' in CONSOLE_HTML
    for control in ("sdDeviceType", "sdMode", "sdNetHost", "sdUsbIf",
                    "sdLogKind", "sdGoldenSource", "sdEndpointState"):
        assert f'id="{control}"' in CONSOLE_HTML, f"missing sender control {control}"
    assert "事件触发配置（发送方）" in CONSOLE_HTML
    assert "触发设置（接收方 / 示波器）" in CONSOLE_HTML
    assert "设备连接（示波器 / USB TMC 或 LAN VXI-11）" in CONSOLE_HTML
    assert "采集 / 录制" in CONSOLE_HTML
    assert 'value="vxi11"' in CONSOLE_HTML
    assert 'value="lan_socket"' in CONSOLE_HTML
    assert "6250000" not in CONSOLE_HTML


def test_plan3_dynamic_visibility_and_validation():
    js = _script()
    for name in ("function updateSenderVisibility", "function validateSenderConfig",
                 "function senderConfigPayload", "async function fillDefaultSrate"):
        assert name in js, f"missing {name}"
    start = js.split("async function syncStart", 1)[1]
    start = start.split("function syncStop", 1)[0]
    assert "validateSenderConfig()" in start
    assert "'/api/v1/sender/config'" in start
    assert "cfg.events.rules" in start


def test_replay_hover_readout_uses_matching_channel_colours():
    """Paused replay must show per-channel values in the trace's own colour."""
    from dho_capture.server import CONSOLE_HTML

    assert 'id="replayCanvasWrap"' in CONSOLE_HTML
    assert 'id="replayHover"' in CONSOLE_HTML
    # Hover only repaints cached series; it never re-fetches the CSV.
    assert "cv.addEventListener('mousemove'" in CONSOLE_HTML
    assert "paintReplayWave(Math.round(e.clientX-r.left))" in CONSOLE_HTML
    assert "const v=s.voltages[i],col=colorOf(s.channel,si);" in CONSOLE_HTML
    assert "Math.round(x/cv.width*(s.times.length-1))" in CONSOLE_HTML
    assert "'<div style=\"color:'+col+'\">'" in CONSOLE_HTML
    assert "v.toFixed(4)" in CONSOLE_HTML


def test_layout_matches_previous_version_with_draggable_splitter():
    """Left = receiver + preview, right = sender + record + files.

    Match v1.0's arrangement: device/preview on the left, all sender-side
    config (event trigger, rule engine) plus record/files in the right
    sidebar, with a draggable boundary.
    """
    from dho_capture.server import CONSOLE_HTML

    left_start = CONSOLE_HTML.index('id="leftPane"')
    splitter = CONSOLE_HTML.index('id="vsplit"')
    right_start = CONSOLE_HTML.index('id="rightPane"')
    assert left_start < splitter < right_start

    sender = CONSOLE_HTML.index('id="senderCard"')
    preview = CONSOLE_HTML.index('屏幕预览 / 波形数据')
    receiver = CONSOLE_HTML.index('id="receiverCard"')
    record = CONSOLE_HTML.index('id="recordCard"')
    files = CONSOLE_HTML.index('id="files"')
    assert sender > splitter and preview < splitter
    assert receiver < splitter and record > splitter and files > splitter
    assert receiver < preview < splitter < sender < record < files

    assert 'grid-template-columns:minmax(560px,1fr) 8px 330px' in CONSOLE_HTML
    assert "bar.addEventListener('mousedown'" in CONSOLE_HTML
    assert "localStorage.setItem(KEY" in CONSOLE_HTML
    assert "mainEl.style.gridTemplateColumns=clamp(w)+'px '+BAR+'px auto'" in CONSOLE_HTML
    assert "bar.addEventListener('dblclick'" in CONSOLE_HTML


def test_trigger_settings_are_compact_and_vxi11_has_no_untested_label():
    from dho_capture.server import CONSOLE_HTML

    assert '.triggerGrid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr))' in CONSOLE_HTML
    for field in ('id="source"', 'id="slope"', 'id="level"', 'id="sweep"'):
        assert field in CONSOLE_HTML
        assert CONSOLE_HTML.index(field) < CONSOLE_HTML.index('id="trigOut"')
    assert 'value="vxi11">LAN VXI-11<' in CONSOLE_HTML
    assert '未实测' not in CONSOLE_HTML
    trigger_buttons = (
        '<div class="row"><button onclick="setTrigger()">应用触发设置</button>'
        '<button onclick="fire()">强制触发</button>'
        '<button class="primary" onclick="waitTrigger()">等待触发并截图</button></div>'
    )
    assert trigger_buttons in CONSOLE_HTML


def test_main_has_exactly_three_columns_without_stray_div():
    """A leftover empty div would occupy the splitter column and push the
    right pane out of view; assert no such stray element remains."""
    import re
    from dho_capture.server import CONSOLE_HTML

    main = re.search(r"<main>(.*?)</main>", CONSOLE_HTML, re.S).group(1)
    ids = re.findall(r'id="(leftPane|vsplit|rightPane)"', main)
    assert ids == ["leftPane", "vsplit", "rightPane"]
    # the stray element was literally an empty <div> between the two panes
    assert not re.search(r"</div>\s*<div>\s*</div>\s*<div id=\"vsplit\"", main)


def test_protocol_decode_panel_and_annotations():
    """v3.3 P0: protocol panel, dynamic params, annotation track and frame table."""
    from dho_capture.server import CONSOLE_HTML

    assert 'id="decodeCard"' in CONSOLE_HTML
    assert 'id="decoderSel"' in CONSOLE_HTML
    assert 'id="decodeParams"' in CONSOLE_HTML
    assert 'id="decodeSnapshot"' in CONSOLE_HTML
    assert 'id="decodeA1"' in CONSOLE_HTML
    assert 'id="decodeFrames"' in CONSOLE_HTML
    assert 'id="decodeOut"' in CONSOLE_HTML
    # API wiring
    assert "'/api/v1/decoders'" in CONSOLE_HTML
    assert "'/api/v1/decode/preview'" in CONSOLE_HTML
    assert "'/api/v1/decode/run'" in CONSOLE_HTML
    assert "'/api/v1/decode/sessions'" in CONSOLE_HTML
    # annotation overlay in the canvas renderer + click-to-seek frame table
    assert "DECODE_ANNOT" in CONSOLE_HTML
    assert "function drawDecodeAnnotations" in CONSOLE_HTML
    assert "decodeSeek(" in CONSOLE_HTML
    # Panel lives on the left, next to the waveform it annotates
    assert CONSOLE_HTML.index('id="decodeCard"') < CONSOLE_HTML.index('id="vsplit"')


def test_decode_annotations_draw_value_text():
    """解码标注轨道在色块旁绘制解码值，并做防重叠抽稀。"""
    js = CONSOLE_HTML
    assert "function drawDecodeAnnotations" in js
    # 绘制 label 文本（解码值本身），并用 measureText 做同 lane 防重叠
    assert "const label=String(an.label||'')" in js
    assert "ctx.measureText(label).width" in js
    assert "ctx.fillText(label,lx,y+2)" in js
    assert "lastTextEnd[lane]" in js


def test_decode_annotations_segment_colors_and_lanes():
    """帧边界/载荷/校验/错误各用独立颜色与固定 lane，段间不重叠。"""
    js = CONSOLE_HTML
    # 段类型 → 固定 lane 映射（不同段永不共 lane）
    assert "const ANN_LANE={start:0,stop:0,frame:1,data:2,crc:3,address:2,error:4}" in js
    assert "const lane=ANN_LANE[kind]!==undefined?ANN_LANE[kind]:2" in js
    # 四类段色：帧边界青(SOF/EOF 同色)、载荷绿、校验紫、帧结果黄、错误红
    assert "start:'#39d0d8',stop:'#39d0d8'" in js
    assert "data:'#3fb950'" in js
    assert "crc:'#d2a8ff'" in js
    assert "frame:'#d29922'" in js
    # danger 优先红，其余按段 kind 取色（不再让 info 盖掉段色）
    assert "an.severity==='danger'?ANN_COLOR.danger:(ANN_COLOR[kind]||ANN_COLOR[an.severity]" in js
    # 图例同步四段色
    assert "帧边界(SOF/EOF)" in js and "载荷" in js and "校验" in js


def test_local_recording_panel_and_wiring():
    """plan4 scenario 4: local-record button, status, unified stop, APIs."""
    from dho_capture.server import CONSOLE_HTML

    # The remote button keeps its internal ID but is renamed in the UI.
    assert 'id="btnStartRec" class="primary" onclick="startRec()">远程录制' in CONSOLE_HTML
    assert 'id="btnLocalRec"' in CONSOLE_HTML
    assert 'id="btnStopRec"' in CONSOLE_HTML
    assert 'id="btnLocalRecRetry"' in CONSOLE_HTML
    assert 'id="recModeOut"' in CONSOLE_HTML
    assert 'id="localRecOut"' in CONSOLE_HTML
    assert 'id="localTrigSource"' in CONSOLE_HTML
    assert 'id="localChunk"' in CONSOLE_HTML
    # JS wiring
    assert "function startLocalRec()" in CONSOLE_HTML
    assert "function retryLocalRec()" in CONSOLE_HTML
    assert "function setRecordButtons(mode,busy)" in CONSOLE_HTML
    assert "'/api/v1/record/mode'" in CONSOLE_HTML
    assert "'/api/v1/record/local/start'" in CONSOLE_HTML
    assert "'/api/v1/record/local/retry'" in CONSOLE_HTML
    assert "post('/api/v1/record/stop'" in CONSOLE_HTML
