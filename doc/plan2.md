# 串口日志 ↔ 示波器 波形数据/图片 匹配与证据链方案

> 2026-12-09 初稿；2026-12-09 二次审核修订（v2）：证据主体从"图片"修正为"波形数据"，新增证据链设计（§4.7）、开源方案对比（§0.5）、离线 UART 复算交叉验证（步骤 16.5），吸收真机实测坑（read_raw 分片、复合命令错位）。
> 2026-12-10 实现修订（v3）：**修正采集时序**——原设计"命中后才配置触发并 `:SINGle` 武装"是错的，日志事件早已过去，抓到的是之后的另一个触发事件。改为 `freeze` 默认模式：会话启动时预置触发条件并让示波器连续采集，命中第一件事发 `:STOP` 冻结预触发缓冲（§4.4、步骤 15.3、架构图同步更新）；`rearm` 保留为兼容旧行为，GUI 可切换。同时实现三个动作的真实差异与 GUI 大小写选项。
>
> 2026-12-10 实现修订（v4）：补 `resume_after_capture`（默认 `true`）——`freeze` 冻结后若永不 `:RUN`，同一会话的第二次命中会停在一份已经冻结的内存上，把上一张画面当成新证据存档。现在改为证据全部落盘并算完哈希后再重新预置触发 + `:RUN`，使连续抓拍每次都拿到新波形；恢复失败不影响已存证据。顺带修正 GUI「应用触发设置」未同步到 `config.trigger`、导致 freeze 预置用旧值的缺陷。
> 配套 `doc/plan.md`（阶段 11 已规划串口捕获与规则联动，阶段 7 规划波形读取）
> 本文解决一个问题：**怎么让"某一行串口日志"和"某一次采集的波形数据"对得上，并组成一条事后可复核、可防篡改的证据链。**
> 前置状态：`trigger.py`（单次触发/触发等待）、`screenshot.py`（`:DISPlay:DATA?`）、`record.py`、`server.py`（全局锁 + 任务）已可用；`config.py` 已有 `[serial]` 段；**串口读取模块与波形读取（plan.md 阶段 7）尚未实现，阶段 16 前必须先补**。

---

## 0. 结论速览

**证据主体是波形数据（`:WAVeform:DATA?`），不是图片。** 图片只是示波器的"渲染意见"——分辨率 1024×600、量程被屏幕压缩、还不能证明没被截图工具改过。波形原始采样点 + 前导码（`XORigin/XINCrement/XREFerence`）才是可以离线复算、经得起质疑的证据。图片作为"人眼可读的辅助材料"与波形数据同 event_id 存档。

| 做法 | 精度 | 代价 | 定位 |
|---|---|---|---|
| **A. 事件 ID 因果绑定** | 归属 100%（逻辑上不可能错） | 无额外硬件 | **必做**，这是"匹配"的地基 |
| **B. BUS 解码同源重建** | µs 级（1 个采样点） | 1 根线把 UART 接到 CH2 | **推荐**，唯一能做到"波形里第几微秒就是这行日志" |
| **C. 离线 UART 复算** | 同 B（µs 级） | 无（复用 B 的接线） | **证据链闭环**：从波形原始数据独立解出 UART，与日志三方互证 |
| D. 时钟偏移标定 | ±5 ~ 30 ms | 无 | 兜底，仅在无法接线时用 |
| E. 直接比对时间戳 | ±0.5 ~ 2000 ms 随机 | — | **不可行，不要做** |

一句话：**A 建立"哪行日志 ↔ 哪次采集"的映射，B 把映射精确到采样点，C 用独立算法复算一遍证明 B 没算错；时间戳只配做检索索引。** 证据链的完整性由哈希链（§4.7）保证。

---

## 0.5 开源方案对比（审核结论：没有现成可用的更好方案）

2026-12-09 调研 GitHub 与相关生态，**没有找到任何"串口日志 ↔ 示波器采集对齐 + 证据链"的现成工具**。找到的最接近者及其借鉴价值：

| 项目 | 它在做什么 | 与本需求的关系 | 可借鉴 |
|---|---|---|---|
| sigrok / PulseView（455★级） | LA/示波器采集 + 131 解码器 | 采集是它做，**对齐与证据链完全空白**；且 DHO924S 不在支持列表（见 `doc/sigrok_comparison.md`） | 解码器可离线复用（方案 C 的备选实现） |
| xRayScope（github.com/zhaory/xRayScope） | 串口调试助手 + µs 时间戳 | 只做串口一侧 | **`timeBeginPeriod(1)`**：Windows 默认定时器 15.6 ms，调到 1 ms 才能谈打戳精度；其实测数据（Win11 下 5 ms 周期发送抖动 σ≈78 ms）已吸收进 §2.6 |
| Serial-Oscilloscope / SmartSerialScope | 串口数据画波形 | 名字像，功能完全不同（串口数值可视化） | 无 |
| Saleae Logic 2（闭源软件 + Python API） | LA 采集，自带 CSV/VCD/binary 导出 | 若买一台 Logic，可作为"波形数据 + 时间戳"的**外接替代路线**（替代本文 B/C 的接线方案，架构不变） | `export_data2()` 的时间戳导出格式；模拟+数字混合采集（MSO API） |
| labgrid（Pengutronix，pytest 生态） | 嵌入式板卡测试框架 | 有电源/串口/网络抽象，**无示波器与证据链概念** | pytest fixture 组织方式可参考 |
| 各类 SCPI 自动化教程文章 | pyvisa 测量 → Excel 报告 | 只到"测个数"，没有对齐、没有证据 | 无 |

结论：**这条路没有轮子可抄，本方案的设计（同源重建 + 哈希链）在开源界找不到先例，方向上自证成立即可，不需要改动架构去凑某个现有项目。** 若团队后续采购 Saleae Logic，可把 §16 的 BUS 解码换成 LA 通道，架构不变（都是"波形 → 解出 UART 字节 → 与日志互证"）。

---

## 1. 先厘清"匹配"的四个层次

很多人把这几件事混成一件事，于是方案必然失败。

| 层次 | 问题 | 需要什么 | 本项目能否做到 |
|---|---|---|---|
| **L0 完整性** | 证据没被改过、顺序没被重排？ | 哈希链 + 固定格式 | 可以（§4.7） |
| **L1 归属** | 这次采集属于哪一行日志？ | 因果链 + 唯一 ID | 可以，且必须 100% |
| **L2 时间定位** | 波形里哪一点，对应日志这一刻？ | 同一时基的观测 | 可以（B 方案，µs 级） |
| **L3 语义对应** | 波形里的字节，是不是这一行文字？ | 波形里能看见 UART 帧 | 可以（B 附带产物；C 独立复算确认） |

真正难的是 L2。L1 是工程纪律问题，L0 是格式设计问题，都不是算法问题。

---

## 2. 为什么"时间戳对齐"走不通（六个硬事实）

这六条都能在现有代码库、官方手册或公开实测数据里验证，任何一条都足以让时间戳对齐失效。

### 2.1 示波器没有可读的实时时钟

实测 `doc/DHO800900_ProgrammingGuide_EN.pdf`（452 页）全文检索：`SYSTem:TIME` 出现 **0 次**，只有 `:SYSTem:DATE <year>,<month>,<day>` 这种**写入**接口，没有 `?` 查询。

> 结论：无法从示波器读到"当前时刻"，因此**不存在** `scope_time` 这个量，任何"用两边时间戳相减"的公式都缺一项。

### 2.2 一次完整采集（波形 + 截图）要 1 ~ 4 s

`record.py` 顶部注释已记录实测值：DHO924S 上一个 `:DISPlay:DATA?` 往返 0.4–0.6 s，所以录屏上限只有 2–3 fps。波形数据更大：1M 点 WORD 模式约 2 MB，受 pyvisa 20480 B/片限制要循环读约 100 次（真机实测见 4.4-5）。

**但这不影响正确性**——这是最容易搞错的一点，单独说明：

```
错误理解：读取慢 → 读到的是 0.5s 之后的波形 → 和日志错位
正确理解：命中瞬间先 :STOP 冻结（见 §4.4 freeze 模式），再慢慢读 →
         波形数据/图片内容 = 冻结那一刻的内存，读多慢都一样
         读取耗时只影响"我什么时候拿到文件"，不影响"文件里是什么"
```

所以延迟只污染"归属判断"，不污染"证据内容"。而归属由 A 方案的 event_id 解决。
但要注意：**命中 → `:STOP` 这段延迟不能让事件滚出预触发缓冲**，因此时基窗口必须够大（≥ 200 ms/div，见 §4.4）；这与"读取慢"是两件事。

### 2.3 USB-TTL 转换器有 16 ms 的隐形延迟

FTDI 芯片默认 `Latency Timer = 16 ms`：字节早就到了芯片，但驱动要等 16 ms 才批量上报。这直接叠加在**每一行**日志的接收时间戳上，而且抖动方向随机。

> 处理：设备管理器 → 端口 → 高级 → Latency Timer 改成 **1 ms**。CH340/CP210x 无此选项，但批处理行为类似，需实测标定。

### 2.4 串口本身的时间分辨率只有毫秒级

115200 8N1 = 每字节 10 bit = 86.8 µs。一行 60 字符 = **5.2 ms** 的物理传输时间。也就是说，两行日志"谁先谁后"的判定精度天然是 5.2 ms 量级，再叠加 2.3 的 16 ms。

提速手段：波特率升到 921600，60 字符降到 0.65 ms。这是**零成本**改善对齐精度的第一步。

### 2.5 被测设备自己打印的时间戳不可信

MCU 的 `printf` 时间戳来自它自己的 SysTick，和 PC 时钟没有任何关系，且往往只有 ms 精度、还会因中断丢失而跳变。**它能用于"行内相对顺序"，不能用于"与采集对齐"。**

### 2.6 Windows 的调度抖动远比想象的大

PC 侧打戳的精度受 OS 调度支配。两个公开事实：

- Windows 默认时钟中断周期 **15.6 ms**，`time.sleep()` 的实际唤醒时刻按它取整。
- xRayScope 项目的实测数据（公开文档）：**Win11 下以 5 ms 周期发送，抖动 σ ≈ 78 ms**；同样代码在 Linux PREEMPT RT 隔离核上 σ < 5 µs。差距来自 Windows 的调度器与 USB 协议栈行为，不是 Python 慢。

> 处理：
> 1. 采集启动时调用 `timeBeginPeriod(1)`（ctypes，`winmm.dll`），把定时精度从 15.6 ms 降到 1 ms，退出前 `timeEndPeriod(1)` 恢复。
> 2. **承认打戳抖动 ±几十 ms 的现实**，任何"精度声明"只限 B/C 方案的示波器侧时间——PC 时间戳只用于排序和检索，不用于定量对齐。这是本方案把定量精度完全寄托在示波器内部时基上的根本原因。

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
   |        (方案 B/C, 1 根杜邦线)                  |
   +-- UART TX --> 示波器 CH2 --+                   |
                                |                   |
                     :BUS1:MODE RS232               |
                     :BUS1:DATA?  --> 解码事件表 ---+---+
                                                        |
                                                        v
                              CaptureWorker（单线程，独占全局锁）
                     启动会话时：预置 :TRIGger:* + :RUN（连续采集）
                               1. :STOP 立即冻结  ← 命中后第一条命令
                                  （预触发缓冲里仍保有日志那一刻）
                               2. 冻结后不再发 :RUN
                               3. :BUS1:DATA?    取解码表，算 t_trig_rel_us
                               4. :WAVeform:...   取波形原始数据（主证据）
                               5. :DISPlay:DATA?  截图（辅助证据）
                               6. 波形/图片内嵌 event_id；算哈希、串链
                               7. 追加 events.jsonl（prev_hash 链）
                                                        |
                                                        v
                 sessions/<sid>/{events.jsonl, waveforms/, images/, logs/,
                                 calibration.json, report.html}
```

四条路径的分工：

- **A（主）**：规则命中 → 生成 `event_id` → 按此 ID 采集 → ID 同时写进波形/图片和 jsonl。**这是"匹配"的定义来源。**
- **B（增强）**：UART 接到 CH2，示波器自己解码，`:BUS<n>:DATA?` 吐出 `时间,数据` 表。用日志文本去这张表里做**字符串匹配**，直接得到"这行日志在触发后第几微秒"。**完全免疫时钟问题**——因为两边是同一个信号源。
- **C（闭环）**：从**波形原始数据**出发，用独立实现的 UART 解码器离线解出字节流，与串口日志、BUS 解码表**三方互证**。B 证明"对得上"，C 证明"B 没算错"——证据链的交叉验证环节。
- **D（兜底）**：不能接线时，用已知电气事件标定 offset，只给到 ms 级精度。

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
├── events.jsonl          事件流，一行一事件，追加写，含 prev_hash 链（§4.7）
├── calibration.json      时钟/通道标定结果
├── logs/serial-<date>.log  原始日志（与阶段 11 一致）
├── waveforms/EVT-...-0007.csv   波形原始数据 + 时间轴（主证据）
├── images/EVT-...-0007.png     截图（辅助证据，PNG tEXt 带 event_id）
├── bus/EVT-...-0007.csv        该事件的 BUS 解码事件表（可选）
└── report.html           离线报告：时间轴 + 波形/图片 + 日志高亮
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

### 4.4 顺序：启动时预置触发 → 命中即冻结 → 取解码表 → 取波形 → 截图

> **v3 修正（2026-12-10）**：原方案是"命中后 `ctrl.apply(cfg)` → `ctrl.single()` → 等 TD"，这是错的。串口日志到达 PC 时，对应的电气事件早已过去；此刻再去配置触发源/边沿/电平并武装单次触发，抓到的是**之后发生的另一个触发事件**，与那行日志没有任何因果或时间关系。用户在实际使用中指出了这一点。

正确的 `freeze` 模式把"配置触发"提前到**会话启动时**，命中后只做冻结与读取：

```python
# —— 会话启动时（SerialSyncService.start，仅一次）——
ctrl = TriggerController(transport)
ctrl.apply(TriggerConfig(..., sweep="AUTO"))   # 触发源/边沿/电平
ctrl.run()                                    # 示波器连续采集，波形内存持续滚动

# —— 规则命中时（CaptureWorker._capture，第一件事就是冻结）——
ctrl.stop()                             # :STOP —— 唯一需要抢时间的命令
# 冻结后内存不再变化，预触发缓冲里仍保有日志发出那一刻的波形
bus = query_bus_table(transport, bus_no) # :BUS<n>:DATA?  ← 先取表
wave = read_waveform(transport, channels) # :WAVeform:DATA? ← 再取主证据
png = capture_image(transport, "PNG")    # 最后截图（辅助证据）
```

**为什么必须这样**：冻结前的所有延迟（串口 16 ms latency timer、Windows 调度抖动、Python 队列）都在"日志到达 PC"之后，但波形内存是**连续滚动**的，只要时基窗口覆盖这段延迟，日志那一刻的采样点就还在预触发缓冲里。而 `rearm` 模式（命中后才 `:SINGle`）把整段延迟暴露在"武装之前"，波形必然错过事件。

**时基窗口要求**：`命中 → :STOP` 的端到端延迟约 0.1~0.5 s（见 §2.6），因此水平时基必须大于该值，建议 **≥ 200 ms/div**（10 div 屏 ≈ 2 s 窗口）。时基太小会导致事件滚出缓冲，此时应增大时基或降低主机侧延迟。

配置：`[serial.sync] capture_mode = "freeze"`（默认）、`prearm = true`、`resume_after_capture = true`（证据落盘后自动 `:RUN`，连续抓拍必需）。`rearm` 仅在需要"抓日志之后的下一个硬件触发事件"这种特殊场景使用，GUI 的「采集模式」下拉可切换；Web 请求也可带 `capture_mode` / `resume_after_capture` 覆盖，不改动 TOML。

**窗口长度**：由屏幕格数决定，不是软件参数——`时基 × 10 div`，触发点默认居中（`TRIGger:POSition = 0`）即**触发前 5 格 / 后 5 格**；200 ms/div ⇒ 总 2 s、前后各 1 s。后触发侧实际只填到 `:STOP` 到达为止，故仍需 `5 × 时基 >` 冻结延迟。`rearm` 的 `:SINGle` 会采满整屏，前后两半都完整，但语义是"日志之后的新触发"。

注意：

1. 冻结（`:STOP`）后**在证据读完之前不要发 `:RUN`**，否则波形/图像会在读取期间被刷新。证据全部落盘并算完哈希后，若 `resume_after_capture = true`（默认），服务重新预置触发并 `:RUN`，让下一次命中看到新波形。没有这一步，同会话的第二次命中会把上一张冻结画面当成新证据存档（错误证据，比漏抓更糟）。`rearm` 模式则重新 `:SINGle`。
2. `:BUS<n>:DATA?` 与波形读取必须在截图**之前**——先取证据，再取"漂亮图"；截图失败时不应丢掉已到手的数据。
3. 若 `:RECord:WRECord:ENABle` 为 ON，触发/扫描行为异常（手册阶段 6 已验证 `:SINGle` 无效），采集前必须关录制。
4. **禁止复合命令**（真机实测 2026-12-09：`:RUN;:STOP` 返回 `-100,"Command err"`，且超时会让后续 `:SYSTem:ERRor?` 应答整体错位一格）。所有 SCPI 一条一条发，绝不使用 `;` 拼接。
5. **波形读取必须循环累积**（真机实测 2026-12-09：pyvisa `read_raw()` 单次最多 20480 字节；1M 点 WORD 模式约 2 MB，需 ~100 次循环读满）。块头解析失败时退化为"按声明长度收满"，收不满时报错而不是存半截。截图侧同类坑已用"搜 PNG 魔数 + 收到 IEND"解决（`tools/capture_pyvisa.py` 的 `read_full_block()`），波形侧逻辑等价，建议直接抽公共函数复用。
6. pyvisa 路径下超时后**重开会话即恢复**，不需要断电（真机已验证）；断电只对自研 WinUSB 通道的假死有效。超时重试策略：重开一次，再失败则事件记 `error` 放弃。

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

### 4.7 证据链设计

"对得上"只是起点，"事后能证明对得上、且没被改过"才是目标。一个事件（hit）的证据链由五类要素组成：

| 编号 | 证据要素 | 载体 | 证明什么 |
|---|---|---|---|
| E1 | 串口日志行 | `logs/serial-*.log`（含 `mono_ns`） | "设备说了这句话" |
| E2 | 触发上下文 | `events.jsonl`：规则名、命令序列、`trigger_status` | "这句话导致了一次采集" |
| E3 | 波形原始数据 | `waveforms/<event_id>.csv` + 前导码 | "信号本身长这样" |
| E4 | BUS 解码表 | `bus/<event_id>.csv` | "示波器从波形里解出了这行字" |
| E5 | 截图 | `images/<event_id>.png`（tEXt 内嵌 event_id） | "示波器当时屏幕上显示的就是它" |

链式哈希（防篡改 + 防重排）：

```python
def event_digest(record: dict) -> str:
    """对证据要素的规范化序列做哈希；字段顺序固定，排除 prev_hash 自身。"""
    payload = json.dumps(record, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()

# 追加事件时：
record["prev_hash"] = self.last_digest          # 上一个事件的 digest
record["digest"] = event_digest(record)        # 本事件 digest（含 prev_hash）
self.last_digest = record["digest"]
```

性质与代价（诚实说明）：

- 每个事件的 `digest` 覆盖其 `prev_hash` → **改任何一个历史事件的内容或顺序，其后所有 digest 都对不上**。校验是 O(n) 一遍扫描。
- 这是**防误改/防悄悄篡改**，不是密码学级别的防伪造（哈希密钥不保密，攻击者可整条链重算）。对测试证据场景足够；若要防真小人，追加一个只有写入方持有的 HMAC 密钥即可，留作扩展。
- 波形/图片文件的完整性用文件级 `sha256` 记录在事件里（E3/E5 各一个字段），文件本身不进哈希链——2 MB 波形做 30 次事件哈希会拖慢追加。

**证据链的"闭环"不是链式哈希，而是交叉验证**（步骤 16.5）：同一行日志在 E1（串口原文）、E4（示波器解码）、E3 复算（自研回放解码）三处独立出现且一致，才宣告"对上"。哈希链只保证这三个副本没被换过。

---

## 5. 延迟预算（DHO924S 实测 + 手册推导）

| 环节 | 典型耗时 | 引入的不确定度 | 处理办法 |
|---|---|---|---|
| DUT 发出日志 → UART 传输完 | 0.65–5.2 ms | 与行长度成正比 | 提高波特率 |
| USB-TTL 上报 PC | **16 ms（默认）** | ±16 ms 随机 | Latency Timer → 1 ms |
| `read()` 返回 → 打戳 | < 50 µs | 可忽略 | 读线程只打戳不解析 |
| 规则匹配 | < 100 µs | 可忽略 | regex 预编译 |
| 入队 | ~0 | 0 | 有界队列 + 背压 |
| SCPI 写 `:STOP`（命中 → 冻结） | 1–5 ms | ±2 ms | **唯一需要抢时间的命令**（§4.4 freeze） |
| 等待触发（轮询 `:TRIGger:STATus?`） | — | — | freeze 模式下**不存在**：触发条件在会话启动时已预置且连续采集；仅 `rearm` 模式有此项（25 ms 抖动，最大误差源） |
| 冻结 → 内存停止刷新 | 0 | 0（硬件保证） | `:STOP` 即冻结 |
| `:BUS<n>:DATA?` | 20–80 ms | 0（内容是历史数据） | — |
| `:WAVeform:DATA?`（1M 点 WORD，2 MB） | **0.5–3 s**（受 20480 B/片限制，约 100 次循环读） | **0（不污染内容）** | 分片累积 + 声明长度校验 |
| `:DISPlay:DATA?` | **400–600 ms** | **0（不污染内容）** | — |
| 落盘 + jsonl 追加（含哈希） | 2–10 ms | 0 | — |
| **端到端（日志→文件）** | **~1–4 s** | — | 可接受 |
| **波形内容的对齐误差** | **A 方案：逻辑 0；B/C 方案：1/SRATe** | — | — |

关键读法：**端到端数秒是"响应延迟"，不是"对齐误差"。** 两者必须分开看，否则会误以为方案不可用。也正因为它在秒级，`hit_q` 反压（4.3）才必须存在：1 kHz 日志下连续命中会天然限流到 ~1 事件/秒，多余命中如实记 `scope_busy`。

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
freeze_before_capture = true      # false 是 rearm 的旧别名
capture_mode = "freeze"           # freeze | rearm
prearm = true                     # 会话启动时预置触发 + :RUN
resume_after_capture = true       # 证据落盘后重新预置 + :RUN（连续抓拍必需）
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
- 读线程在 2 s 阻塞（模拟一次完整采集）期间，注入 6000 字节，`dropped == 0`（验证 `timeout` 与缓冲设置合理，读线程不被采集拖死）。

---

### 阶段 15：事件绑定与因果采集（方案 A）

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
    # 填充于采集完成后
    waveform: str = ""             # waveforms/<event_id>.csv（主证据）
    waveform_sha256: str = ""
    waveform_points: int = 0
    image: str = ""                 # images/<event_id>.png（辅助证据）
    image_sha256: str = ""
    trigger_status: str = ""
    t_trig_rel_us: float | None = None   # B 方案填
    align_method: str = "causal"
    align_error_us: float | None = None
    cross_check: str = ""           # "ok" | "mismatch" | "skipped"（步骤 16.5）
    prev_hash: str = ""             # 证据链（§4.7）
    digest: str = ""
    scope: dict[str, Any] = field(default_factory=dict)  # srate/timebase/trigger/preamble
    error: str = ""

def make_event_id(clock: Clock, seq: int) -> str:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime())
    digest = hashlib.sha1(f"{seq}-{mono_ns()}".encode()).hexdigest()[:4]
    return f"EVT-{stamp}-{seq:04d}-{digest}"
```

#### 步骤 15.3：`CaptureWorker`

单线程消费 `hit_q`，串行化所有设备操作（实际实现见 `src/dho_capture/capture_worker.py`）：

```python
def handle(self, ev: HitEvent) -> None:
    with self.service.lock:                  # 复用 server.ScopeService 的 RLock
        if not self.service.try_acquire_scope():
            ev.error = "scope_busy"          # 不排队，见 4.6
            self._append(ev); return
        try:
            self._capture(ev)
        except Exception as exc:
            ev.error = f"{type(exc).__name__}: {exc}"     # 超时重开会话一次，见 4.4-6
        finally:
            self.service.release_scope()
        self._append(ev)        # 追加 events.jsonl：填 prev_hash/digest 后写（§4.7）

def _capture(self, ev):
    action = ev.hit.action or "trigger_capture"
    mode = "freeze" if cfg.freeze_before_capture else "rearm"   # 见 4.4
    if mode == "freeze":
        # 触发条件已在会话启动时预置，示波器正连续采集。
        ctrl.stop()                        # :STOP —— 命中后第一条命令
        ev.trigger_status = "STOP"
    else:                                  # 兼容旧行为：抓之后的另一个事件
        cfg = self._trigger_cfg_for(ev)
        ev.commands.extend(ctrl.apply(cfg)) # apply 逐条 write，无复合命令
        ev.trigger_status = ctrl.arm_and_wait(timeout_ms=cfg.timeout_ms)
    ev.scope = self._scope_snapshot()      # SRATe/MDEPth/SCALe/TRIGger:POSition?/前导码

    # 三个动作的真实差异（v3 实现，不再走同一条流水线）
    if action == "trigger_capture":        # 完整证据
        if self.align_bus is not None:     # 方案 B
            table = query_bus_table(self.transport, self.align_bus)
            ev.t_trig_rel_us, ev.align_method, ev.align_error_us = \
                locate_in_table(self.recent_lines(), table)
            self._save_bus_table(ev, table)                 # 证据 E4
        self._capture_waveform(ev)                          # 证据 E3（分片累积见 4.4）
        ev.cross_check = cross_check_three_way(...)          # 步骤 16.5
        self._capture_image(ev)                             # 证据 E5
    elif action == "capture":              # 轻量：冻结 + 仅截图，不读波形/BUS
        self._capture_image(ev)
    elif action == "record_screen":        # 冻结后连抓 N 帧，逐帧自描述 + sha256
        self._record_frames(ev)            # ev.frames / ev.frame_sha256s

    # 证据已全部落盘并算完哈希，此时才允许刷新内存（见 4.4 注意 1）
    if mode == "freeze" and cfg.resume_after_capture:
        ev.commands.extend(resume_scope())  # 重新预置触发 + :RUN
```

`_scope_snapshot()` 读取：`:ACQuire:SRATe?`、`:ACQuire:MDEPth?`、`:TIMebase:MAIN:SCALe?`、`:TRIGger:POSition?`、`:TRIGger:STATus?`、以及 `:WAVeform:PREamble?`（`XORigin/XINCrement/XREFerence/YORigin/YINCrement/YREFerence`）。**前导码必须随波形存档**：没有它，波形就只是一列整数，无法换算时间/电压；有了它，任何第三方都能独立重算时间轴——这是"证据可复核"的前提。

波形 CSV 格式（首两行注释 + 时间列由前导码复算）：

```csv
# event_id=EVT-20261209T104112-0007-a3f1  srate=1.0e7  xorigin=-1.0e-3  xincrement=1.0e-7
# channels=CHANnel1,CHANnel2  trigger_status=STOP
t_s,CH1_V,CH2_V
-1.000000e-03,-1.08,3.30
-9.999900e-04,-1.08,3.30
```

#### 步骤 15.4：未命中也要留痕（可选但推荐）

规则未命中时，若配置了 `pre_buffer_s`，则每 N 秒截一帧作为"背景帧"，同样带 event_id 和 `rule="periodic"`。这样报告里日志是连续的，不会出现"命中间隙里发生了什么"的空白。

**阶段完成标准**

- 命中后 3 s 内 `waveforms/<event_id>.csv`、`images/<event_id>.png` 与 `events.jsonl` 记录三者同时存在（波形大时放宽到 5 s）。
- 用 `png_meta` 读取器能从图片里读回 `event_id`，与 jsonl 一致；波形 CSV 头两行注释里有同样的 `event_id`。
- 波形 CSV 用前导码复算的时间轴，与 `:TIMebase` 读数互差 < 1e-6 相对值。
- 连续注入 100 次命中，`event_id` 无重复，`seq` 严格递增，`digest` 链首尾相接（每条 `prev_hash` == 上一条 `digest`）。
- 冷却期内重复命中不产生新事件（`cooldown_ms=2000`，1 s 内命中 5 次只出 1 个事件）。
- 录屏进行中触发命中 → `events.jsonl` 出现 `error="scope_busy"`，不产生损坏文件。
- 单测（`freeze` 模式）：假 transport 记录命令序列，断言命中后**第一条**是 `:STOP`，其后为 （`:BUS:DATA?`）→ `:WAVeform:...` → `:DISPlay:DATA?`，命中路径上无 `:SINGle`、无 `;` 复合命令；`:RUN` 只出现在两处——会话启动的预置阶段，以及**证据落盘并算完哈希之后**的恢复（`resume_after_capture`）。恢复失败的单元测试断言事件仍完整入链（`scope.resumed=false`、`error` 为空）。
- 单测（`rearm` 模式）：断言顺序为 `:TRIGger:...` → `:SINGle` → 读取序列，且全程无 `:RUN`，也不触发恢复钩子。
- 单测：三个动作产物不同——`trigger_capture` 同时有 `waveforms/*.csv` + `images/*.png` + `bus/*.json`；`capture` 只有图片（无波形/BUS）；`record_screen` 有 N 帧 `*_f000.png…` 且 `frames`/`frame_sha256s` 长度一致。
- 单测：规则 `case_sensitive=false` 时，小写 `pattern` 能命中大写日志行（GUI 勾选框、`set_rules`、`test_rule` 三处透传一致）。
- 单测：假 transport 把波形应答切成 20480 字节分片，`read_waveform` 能收满并校验长度。

---

### 阶段 16：BUS 解码同源重建与离线复算（方案 B/C，核心）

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

审核修订（v2）：初稿用 `rfind` 盲取"最后一次出现"，在解码流里有大量重复文本（比如周期性心跳行）时可能匹配到错误位置。v2 加入**时间窗约束**：候选位置换算出的"PC 侧接收时刻"必须与该行日志实际打戳的 `mono_ns` 相容（差值 < 标定的容差），否则弃选。

```python
@dataclass
class BusMatch:
    t_s: float              # 该行首字节的相对触发时间
    anchor_lines: int       # 用几行做锚点
    matched_chars: int
    confidence: float
    candidates_rejected: int # 因时间窗被否决的候选数（>0 说明有重复文本，写进报告）

def locate_in_table(lines: list[str], events: list[BusEvent],
                    anchor: int = 3,
                    line_mono_ns: int = 0,          # 该行日志的 PC 打戳
                    trigger_mono_ns: int = 0,       # 首次观察到 TD/STOP 的 mono 时刻
                    tolerance_s: float = 0.2) -> BusMatch | None:
    """在解码出的字节流里定位日志行的位置。

    1. 用最近 anchor 行拼接做锚点消除重复行歧义，失败再退化为单行。
    2. 收集 probe 在 stream 里的【所有】出现位置，不直接 rfind。
    3. 每个候选 t_s 换算预测打戳：pred = trigger_mono_ns + t_s*1e9，
       与实际 line_mono_ns 相差超过 tolerance_s 的候选全部否决。
    4. 多个候选都过窗时取 |差值| 最小的那个；全被否决则报错而非硬猜。
    """
    stream = "".join(chr(e.value) for e in events)
    for k in range(min(anchor, len(lines)), 0, -1):
        probe = "".join(lines[-k:])
        starts = []
        i = stream.find(probe)
        while i >= 0:
            starts.append(i)
            i = stream.find(probe, i + 1)
        if not starts:
            continue
        ok, rejected = [], 0
        for idx in starts:
            pred_ns = trigger_mono_ns + int(events[idx].t_s * 1e9)
            if abs(pred_ns - line_mono_ns) <= tolerance_s * 1e9:
                ok.append((abs(pred_ns - line_mono_ns), idx))
            else:
                rejected += 1
        if not ok:
            if rejected:
                return None          # 有匹配但全在时间窗外：宁可无，不可错
            continue
        _, idx = min(ok)
        return BusMatch(t_s=events[idx].t_s, anchor_lines=k,
                        matched_chars=len(probe),
                        confidence=1.0 if k == anchor else k / anchor,
                        candidates_rejected=rejected)
    return None
```

`trigger_mono_ns` 与 `tolerance_s` 的取值：轮询粒度（`poll_interval/2`）+ 串口到达抖动（latency timer）+ 行传输时间三者之和；`poll=50 ms`、latency=1 ms 时取 200 ms 已很宽裕。没有标定时传 `tolerance_s=∞` 退化为 v1 行为，但报告必须标注 `align_method="bus_no_window"`。

四个工程细节：

1. **先剔除行尾**：日志行含 `\r\n`，解码流里可能也含。两边都 `strip()` 后再比。
2. **乱码检测**：若 `events` 中 `chr(value)` 落在不可打印区间的比例 > 30%，说明波特率/阈值/接线有问题，直接返回 `None` 并把 `align_method` 置为 `"none"`，**不要给出错误的时间**。宁可没有，不可给错。
3. **窗口限制**：解码表只覆盖屏内内存深度。若日志行超出窗口，匹配失败，此时退化为 A 方案（`align_method="causal"`），并把 `align_error_us` 置为 `±(行传输时间 + 轮询粒度)`。
4. **候选全部在窗外**是重要诊断信号：往往意味着"这行是设备重发的旧行"或"时间窗太紧"，报告里要能看到 `candidates_rejected`。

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

#### 步骤 16.5：离线 UART 复算交叉验证（证据链闭环）

B 方案给出的 `t_s` 来自**示波器固件的解码器**。证据链要求"不能只信一台设备的固件"——所以用我们自己写的一个**独立** UART 解码器，从波形原始数据（E3）重新解出字节流，三方互证：

```
E1 串口日志（PC 收到什么）     E4 BUS 解码表（示波器说它解出了什么）
          \                           /
           \        三方 diff          /
            ▼                       ▼
      E3 波形原始数据 ——自研 UART 解码器（离线、可单测）——> 字节流 + 逐字节 t_s
```

自研回放解码器（不复用示波器固件逻辑，约 60 行，参考 `doc/protocol_decoder_integration.md` 路径 C"工程内自写轻量解码"的思路）：

```python
# src/dho_capture/uart_replay.py
@dataclass(frozen=True)
class DecodedByte:
    t_s: float      # 波形时间轴上的字节中点
    value: int

def decode_uart_stream(samples: list[float], t0_s: float, dt_s: float,
                       baud: int, threshold_v: float,
                       data_bits: int = 8, stop_bits: int = 1) -> list[DecodedByte]:
    """从单通道采样序列解出 UART 字节。samples 为电压值，逐位采样于位中心。"""
    bit_t = 1.0 / baud
    i, out = 0, []
    n = len(samples)
    while i < n:
        if samples[i] < threshold_v:               # 起始位下降沿
            center = i + bit_t / (2 * dt_s)
            if center + (1 + data_bits + stop_bits) * bit_t / dt_s >= n:
                break
            byte, valid = 0, True
            for b in range(data_bits):
                bc = int(center + b * bit_t / dt_s)
                if samples[bc] >= threshold_v:
                    byte |= 1 << b                # LSB first
            # 校验停止位：必须为高，否则整段丢弃（防毛刺产生假字节）
            sc = int(center + data_bits * bit_t / dt_s)
            if samples[sc] < threshold_v:
                valid = False
            if valid:
                out.append(DecodedByte(t_s=t0_s + center * dt_s, value=byte))
            i = max(int(center + (data_bits + stop_bits) * bit_t / dt_s), i + 1)
        else:
            i += 1
    return out
```

三方比对规则（`cross_check` 字段）：

| 结果 | 判定 | 报告展示 |
|---|---|---|
| 解出的字节流 == 串口日志命中段，且与 E4 解码表一致，且复算 `t_s` 与 B 方案 `t_s` 差 ≤ 2 个位时间 | `ok` | 绿色，附三方 diff 结果 |
| 解出字节流与日志一致，但与示波器 BUS 表不一致 | `ok_with_warning` | 黄色："示波器解码表可能缺帧（超出窗口），以波形复算为准" |
| 解出字节流与日志不一致（乱码/丢字节） | `mismatch` | 红色，`t_s` **作废**，降级 `align_method="causal"` |
| 未启用 B/未接 CH2 | `skipped` | 灰色 |

为什么这一步是证据链的灵魂：B 方案只证明"示波器说这行字在 t 时刻"；C 方案用**另一个独立实现**从**原始物理证据**（采样点）推出了同样的结论。此时任何一方（串口驱动、示波器固件、我们的匹配代码）单独出错都会被暴露。**两个独立来源指向同一结论 = 这才叫"对得上"的证据，而不是"我猜对上了"。**

注意：解码器必须在**采样率 ≥ 16× 波特率**时才可靠（位中心采样定理的经验值）；`SRATe=10 Msa/s` 对 115200 波特余量充足（86×），对 1 M 波特则不够，需先查 `:ACQuire:SRATe?` 并在报告中校验。

单测（不需要真机）：合成一段已知 UART 采样序列（含噪声、毛刺、随机空闲），断言解出的字节流逐字节等于构造输入；故意注入一个低于停止位阈值的毛刺，断言该字节被丢弃。

**阶段完成标准**

- `dho-capture bus dump --bus 1 --output bus.csv` 能导出 `t_s,value` 两列，行数与屏幕解码行数目视一致。
- 把导出的 `value` 拼成字符串，与同时抓的串口日志**逐字符相同**（这是最有力的验证：同源信号，两路应完全一致）。
- `locate_in_table()` 在 200 行日志上定位成功率 ≥ 95%（剩余为超出解码窗口）。
- 故意把波特率配错 9600（实际 115200），算法返回 `None` 而不是错误时间。
- 重复行（同一句打印 3 次，时间相距 > tolerance）各自定位到正确位置，`candidates_rejected ≥ 2`。
- 合成 UART 波形单测：`decode_uart_stream()` 逐字节还原构造输入；含毛刺的序列毛刺字节被丢弃。
- 交叉验证：真机上跑一次完整事件，`cross_check == "ok"`，且复算 `t_s` 与 B 方案 `t_s` 差 ≤ 2 个位时间。
- 真机验证：波形 CSV 复算出的该行起始字节位置与 `t_s` 换算的屏幕横坐标偏差 ≤ 1 个网格的 1%。

---

### 阶段 17：时钟标定（方案 D，无接线兜底）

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
event_id,seq,mono_ns,wall_iso,line_no,rule,action,line,\
waveform,waveform_sha256,waveform_points,image,image_sha256,\
trigger_status,t_trig_rel_us,align_method,align_error_us,cross_check,\
digest,error
```

#### 步骤 18.2：`report.html`（单文件，无外部依赖）

一屏三栏：

```
┌──────────────┬─────────────────────────────┬──────────────┐
│ 事件列表      │ 选中事件的波形(simple SVG)    │ 该行前后的日志 │
│ EVT-...-0007 │  + 图片(辅助) + t_s 标记线    │ 高亮命中行     │
│ 10:41:12.003 │  + cross_check 徽章(绿/黄/红)│ ↑↓ 翻前后 5 行 │
└──────────────┴─────────────────────────────┴──────────────┘
底部：时间轴（事件点 + 缩略图），点击跳转；右上角：链校验状态徽章
```

- 波形/图片用相对路径，整个 `sessions/<sid>/` 目录可整体拷走。
- 每个事件有锚点 `<a id="EVT-...">`，方便贴链接。
- 波形绘制直接读 `waveforms/<event_id>.csv` 前几百行画 SVG 折线，叠加 `t_s` 竖线与解码字节标注——**报告必须能看到"波形里那几个字符就是日志那行字"**，否则证据链只是文件堆。
- 顶部固定显示：设备型号/固件、采样率、时基、对齐方式与置信区间、链校验结果。**这行元数据是报告可信度的来源，不能省。**

#### 步骤 18.3：CLI

```bash
dho-capture serial-sync run --port COM5 --session S1          # 启动采集 + 联动
dho-capture serial-sync run --port COM5 --no-scope            # 只抓日志，验证串口链路
dho-capture bus enable --bus 1 --tx CHANnel2 --baud 115200    # 配置示波器解码
dho-capture bus dump --bus 1 --output bus.csv                 # 导出解码事件表
dho-capture align calibrate --method gpio --samples 30        # 标定
dho-capture serial-sync report --session S1                   # 生成 report.html + csv
dho-capture serial-sync verify --session S1                   # 证据链校验
```

`verify` 做的事（很重要，是对"证据链是否可信"的自动化检查）：

1. **文件完整性**：每个 `waveform` / `image` 文件存在，`sha256` 与记录一致。
2. **自描述一致**：图片 tEXt / 波形注释头里的 `event_id`、`waveform_sha256` 与 jsonl 记录一致。
3. **链校验**：每条 `prev_hash` == 上一条 `digest`；`digest` 重算一致；`mono_ns` 单调递增。任何一环断裂 → 报出**第一条断裂事件的 event_id**。
4. **对齐自洽**：有 `t_trig_rel_us` 的事件，`align_method` 必须是 `bus`/`bus_no_window`；否则应有 `align_error_us`。
5. **交叉验证汇总**：`cross_check` 分布（ok / ok_with_warning / mismatch / skipped），`mismatch > 0` 时返回码非 0。
6. **丢弃可查**：`dropped` / `scope_busy` 计数，与 `drop` 事件核对。
7. 输出：`verify-report.json`（机器可读）+ 终端摘要（人可读）。

**阶段完成标准**

- `report.html` 用浏览器直接打开（`file://`）即可用，无 JS 报错、无外部请求。
- 把整个 `sessions/S1` 目录拷到另一台机器，报告仍完整可读。
- `verify` 在全绿的会话上返回码 0。
- 篡改实验三连（每项都要能定位到具体 event_id）：
  1. 手动改坏一张图片的字节 → `verify` 报 sha256 不符。
  2. 手动交换 `events.jsonl` 里两条相邻记录的位置 → `verify` 报链断裂。
  3. 删掉一条中间事件再拼接 jsonl → `verify` 报 prev_hash 断裂。

---

## 7. 数据结构汇总

### `events.jsonl`（每行一个 JSON）

```json
{"type":"session_start","sid":"S1","mono_ns":1849204712003,"wall":"2026-12-09T10:41:12.003412",
 "scope":{"idn":"RIGOL TECHNOLOGIES,DHO924S,...","model":"DHO924S","firmware":"00.01.04"},
 "serial":{"port":"COM5","baudrate":115200},"align":{"method":"bus","bus":1,"channel":"CHANnel2"},
 "prev_hash":"0000000000000000000000000000000000000000000000000000000000000000",
 "digest":"a1b2..."}

{"type":"hit","event_id":"EVT-20261209T104112-0007-a3f1","seq":7,
 "mono_ns":1849204731518,"wall":"2026-12-09T10:41:12.034120",
 "line_no":4821,"rule":"error_keyword","action":"trigger_capture","line":"ERROR: uart timeout",
 "waveform":"waveforms/EVT-20261209T104112-0007-a3f1.csv",
 "waveform_sha256":"7d0e...","waveform_points":1000000,
 "image":"images/EVT-20261209T104112-0007-a3f1.png","image_sha256":"9f2c...",
 "trigger_status":"STOP","capture_mode":"freeze",
 "t_trig_rel_us":-1180.0,"align_method":"bus","align_error_us":0.1,
 "cross_check":"ok",
 "scope":{"srate":10000000.0,"mdepth":"1M","timebase_s_div":2e-4,"trig_pos":0.0,
          "preamble":{"xorigin":-1.0e-3,"xincrement":1.0e-7,"xreference":0}},
 "prev_hash":"a1b2...","digest":"c3d4...","error":""}

{"type":"drop","mono_ns":...,"dropped":300,"reason":"raw_queue_full"}
{"type":"reconnect","mono_ns":...,"port":"COM5","attempt":2}
```

说明：`session_start` 是链的创世记录（`prev_hash` 为全零）；`drop`/`reconnect` 这类运维事件**也进链**——它们同样是证据的一部分（"哪些数据丢了"必须不可抵赖）。

### `calibration.json`

见步骤 17.2。字段：`method / uncertainty_us / samples / fingerprints{port,driver,baud,firmware} / valid_until`。

---

## 8. HTTP 接口（扩展阶段 9）

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/v1/serial/sync/status` | 会话、队列深度、丢弃数、对齐方式 |
| POST | `/api/v1/serial/sync/start` | 启动会话 |
| POST | `/api/v1/serial/sync/stop` | 停止并落盘 |
| GET | `/api/v1/events` | 分页查询事件（按时间/规则/是否有波形或图） |
| GET | `/api/v1/events/{event_id}` | 单事件详情（含波形/图片下载 URL 与链校验状态） |
| GET | `/api/v1/bus/{n}/dump` | 解码事件表（CSV 或 JSON） |
| POST | `/api/v1/align/calibrate` | 触发标定 |
| POST | `/api/v1/serial/sync/report` | 生成报告 |
| POST | `/api/v1/serial/sync/verify` | 证据链校验（返回 verify-report.json） |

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
| `test_evidence_chain.py` | digest 链首尾相接；交换/删除/改写任一记录后链断裂并定位；创世记录 |
| `test_waveform_capture.py` | 20480 B 分片累积收满；声明长度校验；半截数据报错不落盘；前导码进 CSV 头 |
| `test_bus_decode.py` | 时间单位解析（ns/us/ms/负值）；TMC 头剥离；乱码检测 |
| `test_align.py` | `locate_in_table` 全候选枚举；时间窗否决；重复行各归各位；超窗退化；返回 `None` 不给错值 |
| `test_uart_replay.py` | 合成 UART 逐字节还原；毛刺丢弃；16× 采样率前置校验 |
| `test_png_meta.py` | 注入后原图字节完全不变（除新增 chunk）；重复注入替换而非叠加；CRC 正确 |

### 9.2 时序测试（`test_sync_timing.py`）

用假 transport（`examples/mock_scope.py` 已在），把波形/截图函数替换成 `time.sleep(2)`，断言：

- 采集阻塞 2 s 期间，串口读线程不受影响（注入 6000 字节，`dropped == 0`）。
- 命令顺序（freeze）：命中后**第一条**是 `:STOP`，命中路径上**没有** `:SINGle`；所有写命令中**没有 `;`**。`:RUN` 只允许出现在会话启动预置阶段与证据落盘后的恢复阶段（`resume_after_capture`）。
- 20 次连续命中，`events.jsonl` 的 `mono_ns` 严格递增，链不断。
- 1 kHz 连续命中下，单位时间产生的 `scope_busy` 事件数 ≈ 采集周期倒数（验证限流符合预期）。

### 9.3 一致性测试（需真机）

`dho-capture serial-sync verify --session S1`，把上面"阶段完成标准"里的检查全部自动化。

---

## 10. 硬件联调 checklist

按顺序做，任一步不过不要往下走。

1. **接线**：CH2 接 DUT TX，GND 共地，阈值 1.65 V。用示波器 AUTO 看 CH2 是否能看到 UART 波形（空闲高电平）。
2. **解码**：`dho-capture bus enable --bus 1 --tx CHANnel2 --baud 115200`，肉眼确认屏幕上的解码字符与串口日志一致。
3. **导出**：`dho-capture bus dump --bus 1 --output bus.csv`，检查 `t_s` 列有正有负（负 = 预触发），说明时间基准正确。
4. **同源比对**：把 `bus.csv` 拼成字符串，与串口日志做 diff。**逐字符相同才算通过。**
5. **波形读取**：读一次 `:WAVeform:DATA?`（1M 点），核对字节数 = 声明长度、CSV 时间轴与前导码互验。分片场景已在单测覆盖，此处只验真机。
6. **交叉验证**：跑 `verify`，确认 `cross_check == "ok"`（自研解码器从波形解出的字节 == 日志 == BUS 表）。
7. **因果绑定**：注入一行 `ERROR`，确认 3 s 内有波形+图片，tEXt/CSV 头里的 `event_id` 与 jsonl 一致。
8. **链校验**：`verify` 链徽章为绿；手动改 jsonl 一条记录再跑，必须报断裂。
9. **抗压**：以 1 kHz 打印（115200 下建议改用 921600），持续 10 分钟，检查 `dropped` 与 `scope_busy` 计数。
10. **异常**：运行中拔串口 / 拔 USB 数据线 / 把 `:TRIGger:SWEep` 改成 AUTO，各跑一次，确认都有明确错误信息且不崩。

---

## 11. 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| 采集 2 s+ 期间串口溢出 | 静默丢行 | 读线程与采集线程分离 + `timeout` + 有界队列 + `dropped` 计数 |
| pyvisa `read_raw()` 20480 B 分片 | 波形半截、CSV 损坏 | 循环累积 + 声明长度校验，收不满报错不落盘（单测覆盖） |
| 复合命令 `:RUN;:STOP` | Command err + 应答错位（真机已证） | 全部逐条 write；时序测试断言无 `;` |
| FTDI latency timer 16 ms | 时间戳整体后移且抖动 | 改 1 ms；或在报告中计入并标注 |
| Windows 调度抖动（实测 σ≈78 ms@5ms 周期） | PC 打戳不可定量使用 | `timeBeginPeriod(1)`；精度声明只限示波器侧时间 |
| 轮询触发 ±25 ms | L2 精度被 A 方案锁死 | 用 B/C 方案绕开；降 `poll_interval_ms` 到 5 |
| 单次触发后误发 `:RUN` | 读取期间波形被刷新，证据失效 | `CaptureWorker` 明确不发 `:RUN`，单测断言 |
| 录制功能开启时 `:SINGle` 无效 | 永远等不到触发 | 采集前读 `:RECord:WRECord:ENABle?`，为 ON 则先 OFF |
| 解码乱码（波特率/阈值/共地） | 给出错误的 `t_s` | 乱码率 > 30% 返回 `None`；交叉验证 mismatch 时作废 `t_s` |
| `:BUS:DATA?` 覆盖范围有限 | 超窗行无法定位 | 退化为 `align_method="causal"` 并标注误差 |
| 重复文本导致定位错配 | 时间窗否决所有候选（v2 修复） | 全候选枚举 + 时间窗；全部否决时报错不硬猜 |
| 多字节日志跨 UART 帧 | 解码流拼接错位 | 用"最近 3 行拼接"做锚点，提高唯一性 |
| 波形采样率 < 16× 波特率 | 复算解码器不可靠 | 读 `:ACQuire:SRATe?` 前置校验，报告中标注 |
| USB 热插拔导致 SCPI 半包 | 文件损坏 | 复用 `find_binary_block`，失败重开会话一次后放弃并记 `error` |
| NTP 步进 | 事件顺序错乱 | 排序只用 `mono_ns`，墙钟仅展示 |
| 端口被其它工具占用（串口助手） | 打不开串口 | 启动时明确报 `PermissionError`，提示关闭占用程序 |
| 报告体积过大（波形 CSV 2 MB/事件） | 打开卡顿、磁盘占用 | 波形抽稀画图（每 N 点取一）；CSV 用 `gzip` 可选；缩略图懒加载 |
| 哈希链被整体重算伪造 | 防伪强度不足（诚实声明） | 防误改足够；需更强时加 HMAC 密钥（扩展项） |

---

## 12. 验收标准

证据链视角（新增项在最前）：

1. **三方一致**：开启 B/C 后，同一行日志在串口原文、示波器 BUS 表、波形复算三处逐字符一致（`cross_check == "ok"`）。
2. **链不可悄悄断裂**：`verify` 对改内容/换顺序/删记录三种篡改都能定位到第一个断裂的 event_id；正常会话返回 0。
3. **证据可独立复核**：第三方拿到 `waveforms/<id>.csv` + 前导码，**不连示波器**就能复算时间轴、重解 UART、得到同样的字节流。
4. **证据自描述**：波形 CSV 注释头与图片 tEXt 均含 `event_id`，被拷走重命名后仍可反查 jsonl。

匹配与稳定性：

5. 串口打印 `ERROR` 后 **3 s 内**生成带 `event_id` 的波形 + 图片与 `events.jsonl` 记录。
6. `bus.csv` 拼出的字符串与串口日志**逐字符一致**。
7. 同一行日志在波形上定位误差 ≤ 2 个采样点（10 Msa/s 时 ≤ 200 ns）。
8. 115200 波特率连续 30 分钟，`dropped` 为 0 或有明确计数且原因可查；`scope_busy` 计数与采集周期相容。
9. 断线重连后事件序号连续、无重复 `event_id`。
10. 1000 次触发无 `event_id` 冲突、无文件覆盖。
11. 报告在离线机器上可完整打开，包含对齐方式、置信区间、链校验徽章与 `cross_check` 分布。
12. 所有"等不到触发/串口打不开/解码失败/波形收不满"都有可读错误，不出现裸 traceback。

---

## 13. 与 plan.md 的关系

| plan.md | 本文 |
|---|---|
| **阶段 7：波形读取与导出（未实现）** | **前置依赖**：步骤 15.3 的 `read_waveform` 建立在它之上；分片累积、前导码解析按本文 4.4 补强 |
| 阶段 11：串口连接、落盘、环形缓冲 | 步骤 14.2/14.4 继承，只补单调时钟与背压 |
| 阶段 11：规则引擎、五种 match | 步骤 15.1 继承，不重新设计 |
| 阶段 11：`capture` / `trigger_capture` / `record_screen` 动作 | 步骤 15.3 在其上加 `event_id`、波形采集与元数据 |
| 阶段 11：冷却去重、`trigger_events.jsonl` | 步骤 15.2 升级为 `events.jsonl`（哈希链）+ `correlation.csv` |
| — | **本文新增**：BUS 同源重建、离线 UART 复算交叉验证、证据链与 `verify`、PNG/CSV 自描述、离线报告、Windows 定时精度对策 |

阶段 11 解决"命中就采集"，阶段 7 解决"采得到波形"，本文解决"采到的波形怎么证明是那一行、且没被改过"。**三者是依赖链：7 → 11 → 本文。**

---

## 14. 最小可用路径（半天可跑通）

如果只想尽快看到效果，按这个顺序做，跳过 B/C/D：

1. `clock.py` + `serial_link.py`（步骤 14.1/14.2）。
2. `rules.py` + `correlate.py` + `CaptureWorker` 的**截图分支**（步骤 15.1~15.3，波形部分暂缓）。
3. PNG tEXt 注入 + 哈希链追加（步骤 4.5 / §4.7）。
4. `correlation.csv` + 一个简版 `report.html` + `verify` 的 1/2/3 项（步骤 18.1~18.3）。

此时你已经拿到：**每张图都唯一对应一行日志、图自带 event_id、事件链可校验。** 波形数据（主证据）和 B/C 的 µs 级对齐是第二天的活——先让证据链的"骨架"跑起来，再把"血肉"（波形 + 复算）填进去。

阶段推进与依赖顺序（修正后）：

```
plan.md 阶段 7（波形读取，前置） ──►  本文阶段 14（串口底座） ──►  阶段 15（因果绑定+采集）
                                                                    │
                                                     ┌──────────────┴──────────────┐
                                                     ▼                             ▼
                                             阶段 16（B 同源 + C 复算）      阶段 17（D 标定，可选）
                                                     └──────────────┬──────────────┘
                                                                    ▼
                                                            阶段 18（报告 + verify）
```
