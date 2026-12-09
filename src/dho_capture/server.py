"""Local HTTP service exposing the scope over REST plus a small Web console.

Start it with::

    PYTHONPATH=src python -m dho_capture serve --port 8765

The scope is a single exclusive resource, so every capture goes through one
lock and recording runs in a background thread.
"""

from __future__ import annotations

import json
import threading
import time
import traceback
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from .config import Config
from .errors import DhoCaptureError, ScopeNotConnectedError
from .models import TriggerConfig
from .record import (
    RecordResult,
    record_screen,
    start_waveform_recording,
    stop_waveform_recording,
    waveform_record_state,
)
from .screenshot import capture_image
from .scope import ensure_supported, identify
from .trigger import TriggerController

TransportFactory = Callable[[], tuple[Any, str]]


@dataclass
class ServiceState:
    connected: bool = False
    resource: str = ""
    idn: str = ""
    model: str = ""
    firmware: str = ""
    error: str = ""
    started_at: str = ""
    last_frame: str = ""


@dataclass
class RecordingJob:
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    session_dir: str = ""
    running: bool = False
    result: RecordResult | None = None
    error: str = ""
    frames: int = 0
    started_at: float = 0.0


class ScopeService:
    """Owns the single transport and serialises all device access."""

    def __init__(self, factory: TransportFactory, config: Config):
        self.factory = factory
        self.config = config
        self.lock = threading.RLock()
        self.transport: Any | None = None
        self.state = ServiceState(started_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        self.job = RecordingJob()
        self.trigger_cfg = config.trigger

    # ----- lifecycle --------------------------------------------------
    def connect(self, required: bool = False) -> bool:
        with self.lock:
            if self.transport is not None:
                return True
            try:
                transport, desc = self.factory()
                transport.connect(desc)
                info = identify(transport)
                ensure_supported(info)
                self.transport = transport
                self.state.connected = True
                self.state.resource = desc
                self.state.idn = info.raw
                self.state.model = info.model
                self.state.firmware = info.firmware
                self.state.error = ""
                return True
            except Exception as exc:  # noqa: BLE001 - service stays up
                self.state.connected = False
                self.state.error = f"{type(exc).__name__}: {exc}"
                if required:
                    raise
                return False

    def close(self) -> None:
        with self.lock:
            if self.transport is not None:
                try:
                    self.transport.close()
                except Exception:  # noqa: BLE001
                    pass
                self.transport = None
            self.state.connected = False

    def _require_transport(self):
        if self.transport is None:
            if not self.connect():
                raise ScopeNotConnectedError(
                    "Scope not connected: " + (self.state.error or "unknown error")
                )
        return self.transport

    def trigger(self) -> TriggerController:
        return TriggerController(self._require_transport())

    # ----- operations -------------------------------------------------
    def scope_info(self) -> dict[str, Any]:
        return {
            "connected": self.state.connected,
            "resource": self.state.resource,
            "idn": self.state.idn,
            "model": self.state.model,
            "firmware": self.state.firmware,
            "error": self.state.error,
        }

    def preview(self, fmt: str = "PNG") -> bytes:
        with self.lock:
            transport = self._require_transport()
            return capture_image(transport, fmt)

    def capture(self, fmt: str = "PNG", filename: str = "") -> dict[str, Any]:
        with self.lock:
            transport = self._require_transport()
            ctrl = TriggerController(transport)
            status = ""
            try:
                status = ctrl.status()
            except DhoCaptureError:
                status = ""
            payload = capture_image(transport, fmt)
            out_dir = Path(self.config.http.output_root)
            out_dir.mkdir(parents=True, exist_ok=True)
            fmt = fmt.upper()
            name = filename or f"shot_{time.strftime('%Y%m%d_%H%M%S')}.{fmt.lower()}"
            name = Path(name).name  # no path traversal
            (out_dir / name).write_bytes(payload)
            self._append_manifest(out_dir, name, fmt, status)
            self.state.last_frame = name
            return {
                "ok": True,
                "file": name,
                "bytes": len(payload),
                "format": fmt,
                "trigger_status": status,
                "download_url": f"/api/v1/files/{name}",
            }

    def _append_manifest(self, out_dir: Path, name: str, fmt: str, status: str) -> None:
        manifest = out_dir / "manifest.json"
        records: list[dict[str, Any]] = []
        if manifest.exists():
            try:
                loaded = json.loads(manifest.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    records = loaded
            except (json.JSONDecodeError, OSError):
                records = []
        records.append(
            {
                "file": name,
                "format": fmt,
                "trigger_status": status,
                "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "source": "http",
            }
        )
        manifest.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")

    def trigger_state(self) -> dict[str, Any]:
        with self.lock:
            return self.trigger().read_state().as_dict()

    def set_trigger(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            cfg = TriggerConfig(
                type=str(payload.get("mode") or payload.get("type") or self.trigger_cfg.type),
                mode=str(payload.get("mode") or self.trigger_cfg.mode),
                source=str(payload.get("source") or self.trigger_cfg.source),
                slope=str(payload.get("slope") or self.trigger_cfg.slope),
                level=float(payload.get("level", self.trigger_cfg.level)),
                sweep=str(payload.get("sweep") or self.trigger_cfg.sweep),
                poll_interval_ms=int(payload.get("poll_interval_ms", self.trigger_cfg.poll_interval_ms)),
                timeout_ms=int(payload.get("timeout_ms", self.trigger_cfg.timeout_ms)),
            )
            ctrl = self.trigger()
            cmds = ctrl.apply(cfg)
            self.trigger_cfg = cfg
            return {"ok": True, "commands": cmds, "state": ctrl.read_state().as_dict()}

    def fire_trigger(self) -> dict[str, Any]:
        with self.lock:
            ctrl = self.trigger()
            ctrl.force()
            time.sleep(0.2)
            return {"ok": True, "status": ctrl.status()}

    def wait_and_capture(self, payload: dict[str, Any]) -> dict[str, Any]:
        timeout_ms = int(payload.get("timeout_ms", self.config.trigger.timeout_ms))
        fmt = str(payload.get("format", self.config.capture.format)).upper()
        with self.lock:
            ctrl = self.trigger()
            if payload.get("configure", True):
                cfg = self.trigger_cfg
                if "level" in payload or "source" in payload or "slope" in payload:
                    cfg = TriggerConfig(
                        type=self.trigger_cfg.type,
                        mode=self.trigger_cfg.mode,
                        source=str(payload.get("source", self.trigger_cfg.source)),
                        slope=str(payload.get("slope", self.trigger_cfg.slope)),
                        level=float(payload.get("level", self.trigger_cfg.level)),
                        sweep=str(payload.get("sweep", self.trigger_cfg.sweep)),
                        poll_interval_ms=self.trigger_cfg.poll_interval_ms,
                        timeout_ms=timeout_ms,
                    )
                    ctrl.apply(cfg)
                    self.trigger_cfg = cfg
            status = ctrl.arm_and_wait(timeout_ms=timeout_ms)
            payload_bytes = capture_image(self._require_transport(), fmt)
            out_dir = Path(self.config.http.output_root)
            out_dir.mkdir(parents=True, exist_ok=True)
            name = Path(str(payload.get("filename") or f"trigger_{time.strftime('%Y%m%d_%H%M%S')}.{fmt.lower()}")).name
            (out_dir / name).write_bytes(payload_bytes)
            self._append_manifest(out_dir, name, fmt, status)
            return {
                "ok": True,
                "file": name,
                "bytes": len(payload_bytes),
                "trigger_status": status,
                "download_url": f"/api/v1/files/{name}",
            }

    # ----- recording --------------------------------------------------
    def start_screen_recording(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.job.thread is not None and self.job.thread.is_alive():
            raise DhoCaptureError("A recording is already running")
        with self.lock:
            self._require_transport()
        session = str(payload.get("session") or f"session_{time.strftime('%Y%m%d_%H%M%S')}")
        interval_ms = int(payload.get("interval_ms", self.config.record_screen.interval_ms))
        duration_s = float(payload.get("duration_s", self.config.record_screen.duration_s))
        fmt = str(payload.get("format", self.config.capture.format)).upper()
        wait_trigger = bool(payload.get("wait_trigger", self.config.record_screen.wait_trigger))
        out_dir = Path(self.config.http.output_root) / Path(session).name

        job = RecordingJob(
            session_dir=str(out_dir),
            running=True,
            started_at=time.time(),
        )

        def _run() -> None:
            try:
                result = record_screen(
                    self._require_transport(),
                    out_dir,
                    interval_ms=interval_ms,
                    duration_s=duration_s,
                    fmt=fmt,
                    wait_trigger=wait_trigger,
                    trigger=self.trigger(),
                    stop_event=job.stop_event,
                    on_frame=lambda n, entry: setattr(job, "frames", n),
                )
                job.result = result
            except Exception as exc:  # noqa: BLE001
                job.error = f"{type(exc).__name__}: {exc}"
            finally:
                job.running = False

        job.thread = threading.Thread(target=_run, name="dho-record", daemon=True)
        self.job = job
        job.thread.start()
        return {
            "ok": True,
            "session": Path(job.session_dir).name,
            "session_dir": job.session_dir,
            "interval_ms": interval_ms,
            "duration_s": duration_s,
        }

    def recording_status(self) -> dict[str, Any]:
        job = self.job
        out: dict[str, Any] = {
            "running": job.running,
            "session_dir": job.session_dir,
            "frames": job.frames,
            "elapsed_s": round(time.time() - job.started_at, 1) if job.started_at else 0,
            "error": job.error,
        }
        if job.result is not None:
            out["result"] = job.result.as_dict()
        return out

    def stop_screen_recording(self) -> dict[str, Any]:
        job = self.job
        if job.thread is None or not job.thread.is_alive():
            return {"ok": True, "running": False, "frames": job.frames}
        job.stop_event.set()
        job.thread.join(timeout=20)
        return {"ok": True, **self.recording_status()}

    def start_waveform_recording(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            transport = self._require_transport()
            frames = int(payload.get("frames", self.config.record_waveform.frames))
            interval = float(payload.get("interval", self.config.record_waveform.interval))
            return start_waveform_recording(transport, frames=frames, interval_s=interval)

    def stop_waveform_recording(self) -> dict[str, Any]:
        with self.lock:
            return stop_waveform_recording(self._require_transport())

    def waveform_state(self) -> dict[str, Any]:
        with self.lock:
            return waveform_record_state(self._require_transport()).as_dict()

    # ----- files ------------------------------------------------------
    def _root(self) -> Path:
        return Path(self.config.http.output_root).resolve()

    def list_files(self) -> dict[str, Any]:
        root = self._root()
        items: list[dict[str, Any]] = []
        if root.exists():
            for p in sorted(root.rglob("*")):
                if not p.is_file() or p.name == "manifest.json":
                    continue
                rel = p.relative_to(root).as_posix()
                items.append(
                    {
                        "name": rel,
                        "bytes": p.stat().st_size,
                        "modified": time.strftime(
                            "%Y-%m-%dT%H:%M:%S", time.localtime(p.stat().st_mtime)
                        ),
                        "url": f"/api/v1/files/{rel}",
                    }
                )
        return {"ok": True, "root": str(root), "count": len(items), "files": items}

    def resolve_file(self, name: str) -> Path:
        root = self._root()
        candidate = (root / unquote(name)).resolve()
        if not str(candidate).startswith(str(root)) or not candidate.is_file():
            raise DhoCaptureError(f"File not found: {name}")
        return candidate


CONSOLE_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>DHO924S 控制台</title>
<style>
 body{font-family:system-ui,"Segoe UI",sans-serif;margin:0;background:#0f1419;color:#e6edf3}
 header{padding:12px 18px;background:#161b22;border-bottom:1px solid #30363d;display:flex;gap:14px;align-items:center}
 h1{font-size:15px;margin:0;font-weight:600}
 .dot{width:9px;height:9px;border-radius:50%;background:#8b949e}
 .dot.on{background:#3fb950}
 main{display:grid;grid-template-columns:minmax(520px,1fr) 330px;gap:14px;padding:14px}
 .card{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:12px}
 .card h2{font-size:13px;margin:0 0 10px;color:#8b949e;font-weight:600;text-transform:uppercase;letter-spacing:.4px}
 img{width:100%;border-radius:6px;background:#000;display:block}
 label{display:block;font-size:12px;color:#8b949e;margin:8px 0 3px}
 input,select{width:100%;padding:6px;border-radius:5px;border:1px solid #30363d;background:#0d1117;color:#e6edf3;font-size:12px;box-sizing:border-box}
 .row{display:flex;gap:8px}
 .row>*{flex:1}
 button{margin-top:8px;width:100%;padding:7px;border-radius:5px;border:1px solid #30363d;background:#21262d;color:#e6edf3;font-size:12px;cursor:pointer}
 button:hover{background:#30363d}
 button.primary{background:#1f6feb;border-color:#1f6feb}
 pre{font-size:11px;background:#0d1117;padding:8px;border-radius:5px;overflow:auto;max-height:150px;margin:8px 0 0;color:#7ee787}
</style></head><body>
<header><span class="dot" id="dot"></span><h1>DHO924S 控制台</h1>
<span id="idn" style="font-size:12px;color:#8b949e"></span></header>
<main>
 <div>
  <div class="card"><h2>屏幕预览</h2><img id="preview" alt="preview">
   <button class="primary" onclick="refresh()">刷新预览</button></div>
 </div>
 <div>
  <div class="card"><h2>触发设置</h2>
   <label>触发源</label><select id="source"><option>CHANnel1</option><option>CHANnel2</option><option>CHANnel3</option><option>CHANnel4</option></select>
   <label>边沿</label><select id="slope"><option>POSitive</option><option>NEGative</option><option>RFALl</option></select>
   <label>电平 (V)</label><input id="level" type="number" step="0.1" value="1.0">
   <label>扫描方式</label><select id="sweep"><option>AUTO</option><option>NORMal</option><option>SINGle</option></select>
   <button onclick="setTrigger()">应用触发设置</button>
   <button onclick="fire()">强制触发</button>
   <button class="primary" onclick="waitTrigger()">等待触发并截图</button>
   <pre id="trigOut"></pre></div>
  <div class="card"><h2>录屏</h2>
   <div class="row"><div><label>间隔 (ms)</label><input id="interval" type="number" value="500"></div>
   <div><label>时长 (s)</label><input id="duration" type="number" value="10"></div></div>
   <button class="primary" onclick="startRec()">开始录屏</button>
   <button onclick="stopRec()">停止录屏</button>
   <pre id="recOut"></pre></div>
  <div class="card"><h2>文件</h2><pre id="files"></pre></div>
 </div>
</main>
<script>
const out=(id,v)=>document.getElementById(id).textContent=JSON.stringify(v,null,1);
async function j(url,opt){const r=await fetch(url,opt);return r.json();}
async function refresh(){document.getElementById('preview').src='/api/v1/capture/preview?t='+Date.now();}
async function setTrigger(){
 out('trigOut',await j('/api/v1/trigger',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({source:source.value,slope:slope.value,level:parseFloat(level.value),sweep:sweep.value})}));}
async function fire(){out('trigOut',await j('/api/v1/trigger/fire',{method:'POST'}));}
async function waitTrigger(){
 out('trigOut','等待中...');
 out('trigOut',await j('/api/v1/trigger/wait',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({source:source.value,slope:slope.value,level:parseFloat(level.value),
  sweep:'SINGle',timeout_ms:10000})}));refresh();}
async function startRec(){
 out('recOut',await j('/api/v1/record/screen/start',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({interval_ms:parseInt(interval.value),duration_s:parseFloat(duration.value)})}));}
async function stopRec(){out('recOut',await j('/api/v1/record/screen/stop',{method:'POST'}));}
async function tick(){
 try{const s=await j('/api/v1/scope');
  document.getElementById('dot').className='dot'+(s.connected?' on':'');
  document.getElementById('idn').textContent=s.idn||s.error||'未连接';
  if(!document.hidden)document.getElementById('preview').src='/api/v1/capture/preview?t='+Date.now();
 }catch(e){}
}
setInterval(tick,3000);tick();
j('/api/v1/files').then(f=>out('files',f.files.slice(-12))).catch(()=>{});
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    service: ScopeService
    server_version = "dho-capture/0.1"

    # quiet-ish logging
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        print(f"[http] {self.address_string()} {fmt % args}", flush=True)

    # ----- helpers ----------------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code: int, payload: dict[str, Any]) -> None:
        self._send(code, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise DhoCaptureError("Request body must be JSON")
        return data if isinstance(data, dict) else {}

    def _authorized(self) -> bool:
        key = self.service.config.http.api_key
        if not key:
            return True
        header = self.headers.get("Authorization", "")
        return header == f"Bearer {key}"

    def _guard(self, fn: Callable[[], Any]) -> None:
        if not self._authorized():
            self._json(401, {"ok": False, "error": "Unauthorized"})
            return
        try:
            result = fn()
            if isinstance(result, dict):
                self._json(200, result)
        except ScopeNotConnectedError as exc:
            self._json(503, {"ok": False, "error": str(exc), "code": "ScopeNotConnected"})
        except DhoCaptureError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    # ----- routing ----------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/":
            self._send(200, CONSOLE_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/health":
            self._json(200, {"ok": True, "connected": self.service.state.connected})
            return
        if path == "/api/v1/scope":
            self._json(200, {"ok": True, **self.service.scope_info()})
            return
        if path == "/api/v1/capture/preview":
            self._guard(lambda: self._send(200, self.service.preview("PNG"), "image/png"))
            return
        if path == "/api/v1/trigger":
            self._guard(lambda: {"ok": True, "state": self.service.trigger_state()})
            return
        if path == "/api/v1/record/status":
            self._guard(lambda: {"ok": True, **self.service.recording_status()})
            return
        if path == "/api/v1/record/waveform":
            self._guard(lambda: {"ok": True, **self.service.waveform_state()})
            return
        if path == "/api/v1/files":
            self._guard(lambda: self.service.list_files())
            return
        if path.startswith("/api/v1/files/"):
            name = path[len("/api/v1/files/"):]
            self._guard(lambda: self._send_file(name))
            return
        self._json(404, {"ok": False, "error": f"No route for GET {path}"})

    def _send_file(self, name: str) -> None:
        target = self.service.resolve_file(name)
        suffix = target.suffix.lower()
        ctype = {
            ".png": "image/png",
            ".bmp": "image/bmp",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".json": "application/json",
        }.get(suffix, "application/octet-stream")
        self._send(200, target.read_bytes(), ctype)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        routes: dict[str, Callable[[dict[str, Any]], Any]] = {
            "/api/v1/capture": lambda b: self.service.capture(
                str(b.get("format", "PNG")), str(b.get("filename", ""))
            ),
            "/api/v1/trigger": self.service.set_trigger,
            "/api/v1/trigger/fire": lambda b: self.service.fire_trigger(),
            "/api/v1/trigger/wait": self.service.wait_and_capture,
            "/api/v1/record/screen/start": self.service.start_screen_recording,
            "/api/v1/record/screen/stop": lambda b: self.service.stop_screen_recording(),
            "/api/v1/record/waveform/start": self.service.start_waveform_recording,
            "/api/v1/record/waveform/stop": lambda b: self.service.stop_waveform_recording(),
        }
        handler = routes.get(path)
        if handler is None:
            self._json(404, {"ok": False, "error": f"No route for POST {path}"})
            return
        self._guard(lambda: handler(self._body()))


def build_server(service: ScopeService, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"service": service})
    return ThreadingHTTPServer((host, port), handler)


def serve(config: Config, factory: TransportFactory, host: str = "", port: int = 0) -> int:
    host = host or config.http.host
    port = port or config.http.port
    service = ScopeService(factory, config)
    if not service.connect():
        print(f"[serve] 设备未连接，采集接口将返回 503：{service.state.error}", flush=True)
    httpd = build_server(service, host, port)
    print(f"[serve] 控制台 http://{host}:{port}/  (Ctrl+C 退出)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[serve] 停止", flush=True)
    finally:
        httpd.shutdown()
        service.close()
    return 0
