# DHO924S PC 端远程采集工具实施计划（推荐路线 1）

## 1. 目标与边界

### 1.1 目标

实现一个独立 PC 端工具，通过 USB 或网口控制 RIGOL DHO924S 示波器，完成：

1. 获取示波器当前屏幕截图，保存为 PNG/BMP/JPG。
2. 配置并等待触发事件，触发后再截图。
3. 支持 PC 端连续截图录制。
4. 支持示波器内部波形录制模式的启停和参数配置。
5. 支持波形数据读取并导出 CSV/二进制。
6. 提供本地 HTTP Server，供外部系统远程触发 trigger、启动/停止录屏、查询状态并下载采集结果。
7. 提供与 HTTP Server 配套的 Web 控制界面，可在浏览器中完成连接、触发、录屏、预览和文件管理。
8. 接收设备串口输出日志，按可配置捕获条件自动发送 trigger 或录屏指令。

### 1.2 不做的事

1. 不修改 PulseView。
2. 不修改 `libsigrok`。
3. 不把 DHO924S 包装成 sigrok 设备。
4. 不通过 HDMI 采集图像，HDMI 只作为示波器输出。

### 1.3 设备对象

- 型号：RIGOL DHO924S
- 带宽：250 MHz
- 采样率：1.25 GSa/s
- 垂直分辨率：12-bit
- 接口：USB DEVICE、LAN、USB Host、HDMI
- 远程控制接口：USB TMC、LAN VISA/LXI、Socket

---

## 2. 技术选型

| 项目 | 选择 | 说明 |
|---|---|---|
| 语言 | Python 3.10+ | 开发快，PyVISA 生态成熟 |
| 仪器通信 | PyVISA + pyvisa-py | 无 NI-VISA 时也可运行 |
| LAN 备选 | python-vxi11 | 用于 VXI-11 兼容路径 |
| 图片处理 | Pillow | 校验、转码、裁剪 |
| 视频编码 | opencv-python，可选 | 把 PNG 序列编码为 MP4 |
| 配置 | TOML | 可读性好 |
| HTTP Server | FastAPI + uvicorn | 提供 REST 接口和 OpenAPI 文档 |
| 异步任务 | asyncio + 后台任务队列 | 触发/录制为长任务，避免阻塞请求 |
| 任务状态 | 内存状态机 + JSON 持久化 | 重启后可恢复任务记录 |
| Web 界面 | Vue 3 + Vite + TypeScript | 单页应用，构建后由 FastAPI 托管 |
| 实时通信 | WebSocket + SSE | WebSocket 推串口日志，SSE 推任务进度 |
| 串口通信 | pyserial | 监听设备 UART/USB-TTL 输出 |
| 日志规则 | 正则/关键字规则引擎 | 命中条件后联动 trigger 或录屏 |
| 测试 | pytest + httpx + pytest-asyncio | 解析器、HTTP 接口和规则引擎测试 |
| 打包 | pyinstaller，可选 | Windows 下生成 exe |

---

## 3. 建议目录结构

```text
doc/
  plan.md

src/dho_capture/
  __init__.py
  __main__.py
  cli.py
  config.py
  transport.py
  scope.py
  screenshot.py
  trigger.py
  recorder.py
  waveform.py
  models.py
  errors.py
  utils/
    __init__.py
    ieee488.py
    naming.py
    logging.py
  http_api/
    __init__.py
    app.py            # FastAPI 应用入口
    routes.py         # REST 路由
    schemas.py        # Pydantic 请求/响应模型
    tasks.py          # 后台任务管理器
    events.py         # SSE 进度推送
    websocket.py      # 串口日志 WebSocket 推送
    auth.py           # 可选 API Key 鉴权
  serial_mon/
    __init__.py
    reader.py         # pyserial 异步读取
    rules.py          # 捕获条件规则引擎
    actions.py        # 规则命中后的动作分发
    buffer.py         # 环形缓冲区与落盘
  webui/
    index.html
    package.json
    vite.config.ts
    src/
      main.ts
      App.vue
      api.ts
      views/
        Dashboard.vue
        TriggerPanel.vue
        ScreenRecorder.vue
        SerialLog.vue
        RuleEditor.vue
        FileManager.vue
      components/
        ScopeStatus.vue
        TaskProgress.vue
        ImagePreview.vue
    dist/             # 构建产物，由 FastAPI 托管

tests/
  test_ieee488.py
  test_screenshot.py
  test_trigger.py
  test_waveform.py
  test_fake_scope.py
  test_http_api.py
  test_serial_rules.py

examples/
  config.toml
  single_capture.py
  trigger_capture.py
  record_screen.py
  http_client.py

README.md
pyproject.toml
requirements.txt
```

---

## 4. 分阶段实施步骤

## 阶段 0：环境确认

### 步骤 0.1：确认物理连接

1. USB 路线：
   - 用 USB 线连接示波器后面板 **USB DEVICE** 到 PC。
   - 在设备管理器中确认 USB TMC 设备出现。
   - 如 Windows 未识别，用 Zadig 安装 WinUSB 驱动。

2. LAN 路线：
   - 网线连接示波器 LAN 口到局域网。
   - 在示波器 `Utility > IO` 中配置 IP、掩码、网关。
   - PC 能 ping 通示波器 IP。
   - 浏览器访问 `http://<示波器IP>`，确认 Web Control 可打开。

### 步骤 0.2：确认 SCPI 可达

1. 用 PyVISA 枚举资源。
2. 发送 `*IDN?`。
3. 期望返回类似：

```text
RIGOL TECHNOLOGIES,DHO924S,xxxxx,00.01.xx
```

4. 记录以下信息：
   - USB VID/PID，DHO924S 实测 PID 常见为 `0x044C`
   - LAN IP
   - `:LAN:VISA?` 返回值
   - 固件版本

### 阶段完成标准

- 能从 PC 成功读到 `*IDN?`。
- 能确认设备型号为 `DHO924S`。

---

## 阶段 1：建立项目骨架

### 步骤 1.1：初始化 Python 项目

创建：

```text
pyproject.toml
requirements.txt
README.md
src/dho_capture/
tests/
examples/
```

### 步骤 1.2：定义配置模型

配置文件 `config.toml` 示例：

```toml
[connection]
mode = "auto"
resource = ""
ip = ""
timeout_ms = 10000

[trigger]
type = "EDGE"
source = "CHANnel1"
slope = "POSitive"
level = 1.0
sweep = "SINGle"
poll_interval_ms = 50
timeout_ms = 10000

[capture]
format = "PNG"
output_dir = "captures"
filename_pattern = "dho924s_{seq:06d}.png"

[record_screen]
interval_ms = 200
duration_s = 10
wait_trigger = false

[record_waveform]
frames = 100
interval = 0.01
enable = true

[waveform]
channel = "CHANnel1"
mode = "NORMal"
format = "WORD"

[http]
enable = true
host = "127.0.0.1"
port = 8765
api_key = ""              # 非空时启用 Bearer Token 鉴权
cors_origins = []         # 仅 Vite 开发模式需要，生产同源部署不需要
task_ttl_s = 3600         # 已完成任务记录保留时间
output_root = "captures"  # 对外下载根目录，禁止越界访问

[webui]
enable = true
route = "/"
dev_port = 5173

[serial]
enable = false
port = "COM3"
baudrate = 115200
bytesize = 8
parity = "N"
stopbits = 1
log_dir = "logs/serial"
buffer_lines = 2000

[[serial.rules]]
name = "error_keyword"
match = "contains"
pattern = "ERROR|FAULT"
action = "capture"
enabled = true
cooldown_ms = 2000

[[serial.rules]]
name = "test_done"
match = "regex"
pattern = "TEST\\s+DONE\\s+(\\d+)"
action = "trigger_capture"
enabled = true
cooldown_ms = 5000

[[serial.rules]]
name = "long_run"
match = "contains"
pattern = "START_RECORD"
action = "record_screen"
enabled = false
cooldown_ms = 10000

[serial.rules.params]
record_duration_s = 10
record_interval_ms = 200
```

### 步骤 1.3：定义核心异常

在 `errors.py` 中定义：

```text
ScopeNotConnectedError
ScopeTimeoutError
TriggerTimeoutError
ScreenshotParseError
WaveformParseError
UnsupportedModelError
```

### 阶段完成标准

- 项目可安装。
- 配置文件可加载。
- 异常类型完整。

---

## 阶段 2：实现通信传输层

### 步骤 2.1：实现 `transport.py`

设计接口：

```python
class ScopeTransport:
    def connect(self, resource: str) -> None: ...
    def write(self, cmd: str) -> None: ...
    def query(self, cmd: str) -> str: ...
    def query_binary(self, cmd: str) -> bytes: ...
    def close(self) -> None: ...
```

### 步骤 2.2：支持三种连接方式

1. 自动检测：
   - 优先 USB TMC。
   - 找不到 USB 时尝试 LAN。

2. USB：
   - PyVISA 资源示例：

```text
USB::0x1AB1::0x044C::SERIAL::INSTR
```

3. LAN：
   - PyVISA 资源示例：

```text
TCPIP::192.168.1.100::INSTR
TCPIP::192.168.1.100::5025::SOCKET
```

4. VXI-11 备选：
   - 使用 `python-vxi11` 直接按 IP 连接。

### 步骤 2.3：实现设备识别

发送：

```scpi
*IDN?
```

校验 manufacturer 和 model。

如果不是 `DHO924S`，给出明确提示，避免误操作其他设备。

### 阶段完成标准

- `dho-capture probe` 能输出连接方式和 IDN。
- USB 和 LAN 两种方式至少各验证一次。

---

## 阶段 3：实现截图获取

### 步骤 3.1：发送截图命令

```scpi
:DISPlay:DATA? PNG
```

可选格式：

```text
BMP | PNG | JPG
```

默认格式是 `BMP`，工具建议默认使用 `PNG`。

### 步骤 3.2：解析 TMC/IEEE 488.2 数据块

返回结构：

```text
#NXXXXXX + 二进制图片数据 + 结束符
```

示例：

```text
#9000387356
```

解析规则：

1. 读取 `#`。
2. 读取下一位数字 `N`。
3. 读取 `N` 位 ASCII 长度。
4. 按长度读取二进制数据。
5. 忽略结尾换行符。

### 步骤 3.3：保存文件

1. 输出到 `captures/`。
2. 文件名使用递增编号。
3. 写入 `manifest.json`，记录：
   - 时间戳
   - 文件名
   - 触发状态
   - 设备 IDN
   - 截图格式

### 阶段完成标准

- `dho-capture capture --format PNG` 生成可打开的 PNG。
- PNG 分辨率应为 1024x600 量级。
- `manifest.json` 内容正确。

---

## 阶段 4：实现 Trigger 控制

### 步骤 4.1：配置边沿触发

基础命令：

```scpi
:TRIGger:MODE EDGE
:TRIGger:EDGE:SOURce CHANnel1
:TRIGger:EDGE:SLOPe POSitive
:TRIGger:EDGE:LEVel 1.0
:TRIGger:SWEep SINGle
```

可选触发模式：

```text
AUTO | NORMal | SINGle
```

### 步骤 4.2：实现运行控制

```scpi
:RUN
:STOP
:SINGle
:TFORce
```

说明：

- `:SINGle` 等同于设置单次触发。
- `:TFORce` 仅适用于 normal 和 single 模式。
- 录制模式开启时，`:SINGle` 无效。

### 步骤 4.3：实现触发等待

轮询：

```scpi
:TRIGger:STATus?
```

返回值：

```text
TD | WAIT | RUN | AUTO | STOP
```

判定逻辑：

1. `TD`：已触发，立即截图。
2. `WAIT`：继续等待。
3. `RUN`：继续等待。
4. `AUTO`：继续等待或提示当前不是单次模式。
5. `STOP`：停止并报错。
6. 超时后抛出 `TriggerTimeoutError`。

### 阶段完成标准

- `dho-capture capture --trigger` 只在触发后截图。
- 超时场景有清晰错误。
- 强制触发模式可用。

---

## 阶段 5：实现 PC 端截图录制

### 步骤 5.1：实现循环截图

参数：

```text
--interval-ms 200
--duration-s 10
--wait-trigger false
--output-dir captures/session_001
```

逻辑：

1. 创建会话目录。
2. 若开启 `--wait-trigger`，每次截图前等待触发。
3. 循环发送 `:DISP:DATA? PNG`。
4. 按序号保存。
5. 写 `session.json`。

### 步骤 5.2：可选 MP4 编码

使用 opencv-python：

```text
frame_000001.png + frame_000002.png + ... -> recording.mp4
```

默认不启用，避免引入额外依赖。

### 步骤 5.3：限速和稳定性

1. 初始目标帧率设为 2~10 fps。
2. 每次截图后根据设备响应动态调整等待。
3. 不使用多线程并发发送 SCPI，避免仪器命令交错。
4. 超时自动停止并记录失败帧。

### 阶段完成标准

- 连续录制 10 秒不中断。
- 文件名连续。
- 图片可打开。
- 触发门控模式下，只在触发后产生截图。

---

## 阶段 6：实现示波器内部波形录制

### 步骤 6.1：启用录制

```scpi
:RECord:WRECord:ENABle ON
```

兼容旧命令：

```scpi
:RECord:ENABle ON
```

### 步骤 6.2：配置参数

```scpi
:RECord:WRECord:FINTerval 0.01
:RECord:WRECord:FRAMes 100
```

查询最大帧数：

```scpi
:RECord:WRECord:FMAX?
```

最大帧数由当前存储深度决定。

### 步骤 6.3：启动和停止

```scpi
:RECord:WRECord:OPERate RUN
:RECord:WRECord:OPERate STOP
```

兼容旧命令：

```scpi
:RECord:STARt ON
:RECord:STARt OFF
```

### 步骤 6.4：回放控制，可选

```scpi
:RECord:WREPlay:FCURrent <frame>
:RECord:WREPlay:FSTart <frame>
:RECord:WREPlay:FEND <frame>
:RECord:WREPlay:MODE <mode>
:RECord:WREPlay:OPERate <operate>
:RECord:PLAY
:RECord:WREPlay:NEXT
:RECord:WREPlay:BACK
```

### 阶段完成标准

- 能启用/关闭录制。
- 能设置帧间隔和帧数。
- 能查询最大帧数。
- 能启动和停止录制。

---

## 阶段 7：实现波形数据读取与导出

### 步骤 7.1：配置读取参数

```scpi
:WAVeform:SOURce CHANnel1
:WAVeform:MODE NORMal
:WAVeform:FORMat WORD
:WAVeform:POINts 1000
```

读取屏幕波形：

```scpi
:WAVeform:DATA?
```

读取内部存储器：

```scpi
:STOP
:WAVeform:SOURce CHANnel1
:WAVeform:MODE RAW
:WAVeform:FORMat WORD
:WAVeform:DATA?
```

### 步骤 7.2：解析前导码

```scpi
:WAVeform:PREamble?
```

返回 10 个参数：

```text
format,type,points,count,xincrement,xorigin,xreference,yincrement,yorigin,yreference
```

### 步骤 7.3：换算电压

WORD/BYTE 格式：

```text
voltage = (raw - YORigin - YREFerence) * YINCrement
```

时间：

```text
time = XORigin + n * XINCrement
```

### 步骤 7.4：导出 CSV

CSV 列：

```text
index,time_s,raw,voltage_v
```

### 阶段完成标准

- 能导出 CH1~CH4 波形。
- WORD 模式保留 12-bit 精度。
- CSV 与示波器手动导出数据趋势一致。

---

## 阶段 8：实现 CLI

### 命令设计

```text
dho-capture probe
dho-capture capture --format PNG --output out.png
dho-capture capture --trigger --output out.png
dho-capture record-screen --duration 10 --interval-ms 200
dho-capture record-waveform --frames 100 --interval 0.01
dho-capture waveform --channel CHANnel1 --format WORD --output ch1.csv
dho-capture serve --host 127.0.0.1 --port 8765
dho-capture serial-rules list
dho-capture serial-rules reload
```

### 通用参数

```text
--config examples/config.toml
--resource USB::0x1AB1::0x044C::SERIAL::INSTR
--ip 192.168.1.100
--timeout-ms 10000
--no-webui          # serve 时不挂载 Web 界面
--serial-port COM3  # 覆盖串口配置
--verbose
```

### 阶段完成标准

- 每个子命令都有帮助信息。
- 错误信息直接可读。
- 成功时输出 JSON 摘要，便于脚本调用。
- `serve` 与 `serial-rules` 本阶段只完成命令骨架和帮助信息，实际功能分别依赖阶段 9 和阶段 11。

---

## 阶段 9：实现 HTTP Server 接口

### 步骤 9.1：设计原则

1. 本地优先：默认只监听 `127.0.0.1`，需要局域网访问时显式配置 `host`。
2. 长任务异步化：触发等待和录屏是秒级到分钟级操作，不阻塞 HTTP 请求。
3. 单一设备锁：示波器是独占资源，同一时刻只允许一个采集任务运行。
4. 可观测：任务有 ID、状态、进度和日志，可通过接口查询或订阅。
5. 结果可下载：截图和录制文件通过 HTTP 直接下载，不需要访问本地目录。

### 步骤 9.2：HTTP 配置

完整配置见步骤 1.2 的 `[http]` 段，关键字段说明：

```text
host          监听地址，默认 127.0.0.1，局域网访问需显式修改
api_key       非空时启用 Bearer Token 鉴权
task_ttl_s    已完成任务记录保留时间，超时自动清理记录（不删文件）
output_root   对外下载的根目录，接口访问不得越界
```

启动方式：

```text
dho-capture serve --host 127.0.0.1 --port 8765
```

服务启动时完成设备连接和 `*IDN?` 校验；连接失败也能启动，但采集接口返回 `503`，错误码为 `ScopeNotConnected`。

### 步骤 9.3：REST 端点清单

| 方法 | 路径 | 用途 | 同步/异步 |
|---|---|---|---|
| GET | `/health` | 健康检查 | 同步 |
| GET | `/api/v1/scope` | 设备信息与连接状态 | 同步 |
| POST | `/api/v1/capture` | 立即截图，返回图片或任务 ID | 可配置 |
| GET | `/api/v1/capture/preview` | 立即返回当前屏幕 PNG，供 `<img>` 预览 | 流式 |
| POST | `/api/v1/trigger/config` | 配置触发参数 | 同步 |
| POST | `/api/v1/trigger/fire` | 强制触发 `:TFORce` | 同步 |
| POST | `/api/v1/trigger/wait` | 等待触发后截图 | 异步任务 |
| POST | `/api/v1/record/screen/start` | 启动录屏 | 异步任务 |
| POST | `/api/v1/record/screen/stop` | 停止录屏 | 同步 |
| POST | `/api/v1/record/waveform/start` | 启动示波器内部波形录制 | 同步 |
| POST | `/api/v1/record/waveform/stop` | 停止波形录制 | 同步 |
| GET | `/api/v1/tasks` | 任务列表，支持 `?active=true` 过滤 | 同步 |
| POST | `/api/v1/tasks/{task_id}/cancel` | 取消排队或运行中的任务 | 同步 |
| GET | `/api/v1/tasks/{task_id}` | 查询任务状态和进度 | 同步 |
| GET | `/api/v1/tasks/{task_id}/events` | SSE 订阅任务进度 | 流式 |
| POST | `/api/v1/waveform/export` | 导出波形 CSV，可选 | 异步任务 |
| GET | `/api/v1/files` | 列出可下载文件 | 同步 |
| GET | `/api/v1/files/{name}` | 下载截图或录屏文件 | 流式 |
| DELETE | `/api/v1/files/{name}` | 删除指定文件 | 同步 |

### 步骤 9.4：核心接口定义

#### 9.4.1 触发后截图

```http
POST /api/v1/trigger/wait
Content-Type: application/json
```

请求体：

```json
{
  "trigger": {
    "mode": "EDGE",
    "source": "CHANnel1",
    "slope": "POSitive",
    "level": 1.0,
    "sweep": "SINGle"
  },
  "format": "PNG",
  "timeout_ms": 10000,
  "filename": "trigger_001.png"
}
```

响应：

```json
{
  "task_id": "tsk_20261208_154629_001",
  "status": "queued",
  "poll_url": "/api/v1/tasks/tsk_20261208_154629_001"
}
```

任务完成后查询返回：

```json
{
  "task_id": "tsk_20261208_154629_001",
  "status": "succeeded",
  "progress": 100,
  "result": {
    "file": "trigger_001.png",
    "download_url": "/api/v1/files/trigger_001.png",
    "trigger_status": "TD",
    "saved_at": "2026-12-08T15:46:31+08:00"
  }
}
```

#### 9.4.2 启动录屏

```http
POST /api/v1/record/screen/start
```

请求体：

```json
{
  "interval_ms": 200,
  "duration_s": 10,
  "wait_trigger": false,
  "format": "PNG",
  "session": "session_001"
}
```

响应：

```json
{
  "task_id": "tsk_20261208_154630_002",
  "status": "running",
  "session": "session_001"
}
```

录屏期间可通过 `GET /api/v1/tasks/{task_id}` 查询已录制帧数；通过 `POST /api/v1/record/screen/stop` 提前停止。

#### 9.4.3 立即截图

```http
POST /api/v1/capture
```

请求体：

```json
{ "format": "PNG", "inline": false }
```

- `inline = true`：直接在 HTTP 响应中返回 `image/png` 二进制，适合前端预览。
- `inline = false`：后台保存文件，返回 `download_url`。

#### 9.4.4 强制触发

```http
POST /api/v1/trigger/fire
```

响应：

```json
{ "ok": true, "command": ":TFORce", "scope_status": "RUN" }
```

#### 9.4.5 配置触发

```http
POST /api/v1/trigger/config
```

请求体：

```json
{
  "mode": "EDGE",
  "source": "CHANnel1",
  "slope": "POSitive",
  "level": 1.0,
  "sweep": "SINGle"
}
```

响应：

```json
{ "ok": true }
```

#### 9.4.6 停止录屏

```http
POST /api/v1/record/screen/stop
```

请求体：

```json
{ "task_id": "tsk_20261208_154630_002" }
```

`task_id` 可省略，省略时停止当前运行中的录屏任务。响应：

```json
{ "ok": true, "frames": 37, "session": "session_001" }
```

### 步骤 9.5：任务状态机

```text
queued -> running -> succeeded
                 -> failed
                 -> cancelled
```

`cancelled` 仅由 `POST /api/v1/tasks/{task_id}/cancel` 触发：排队任务直接移除，运行中任务通过停止事件中断后收尾。

任务记录字段：

```text
task_id, kind, status, progress, created_at, started_at, finished_at,
request, result, error, log[]
```

持久化到 `captures/tasks.json`，服务重启后加载未完成任务并标记为 `failed`，避免残留 `running` 状态。

### 步骤 9.6：并发与资源控制

1. 使用 `asyncio.Lock` 保证同一时刻只有一个任务操作示波器。
2. 新任务到达时若锁被占用：
   - 默认返回 `409 ScopeBusy`，响应中带当前 `task_id`。
   - 可选 `queue = true` 进入 FIFO 队列。
3. 同步接口（配置、强制触发、停止）也要获取同一把锁，避免与录制命令交错。
4. SCPI 通信放在独立线程或线程池执行，不在事件循环里做阻塞 I/O。
5. 录屏任务通过 `asyncio.sleep` 控制间隔，不忙等。
6. 停止信号使用 `asyncio.Event`，保证 `stop` 接口能及时中断循环。
7. `queue = true` 进入队列的任务同样可被 cancel 接口取消。

### 步骤 9.7：进度推送

提供 SSE 端点：

```text
GET /api/v1/tasks/{task_id}/events
Content-Type: text/event-stream
```

事件示例：

```text
event: progress
data: {"task_id":"tsk_...","status":"running","progress":30,"frames":3}

event: completed
data: {"task_id":"tsk_...","status":"succeeded","file":"session_001/frame_000030.png"}
```

前端可用于实时显示录屏帧数和触发等待状态，无需轮询。

### 步骤 9.8：文件下载与安全

1. `output_root` 之外的路径一律拒绝，防止目录穿越。
2. 文件名只允许字母、数字、下划线、连字符和点，禁止 `..` 和路径分隔符。
3. 下载接口使用 `FileResponse`，支持断点续传。
4. `DELETE /api/v1/files/{name}` 只删除 `output_root` 内的文件。
5. 命中 `task_ttl_s` 的任务记录自动清理，但默认不删除文件。

### 步骤 9.9：鉴权与错误

1. `api_key` 为空时不鉴权，适合本机使用。
2. 非空时所有 `/api/v1/*` 接口要求 `Authorization: Bearer <api_key>`。
3. `/health` 不需要鉴权。
4. 统一错误格式：

```json
{
  "error": {
    "code": "TRIGGER_TIMEOUT",
    "message": "Trigger wait exceeded 10000 ms",
    "task_id": "tsk_..."
  }
}
```

错误码：

```text
ScopeNotConnected, ScopeBusy, InvalidRequest, TriggerTimeout,
CaptureFailed, FileNotFound, Unauthorized, InternalError
```

### 阶段完成标准

- `dho-capture serve` 启动后 `/health` 返回 200。
- `/docs` 能看到完整 OpenAPI 文档。
- 触发截图和录屏都通过 HTTP 成功发起，并拿到文件。
- 任务状态、进度和 SSE 推送可用。
- 并发第二个任务返回 `409 ScopeBusy`。
- 无硬件时使用 Mock Server 能跑通全部接口。

---

## 阶段 10：实现 Web 控制界面

### 步骤 10.1：设计原则

1. 界面与 HTTP Server 共用同一套 API，不另开私有协议。
2. 单页应用，启动服务后浏览器访问 `http://127.0.0.1:8765/` 即可使用。
3. 所有写操作二次确认，避免误触发或误删除。
4. 长任务不阻塞界面，通过 SSE/WebSocket 实时刷新。
5. 界面响应式，桌面上分栏，窄屏下自动堆叠。

### 步骤 10.2：页面结构

| 视图 | 功能 |
|---|---|
| `Dashboard.vue` | 设备状态、连接信息、最近任务、实时截图预览 |
| `TriggerPanel.vue` | 触发类型/信源/电平/边沿配置，单次触发、强制触发、等待触发截图 |
| `ScreenRecorder.vue` | 录屏参数、开始/停止、实时帧数、结果预览 |
| `SerialLog.vue` | 串口日志实时滚动、关键字高亮、启停监听 |
| `RuleEditor.vue` | 捕获条件与联动动作的配置、启停、测试匹配 |
| `FileManager.vue` | 文件列表、预览、下载、删除 |

### 步骤 10.3：界面与 API 映射

| 界面操作 | 调用接口 |
|---|---|
| 加载设备状态 | `GET /api/v1/scope` |
| 实时屏幕预览 | `GET /api/v1/capture/preview` |
| 立即截图 | `POST /api/v1/capture` |
| 配置触发 | `POST /api/v1/trigger/config` |
| 强制触发 | `POST /api/v1/trigger/fire` |
| 等待触发截图 | `POST /api/v1/trigger/wait` |
| 开始/停止录屏 | `/api/v1/record/screen/start|stop` |
| 任务进度 | `GET /api/v1/tasks/{id}` + SSE |
| 文件管理 | `/api/v1/files` 系列 |
| 串口日志流 | `WS /api/v1/serial/stream` |
| 规则管理 | `/api/v1/serial/rules` 系列 |

### 步骤 10.4：实时预览与进度

1. 截图预览使用 `GET /api/v1/capture/preview` 返回的 `image/png`，直接放进 `<img>`；需要保存文件时走 `POST /api/v1/capture`。
2. 任务进度订阅 `GET /api/v1/tasks/{id}/events`，更新进度条和帧计数。
3. 界面定时轮询 `GET /api/v1/tasks?active=true`，恢复刷新后丢失的任务。
4. WebSocket 断线自动重连，重连后重新拉取最近 100 条日志。

### 步骤 10.5：构建与托管

1. 开发期：`npm run dev`，Vite 运行在 5173，配置代理指向 8765。
2. 构建：`npm run build` 生成 `webui/dist/`。
3. FastAPI 用 `StaticFiles` 挂载 `/`，并保留 `/api` 和 `/docs` 路由优先级。
4. 无 `dist/` 时返回提示页，不影响 API 独立使用。

### 步骤 10.6：交互细节

1. 触发配置表单校验电平范围，非法值前端先拦截。
2. 录屏开始按钮显示预计帧数和磁盘占用。
3. 删除文件弹出确认框，明确文件名。
4. 所有接口错误统一弹 toast，展示 `error.code` 和 `error.message`。
5. 支持深色模式，跟随系统主题。

### 阶段完成标准

- 浏览器打开根路径能看到完整控制界面。
- 界面可完成连接检查、触发截图、录屏、下载全流程。
- 任务进度和串口日志实时刷新。
- 构建产物可由 FastAPI 独立托管，不依赖 Vite 开发服务器。

---

## 阶段 11：串口日志捕获与联动

说明：串口监听对象是**被测设备**的 UART 输出（经 USB-TTL 转换器接入 PC），不是示波器本身；示波器只通过 USB TMC / LAN 控制。

### 步骤 11.1：串口连接

串口参数见步骤 1.2 的 `[serial]` 段。

1. 使用 `pyserial` 打开串口，参数全部可配置。
2. 支持热插拔检测：串口断开后按固定间隔重连。
3. 读取放在独立线程，按行解析，兼容 `\r\n` 和 `\n`。
4. 非 UTF-8 字节按 `replace` 解码，避免程序崩溃。

### 步骤 11.2：日志缓冲与落盘

1. 内存中保留最近 `buffer_lines` 行，使用环形缓冲。
2. 每行带时间戳和来源端口，写入 `logs/serial/YYYYMMDD.log`。
3. 按天滚动，超过配置大小可自动分片。
4. 缓冲内容通过 WebSocket 推送给界面。

### 步骤 11.3：捕获条件规则

匹配类型：

| match | 说明 |
|---|---|
| `contains` | 日志行包含任一关键字，支持 `\|` 分隔 |
| `regex` | 正则匹配，捕获组可作为动作参数 |
| `equals` | 整行完全相等 |
| `startswith` | 行首匹配 |
| `threshold` | 用正则从日志提取数字，按 `params` 中的 `op` 和 `value` 比较 |

规则字段：

```text
name, match, pattern, action, enabled, cooldown_ms, params{}
```

`threshold` 的 `params` 示例：

```json
{ "op": ">", "value": 80 }
```

1. 每条规则绑定一个动作；需要多个动作时配置多条规则，按声明顺序求值。
2. `enabled = false` 的规则跳过。
3. 提供“测试匹配”接口，用样例日志验证规则，不触发真实动作。

### 步骤 11.4：联动动作

| action | 行为 |
|---|---|
| `capture` | 立即截图 |
| `trigger_capture` | 配置触发、等待触发后截图 |
| `record_screen` | 启动录屏，持续 `record_duration_s` |
| `record_waveform` | 启动示波器内部波形录制 |
| `webhook` | 向指定 HTTP 地址推送命中事件，可选 |

动作参数示例：

```json
{
  "action": "trigger_capture",
  "params": {
    "format": "PNG",
    "timeout_ms": 10000,
    "filename_template": "serial_{match1}_{ts}.png"
  }
}
```

`filename_template` 支持：

```text
{ts}        时间戳
{match1}    正则第一个捕获组
{rule}      规则名
{seq}       递增序号
```

### 步骤 11.5：冷却与去重

1. 每条规则有独立 `cooldown_ms`，冷却期内重复命中不触发。
2. 相同日志行连续出现可配置去重窗口。
3. 命中事件写入 `captures/trigger_events.jsonl`（与任务记录同在 `output_root` 下），记录规则名、原文、动作、任务 ID。
4. 规则触发的任务同样受示波器全局锁约束；设备忙时记录 `scope_busy` 事件，不排队。

### 步骤 11.6：HTTP 与 WebSocket 接口

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/v1/serial/status` | 串口连接状态与统计 |
| PUT | `/api/v1/serial/config` | 更新串口参数并重连 |
| GET | `/api/v1/serial/rules` | 列出规则 |
| POST | `/api/v1/serial/rules` | 新建规则 |
| PUT | `/api/v1/serial/rules/{name}` | 更新规则 |
| DELETE | `/api/v1/serial/rules/{name}` | 删除规则 |
| POST | `/api/v1/serial/rules/test` | 用样例日志测试规则 |
| GET | `/api/v1/serial/logs` | 查询历史日志，支持关键字过滤 |
| WS | `/api/v1/serial/stream` | 实时推送日志与规则命中事件 |
| GET | `/api/v1/serial/events` | 查询命中事件记录 |

WebSocket 消息示例：

```json
{"type":"log","ts":"2026-12-08T15:52:32+08:00","line":"TEST DONE 42"}

{"type":"hit","rule":"test_done","line":"TEST DONE 42","task_id":"tsk_...","action":"trigger_capture"}
```

### 步骤 11.7：与采集任务的协调

1. 串口规则引擎和手动操作共用同一个 `asyncio.Lock`。
2. 规则命中后通过任务管理器创建任务，不直接调用示波器 API。
3. 界面上可一键暂停全部规则，便于手动调试。
4. 串口监听失败不影响 HTTP Server 和采集功能。

### 阶段完成标准

- 串口日志能在界面实时显示并保存文件。
- 关键字和正则规则能正确命中。
- 命中后成功触发截图或录屏，并生成可下载文件。
- 冷却期和去重生效。
- 串口断开后能自动重连。

---

## 阶段 12：测试与验证

### 步骤 12.1：单元测试

1. TMC 头解析：
   - `#9000387356`
   - 长度位数为 1~9 的情况
   - 错误头部
   - 截断数据

2. 配置加载：
   - 默认配置
   - 自定义配置
   - 非法字段

3. 触发状态机：
   - `WAIT -> TD`
   - `RUN -> TD`
   - 超时
   - `STOP`

4. 波形换算：
   - BYTE
   - WORD
   - preamble 解析

5. 规则引擎：
   - contains / regex / threshold 匹配
   - 冷却期拦截
   - `filename_template` 渲染
   - 非法规则报错

### 步骤 12.2：模拟仪器测试

实现一个最小 TCP SCPI Mock Server，支持：

```text
*IDN?
:RUN
:STOP
:SINGle
:TFORce
:TRIGger:MODE
:TRIGger:STATus?
:DISPlay:DATA? PNG
:WAVeform:PREamble?
:WAVeform:DATA?
:RECord:WRECord:ENABle
:RECord:WRECord:OPERate
```

用途：无硬件时验证流程和解析逻辑。

### 步骤 12.3：HTTP 接口测试

使用 `httpx.AsyncClient` 配合 Mock Server：

1. `/health` 返回 200。
2. 触发截图任务从 `queued` 到 `succeeded`。
3. 录屏任务能查询进度并提前停止。
4. 并发第二个任务返回 409。
5. SSE 收到 `progress` 和 `completed` 事件。
6. 文件下载返回正确二进制内容。
7. 目录穿越请求被拒绝。
8. 启用 `api_key` 后未鉴权请求返回 401。

### 步骤 12.4：Web 界面与串口联动测试

1. 浏览器完成一次触发截图和一次录屏。
2. 界面任务进度与 SSE 数据一致。
3. WebSocket 日志实时显示，断线后自动重连。
4. 关键字规则命中后生成截图任务。
5. 正则捕获组正确写入文件名。
6. 冷却期内重复日志不重复触发。
7. 串口断开后自动重连，界面状态更新。
8. 规则暂停后不再触发新任务。

### 步骤 12.5：真实设备测试清单

1. USB 连接测试。
2. LAN 连接测试。
3. Web Control 交叉验证。
4. 单次触发截图。
5. 连续截图录制。
6. 强制触发。
7. 波形录制启动/停止。
8. 波形导出。
9. 长时间稳定性测试，至少 10 分钟。

### 阶段完成标准

- 单元测试全部通过。
- HTTP 接口测试全部通过。
- Web 界面与串口联动测试全部通过。
- 真实设备完成 8 项以上验证。
- 无未处理异常。

---

## 阶段 13：文档与交付

### 步骤 13.1：编写 README

包含：

1. 功能说明。
2. 支持型号。
3. USB 连接步骤。
4. LAN 连接步骤。
5. 安装依赖。
6. 命令示例。
7. HTTP 接口与 curl 调用示例。
8. Web 控制界面使用说明。
9. 串口日志与规则配置示例。
10. 故障排查。

### 步骤 13.2：编写故障排查表

| 现象 | 可能原因 | 处理 |
|---|---|---|
| 找不到 USB 设备 | 驱动不对 | 安装 WinUSB |
| LAN 连接超时 | IP/防火墙错误 | 检查 IP、端口、防火墙 |
| 截图为空 | 数据块解析错误 | 检查 TMC 头 |
| 触发超时 | 电平/信源错误 | 检查触发设置 |
| `:SINGle` 无效 | 录制模式开启 | 关闭录制 |
| WORD 数据异常 | 字节序错误 | 按小端解析 |
| Web 界面打不开 | `dist/` 未构建 | 执行 `npm run build`，或检查 `--no-webui` |
| 串口打不开 | 端口占用或参数错误 | 关闭占用程序，核对 COM 口和波特率 |
| 规则不触发 | 匹配模式或正则写错 | 用规则测试接口验证样例日志 |
| 规则命中但无任务 | 示波器忙 | 查看 `scope_busy` 事件，等待后重试 |

### 步骤 13.3：可选打包

Windows 下：

```text
pyinstaller -F -n dho-capture src/dho_capture/__main__.py
```

### 阶段完成标准

- README 可独立指导新用户完成首次截图。
- 输出目录结构清晰。
- 打包版本可运行，若选择打包。

---

## 5. 关键 SCPI 命令速查

| 功能 | 命令 |
|---|---|
| 设备识别 | `*IDN?` |
| 查询 VISA 地址 | `:LAN:VISA? [USB|LXI|SOCKet]` |
| 截图 | `:DISPlay:DATA? PNG` |
| 设置触发类型 | `:TRIGger:MODE EDGE` |
| 设置触发源 | `:TRIGger:EDGE:SOURce CHANnel1` |
| 设置边沿 | `:TRIGger:EDGE:SLOPe POSitive` |
| 设置电平 | `:TRIGger:EDGE:LEVel 1.0` |
| 设置单次触发 | `:TRIGger:SWEep SINGle` |
| 查询触发状态 | `:TRIGger:STATus?` |
| 强制触发 | `:TFORce` |
| 运行 | `:RUN` |
| 停止 | `:STOP` |
| 单次 | `:SINGle` |
| 启用录制 | `:RECord:WRECord:ENABle ON` |
| 设置帧间隔 | `:RECord:WRECord:FINTerval <interval>` |
| 设置帧数 | `:RECord:WRECord:FRAMes <frames>` |
| 查询最大帧数 | `:RECord:WRECord:FMAX?` |
| 启动录制 | `:RECord:WRECord:OPERate RUN` |
| 停止录制 | `:RECord:WRECord:OPERate STOP` |
| 波形源 | `:WAVeform:SOURce CHANnel1` |
| 波形模式 | `:WAVeform:MODE NORMal` |
| 波形格式 | `:WAVeform:FORMat WORD` |
| 波形数据 | `:WAVeform:DATA?` |
| 前导码 | `:WAVeform:PREamble?` |

---

## 6. 验收标准

工具完成后，以下命令必须可用：

```bash
dho-capture probe
dho-capture capture --format PNG --output out.png
dho-capture capture --trigger --output triggered.png
dho-capture record-screen --duration 10 --interval-ms 200
dho-capture record-waveform --frames 100 --interval 0.01
dho-capture waveform --channel CHANnel1 --format WORD --output ch1.csv
dho-capture serve --host 127.0.0.1 --port 8765
```

HTTP 接口验收：

```bash
curl http://127.0.0.1:8765/health
curl -X POST http://127.0.0.1:8765/api/v1/trigger/wait \
  -H "Content-Type: application/json" \
  -d '{"format":"PNG","timeout_ms":10000}'
curl -X POST http://127.0.0.1:8765/api/v1/record/screen/start \
  -H "Content-Type: application/json" \
  -d '{"interval_ms":200,"duration_s":10}'
curl http://127.0.0.1:8765/api/v1/serial/status
curl http://127.0.0.1:8765/api/v1/serial/rules
```

Web 与串口联动验收：

1. 浏览器打开 `http://127.0.0.1:8765/` 显示控制界面。
2. 在界面完成一次触发截图并下载文件。
3. 在界面启动录屏，进度条实时更新。
4. 串口输出测试日志后，规则命中并生成截图任务。

验收结果要求：

1. USB 和 LAN 至少各能连通一次。
2. 截图文件可被系统图片查看器打开。
3. 触发截图只在触发后生成。
4. 截图录制文件编号连续。
5. 波形录制可启动、查询和停止。
6. WORD 模式波形导出保留 12-bit 信息。
7. 所有超时和解析错误都有明确错误信息。
8. 不依赖 PulseView 或 libsigrok 修改。
9. HTTP Server 可通过接口完成触发截图和录屏，并下载结果文件。
10. 并发采集被正确拒绝，任务状态和进度可查询。
11. Web 界面覆盖触发、录屏、日志和文件管理主要操作。
12. 串口日志可按条件命中并自动触发截图或录屏，冷却期生效。

---

## 7. 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| Windows USB TMC 驱动异常 | 无法枚举 USB | 用 Zadig 安装 WinUSB，保留 LAN 路线 |
| PyVISA 后端缺失 | 无法通信 | 安装 `pyvisa-py`，必要时安装 NI-VISA |
| LAN 防火墙拦截 | 连接超时 | 检查 IP、端口、防火墙；优先用 Web Control 验证 |
| TMC 数据块解析错误 | 图片损坏 | 单独写解析器单测，支持 IEEE 488.2 头 |
| 触发等待过早超时 | 截不到目标波形 | 电平/信源检查，超时可配置 |
| 截图录制帧率过高 | 仪器响应失败 | 默认 200 ms 间隔，失败帧记录 |
| 录制模式与 `:SINGle` 冲突 | 单次触发无效 | 截图前关闭 `:RECord:WRECord:ENABle` |
| 12-bit 被降级 | 精度丢失 | 波形导出默认 WORD，不用 BYTE |
| 字节序错误 | 波形数值异常 | DHO 数据按小端解析，单测覆盖 |
| HTTP 并发请求冲突 | SCPI 命令交错、数据错乱 | 全局 asyncio.Lock，冲突返回 409 |
| 录屏任务阻塞事件循环 | 接口超时 | SCPI 放线程池，间隔用 asyncio.sleep |
| 文件下载目录穿越 | 本地文件泄露 | 限定 output_root，白名单文件名 |
| HTTP 端口暴露到局域网 | 未授权控制设备 | 默认 127.0.0.1，可选 api_key |
| Web 构建产物缺失 | 界面 404 | 启动时检测 `dist/`，给提示页并保证 API 可用 |
| 串口日志误触发 | 产生大量无效截图 | 默认禁用规则，冷却期 + 去重 + 规则开关 |
| 串口线程阻塞读取 | 日志丢失 | 独立线程 + 环形缓冲，超时重连 |
| 规则动作与手动操作冲突 | 任务交错 | 共用全局锁，忙时记录事件不排队 |

---

## 8. 参考资料

1. RIGOL DHO800/DHO900 Programming Guide  
   https://www.rigol.com/dam/global/downloads/brochures/en/program-guide/oscilloscopes/DHO800900_ProgrammingGuide_EN.pdf

2. DHO924 截图脚本  
   https://github.com/rdpoor/rigol-grab/blob/master/dho924-grab.py

3. DHO900 USB PID 与 `:DISP:DATA? PNG` 实测讨论  
   https://github.com/rdpoor/rigol-grab/issues/11

4. VXI-11 截图脚本  
   https://github.com/pavel8tribunsky/tools/blob/main/ate/rigol_dho924_control_vxi11.py

5. libsigrok 当前 Rigol DS 驱动，仅作为后续路线 2 参考  
   https://github.com/sigrokproject/libsigrok/tree/master/src/hardware/rigol-ds
