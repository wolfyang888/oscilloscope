# 串口日志 ↔ 示波器图片 匹配方案

> 2026-12-09 ／ 配套 `doc/plan.md`（阶段 11 已规划串口捕获与规则联动）
> 本文只解决一个问题：**怎么让"某一行串口日志"和"某一张示波器图片"对得上，并且能证明它对得上。**
> 前置状态：`trigger.py`（单次触发/触发等待）、`screenshot.py`（`:DISPlay:DATA?`）、`record.py`、`server.py`（全局锁 + 任务）已可用；`config.py` 已有 `[serial]` 段；**串口读取模块尚未实现**。

---

## 0. 结论速览

| 做法 | 精度 | 代价 | 定位 |
|---|---|---|---|
| **A. 事件 ID 因果绑定** | 归属 100%（逻辑上不可能错） | 无额外硬件 | **必做**，这是"匹配"的地基 |
| **B. BUS 解码同源重建** | µs 级（1 个采样点） | 1 根线把 UART 接到 CH2 | **推荐**，唯一能做到"图上第几微秒就是这行日志" |
| C. 时钟偏移标定 | ±5 ~ 30 ms | 无 | 兜底，仅在无法接线时用 |
| D. 直接比对时间戳 | ±0.5 ~ 2000 ms 随机 | — | **不可行，不要做** |

一句话：**用 A 建立"一对多"的映射关系，用 B 把关系精确到采样点；不要试图用时间戳去对齐。**

---

## 1. 先厘清"匹配"的三个层次

很多人把这三件事混成一件事，于是方案必然失败。

| 层次 | 问题 | 需要什么 | 本项目能否做到 |
|---|---|---|---|
| **L1 归属** | 这张图属于哪一行日志？ | 因果链 + 唯一 ID | 可以，且必须 100% |
| **L2 时间定位** | 图上哪一点，对应日志这一刻？ | 同一时基的观测 | 可以（B 方案，µs 级） |
| **L3 语义对应** | 图上的字节，是不是这一行文字？ | 波形里能看见 UART 帧 | 可以（B 方案附带产物） |

真正难的是 L2。L1 是工程纪律问题，不是算法问题。

---

## 2. 为什么"时间戳对齐"走不通（五个硬事实）

这五条都能在现有代码库或官方手册里验证，任何一条都足以让时间戳对齐失效。

### 2.1 示波器没有可读的实时时钟

实测 `doc/DHO800900_ProgrammingGuide_EN.pdf`（452 页）全文检索：`SYSTem:TIME` 出现 **0 次**，只有 `:SYSTem:DATE <year>,<month>,<day>` 这种**写入**接口，没有 `?` 查询。

> 结论：无法从示波器读到"当前时刻"，因此**不存在** `scope_time` 这个量，任何"用两边时间戳相减"的公式都缺一项。

### 2.2 截图本身要 0.4 ~ 0.6 s

`record.py` 顶部注释已记录实测值：DHO924S 上一个 `:DISPlay:DATA?` 往返 0.4–0.6 s，所以录屏上限只有 2–3 fps。

**但这不影响正确性**——这是最容易搞错的一点，单独说明：

```
错误理解：截图慢 → 截到的是 0.5s 之后的波形 → 和日志错位
正确理解：先让示波器"冻结"，再截图 → 图片内容 = 冻结那一刻的内存
         截图耗时只影响"我什么时候拿到文件"，不影响"文件里是什么"
```

所以延迟只污染"归属判断"，不污染"波形内容"。而归属由 A 方案的 event_id 解决。

### 2.3 USB-TTL 转换器有 16 ms 的隐形延迟

FTDI 芯片默认 `Latency Timer = 16 ms`：字节早就到了芯片，但驱动要等 16 ms 才批量上报。这直接叠加在**每一行**日志的接收时间戳上，而且抖动方向随机。

> 处理：设备管理器 → 端口 → 高级 → Latency Timer 改成 **1 ms**。CH340/CP210x 无此选项，但批处理行为类似，需实测标定。

### 2.4 串口本身的时间分辨率只有毫秒级

115200 8N1 = 每字节 10 bit = 86.8 µs。一行 60 字符 = **5.2 ms** 的物理传输时间。也就是说，两行日志"谁先谁后"的判定精度天然是 5.2 ms 量级，再叠加 2.3 的 16 ms。

提速手段：波特率升到 921600，60 字符降到 0.65 ms。这是**零成本**改善对齐精度的第一步。

### 2.5 被测设备自己打印的时间戳不可信

MCU 的 `printf` 时间戳来自它自己的 SysTick，和 PC 时钟没有任何关系，且往往只有 ms 精度、还会因中断丢失而跳变。**它能用于"行内相对顺序"，不能用于"与图片对齐"。**

---

## 3. 推荐架构

```
  DUT（被测设备）
   |
   +-- 固件 printf --> UART TX --[USB-TTL]--> SerialReader 线程(只 read+打戳)
   |                                               |
   |                                               v
   |                                        原始行队列(可丢, 计数 dropped)
   |                                               |
   |                                               v
   |                                          规则引擎(冷却/去重)
   |                                               |
   |                                               v
   |                                        命中队列(不可丢, 满则反压)
   |                                               |
   |        (方案 B, 1 根杜邦线)                     |
   +-- UART TX --> 示波器 CH2 --+                   |
                                |                   |
                     :BUS1:MODE RS232               |
                     :BUS1:DATA?  --> 解码事件表 ---+---+
                                                        |
                                                        v
                              CaptureWorker（单线程，独占全局锁）
                               1. :SINGle 武装 --> 等 TD / STOP
                               2. 内存已冻结（不再发 :RUN）
                               3. :BUS1:DATA?   取解码表，算 t_trig_rel_us
                               4. :DISPlay:DATA? 截图
                               5. 图片内嵌 event_id（PNG tEXt）
                               6. 追加 events.jsonl
                                                        |
                                                        v
                 sessions/<sid>/{events.jsonl, images/, logs/, calibration.json, report.html}
```

三条路径的分工：

- **A（主）**：规则命中 → 生成 `event_id` → 按此 ID 截图 → ID 同时写进图片和 jsonl。**这是"匹配"的定义来源。**
- **B（增强）**：UART 接到 CH2，示波器自己解码，`:BUS<n>:DATA?` 吐出 `时间,数据` 表。用日志文本去这张表里做**字符串匹配**，直接得到"这行日志在触发后第几微秒"。**完全免疫时钟问题**——因为两边是同一个信号源。
- **C（兜底）**：不能接线时，用已知电气事件标定 offset，只给到 ms 级精度。

---

## 4. 关键设计决策

### 4.1 单调时钟是主键，墙钟只做展示

```python
# src/dho_capture/clock.py
import time

def mono_ns() -> int:
    """全项目唯一允许的时间源。"""
    return time.perf_counter_ns()

class Clock:
    """mono_ns 为主键；墙钟由锚点换算，避免 NTP 跳变打乱排序。"""
    def __init__(self) -> None:
        self.t0_mono = mono_ns()
        self.t0_epoch_ns = time.time_ns()

    def mono(self) -> int:
        return mono_ns()

    def wall_iso(self, mono: int | None = None) -> str:
        m = self.mono() if mono is None else mono
        epoch_ns = self.t0_epoch_ns + (m - self.t0_mono)
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(epoch_ns / 1e9)) + \
               f".{(epoch_ns // 1000) % 1_000_000:06d}"
```

规则：`events.jsonl` 按 `mono_ns` 排序，**禁止**用 `datetime.now()` 做排序键。Windows 上 NTP 步进一次就能让日志顺序整体错位。

### 4.2 事件 ID 贯穿全链路

格式：`EVT-<yyyymmddTHHMMSS>-<seq:04d>-<hash4>`

例：`EVT-20261209T104112-0007-a3f1`

- 出现在：图片文件名、PNG 内嵌 tEXt、`events.jsonl` 的 `event_id`、`correlation.csv`、`report.html` 锚点、HTTP 返回。
- 用途：任意拿到其中一个（哪怕只剩一张图），都能反查其余全部。

目录约定：

```
captures/sessions/<sid>/
├── session.json          会话参数与设备信息（*IDN?、时基、采样率）
├── events.jsonl          事件流，一行一事件，追加写
├── calibration.json      时钟/通道标定结果
├── logs/serial-<date>.log  原始日志（与阶段 11 一致）
├── images/EVT-...-0007.png
└── report.html           离线报告：时间轴 + 图片 + 日志高亮
```

### 4.3 两级队列：原始行可丢，命中事件不可丢

**这是最容易踩的坑。** 串口读线程绝不能直接调 SCPI：

- 一次截图 0.5 s，期间不读串口 → OS 缓冲（默认 4 KB）在 115200 下 **0.34 s 就溢出** → 整段日志静默丢失。
- 反过来，日志量大时若队列无界 → 内存爆炸。

```python
raw_q: queue.Queue[LogLine] = queue.Queue(maxsize=50_000)   # 满了丢最旧，计数 dropped
hit_q: queue.Queue[HitEvent] = queue.Queue(maxsize=2_000)   # 满了两条路
```

- `raw_q` 满：`put_nowait` 失败 → `dropped += 1`，写一条 `{"type":"drop"}` 事件。**保证"丢了这件事"本身可查。**
- `hit_q` 满：优先阻塞读线程（反压），而不是丢命中事件——因为一旦丢掉，L1 归属就断了。

读线程只做三件事：`read()` → 立刻取 `mono_ns()` → `put_nowait`。**解析和规则匹配放另一个线程。**

### 4.4 顺序：武装 → 等触发 → 冻结 → 取解码表 → 截图

```python
ctrl.single()                       # 武装单次
status = ctrl.wait_trigger(timeout_ms)   # 返回 TD 或 STOP 即已采集完成
# 此刻内存已冻结，后续所有读操作都不会改变波形内容
bus = query_bus_table(transport, bus_no)  # :BUS<n>:DATA?  ← 先取表
png = capture_image(transport, "PNG")     # 再截图（0.5s，但波形不变）
```

注意：

1. 单次触发完成后示波器自动进入 STOP，**不要再发 `:RUN`**，否则图像会在 0.5 s 截图期间被刷新。
2. `:BUS<n>:DATA?` 必须在截图**之前**取——虽然冻结后两者都稳定，但先取表可以避免截图失败时丢掉唯一的对齐依据。
3. 若 `:RECord:WRECord:ENABle` 为 ON，`:SINGle` 无效（手册阶段 6 已验证），截图前必须关录制。

### 4.5 让图片自己携带 event_id（PNG tEXt，零依赖）

不需要 Pillow。PNG 的 `tEXt` chunk 就是 `长度(4) + "tEXt" + 关键字\0文本 + CRC32(4)`，插在 `IHDR` 之后即可：

```python
# src/dho_capture/png_meta.py
import struct, zlib

def inject_text(png: bytes, key: str, value: str) -> bytes:
    """在 IHDR 之后插入一个 tEXt chunk；已存在同名 key 则先剔除。"""
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    out, i = [png[:8]], 8
    payload = key.encode("latin-1") + b"\x00" + value.encode("latin-1")
    chunk = struct.pack(">I", len(payload)) + b"tEXt" + payload + \
            struct.pack(">I", zlib.crc32(b"tEXt" + payload) & 0xFFFFFFFF)
    inserted = False
    while i < len(png):
        (ln,) = struct.unpack(">I", png[i:i+4])
        ctype = png[i+4:i+8]
        body = png[i+8:i+8+ln]
        end = i + 12 + ln
        keep = not (ctype == b"tEXt" and body.split(b"\x00", 1)[0] == key.encode())
        if keep:
            out.append(png[i:end])
        if ctype == b"IHDR" and not inserted:
            out.append(chunk)
            inserted = True
        i = end
    return b"".join(out)
```

写入内容示例（单行 JSON，避免注入麻烦）：

```
event_id=EVT-20261209T104112-0007-a3f1
line_no=4821
rule=error_keyword
mono_ns=1849204712003
t_trig_rel_us=-1180
align=bus
```

好处：图片被拷走、重命名、甚至发到微信再保存，仍能反查来源。**这是"匹配"落到交付物上的最后一道保险。**

### 4.6 全局锁

`ScopeService.lock` 已经是 `RLock`。串口触发的截图必须走**同一个锁**；设备忙时（正在录屏/正在手动截图）**记录 `scope_busy` 事件并放弃**，不要排队——排队会导致 event 的时间戳与实际采集时刻偏离越来越大，反而破坏归属可信度。

---

## 5. 延迟预算（DHO924S 实测 + 手册推导）

| 环节 | 典型耗时 | 引入的不确定度 | 处理办法 |
|---|---|---|---|
| DUT 发出日志 → UART 传输完 | 0.65–5.2 ms | 与行长度成正比 | 提高波特率 |
| USB-TTL 上报 PC | **16 ms（默认）** | ±16 ms 随机 | Latency Timer → 1 ms |
| `read()` 返回 → 打戳 | < 50 µs | 可忽略 | 读线程只打戳不解析 |
| 规则匹配 | < 100 µs | 可忽略 | regex 预编译 |
| 入队 | ~0 | 0 | 有界队列 + 背压 |
| SCPI 写 `:SINGle` | 1–5 ms | ±2 ms | — |
| 等待触发（轮询 `:TRIGger:STATus?`） | poll_interval/2 = **25 ms** | **最大误差源** | 降到 5 ms，或改用 B 方案绕开 |
| 触发 → 内存冻结 | 0 | 0（硬件保证） | 单次扫描 |
| `:BUS<n>:DATA?` | 20–80 ms | 0（内容是历史数据） | — |
| `:DISPlay:DATA?` | **400–600 ms** | **0（不污染内容）** | — |
| 落盘 + jsonl 追加 | 1–3 ms | 0 | — |
| **端到端（日志→文件）** | **~0.5–0.7 s** | — | 可接受 |
| **波形内容的对齐误差** | **A 方案：逻辑 0；B 方案：1/SRATe** | — | — |

关键读法：**端到端 0.5 s 是"响应延迟"，不是"对齐误差"。** 两者必须分开看，否则会误以为方案不可用。

`1/SRATe` 举例：`SRATe = 10 Msa/s` → 100 ns。这就是 B 方案的物理精度天花板。

---

## 6. 实施阶段

沿用 `plan.md` 的编号，从阶段 14 起（plan.md 至阶段 13 结束）。

### 阶段 14：串口采集底座

#### 步骤 14.1：新增 `src/dho_capture/clock.py`

按 4.1 实现 `mono_ns()` 与 `Clock`。全部模块统一从它取时间。

#### 步骤 14.2：新增 `src/dho_capture/serial_link.py`

```python
@dataclass(frozen=True)
class LogLine:
    seq: int          # 全局递增，从 1 开始
    mono_ns: int      # read() 返回瞬间
    text: str         # 已 strip 行尾
    port: str
    truncated: bool = False   # 超长行被截断

class SerialReader:
    """独立线程按行读取；断线按 reconnect_ms 重连；只打戳不做解析。"""

    def __init__(self, cfg: SerialConfig, clock: Clock,
                 on_line: Callable[[LogLine], None],
                 reconnect_ms: int = 1000) -> None: ...

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def stats(self) -> dict[str, Any]:
        """{connected, bytes, lines, dropped, truncated, reconnects, last_error}"""
```

要点：

1. `serial.Serial(port, baudrate, timeout=0.05)`，**必须设 timeout**，否则 `readline()` 可能永久阻塞导致 `stop()` 关不掉。
2. 用 `readline()` + `in_waiting` 批量取，避免逐字节 syscall。
3. 非 UTF-8 用 `errors="replace"`，并置 `truncated=True`。
4. 单行超 `max_line_bytes`（默认 4096）强制切断并标记，防止设备不发换行导致内存涨。
5. 断线后指数退避重连（1s→2s→4s，上限 10s），每次重连写一条 `reconnect` 事件。

#### 步骤 14.3：扩展 `[serial]` 配置

```toml
[serial]
enable = true
port = "COM5"
baudrate = 115200          # 建议 921600，见 2.4
log_dir = "logs/serial"
buffer_lines = 2000
max_line_bytes = 4096
reconnect_ms = 1000

[serial.sync]
session_root = "captures/sessions"
queue_max = 50000
hit_queue_max = 2000
freeze_before_capture = true      # 单次完成后不发 :RUN
png_metadata = true
```

同步更新 `config.py` 的 `SerialConfig` 与 `examples/config.toml`，并在 `tests/test_config.py` 补一条解析用例。

#### 步骤 14.4：落盘与环形缓冲

复用阶段 11 的约定：`logs/serial/YYYYMMDD.log`，每行 `ISO时间 | mono_ns | 原文`。
内存环形缓冲保留最近 `buffer_lines` 行，供 B 方案做字符串匹配时取"最近 N 行"。

**阶段完成标准**

- `pytest` 新增用例：假串口注入 1000 行、每行间隔 5 ms，全部收到且 `mono_ns` 严格递增。
- 故意不发换行，验证 `max_line_bytes` 截断生效且进程内存不增长。
- 运行中拔掉 USB-TTL，进程不崩溃，日志里能看到 `reconnect` 事件，插回后恢复。
- 读线程在 0.5 s 阻塞（模拟截图）期间，注入 6000 字节，`dropped == 0`（因为只有读线程阻塞才丢；本例用于验证 `timeout` 与缓冲设置合理）。

---

### 阶段 15：事件绑定与因果截图（方案 A）

#### 步骤 15.1：规则引擎

`models.SerialRule` 已定义（`name/match/pattern/action/enabled/cooldown_ms/params`）。新增 `src/dho_capture/rules.py`：

```python
@dataclass
class RuleHit:
    rule: str
    action: str
    params: dict[str, Any]
    groups: tuple[str, ...]      # 正则捕获组，供 filename_template

class RuleEngine:
    def __init__(self, rules: list[SerialRule], clock: Clock): ...
    def evaluate(self, line: LogLine) -> list[RuleHit]:
        """按声明顺序求值；命中后更新 cooldown 时间戳。"""
```

- 正则预编译，`re.compile(pattern)` 放在构造函数。
- 冷却用 `mono_ns` 比较，不用墙钟（理由同 4.1）。
- 五种 match 类型见 plan.md 步骤 11.3，不重复设计。

#### 步骤 15.2：`src/dho_capture/correlate.py`

```python
@dataclass
class HitEvent:
    event_id: str
    line: LogLine
    hit: RuleHit
    created_ns: int
    # 填充于截图完成后
    image: str = ""
    image_sha256: str = ""
    trigger_status: str = ""
    t_trig_rel_us: float | None = None   # B 方案填
    align_method: str = "causal"
    align_error_us: float | None = None
    scope: dict[str, Any] = field(default_factory=dict)  # srate/timebase/trigger
    error: str = ""

def make_event_id(clock: Clock, seq: int) -> str:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime())
    digest = hashlib.sha1(f"{seq}-{mono_ns()}".encode()).hexdigest()[:4]
    return f"EVT-{stamp}-{seq:04d}-{digest}"
```

#### 步骤 15.3：`CaptureWorker`

单线程消费 `hit_q`，串行化所有设备操作：

```python
def handle(self, ev: HitEvent) -> None:
    with self.service.lock:                  # 复用 server.ScopeService 的 RLock
        if not self.service.try_acquire_scope():
            ev.error = "scope_busy"          # 不排队，见 4.6
            self._append(ev); return
        try:
            cfg = self._trigger_cfg_for(ev)   # 规则 params 可覆盖 source/slope/level
            ctrl = TriggerController(self.transport)
            ctrl.apply(cfg)
            ev.trigger_status = ctrl.arm_and_wait(timeout_ms=cfg.timeout_ms)
            ev.scope = self._scope_snapshot() # SRATe/MDEPth/SCALe/TRIGger:POSition?
            if self.align_bus is not None:    # 方案 B
                table = query_bus_table(self.transport, self.align_bus)
                ev.t_trig_rel_us, ev.align_method, ev.align_error_us = \
                    locate_in_table(self.recent_lines(), table)
            png = capture_image(self.transport, fmt)
            if self.png_metadata:
                png = inject_text(png, "event_id", ev.event_id)
                png = inject_text(png, "line_no", str(ev.line.seq))
            path = self.images_dir / f"{ev.event_id}.png"
            path.write_bytes(png)
            ev.image = path.name
            ev.image_sha256 = hashlib.sha256(png).hexdigest()
        except Exception as exc:
            ev.error = f"{type(exc).__name__}: {exc}"
        finally:
            self.service.release_scope()
        self._append(ev)        # 追加 events.jsonl，flush + fsync 可选
```

`_scope_snapshot()` 读取：`:ACQuire:SRATe?`、`:ACQuire:MDEPth?`、`:TIMebase:MAIN:SCALe?`、`:TRIGger:POSition?`、`:TRIGger:STATus?`。这些是**事后追溯的元数据**：日后想算"图上 1 格是多少时间"，不用再连设备。

#### 步骤 15.4：未命中也要留痕（可选但推荐）

规则未命中时，若配置了 `pre_buffer_s`，则每 N 秒截一帧作为"背景帧"，同样带 event_id 和 `rule="periodic"`。这样报告里日志是连续的，不会出现"命中间隙里发生了什么"的空白。

**阶段完成标准**

- 命中后 1.5 s 内 `images/<event_id>.png` 与 `events.jsonl` 记录同时存在。
- 用 `png_meta` 读取器能从图片里读回 `event_id`，与 jsonl 一致。
- 连续注入 100 次命中，`event_id` 无重复，`seq` 严格递增。
- 冷却期内重复命中不产生新事件（`cooldown_ms=2000`，1 s 内命中 5 次只出 1 个事件）。
- 录屏进行中触发命中 → `events.jsonl` 出现 `error="scope_busy"`，不产生损坏图片。
- 单测：假 transport 记录命令序列，断言顺序为 `:TRIGger:...` → `:SINGle` → （`:BUS?:DATA?`）→ `:DISPlay:DATA?`，且全程无 `:RUN`。

---

### 阶段 16：BUS 解码同源重建（方案 B，核心）

这一阶段是整份方案的技术核心。**原理：让示波器自己"听" UART，它给出的字节序列和串口日志是同一个信号源，因此不存在时钟问题。**

#### 步骤 16.1：硬件接线

| 示波器 | 接到 | 说明 |
|---|---|---|
| CH2（或任意空闲模拟通道） | DUT 的 **UART TX** | 只需单向；若要看双向，CH3 接 RX |
| GND | DUT GND | 必须共地，否则解码全是乱码 |
| CH1 | 触发器/待测信号 | 保持原有用途 |

电平注意：DHO924S 阈值可设，3.3 V TTL 设 **1.65 V**，5 V TTL 设 **2.5 V**。

若使用 DHO924S 的逻辑分析通道（D0–D15），把 TX 接到 D0 也可，`RS232` 解码与触发都支持数字通道。

#### 步骤 16.2：新增 `src/dho_capture/bus_decode.py`

配置解码器（顺序不能错：先设类型再设参数）：

```python
def configure_rs232(transport, bus: int = 1, channel: str = "CHANnel2",
                    baudrate: int = 115200, threshold_v: float = 1.65,
                    data_bits: int = 8, stop_bits: int = 1,
                    parity: str = "NONE", polarity: str = "POSitive") -> list[str]:
    cmds = [
        f":BUS{bus}:MODE RS232",
        f":BUS{bus}:RS232:TX {channel}",          # TX = 数据源
        f":BUS{bus}:RS232:BAUD {baudrate}",
        f":BUS{bus}:RS232:DBITs {data_bits}",
        f":BUS{bus}:RS232:SBITs {stop_bits}",
        f":BUS{bus}:RS232:PARity {parity}",
        f":BUS{bus}:RS232:POLarity {polarity}",
        f":BUS{bus}:RS232:ENDian LSB",
        f":BUS{bus}:THReshold {threshold_v:g},TX",
        f":BUS{bus}:DISPlay ON",
        f":BUS{bus}:EVENt ON",
    ]
    for c in cmds:
        transport.write(c)
    return cmds
```

解析事件表（手册 3.4.6 的返回格式，已核对原文）：

```python
# :BUS1:DATA? -> "#9000000086PARALLEL\r\nTime,Data,\r\n-2.47us,0,\r\n-2.444us,1,\r\n..."

@dataclass(frozen=True)
class BusEvent:
    t_s: float      # 相对触发点，负数为预触发
    value: int

_UNIT = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1.0, "": 1.0}

def parse_time(token: str) -> float:
    token = token.strip()
    for unit in ("ns", "us", "ms"):
        if token.endswith(unit):
            return float(token[: -len(unit)]) * _UNIT[unit]
    if token.endswith("s"):
        return float(token[:-1]) * 1.0
    return float(token)

def parse_bus_table(raw: bytes) -> list[BusEvent]:
    body, _ = find_binary_block(raw) or (raw, 0)   # 复用 utils/ieee488
    text = body.decode("ascii", errors="replace")
    rows = [r.strip().rstrip(",") for r in text.replace("\r", "").split("\n")]
    out: list[BusEvent] = []
    for row in rows[1:]:                 # 第 0 行是 "PARALLEL"/"RS232" 类型名
        if "," not in row:
            continue
        t_raw, _, v_raw = row.partition(",")
        try:
            out.append(BusEvent(parse_time(t_raw), int(v_raw)))
        except ValueError:
            continue
    return out
```

> **待真机验证（TODO-V1）**：手册只给了 `PARALLEL` 的样例。RS232 模式下事件表是"每字节一条"还是"起始位/数据/停止位各一条"，需要在真机上确认。若为后者，按 `START` 事件取时间戳、按 `DATA` 事件取值即可，`parse_bus_table` 增加一个 `filter_start` 分支。

#### 步骤 16.3：日志行定位算法 `locate_in_table`

```python
@dataclass
class BusMatch:
    t_s: float              # 该行首字节的相对触发时间
    anchor_lines: int       # 用几行做锚点
    matched_chars: int
    confidence: float

def locate_in_table(lines: list[str], events: list[BusEvent],
                    anchor: int = 3) -> BusMatch | None:
    """在解码出的字节流里定位日志行的位置。

    先用最近 anchor 行拼接做锚点消除重复行歧义，失败再退化为单行。
    取最后一次出现（rfind），因为更靠近现在的那个才是本次事件。
    """
    stream = "".join(chr(e.value) for e in events)
    for k in range(min(anchor, len(lines)), 0, -1):
        probe = "".join(lines[-k:])
        idx = stream.rfind(probe)
        if idx < 0:
            continue
        return BusMatch(
            t_s=events[idx].t_s,
            anchor_lines=k,
            matched_chars=len(probe),
            confidence=1.0 if k == anchor else k / anchor,
        )
    return None
```

三个工程细节：

1. **先剔除行尾**：日志行含 `\r\n`，解码流里可能也含。两边都 `strip()` 后再比。
2. **乱码检测**：若 `events` 中 `chr(value)` 落在不可打印区间的比例 > 30%，说明波特率/阈值/接线有问题，直接返回 `None` 并把 `align_method` 置为 `"none"`，**不要给出错误的时间**。宁可没有，不可给错。
3. **窗口限制**：解码表只覆盖屏内内存深度。若日志行超出窗口，`rfind` 会返回 -1，此时退化为 A 方案（`align_method="causal"`），并把 `align_error_us` 置为 `±(行传输时间 + 轮询粒度)`。

#### 步骤 16.4：RS232 硬触发（进阶，可选）

`:TRIGger:MODE RS232` 可以直接按 UART 帧触发：

```text
:TRIGger:MODE RS232
:TRIGger:RS232:SOURce CHANnel2
:TRIGger:RS232:BAUD 115200
:TRIGger:RS232:WIDTh 8
:TRIGger:RS232:STOP 1
:TRIGger:RS232:PARity NONE
:TRIGger:RS232:POLarity POSitive
:TRIGger:RS232:LEVel 1.65
:TRIGger:RS232:WHEN STARt        # 帧起始
# 或 :TRIGger:RS232:WHEN DATA + :TRIGger:RS232:DATA <字节值>
```

**必须说清的能力边界**（手册 3.27.20.4）：

- `WHEN STARt` = **每一帧**都触发，即"每个字符都触发"，**不是"每行触发"**。
- `WHEN DATA` = 指定字节值，只能锁 1 个字节，无法匹配多字节前缀（如 `"ERROR"`）。
- 因此**硬触发不能替代 A 方案的因果绑定**。它的正确用途是：捕获极短瞬态（例如"某个字节后 200 µs 出现的毛刺"），此时软件触发来不及，必须让硬件等在帧边界上。

配置方法：`params.trigger_mode = "rs232"` 时，`CaptureWorker` 改走这段命令；其余流程不变。

**阶段完成标准**

- `dho-capture bus dump --bus 1 --output bus.csv` 能导出 `t_s,value` 两列，行数与屏幕解码行数目视一致。
- 把导出的 `value` 拼成字符串，与同时抓的串口日志**逐字符相同**（这是最有力的验证：同源信号，两路应完全一致）。
- `locate_in_table()` 在 200 行日志上定位成功率 ≥ 95%（剩余为超出解码窗口）。
- 故意把波特率配错 9600（实际 115200），算法返回 `None` 而不是错误时间。
- 重复行（同一句打印 3 次）定位到最后一次。
- 真机验证：图上该行的起始字节位置与 `t_s` 换算的屏幕横坐标偏差 ≤ 1 个网格的 1%。

---

### 阶段 17：时钟标定（方案 C，无接线兜底）

仅当无法接线（B 不可用）、又需要跨会话对齐时才做。**先明确它的精度天花板**：受 `poll_interval/2` 与串口到达抖动限制，实际 **±5~30 ms**。

#### 步骤 17.1：软件往返标定

```python
def calibrate_rtt(transport, clock: Clock, samples: int = 20) -> dict[str, Any]:
    """用 SCPI 往返测单程延迟的一半作为 offset 的置信半径。"""
    rtts = []
    for _ in range(samples):
        t0 = clock.mono()
        transport.query("*IDN?")
        rtts.append(clock.mono() - t0)
    rtts.sort()
    best = rtts[len(rtts) // 2]           # 取中位数，抗单次 USB 抖动
    return {
        "method": "rtt",
        "rtt_ns_median": best,
        "uncertainty_ns": best // 2,
        "samples": samples,
        "note": "仅覆盖SCPI链路；串口侧延迟需按 latency_timer 单独计入",
    }
```

注意：**这个数字不是 offset**。示波器没有 RTC，offset 无从定义。它只能作为"误差预算"的一项，写进 `calibration.json` 供报告标注置信区间。**不要把 RTT 当成 offset 用**——这是最常见的错误。

#### 步骤 17.2：电气锚点标定（推荐做法）

让 DUT 在打印同步行的同时翻转一个 GPIO，且该 GPIO 接 CH1、并作为**边沿触发源**：

```
固件：GPIO_SET()  →  printf("SYNC %llu\n", tick)
       ↑ 两者间隔 d_fw，需实测（通常 1~20 µs）
```

则：触发时刻 ≈ 日志发出的时刻 + `d_fw` + UART 传输时间。多次采样后取中位数，得到"日志行 → 触发"的系统延迟 `d_sys`，写入 `calibration.json`：

```json
{
  "method": "gpio_anchor",
  "channel": "CHANnel1",
  "d_sys_us_median": 218.4,
  "uncertainty_us": 3000,
  "poll_interval_ms": 5,
  "samples": 30,
  "valid_until": "2026-12-10T10:00:00+08:00",
  "note": "不确定度主要由轮询粒度决定；换 USB 口或重装驱动后必须重标"
}
```

#### 步骤 17.3：标定有效期

标定结果与"USB 口 + 驱动 + 波特率 + 固件版本"绑定。任何一项变化（换口、重装驱动、改波特率、烧新固件）都会让 `d_sys` 漂移，必须重标。`calibration.json` 记录上述指纹，`session.json` 里比对，不一致时在报告顶部打黄标。

**阶段完成标准**

- `dho-capture align calibrate --method gpio --samples 30` 输出 `calibration.json`，且 30 次 `d_sys` 的标准差 < 5 ms。
- 重复标定两次，中位数偏差 < 3 ms。
- 故意换 USB 口后重跑，工具能检测到指纹变化并提示重标。
- 报告中明确显示"对齐方式：gpio_anchor，置信区间 ±3 ms"——**不允许只给一个时间数字而不给误差**。

---

### 阶段 18：离线报告与工具化

#### 步骤 18.1：`correlation.csv`

固定列，便于丢进 Excel：

```csv
event_id,seq,mono_ns,wall_iso,line_no,rule,action,line,image,image_sha256,\
trigger_status,t_trig_rel_us,align_method,align_error_us,error
```

#### 步骤 18.2：`report.html`（单文件，无外部依赖）

一屏三栏：

```
┌──────────────┬────────────────────────┬──────────────┐
│ 事件列表      │ 选中事件的图片           │ 该行前后的日志 │
│ EVT-...-0007 │  <img src=images/...>  │ 高亮命中行     │
│ 10:41:12.003 │  图上叠加 t_s 标记线     │ ↑↓ 翻前后 5 行 │
└──────────────┴────────────────────────┴──────────────┘
底部：时间轴（事件点 + 图片缩略图），点击跳转
```

- 图片用相对路径 `images/<event_id>.png`，整个 `sessions/<sid>/` 目录可整体拷走。
- 每个事件有锚点 `<a id="EVT-...">`，方便贴链接。
- 顶部固定显示：设备型号/固件、采样率、时基、对齐方式与置信区间。**这行元数据是报告可信度的来源，不能省。**

#### 步骤 18.3：CLI

```bash
dho-capture serial-sync run --port COM5 --session S1          # 启动采集 + 联动
dho-capture serial-sync run --port COM5 --no-scope            # 只抓日志，验证串口链路
dho-capture bus enable --bus 1 --tx CHANnel2 --baud 115200    # 配置示波器解码
dho-capture bus dump --bus 1 --output bus.csv                 # 导出解码事件表
dho-capture align calibrate --method gpio --samples 30        # 标定
dho-capture serial-sync report --session S1                   # 生成 report.html + csv
dho-capture serial-sync verify --session S1                   # 一致性自检
```

`verify` 做的事（很重要，是对"匹配是否可信"的自动化检查）：

1. 每个 `image` 文件存在，`sha256` 与记录一致。
2. 每个图片内嵌 `event_id` 与记录一致。
3. `mono_ns` 单调递增。
4. 有 `t_trig_rel_us` 的事件，其 `align_method` 必须是 `bus`；否则应有 `align_error_us`。
5. 报告汇总：总事件数、`scope_busy` 数、`align=none` 数、丢行数。

**阶段完成标准**

- `report.html` 用浏览器直接打开（`file://`）即可用，无 JS 报错、无外部请求。
- 把整个 `sessions/S1` 目录拷到另一台机器，报告仍完整可读。
- `verify` 在全绿的会话上返回码 0；手动改坏一张图的字节后返回码非 0 并指出是哪个 event_id。

---

## 7. 数据结构汇总

### `events.jsonl`（每行一个 JSON）

```json
{"type":"session_start","sid":"S1","mono_ns":1849204712003,"wall":"2026-12-09T10:41:12.003412",
 "scope":{"idn":"RIGOL TECHNOLOGIES,DHO924S,...","model":"DHO924S","firmware":"00.01.04"},
 "serial":{"port":"COM5","baudrate":115200},"align":{"method":"bus","bus":1,"channel":"CHANnel2"}}

{"type":"hit","event_id":"EVT-20261209T104112-0007-a3f1","seq":7,
 "mono_ns":1849204731518,"wall":"2026-12-09T10:41:12.034120",
 "line_no":4821,"rule":"error_keyword","action":"trigger_capture","line":"ERROR: uart timeout",
 "image":"images/EVT-20261209T104112-0007-a3f1.png",
 "image_sha256":"9f2c...",
 "trigger_status":"TD",
 "t_trig_rel_us":-1180.0,"align_method":"bus","align_error_us":0.1,
 "scope":{"srate":10000000.0,"mdepth":"1M","timebase_s_div":2e-4,"trig_pos":0.0},
 "error":""}

{"type":"drop","mono_ns":...,"dropped":300,"reason":"raw_queue_full"}
{"type":"reconnect","mono_ns":...,"port":"COM5","attempt":2}
```

### `calibration.json`

见步骤 17.2。字段：`method / uncertainty_us / samples / fingerprints{port,driver,baud,firmware} / valid_until`。

---

## 8. HTTP 接口（扩展阶段 9）

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/v1/serial/sync/status` | 会话、队列深度、丢弃数、对齐方式 |
| POST | `/api/v1/serial/sync/start` | 启动会话 |
| POST | `/api/v1/serial/sync/stop` | 停止并落盘 |
| GET | `/api/v1/events` | 分页查询事件（按时间/规则/是否有图） |
| GET | `/api/v1/events/{event_id}` | 单事件详情（含图片 URL） |
| GET | `/api/v1/bus/{n}/dump` | 解码事件表（CSV 或 JSON） |
| POST | `/api/v1/align/calibrate` | 触发标定 |
| POST | `/api/v1/serial/sync/report` | 生成报告 |

复用阶段 11 已规划的 `/api/v1/serial/*`，不重复。

---

## 9. 测试方案

### 9.1 单元测试（`tests/`）

| 文件 | 覆盖 |
|---|---|
| `test_clock.py` | 单调性；墙钟换算不跳变（注入假的 `time.time_ns`） |
| `test_serial_link.py` | 假串口注入；无换行截断；断线重连；`timeout` 保证 `stop()` 可退出 |
| `test_rules.py` | 五种 match；冷却期；捕获组提取 |
| `test_correlate.py` | event_id 唯一/格式；`hit_q` 反压不丢；`raw_q` 满时 drop 计数 |
| `test_bus_decode.py` | 时间单位解析（ns/us/ms/负值）；TMC 头剥离；乱码检测 |
| `test_align.py` | `locate_in_table` 重复行取最后；超窗退化；返回 `None` 不给错值 |
| `test_png_meta.py` | 注入后原图字节完全不变（除新增 chunk）；重复注入替换而非叠加；CRC 正确 |

### 9.2 时序测试（`test_sync_timing.py`）

用假 transport（`examples/mock_scope.py` 已在），把截图函数替换成 `time.sleep(0.5)`，断言：

- 截图阻塞 0.5 s 期间，串口读线程不受影响（注入 6000 字节，`dropped == 0`）。
- 命令顺序：`:SINGle` 之后**没有** `:RUN`。
- 20 次连续命中，`events.jsonl` 的 `mono_ns` 严格递增。

### 9.3 一致性测试（需真机）

`dho-capture serial-sync verify --session S1`，把上面"阶段完成标准"里的检查全部自动化。

---

## 10. 硬件联调 checklist

按顺序做，任一步不过不要往下走。

1. **接线**：CH2 接 DUT TX，GND 共地，阈值 1.65 V。用示波器 AUTO 看 CH2 是否能看到 UART 波形（空闲高电平）。
2. **解码**：`dho-capture bus enable --bus 1 --tx CHANnel2 --baud 115200`，肉眼确认屏幕上的解码字符与串口日志一致。
3. **导出**：`dho-capture bus dump --bus 1 --output bus.csv`，检查 `t_s` 列有正有负（负 = 预触发），说明时间基准正确。
4. **同源比对**：把 `bus.csv` 拼成字符串，与串口日志做 diff。**逐字符相同才算通过。**
5. **因果绑定**：注入一行 `ERROR`，确认 1.5 s 内有图片，且图片 tEXt 里的 `event_id` 与 jsonl 一致。
6. **抗压**：以 1 kHz 打印（115200 下建议改用 921600），持续 10 分钟，检查 `dropped`。
7. **异常**：运行中拔串口 / 拔 USB 数据线 / 把 `:TRIGger:SWEep` 改成 AUTO，各跑一次，确认都有明确错误信息且不崩。

---

## 11. 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| 截图 0.5 s 期间串口溢出 | 静默丢行 | 读线程与截图线程分离 + `timeout` + 有界队列 + `dropped` 计数 |
| FTDI latency timer 16 ms | 时间戳整体后移且抖动 | 改 1 ms；或在报告中计入并标注 |
| 轮询触发 ±25 ms | L2 精度被 A 方案锁死 | 用 B 方案绕开；降 `poll_interval_ms` 到 5 |
| 单次触发后误发 `:RUN` | 截图期间波形被刷新，图不对 | `CaptureWorker` 明确不发 `:RUN`，单测断言 |
| 录制功能开启时 `:SINGle` 无效 | 永远等不到触发 | 截图前读 `:RECord:WRECord:ENABle?`，为 ON 则先 OFF |
| 解码乱码（波特率/阈值/共地） | 给出错误的 `t_s` | 乱码率 > 30% 直接返回 `None`，宁可无不可错 |
| `:BUS:DATA?` 覆盖范围有限 | 超窗行无法定位 | 退化为 `align_method="causal"` 并标注误差 |
| 多字节日志跨 UART 帧 | 解码流拼接错位 | 用"最近 3 行拼接"做锚点，提高唯一性 |
| USB 热插拔导致 SCPI 半包 | 图片损坏 | 复用 `find_binary_block`，失败重试一次后放弃并记 `error` |
| NTP 步进 | 事件顺序错乱 | 排序只用 `mono_ns`，墙钟仅展示 |
| 端口被其它工具占用（串口助手） | 打不开串口 | 启动时明确报 `PermissionError`，提示关闭占用程序 |
| 报告体积过大 | 打开卡顿 | 图片缩略图懒加载；默认 `loading="lazy"` |

---

## 12. 验收标准

1. 串口打印 `ERROR` 后 **1.5 s 内**生成带 `event_id` 的图片，`events.jsonl` 有对应记录。
2. 从图片文件本身（不查任何数据库）能读出 `event_id` 并经 `/api/v1/events/{id}` 反查到原始日志行。
3. 开启 B 方案后，`bus.csv` 拼出的字符串与串口日志**逐字符一致**。
4. 同一行日志在图上定位误差 ≤ 2 个采样点（10 Msa/s 时 ≤ 200 ns）。
5. 115200 波特率连续 30 分钟，`dropped` 为 0 或有明确计数且原因可查。
6. 断线重连后事件序号连续、无重复 `event_id`。
7. 1000 次触发无 `event_id` 冲突、无图片覆盖。
8. `verify` 在正常会话上返回 0，在篡改过的会话上返回非 0 并定位到具体事件。
9. 报告在离线机器上可完整打开，包含对齐方式与置信区间。
10. 所有"等不到触发/串口打不开/解码失败"都有可读错误，不出现裸 traceback。

---

## 13. 与 plan.md 的关系

| plan.md 阶段 11 | 本文 |
|---|---|
| 串口连接、落盘、环形缓冲 | 步骤 14.2/14.4 继承，只补单调时钟与背压 |
| 规则引擎、五种 match | 步骤 15.1 继承，不重新设计 |
| `capture` / `trigger_capture` / `record_screen` 动作 | 步骤 15.3 在其上加 `event_id` 与元数据 |
| 冷却去重、`trigger_events.jsonl` | 步骤 15.2 升级为 `events.jsonl` + `correlation.csv` |
| — | **本文新增**：B 方案同源重建、时钟标定、PNG 自描述、离线报告、一致性自检 |

阶段 11 解决"命中就拍一张"，本文解决"拍的那张怎么证明是那一行"。**两者不冲突，阶段 11 的规则引擎是本文的输入。**

---

## 14. 最小可用路径（半天可跑通）

如果只想尽快看到效果，按这个顺序做，跳过 B/C：

1. `clock.py` + `serial_link.py`（步骤 14.1/14.2）。
2. `rules.py` + `correlate.py` + `CaptureWorker`（步骤 15.1~15.3）。
3. PNG tEXt 注入（步骤 4.5）。
4. `correlation.csv` + 一个简版 `report.html`（步骤 18.1/18.2）。

此时你已经拿到：**每张图都唯一对应一行日志，且图自己带着证据。** L2 的µs级精度留着以后接 CH2 再做。
