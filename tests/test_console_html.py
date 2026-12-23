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
    # 波形来源统一到唯一的「历史会话」选择器，不再有独立快照下拉框
    assert 'id="decodeSnapshot"' not in CONSOLE_HTML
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
    """载荷/校验值必须显示：关键标签优先放置并豁免抽稀，用 measureText 防重叠。"""
    js = CONSOLE_HTML
    assert "function drawDecodeAnnotations" in js
    assert "const label=String(an.label||'')" in js
    assert "const KEY=new Set(['data','crc','error'])" in js
    # 用 measureText 测宽，关键标签优先、非关键标签让位
    assert "annCtx.measureText(it.label).width" in js
    assert "vis.filter(it=>it.key).forEach(place)" in js
    assert "vis.filter(it=>!it.key).forEach(place)" in js
    # 关键标签所有子档都被占时强制放置，确保载荷/校验不被吞掉
    assert "if(lane<0&&it.key)lane=" in js
    assert "annCtx.fillText(it.label,lx,y+lane*laneH+4)" in js


def test_decode_annotations_segment_colors_and_single_lane():
    """解码标注独占下方画布，不与波形重叠；保留分色并支持拖动加高。"""
    js = CONSOLE_HTML
    assert 'id="annCanvas"' in CONSOLE_HTML
    assert "const annCanvas=document.getElementById('annCanvas')" in js
    # 不再有 per-kind lane 映射，所有段色块共用一条中线
    assert "ANN_LANE" not in js
    track = js.split("function drawDecodeAnnotations", 1)[1].split("function fmtRate", 1)[0]
    assert "const w=annCanvas.width,h=annCanvas.height;" in track
    assert "const y=30;" in track
    assert "const laneH=15,lanes=clamp(Math.floor((h-38)/laneH),2,8);" in track
    # 色块统一画在 y-9 一条中线（不再有按 kind 的 lane 偏移）
    assert "annCtx.fillRect(bx,y-9,bw,4)" in track
    assert "onAnnHandle(e)" in js and "annDrag" in js
    assert "drawBoth(){drawWave();updateReadout();drawDecodeAnnotations();}" in js
    # 文字只在轨道内多条子档错位，不是原来的 5 个固定 lane
    assert "ANN_LANE[kind]" not in track
    # 四类段色仍在：帧边界青(SOF/EOF 同色)、载荷绿、校验紫、帧结果黄、错误红
    assert "start:'#39d0d8',stop:'#39d0d8'" in js
    assert "data:'#3fb950'" in js
    assert "crc:'#d2a8ff'" in js
    assert "frame:'#d29922'" in js
    # danger 优先红，其余按段 kind 取色（不再让 info 盖掉段色）
    assert "an.severity==='danger'?ANN_COLOR.danger:(ANN_COLOR[kind]||ANN_COLOR[an.severity]" in js
    # 图例同步四段色
    assert "帧边界(SOF/EOF)" in js and "载荷" in js and "校验" in js


def test_single_session_selector_and_auto_decode():
    """三处会话/波形选择器合并为一个；选波形即自动解析；回放按钮移到波形面板。"""
    from dho_capture.server import CONSOLE_HTML

    # 只保留波形数据面板里的一个会话选择器
    assert CONSOLE_HTML.count('id="sessionSel"') == 1
    assert 'id="decodeSnapshot"' not in CONSOLE_HTML
    assert 'id="replaySession"' not in CONSOLE_HTML
    # 录制面板不再有自己的「刷新列表」，回放按钮也不再在录制面板
    record = CONSOLE_HTML.split('id="recordCard"', 1)[1].split('<div class="card"><h2>文件', 1)[0]
    assert 'refreshReplaySessions()' not in record
    assert 'openReplay()' not in record
    # 「刷新列表」只在波形面板出现一次（sessionSel 旁）
    assert CONSOLE_HTML.count('onclick="refreshSnaps(true)"') == 1
    # 回放按钮位于波形面板，且共用 sessionSel
    wave = CONSOLE_HTML.split('id="tabWave"', 1)[1].split('</div>\n  </div>\n\n  <div class="card" id="decodeCard"', 1)[0]
    assert 'onclick="openReplay()"' in wave
    assert 'id="replayOut"' in CONSOLE_HTML

    js = _script()
    # 默认选中最新会话：带 loadLatest=true 的刷新强制选 index 0
    assert 'const prev=loadLatest===true?-1:Number(sel.dataset.idx);' in js
    # 选完波形自动解析，且解析源来自唯一选择器
    assert 'function currentSessionSnapshot()' in js
    assert 'snapshot:currentSessionSnapshot()' in js
    load_session = js.split('function loadSession()', 1)[1].split('// The single source', 1)[0]
    assert 'autoDecode();' in load_session
    assert 'function autoDecode()' in js
    assert 'decodePreview();' in js.split('function autoDecode()', 1)[1].split('function decodeBody', 1)[0]
    # 「预览解析」按钮已移除，但解析 API 仍在（自动解析会调用）
    assert '>预览解析<' not in CONSOLE_HTML
    assert "'/api/v1/decode/preview'" in js
    # 回放基于统一会话的 recSession，而非独立下拉框
    open_replay = js.split('function openReplay()', 1)[1].split('// Parse a recorded waveform', 1)[0]
    assert "getElementById('sessionSel')" in open_replay
    assert 'sess.recSession' in open_replay
    assert 'refreshSnaps' in js  # refreshReplaySessions 仍刷新数据，供匹配用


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
