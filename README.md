# DHO924S Remote Capture

在 PC 上控制 RIGOL DHO924S 示波器：截图、触发控制、录屏、机内波形录制，并通过本机  
HTTP 服务暴露成 REST 接口和一个网页控制台。通信支持 USB TMC 与 LAN Socket。

完整设计见 [doc/plan.md](doc/plan.md)；串口日志与波形/图片的证据链匹配见  
[doc/plan2.md](doc/plan2.md)（阶段 14–18 已实现）。

## 当前实现状态

| 能力                      | 命令                                                             | 状态                    |
| ----------------------- | -------------------------------------------------------------- | --------------------- |
| 设备枚举 / 识别               | `list-usb`、`probe`                                             | 可用，真机验证               |
| 截图（PNG/BMP/JPG）         | `capture`                                                      | 可用，真机验证               |
| 触发控制（配置/等待/强制）          | `trigger show\|set\|wait\|fire\|run\|stop`、`capture --trigger` | 可用，真机验证               |
| PC 端录屏                  | `record-screen`                                                | 可用，真机验证               |
| 示波器机内波形录制               | `record-waveform start\|stop\|show`                            | 可用，真机验证               |
| 本机 HTTP 服务 + 网页控制台      | `serve`                                                        | 可用，真机验证               |
| 波形数据读取与 CSV/JSON/TSV 落盘 | `serve` 网页「波形数据」页 / HTTP                                       | 可用，真机验证               |
| 外部停止 + 波形回溯浏览（光标读采样值）   | `POST /api/v1/external/stop`                                   | 可用，真机验证               |
| 串口规则联动 + 波形/图片证据链       | `serial-sync run` / Web 控制台                                    | 已实现（阶段 14–18）         |
| BUS 解码同源重建 / 离线复算 / 链校验 | `bus`、`align`、`serial-sync verify`                             | 已实现，对齐算法单测覆盖；真机需接 CH2 |
| LAN 连接                  | `--ip` / Web 连接面板                                              | 见「已知限制」               |

下文所有命令示例都在 DHO924S（固件 `00.01.04`，USB 连接）上实际跑通过。

## 环境要求

- Python 3.10+
- DHO924S 用 USB DEVICE 口或 LAN 连接
- Windows 上的 USB：安装 PyVISA + PyUSB + libusb（推荐），或把 USB DEVICE  
  接口用 Zadig 绑到 WinUSB 走零依赖原生通道

### USB 连不上时怎么查（`No USB TMC device found`）

按顺序做，**第 1 步就能区分"没插好"和"驱动问题"**：

1. **确认系统是否真的看到设备**（最常见的是根本没上线）：
   ```powershell
   Get-PnpDevice | Where-Object { $_.InstanceId -like "*VID_1AB1*" } |
     Select-Object Status, Class, FriendlyName, InstanceId
   ```
   `Status = OK` 才是正常在线；**`Status = Unknown` 表示设备记录存在但当前不在线**  
   —— 换 USB 线 / 换口 / 确认示波器已开机，先解决这一步，与驱动无关。
2. **确认插的是 USB DEVICE 口**（示波器背面标注 DEVICE，不是 HOST），  
   并插在电脑主板直连口而非无源 HUB。
3. **驱动**：零依赖原生通道需要把该 USB 接口用 Zadig 绑到 **WinUSB**；  
   或改用 pyvisa 路线（`pip install pyvisa pyvisa-py pyusb libusb-package`），  
   此时 `--mode auto` 会优先 PyVISA。
4. **独占**：关闭 RIGOL 官方上位机、串口助手、其他占用该设备的程序。

设备没在线时服务仍能启动（采集接口返回 503），网页控制台可以照常打开、  
配置连接参数、并离线浏览本机已保存的波形。

## 安装

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[test]"
```

USB 还需要装 PyVISA 的 USB 后端：

```bash
pip install pyvisa pyvisa-py pyusb libusb-package   # libusb-package 在 Windows 上自带 DLL
```

## 快速开始

```bash
# 列出 USB TMC 设备（不建立连接）
PYTHONPATH=src python -m dho_capture list-usb

# 读 *IDN? 确认设备
PYTHONPATH=src python -m dho_capture --mode usb probe

# 截一张图
PYTHONPATH=src python -m dho_capture --mode usb capture --format PNG --output shot.png
```

> **Windows PowerShell 注意**：`PYTHONPATH=src python ...` 是 bash 语法。PowerShell 里要先  
> `$env:PYTHONPATH="src"`，之后同终端内直接 `python -m dho_capture ...`。或者先  
> `pip install -e . --no-deps` 把包装进环境，就不用设 `PYTHONPATH`。

连接方式：

| mode             | 实现                             | 说明                  |
| ---------------- | ------------------------------ | ------------------- |
| `usb`            | PyVISA 优先，Windows 下回落原生 WinUSB | 原生通道零依赖             |
| `socket` / `lan` | 标准库 TCP SCPI 客户端               | 端口 5025，`--port` 可改 |
| `auto`           | USB → LAN socket               | USB 优先              |

## 截图文件放在哪

所有产物默认落在项目根的 `captures/` 目录（可用 `--output` 或配置里的  
`capture.output_dir` / `http.output_root` 改）。目录结构：

```text
captures/
├── manifest.json          # 单张截图的追加索引（数组，每截一张追加一条）
├── dho924s_000001.png     # capture 不带 --output 时的默认命名，序号自增
├── shot.png               # capture --output shot.png
├── http_shot.png          # HTTP POST /api/v1/capture 写入
├── rec_demo/              # 录屏会话（record-screen --session rec_demo）
│   ├── frame_000001.png
│   ├── frame_000002.png
│   ├── ...
│   └── session.json       # 会话参数、每帧字节数/触发状态/耗时
└── http_rec/              # HTTP 启动的录屏会话，结构同上
```

规则：

1. **单张截图**写进 `output_dir` 根目录，文件名取 `--filename`；不指定则按  
   `dho924s_{序号:06d}.png` 自增，同时往 `manifest.json` 追加一条记录  
   （`file`/`format`/`trigger_status`/`saved_at`/`idn`）。
2. **`--output` 给的是完整文件路径**（后缀 `.png`/`.bmp`/`.jpg`）时按路径写，不再自增。
3. **录屏**每次会话一个子目录，帧文件 `frame_{序号:06d}.png`，会话元数据在 `session.json`。  
   `manifest.json` 不记录录屏帧。
4. `captures/` 已在 `.gitignore` 里，不会进版本库。

## 触发（Trigger）

### 设备侧的触发状态码

`:TRIGger:STATus?` 的取值，实测含义：

| 状态     | 含义             | 工具的判定                             |
| ------ | -------------- | --------------------------------- |
| `TD`   | 已触发（Triggered） | 立即完成，可以截图                         |
| `WAIT` | 已武装，等触发条件      | 继续轮询                              |
| `RUN`  | 正在采集（预触发阶段）    | 继续轮询                              |
| `AUTO` | 自动扫描模式在自由运行    | 继续轮询                              |
| `STOP` | 已停止            | 若之前见过 `WAIT`/`RUN`，视为单次采集已完成；否则报错 |

单次（Single）模式触发完成后设备报的是 `STOP` 而不是 `TD`——这一点已在真机上  
用 `:TFORce` 确认，工具的等待逻辑据此判定，避免把「设备本来就没在跑」误判成成功。

### 用 CLI 设置触发

```bash
# 查看当前触发设置
PYTHONPATH=src python -m dho_capture --mode usb trigger show

# 设置边沿触发：CH1、上升沿、电平 -0.704 V、单次扫描
PYTHONPATH=src python -m dho_capture --mode usb trigger set \
  --source CHANnel1 --slope POSitive --level -0.704 --sweep SINGle
```

`trigger set` 会依次下发并回读校验：

```text
:TRIGger:MODE EDGE
:TRIGger:EDGE:SOURce CHANnel1
:TRIGger:EDGE:SLOPe POSitive
:TRIGger:EDGE:LEVel -0.704
:TRIGger:SWEep SINGle
```

|                                                        |          |                                                    |
| ------------------------------------------------------ | -------- | -------------------------------------------------- |
| 参数取值：`--source` 用 `CHANnel1..4`；`--slope` 用 \`POSitive | NEGative | RFALl\`；                                           |
| `--sweep` 用 \`AUTO                                     | NORMal   | SINGle`。设备回读时会简写成 `CHAN1`/`POS`/`NEG`/`SING\`，属正常。 |

### 等触发后截图

```bash
# 武装单次采集 → 轮询状态 → 触发后立刻截图（超时 10 秒）
PYTHONPATH=src python -m dho_capture --mode usb capture --trigger \
  --trigger-timeout-ms 10000 --output captures/trigger_001.png

# 同一条路径也可以直接用 trigger wait
PYTHONPATH=src python -m dho_capture --mode usb trigger wait \
  --arm --timeout-ms 10000 --capture captures/trigger_002.png
```

`capture --trigger` 的流程是 `:SINGle`（武装）→ 轮询 `:TRIGger:STATus?` → 触发后  
执行 `:DISPlay:DATA? PNG`。截图结果里的 `trigger_status` 字段记录当时的设备状态。

等不到触发时返回明确错误，而不是静默出图：

```json
{"ok": false, "error": "No trigger within 8.0s (last status WAIT); check source/slope/level, or use --force"}
```

### 强制触发（信号触发不了时）

```bash
PYTHONPATH=src python -m dho_capture --mode usb capture --trigger --force \
  --output captures/trigger_forced.png
```

`--force` 走 `:TFORce`，不管信号条件直接产生一次采集并截图，`trigger_status` 会是 `STOP`。

### 电平设不对就永远等不到触发

这是实测踩到的第一个坑，务必先量信号再设电平。屏幕右侧测量面板（或  
`:MEASure:` 查询）给出的 `Max`/`Min` 才是信号真实摆幅：

```text
CH1 实测 Max = -697.33 mV, Min = -710.66 mV
→ 电平设 -720 mV（在摆幅之外）：永远不会发生正向穿越，状态一直 WAIT
→ 电平设 -704 mV（摆幅中点）：条件成立
```

第二个坑：**慢变信号在窄时基下没有边沿**。同一路信号在 `1.00 ms/div`（采集窗口  
10 ms）内几乎是直线，单次模式武装后一直 `WAIT`；把时基放到 `50 ms/div` 后状态  
立刻变成 `RUN`，说明设备开始采集了。调 `:TIMebase:SCALe` 后再试，或直接用 `--force`。

### 运行控制

```bash
PYTHONPATH=src python -m dho_capture --mode usb trigger run    # :RUN  恢复连续采集
PYTHONPATH=src python -m dho_capture --mode usb trigger stop   # :STOP 停止采集
PYTHONPATH=src python -m dho_capture --mode usb trigger fire   # :TFORce 强制触发
```

## 录播（Recording）

「录播」有两种做法，用途不同：

| 方式     | 命令                | 录什么            | 帧率                    | 帧数上限                 |
| ------ | ----------------- | -------------- | --------------------- | -------------------- |
| PC 端录屏 | `record-screen`   | 示波器屏幕截图序列（PNG） | 约 2–3 fps（受 USB 往返限制） | 只受时长限制               |
| 机内波形录制 | `record-waveform` | 设备内部的采集帧缓存     | 帧间隔最小到 ns 级           | 受存储深度限制，由 `FMAX?` 给出 |

### PC 端录屏

```bash
PYTHONPATH=src python -m dho_capture --mode usb record-screen \
  --interval-ms 500 --duration-s 10 --session rec_demo
```

输出：

```text
captures/rec_demo/
├── frame_000001.png
├── ...
└── session.json
```

**录制波形数据（默认）**：Web 控制台「录制（波形数据）」卡片默认只采集波形，  
不截图；波形通道至少保留一个（默认 CH1），HTTP 传 `waveform_channels` 可指定。  
每帧读取 `:WAVeform:DATA?` 的 NORMal 采样，存到 `waveforms/` 子目录，  
`session.json` 每帧的 `waveforms` 字段记录对应文件，`file` 为 `null`：

```text
captures/rec_demo/
├── waveforms/
│   ├── wave_000001_ch1.csv
│   └── wave_000001_ch2.csv
└── session.json     # capture_screen=false; frames[0].file=null; frames[0].waveforms=[...]
```

**截图可选**：勾选「同时录屏」或 HTTP 传 `capture_screen: true`，则每帧在与截图  
同一持锁设备窗口内读取波形，额外生成 `frame_000001.png` 等截图帧：

```text
captures/rec_demo/
├── frame_000001.png  # capture_screen=true 时才有
├── waveforms/
│   ├── wave_000001_ch1.csv
│   └── wave_000001_ch2.csv
└── session.json
```

波形读取失败不会影响该帧截图，错误记入 `session.json` 的 `errors` 与该帧的  
`waveform_errors`。回放时：含截图的会话显示截图帧，仅波形的会话直接在画布上  
绘制该帧波形曲线；每帧都列出对应波形文件链接，可直接打开核对采样值。

返回的 JSON 摘要（真机实测，3 秒 / 500 ms 间隔）：

```json
{
  "ok": true,
  "session_dir": "captures\\rec_demo",
  "frame_count": 6,
  "requested_interval_ms": 500,
  "requested_duration_s": 3.0,
  "effective_fps": 2.0,
  "wait_trigger": false,
  "stopped_early": false,
  "errors": []
}
```

**帧率现实**：单次 `:DISPlay:DATA? PNG` 在 USB 上耗时 0.4–0.6 s（截图约 136 KB），  
所以 `--interval-ms 200` 实际也只能到约 2 fps。`effective_fps` 字段记录真实吞吐，  
不要按 `interval_ms` 推算。

触发门控录屏（每个触发事件录一帧）：

```bash
PYTHONPATH=src python -m dho_capture --mode usb record-screen \
  --wait-trigger --duration-s 60 --session per_trigger
```

`--max-frames N` 可提前收工；中途出错的帧会记进 `session.json` 的 `errors`，  
循环继续，不会整段作废。

### 机内波形录制

```bash
# 开始录制（帧数会被 FMAX 自动夹到设备上限）
PYTHONPATH=src python -m dho_capture --mode usb record-waveform start --frames 500 --interval 0.01

# 查询状态
PYTHONPATH=src python -m dho_capture --mode usb record-waveform show

# 停止
PYTHONPATH=src python -m dho_capture --mode usb record-waveform stop
```

`start` 的返回（真机实测）：

```json
{
  "ok": true,
  "requested_frames": 30,
  "frames": 30,
  "clamped": false,
  "frame_max": 30,
  "frame_interval_s": 0.01,
  "operate": "RUN"
}
```

`frame_max` 由当前存储深度决定，实测这台设备在默认存储深度下只有 30 帧。请求超过  
`frame_max` 时会被夹到上限并把 `clamped` 置 `true`，不会让设备返回 `-222 Data out of range`。  
设备录制期间 `:SINGle` 无效，这是固件行为。

## 本机 HTTP 服务

### 启动

```bash
PYTHONPATH=src python -m dho_capture --mode usb serve
# 默认 http://127.0.0.1:8765/
```

改地址/端口：

```bash
PYTHONPATH=src python -m dho_capture --mode usb serve --host 127.0.0.1 --port 9000
```

> **Windows PowerShell 用户**：PowerShell 不支持 `PYTHONPATH=src 命令` 这种「环境变量前缀」写法，会报  
> `无法将"PYTHONPATH=src"项识别为 cmdlet`。而且本机已安装该包，直接 `import dho_capture` 即可，  
> **根本不需要 `PYTHONPATH` 前缀**，去掉即可运行：
>
> ```powershell
> python -m dho_capture --mode usb serve
> ```
>
> 若确实要临时指定源码路径（环境变量只在当前终端窗口有效），用 `$env:` 单独一句：
>
> ```powershell
> $env:PYTHONPATH = "src"
> python -m dho_capture --mode usb serve
> ```
>
> 本文其余 bash 示例中的 `PYTHONPATH=src` 前缀，在 PowerShell 下同样直接删掉即可；  
> 环境变量设置一律改用 `$env:NAME = "value"`。

也可以用配置文件里的 `[http]` 段：

```toml
[http]
host = "127.0.0.1"      # 想让局域网访问就改成 0.0.0.0
port = 8765
api_key = ""            # 非空则要求 Authorization: Bearer <key>
output_root = "captures"
```

启动后：

- 浏览器打开 `http://127.0.0.1:8765/` 就是网页控制台（实时预览、触发设置、录制波形、文件列表）
- 设备连接失败时服务照常启动，采集接口返回 `503` + `{"code":"ScopeNotConnected"}`
- 示波器是独占资源，所有采集操作串行执行；录制在后台线程跑


### 用 HTTP 设置触发

控制台页面上可以直接填触发源/边沿/电平/扫描方式。用接口调用时：

```bash
curl -X POST http://127.0.0.1:8765/api/v1/trigger \
  -H "Content-Type: application/json" \
  -d '{"source":"CHANnel1","slope":"POSitive","level":-0.704,"sweep":"SINGle"}'
```

返回下发的命令序列和回读状态：

```json
{
  "ok": true,
  "commands": [
    ":TRIGger:MODE EDGE",
    ":TRIGger:EDGE:SOURce CHANnel1",
    ":TRIGger:EDGE:SLOPe POSitive",
    ":TRIGger:EDGE:LEVel -0.704",
    ":TRIGger:SWEep SINGle"
  ],
  "state": {"mode": "EDGE", "source": "CHAN1", "slope": "POS", "level_v": -0.704, "sweep": "SING", "status": "WAIT"}
}
```

### 端点一览

| 方法   | 路径                                             | 用途                                                                              |
| ---- | ---------------------------------------------- | ------------------------------------------------------------------------------- |
| GET  | `/`                                            | 网页控制台                                                                           |
| GET  | `/health`                                      | 健康检查                                                                            |
| GET  | `/api/v1/scope`                                | 设备信息与连接状态                                                                       |
| GET  | `/api/v1/capture/preview`                      | 当前屏幕 PNG，可直接给 `<img src>`                                                       |
| POST | `/api/v1/capture`                              | 立即截图并落盘                                                                         |
| GET  | `/api/v1/trigger`                              | 读触发设置与状态                                                                        |
| POST | `/api/v1/trigger`                              | 设置触发参数                                                                          |
| POST | `/api/v1/trigger/fire`                         | 强制触发 `:TFORce`                                                                  |
| POST | `/api/v1/trigger/wait`                         | 武装单次、等触发、然后截图                                                                   |
| POST | `/api/v1/trigger/run` | `/api/v1/trigger/stop` | 恢复 / 冻结采集                                                                       |
| GET  | `/api/v1/waveform/preview`                     | 当前屏幕波形采样数据（JSON，`channels` 可重复传多通道）                                             |
| POST | `/api/v1/waveform/snapshot`                    | 立即读取并保存一份波形                                                                     |
| POST | `/api/v1/external/stop`                        | 外部停止信号：冻结 + RAW 快照                                                              |
| GET  | `/api/v1/waveform/snapshots`                   | 已保存的波形快照列表                                                                      |
| GET  | `/api/v1/waveform/snapshots/{name}`            | 回读一份快照                                                                          |
| POST | `/api/v1/waveform/sample`                      | 追加保存光标处采样点                                                                      |
| POST | `/api/v1/record/screen/start`                  | 启动录制（后台线程；默认只录波形，`capture_screen:true` 时额外截图；`waveform_channels` 指定通道，留空默认 CH1） |
| POST | `/api/v1/record/screen/stop`                   | 停止录制                                                                            |
| GET  | `/api/v1/record/status`                        | 录屏进度                                                                            |
| GET  | `/api/v1/record/sessions`                      | 列出所有录屏会话（含每帧波形文件引用，供回放用）                                                        |
| POST | `/api/v1/record/waveform/start`                | 启动机内波形录制                                                                        |
| POST | `/api/v1/record/waveform/stop`                 | 停止机内波形录制                                                                        |
| GET  | `/api/v1/record/waveform`                      | 机内录制状态                                                                          |
| GET  | `/api/v1/files`                                | 列出可下载文件                                                                         |
| GET  | `/api/v1/files/{name}`                         | 下载文件（限定在 output_root 内）                                                         |

常用调用：

```bash
# 立即截图
curl -X POST http://127.0.0.1:8765/api/v1/capture \
  -H "Content-Type: application/json" -d '{"format":"PNG","filename":"shot.png"}'

# 等触发后截图
curl -X POST http://127.0.0.1:8765/api/v1/trigger/wait \
  -H "Content-Type: application/json" \
  -d '{"source":"CHANnel1","slope":"POSitive","level":-0.704,"timeout_ms":10000}'

# 录屏 10 秒，间隔 500 ms
curl -X POST http://127.0.0.1:8765/api/v1/record/screen/start \
  -H "Content-Type: application/json" \
  -d '{"interval_ms":500,"duration_s":10,"session":"rec_001"}'

# 查进度 / 提前停止
curl http://127.0.0.1:8765/api/v1/record/status
curl -X POST http://127.0.0.1:8765/api/v1/record/screen/stop
```

`/api/v1/files/{name}` 只允许 `output_root` 内的文件，路径穿越（如 `../secret`）会被拒绝。

### 波形数据、外部停止与回溯浏览

网页控制台切到「波形数据」页即可看到采样数据曲线，不只是一张屏幕截图。通道选择是**多选勾选框**（CH1~CH4 / MATH1），可同时叠加显示多个通道，每个通道一种颜色，光标处同时读出各通道电压。

> **没有连接示波器也能用这一页**：只要本机 `captures/waveforms/` 里已有快照，切到「波形数据」页后，  
> 下方「历史会话」下拉框会列出全部历史批次，选中即离线绘图（纯读本地 CSV，不访问设备、  
> 不受 503 影响）。要新采数据才需要设备在线。

两种取数方式：

- **读取当前波形**：`:WAVeform:MODE NORMal`，读屏幕窗口的采样点（不落盘）。
- **外部停止并快照**：给示波器发 `:STOP` 冻结在当前位置，再以 `:WAVeform:MODE RAW`  
  从机内内存读一段更长的波形并落盘。任何第三方程序只要能发 HTTP 请求即可触发：

```bash
curl -X POST http://127.0.0.1:8765/api/v1/external/stop \
  -H "Content-Type: application/json" \
  -d '{"channels":["CHANnel1","CHANnel2"]}'
```

传 `channels` 数组即可一次冻结并读取多个通道，返回体里的 `series` 是每个通道一组  
`times`/`voltages`/`preamble`/`file`；单通道时仍保留顶层的 `times`/`voltages`/`file`  
以兼容旧调用。设备是逐通道切换 `:WAVeform:SOURce` 顺序读取的，共用同一时间窗。示波器会**保持在 STOP**，方便逐点查看；查看完点页面上的  
「恢复采集 RUN」，或调用：

```bash
curl -X POST http://127.0.0.1:8765/api/v1/trigger/run
```

页面操作：鼠标拖动平移、滚轮缩放、方向键移动光标（Shift+方向键逐点）、`+`/`-` 缩放、  
`Home`/`End` 跳到两端；光标所在点实时显示**索引、时间、电压值、采样间隔**。  
「保存光标采样点」把当前光标那一个点追加写入 `sample_dir`。

**历史会话叠加**：波形页顶部保留 CH1~CH4 / MATH1 通道勾选框，对实时采集是「选哪几个通道去读」，  
对已加载的历史会话则是「显示哪几个通道」的**筛选器**（取消勾选即隐藏该通道，仅重绘、不重新访问设备）。  
下方的「历史会话」下拉框按采集批次列出所有会话（同一批多通道快照共享 `group` 标记，按保存时间  
倒序，最新在最前）。**选中会话即自动读取并叠加该批全部通道**——打开页面默认加载最新会话，无需额外按钮；  
点「刷新列表」重新拉取会话清单。加载后顶部勾选框会同步为该会话实际包含的通道，可再勾选筛选。  
多通道按 CH1 黄 / CH2 蓝 / CH3 紫 / CH4 青着色，光标处同时显示各通道电压；点数不同的通道按最小点数对齐。  
API 侧每个快照条目带 `group` 字段可用于分组。

```bash
# 当前屏幕波形（JSON，不落盘）
curl "http://127.0.0.1:8765/api/v1/waveform/preview?channels=CHANnel1&channels=CHANnel2&points=1000"

# 列出 / 回读已保存快照
curl http://127.0.0.1:8765/api/v1/waveform/snapshots
curl http://127.0.0.1:8765/api/v1/waveform/snapshots/wave_20261209_113221_475_ch1.csv

# 保存一个光标采样点
curl -X POST http://127.0.0.1:8765/api/v1/waveform/sample \
  -H "Content-Type: application/json" \
  -d '{"index":123,"time_s":-0.00312,"voltage_v":-0.71234,"channel":"CHANnel1"}'
```

## 配置

复制 `examples/config.toml` 后按需改。所有段都可省略，省略即用默认值。

```toml
[connection]
mode = "usb"            # auto | usb | lan | socket
vid = 0x1AB1
pid = 0x044C
timeout_ms = 10000

[trigger]
source = "CHANnel1"
slope = "POSitive"
level = 1.0
sweep = "SINGle"
poll_interval_ms = 50
timeout_ms = 10000

[capture]
format = "PNG"
output_dir = "captures"

[record_screen]
interval_ms = 200
duration_s = 10
wait_trigger = false

[record_waveform]
frames = 100
interval = 0.01

[storage]
waveform_dir = "captures/waveforms"   # 波形快照目录
sample_dir = "captures/samples"       # 光标采样点目录
format = "csv"                        # csv | json | tsv
snapshot_points = 20000               # 外部停止时从 RAW 内存读的点数
preview_points = 4000                 # 网页预览窗口点数

[http]
host = "127.0.0.1"
port = 8765
output_root = "captures"
```

## 已知限制

1. **LAN 在这台设备上不可用**。HTTP 80 无响应、5025 端口被 RST、VXI-11  
   `TCPIP::<ip>::INSTR` 超时，断电重启后依旧。当前只能走 USB。
2. **录屏帧率约 2 fps**，瓶颈是每次截图的 USB 往返，不是软件限速。
3. **机内录制帧数受存储深度限制**，实测 `FMAX?` = 30；需要更多帧要调大存储深度。
4. **单次模式等不到触发**多半是电平不在信号摆幅内，或慢变信号在窄时基下没有边沿，  
   见「触发」一节的实测说明。`--force` 可作为兜底。
5. 外部停止后示波器会保持 STOP，需手动恢复 RUN；RAW 快照点数受内存深度限制。
6. BUS 解码同源重建（方案 B/C）需要把 UART TX 接到 CH2 并共地；`TODO-V1`：  
   RS232 模式下 `:BUS:DATA?` 每字节/每帧的粒度需真机确认。
7. 未经硬件锚定的对齐只给因果绑定（event_id），不给 µs 级时间定位。

## 串口日志 ↔ 波形证据链（plan2 阶段 14–18）

### Web 控制台（推荐，全部配置都在界面里完成，不用命令行）

```powershell
python -m dho_capture --mode usb serve
# 浏览器打开 http://127.0.0.1:8765/
```

> Windows PowerShell 不支持 `PYTHONPATH=src 命令` 前缀写法，直接按上面运行即可（详见上文「启动」节）。

控制台相关面板：

1. **设备连接（USB / LAN）**：选择 `auto/usb/lan/socket`，填 IP 与端口或 VID/PID，  
   点「扫描设备」列出 USB TMC 资源，点「应用并连接」即热切换连接（无需重启服务）。
2. **触发设置**：触发源 / 边沿 / 电平 / 扫描方式，**在启动联动前**先在这里设好。
3. **串口日志规则触发（证据链）**：
   - 填串口端口、波特率，选**采集模式**（见下），
   - 「规则公共设置」里一次选好 **动作 / 忽略大小写 / 冷却 ms**——对所有规则生效，不必每条重复填，
   - 「+ 添加规则」每行只填 **名称 / 匹配方式 / 关键字或正则**，三条在一行显示；**多条规则是「或」关系**，任意一条命中即抓拍（同一行日志同时命中多条会抓拍多次，请用互斥关键字避免重复），
   - 在「样例日志」输入框里粘一行真实日志，点 **「测试匹配」** 可在不接设备、不开串口的情况下
     干跑验证规则是否命中，
   - 点「启动联动」；命中时自动完成 冻结 → BUS 表 → 波形 → 截图 → 内嵌 event_id → 追加哈希链，
   - 点「停止并生成报告」落盘，再用「打开证据报告」「链校验」复核。

匹配类型：`contains`（`|` 分隔多关键字）、`regex`（捕获组可作参数）、`equals`、`startswith`、`threshold`（正则取数 + `op`/`value` 比较）。
**关键字/正则针对的是每一行串口日志文本**，不是下面的「样例日志」输入框（那个只用于干跑测试）。

**例：匹配 `error=0x0001`**（纯界面操作）

| 区域 | 字段 | 填什么 |
| ---- | ---- | ------ |
| 公共设置 | 动作 | `trigger_capture`（完整证据链） |
| 公共设置 | 冷却 ms | `2000` |
| 公共设置 | 忽略大小写 | 固件打印 `ERROR=0x0001` 时**勾选** |
| 规则行 | 名称 | `err_0001`（随意） |
| 规则行 | 匹配 | `contains` |
| 规则行 | 关键字或正则 | `error=0x0001` |

填完点「测试匹配」，样例日志写 `[12:00] ERROR=0x0001 code=5`，返回「命中 ✔」即可点「启动联动」。  
`contains` 是子串匹配，行尾还有别的字段也会命中；要整行完全相等请用 `equals`。

**三个动作的区别**（v3 起是真实差异，不再走同一条流水线）

| 动作                | 命中后做什么                               | 产物                             |
| ----------------- | ------------------------------------ | ------------------------------ |
| `trigger_capture` | 冻结 + 读波形 + BUS 解码表 + 三方交叉验证 + 截图     | 完整证据链（推荐）                      |
| `capture`         | 冻结 + 仅截图，不读波形/BUS                    | 轻量留档，只有图片                      |
| `record_screen`   | 冻结后按间隔连抓 N 帧，逐帧内嵌 event_id 并记 sha256 | `*_f000.png…` 多帧 + `frames` 列表 |

**采集模式（重要，涉及"命中才配置触发是否来得及"）**

| 模式              | 行为                                                                                     | 适用               |
| --------------- | -------------------------------------------------------------------------------------- | ---------------- |
| `freeze`（默认，推荐） | **会话启动时**就按「触发设置」面板预置触发条件并让示波器连续 `:RUN`；规则命中后**第一条命令是 `:STOP`** 立即冻结，预触发缓冲里仍保有日志那一刻的波形 | 日志与波形要有因果时间关系    |
| `rearm`（旧行为）    | 命中后才配置触发并 `:SINGle` 武装，抓的是日志**之后**的另一个触发事件                                             | 只想抓后续事件，不要求与日志对齐 |



> 原来"命中后才配置触发源/边沿/电平"确实已经晚了：日志到达 PC 时电气事件早已过去，  
> 再武装单次触发只会抓到之后的另一个事件。故默认改为 `freeze`。  
> **时基窗口必须大于「命中 → `:STOP`」延迟**（约 0.1~0.5 s），建议 ≥ 200 ms/div，  
> 否则事件会滚出预触发缓冲。配置文件里对应 `[serial.sync] capture_mode` / `prearm`。

**抓拍窗口有多长**：没有"保留前后 N 秒"这种参数，窗口就是示波器屏幕的 10 格，  
即 `时基 × 10`；触发点默认居中（`scope.trig_pos = 0`），所以是**触发前 5 格 / 触发后 5 格**。

| 时基         | 总窗口  | 触发前   | 触发后（理论） |
| ---------- | ---- | ----- | ------- |
| 100 ms/div | 1 s  | 0.5 s | 0.5 s   |
| 200 ms/div | 2 s  | 1 s   | 1 s     |
| 500 ms/div | 5 s  | 2.5 s | 2.5 s   |
| 1 s/div    | 10 s | 5 s   | 5 s     |

后触发侧只能填到 `:STOP` 到达那一刻，所以仍需 `5 × 时基 >` 冻结延迟。`rearm` 用  
`:SINGle` 会采满整屏再停，前后两半都完整，但抓到的是日志之后的新触发，无因果关系。

**连续抓拍**：`freeze` 命中后示波器停在 `STOP`，必须重新 `:RUN` 才能让下一次命中看到新波形。  
`[serial.sync] resume_after_capture = true`（界面上的「抓拍完成后自动恢复采集」，默认开）  
会在**证据全部落盘并算完哈希之后**再重新预置触发 + `:RUN`。关掉它，同一会话的第二次命中  
会把上一张冻结画面当成新证据存档（同一个 event_id 体系下的错误证据）。  
连续命中之间建议保留 ≥ 1 s 冷却（规则里的「冷却 ms」），否则 `:RUN` 后缓冲还没填满就又 `:STOP`。

### 命令行

```bash
# 启动一次联动采集（Ctrl+C 结束并自动生成报告）
PYTHONPATH=src python -m dho_capture serial-sync run --port COM5 --session S1 \
    --duration 60
PYTHONPATH=src python -m dho_capture serial-sync run --port COM5 --no-scope  # 仅抓日志

# BUS 解码器配置与导出
PYTHONPATH=src python -m dho_capture bus enable --bus 1 --tx CHANnel2 --baud 115200
PYTHONPATH=src python -m dho_capture bus dump --bus 1 --output bus.csv

# 时钟标定 / 报告 / 链校验
PYTHONPATH=src python -m dho_capture align calibrate --method rtt --samples 20
PYTHONPATH=src python -m dho_capture serial-sync report
PYTHONPATH=src python -m dho_capture serial-sync verify   # 返回码 0=通过，2=链断裂
```

每次会话落在 `captures/sessions/<sid>/`：`events.jsonl`（含 `prev_hash→digest` 链）、  
`waveforms/*.csv`（主证据，含前导码）、`images/*.png`（tEXt 内嵌 event_id）、  
`bus/*.json`、`correlation.csv`、`verify-report.json`、离线 `report.html`。  
第三方仅凭波形 CSV + 前导码即可不连设备复算时间轴。

## 测试

```bash
pytest
```

当前 179 个测试全部通过，覆盖配置解析、IEEE 488.2 块解析、USB/LAN 传输、  
分片截图/波形重组、触发状态机、录屏、HTTP 服务、单调时钟、串口读线程（截断/重连）、  
规则引擎（含大小写不敏感）、PNG tEXt 自描述、哈希链篡改定位、BUS 解码与对齐、  
UART 离线复算、交叉验证、报告生成、运行时连接配置、freeze/rearm 采集时序、抓拍后自动恢复采集  
与三个动作产物差异，以及控制台内联脚本的语法守卫（防止 Python 字符串转义吞掉 JS 换行导致整块脚本失效）。
