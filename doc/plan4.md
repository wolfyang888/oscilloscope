# 场景 4：本地录制与可断点续传回传方案（plan4，v0.2）

> 目标：在现有「录制 / 回放（接收方）」面板增加「本地录制」按钮。点击后进入布防状态；**发送方或接收方任意一方 Trigger 命中**，即把本次触发对应的波形命名为 session 相关文件名 `A`，先保存在示波器本地，再远程拷贝回 PC 的 `captures/<session>/` 目录。拷贝过程支持断点续传。

> 与已有功能的关系：场景 1 入口按钮改名为「**远程录制**」（内部仍是现有 `start_screen_recording()`）；场景 2（日志/触发联动抓拍，`plan2.md` / `plan3.md`）保持不动。两种录制的区别见下。

> **两种录制的区别**：
> - **远程录制**：通过 SDK / 传输层（`:WAVeform:DATA?`、`:DISPlay:DATA?`）**边采集边把波形拷贝到 PC**，数据直接落在 `captures/<session>/`。对应原「开始录制」按钮，UI 文案改为「远程录制」。
> - **本地录制**：Trigger 命中后先让示波器把波形保存成自己本地盘上的文件 A（`:SAVE:MEMory:WAVeform C:/...`），再由 PC 回传文件 A 到 `captures/<session>/local/`，支持断点续传。对应新增「本地录制」按钮。
> - **停止录制**是统一入口：无论当前跑的是远程录制还是本地录制，点它都会终止当前任务；两个模式互斥，不会同时运行。

> 重要事实：DHO924S 编程指南公开了 `:SAVE:MEMory:WAVeform <path>`（保存到示波器 `C:/`、`D:/`、`E:/`）和 `:WAVeform:DATA?`（远程读波形），但**没有公开“从示波器内部磁盘下载任意文件”的 SCPI 命令**。因此 §5 给出两条实现路径，推荐路径 A（按波形点分块读回，天然支持续传），路径 B（真实本地文件 A + Web/SMB 回传）需先做可行性验证。

---

## 1. 场景编号与范围

| 场景 | 名称 | 数据来源 | 现有状态 |
|---|---|---|---|
| 1 | 远程录制（原「开始录制」） | SDK 定时 `:WAVeform:DATA?` / `:DISPlay:DATA?`，**边采边回传到 PC** | 已实现；UI 文案改为「远程录制」，共用「停止录制」 |
| 2 | 事件联动抓拍 | 发送方日志命中或接收方硬件触发 → PC 抓拍 | 已实现：`capture_worker.py`、`sender_service.py` |
| 3 | 一致性验证 | A1 / B1 / A11 对齐逐字节比对 | 已实现 CLI，见 `plan3.md` |
| **4** | **本地录制 + 可续传回传** | 触发命中 → 示波器本地文件 A → PC `captures/<session>/` | **本文档新增** |

场景 4 不改变场景 1 的采集逻辑，只做两处界面/调度调整：① 把场景 1 的入口按钮从「开始录制」改名为「远程录制」；② 「停止录制」升级为统一停止入口，可终止远程录制或本地录制。其余场景 2、3 的行为不变。

---

## 2. 界面变更

基于用户截图中的「录制 / 回放（接收方）」卡片，保持现有控件和 ID 不变，只插入新按钮与状态行。

### 2.1 目标布局

```text
┌ 录制 / 回放（接收方）────────────────────────────────────┐
│ 采集 / 录制                                              │
│ ── 远程录制（PC 轮询）参数，非示波器采样参数 ──────────── │
│ 间隔(ms) [500]              时长(s) [10]                 │
│ ── 采集/采样参数（作用于示波器）────────────────────────── │
│ 取数模式 [NORMal（连续）▾]  采样率(Hz) [6250000] 点数[1000]│
│ [应用采样率]                        [读取采集设置]        │
│ ☑CH1 ☐CH2 ☐CH3 ☐CH4   ☐同时录屏                         │
│ [远程录制]        ← 原「开始录制」改名                    │
│ [本地录制]        ← 新增                                  │
│ [停止录制]        ← 统一停止两种录制                      │
│ 当前任务：无      ← 新增：无 / 远程录制中 / 本地录制状态  │
│ 本地录制状态：未布防        ← 新增状态行                  │
│ 触发来源：[任一方▾]  (发送方 / 接收方 / 任一方)           │
│ <pre id="recOut">…</pre>                                 │
│ 回放会话 [session_...▾]  [▶ 回放] [刷新列表]             │
│ <pre id="replayOut">…</pre>                              │
└──────────────────────────────────────────────────────────┘
```

**参数归属（避免把录制节奏误当采样参数）**

| 参数 | 归属 | 决定什么 | 来源 |
|---|---|---|---|
| 间隔(ms) `interval_ms` | **远程录制（PC 轮询）节奏参数** | PC 多久向示波器取一轮数据，与示波器怎么采样无关 | `config.py::ReceiverAcquireConfig`，UI 默认值 500 |
| 时长(s) `duration_s` | **远程录制（PC 轮询）节奏参数** | 整个远程录制循环持续多久，到点自动停 | 同上，UI 默认值 10 |
| 取数模式 / 采样率 / 点数 | 采集（采样）参数 | 示波器如何采集、每帧读多少点 | `set_sample_rate()` / `:ACQuire:SRATe?` |

这三个节奏参数**只在远程录制生效**；本地录制是触发驱动的，命中后一次性 `:STOP` 并保存文件 A，不使用间隔/时长。

### 2.2 按钮与状态

| 控件 | ID | 行为 |
|---|---|---|
| 远程录制 | `btnStartRec` | **UI 文案由「开始录制」改为「远程录制」，内部 ID 不变**。点击后通过 SDK 定时读波形并直接写入 PC 的 `captures/<session>/`；运行中显示「远程录制中…」 |
| 本地录制 | `btnLocalRec` | 点击后布防；布防中按钮变灰并显示「本地录制布防中…」；命中后显示「正在保存 / 正在回传」 |
| 停止录制 | `btnStopRec` | **统一停止入口**：当前是远程录制就停远程录制，当前是本地录制就停本地录制（含撤销布防、取消回传但保留断点） |
| 当前任务 | `recModeOut` | 显示「无 / 远程录制中 / 本地录制：<状态>」，由后端状态同步 |
| 本地录制状态 | `localRecOut` | 显示 `IDLE / ARMED / SAVING / COPYING / DONE / ERROR` 与进度（已传点数 / 总点数） |
| 触发来源 | `localTrigSource` | `any`（默认）/ `sender` / `receiver`；与场景 2 的事件触发配置不冲突 |
| 重传 | `btnLocalRecRetry` | 仅在 `ERROR` 或 `COPYING` 中断后可点，调用续传接口 |

按钮状态与现有 `setRecordButtons()` / `syncRecordState()` 同一套逻辑扩展：

- `IDLE`（无任务）：远程录制、本地录制均可用；停止录制禁用；当前任务显示「无」。
- `REMOTE_RUNNING`：远程录制禁用并显示「远程录制中…」，本地录制禁用，停止录制可用；点击停止调用现有 `/api/v1/record/screen/stop`，波形已写入 PC 的部分保留。
- `ARMED` / `SAVING` / `COPYING`（本地录制）：两个录制按钮均禁用，停止录制可用；点击停止撤销布防或取消回传，已生成的文件 A 与 `.copy.json` 断点保留，可稍后重传。
- `DONE` / `ERROR`：远程录制、本地录制恢复可点，停止录制禁用；`ERROR` 时重传按钮可用。
- 设计上两种录制互斥；若因异常同时存在，停止录制依次终止两者，并在 `recOut` 中分别回报结果。

---

## 3. 触发语义

### 3.1 命中来源

| 来源 | 判定方式 | 复用模块 |
|---|---|---|
| 接收方（示波器） | 布防后示波器处于 `RUN` / `AUTO`，轮询 `:TRIGger:STATus?` 出现 `TD` 或稳定 `STOP` | `trigger.py::TriggerController.wait_trigger()` |
| 发送方 | 现有日志源 / 向量 / 状态源命中规则，产生 `RuleHit` | `capture_worker.py`、`sender_service.py` |
| 任一方（默认） | 两条来源同时监听；**first-hit-wins**，另一个来源的结果丢弃 | 新增 `LocalRecordJob` 锁 |

### 3.2 与现有 freeze 模式的一致性

沿用 `capture_worker.py` 已验证的顺序：**命中后第一件事是 `:STOP`**，保证触发前的内存波形仍然在示波器里。

```text
布防：应用触发条件 → :RUN（或保持 AUTO）→ 等待命中
命中：:STOP → 生成本地文件 A → 回传 → 可选恢复 :RUN
```

约束：

1. 命中后不要再发 `:SINGle`，否则会捕获下一次无关触发。
2. `:RECord:WRECord:ENABle` 为 ON 时 `:SINGle` 无效；场景 4 布防前先读该状态，为 ON 则关闭。
3. 命中处理期间持有 `ScopeService.lock`，避免与「远程录制 / 强制触发 / 停止」交错。
4. 同一 session 只允许一个本地录制任务；重复点击布防直接返回当前状态，不产生第二个文件 A。

---

## 4. 文件命名与目录

### 4.1 session

沿用现有命名：`session_YYYYMMDD_HHMMSS`，由 `ScopeService.start_screen_recording()` 生成，目录根为 `Config.http.output_root`（默认 `captures/`）。

### 4.2 文件名 A

全部使用 ASCII，避免示波器文件系统对中文路径的兼容性问题。

```text
session  = session_20261211_193500
A        = <session>_local_<hitseq:06d>_<chans>.<ext>
示例      = session_20261211_193500_local_000001_ch1_ch2.wfm
```

- `hitseq`：本次布防内命中序号，从 `000001` 开始。
- `chans`：按面板勾选顺序，`CHANnel1` 缩写为 `ch1`；至少保留 `ch1`。
- `ext`：默认 `wfm`（`:SAVE:MEMory:WAVeform` 支持 `.bin` / `.csv` / `.wfm`）；可在配置里改为 `bin` 或 `csv`。

### 4.3 两端路径

| 位置 | 路径 |
|---|---|
| 示波器本地 | `C:/DHO_CAP/<session>/<A>`（内部盘）；可选 `D:/DHO_CAP/...`（U 盘） |
| PC 目标 | `captures/<session>/local/<A>` |
| PC 临时文件 | `captures/<session>/local/<A>.part` |
| PC 断点元数据 | `captures/<session>/local/<A>.copy.json` |

`session.json` 新增 `local_record` 段：

```json
"local_record": {
  "trigger_source": "any",
  "hit_at": "2026-12-11T19:35:00+08:00",
  "file_a": "session_20261211_193500_local_000001_ch1_ch2.wfm",
  "scope_path": "C:/DHO_CAP/session_20261211_193500/...",
  "target_path": "captures/session_20261211_193500/local/...",
  "points": 100000,
  "copied_points": 100000,
  "sha256": "...",
  "status": "done"
}
```

---

## 5. 保存到示波器与回传路径

### 5.1 命中后保存到示波器本地

依据《DHO900 编程指南》3.21.8 / 3.21.9 / 3.21.10（PDF 第 239–241 页）：

```scpi
:STOP
:SAVE:OVERlap ON
:SAVE:MEMory:WAVeform C:/DHO_CAP/session_20261211_193500/session_20261211_193500_local_000001_ch1_ch2.wfm
```

随后轮询：

```scpi
:SAVE:STATus?
```

返回 `1` 表示保存完成。默认保存内存波形；若配置 `source=screen`，改为：

```scpi
:SAVE:WAVeform C:/DHO_CAP/<session>/<A>.csv
```

### 5.1.1 存储空间不足时：覆盖还是停止？（查证结论）

分两种“空间”，行为不同，不能混为一谈：

1. **机内波形录制缓冲区（`:RECord:WRECord:*`）** —— 会**自动停止，不覆盖**。
   - 《DHO900 用户手册》20.2（PDF 第 207 页）：*"当已录制的帧数达到设置的录制帧数时，示波器将自动停止录制操作"*。
   - 最大帧数由当前存储深度决定（3.19.8，`:RECord:WRECord:FMAX?`）：存储深度越大，每帧点数越多，可录帧数越少。
   - 注意：场景 4 **不依赖**这条机内录制路径（见 §9），它只保存单帧完整内存波形到文件。

2. **本地磁盘上的波形文件（`C:/`、`D:/`、`E:/`，`:SAVE:*`）** —— **同名才谈覆盖，空间不足则停**。
   - 同名覆盖只由 `:SAVE:OVERlap` 控制（3.21.11）：`ON` 覆盖同名文件，`OFF` 不覆盖；这是“同名策略”，不是“空间满策略”。
   - **编程指南与用户手册均未公开“磁盘空间不足时的自动覆盖或循环覆盖”命令**，也没有“写满后自动删除旧文件”的机制。文档只给出 `:SAVE:STATus?` 返回 `0` 或 `1`（`1` = 保存完成）。
   - 因此场景 4 的确定行为是：**保存失败即停（进入 `ERROR`），不覆盖、不循环**。`SAVING` 状态轮询 `:SAVE:STATus?`，超时未得到 `1` 就判失败；文件 A 带 session + 命中序号，本身也是唯一命名，不与既有文件冲突。

**给场景 4 的处理约定**：`:SAVE:OVERlap` 设为 `OFF`（文件 A 用唯一名，无需覆盖）；空间不足导致 `:SAVE:STATus?` 长期为 `0` 时，状态机进入 `ERROR` 并把错误写入 `localRecOut`，**不自动删除示波器上的旧文件**。清理磁盘由人工/独立的磁盘管理完成，因为公开 SCPI 没有安全的远程删除接口保证。

### 5.1.2 默认采样参数建议（DHO924S）

DHO924S 规格（《DHO900 用户手册》附录与第 7 章）：**250 MHz 带宽、4 通道、单通道实时采样率最高 1.25 GSa/s（双通道 625 MSa/s、全通道 312.5 MSa/s）、最大 50 Mpts 存储深度**；出厂默认存储深度 **10 kpts**、获取方式 `NORMal`。采样率与存储深度随手基联动：

```text
存储深度 ≈ 采样率 × 水平时基(s/div) × 屏幕水平格数
```

约束与建议（针对本项目的 UART 一致性校验场景，非通用示波）：

| 项 | 建议默认值 | 依据 |
|---|---|---|
| 获取方式 `:ACQuire:TYPE` | `NORMal` | 默认；AVER 会降噪但限制最大存储深度（单通道 10 Mpts / 双通道及以上 1 Mpts） |
| 存储深度 `:ACQuire:MDEPth` | **`1M`**（单通道），按需要的捕获时长上调至 `10M` | 命中后要保存整段内存波形，深度决定一次能存多久；默认 10 kpts 太短 |
| 采样率 `:ACQuire:SRATe?` | **回读为准**，UI 中先按 SDK 上限填（USB 6.25 MHz / LAN 1.25 MHz），不满足再调 | 采样率由时基反推，DHO924S 忽略直接写 `:ACQuire:SRATe`；`set_sample_rate()` 通过改 `:TIMebase:MAIN:SCALe` 间接设定 |
| 解码校验下限 | 采样率 ≥ 16 × 目标 UART 波特率 | `uart_replay.py::sample_rate_ok()`；6.25 MHz 可覆盖到 390.625 kbps |
| 通道数 | 只开用到的通道 | 通道越多，单通道可用采样率与最大存储深度越低 |

**默认配置流程**：打开需要的通道 → 设 `MDEPth=1M` → 设时基/采样率 → 回读 `:ACQuire:SRATe?` 确认 → 再布防本地录制。注意改存储深度会改变采样率（3.3.2），所以顺序是**先定深度、再定采样率、最后回读确认**。

### 5.1.3 高采样率下的硬约束：采集时长与回传能力（60.25 MHz 实例）

用户采样率需求 **60.25 MSa/s**。这组数字直接决定场景 4 的可行性边界，必须先厘清。

**概念前提**：决定“单次能连续采集多久”的只有**采集内存（= 存储深度）**，不是磁盘/U 盘/PC 内存。采集时样本先进采集内存，STOP 后才由 `:SAVE:MEMory:WAVeform` 搬到 `C:`/U 盘，再由 PC 回传。磁盘只决定“能存多少个文件”，**不能延长单次采集时长**。

**(a) 单次连续采集时长 = 采集内存 ÷ 采样率**（60.25 MSa/s）

| 通道配置 | 采集内存上限 | 单次连续时长 |
|---|---|---|
| 单通道 | 50 Mpts | **829.9 ms** |
| 双通道 | 25 Mpts | 414.9 ms |
| 3 / 4 通道 | 10 Mpts | 166.0 ms |

60.25 MHz 在 DHO924S 硬件能力内（单通道最高 1.25 GSa/s），但代价是单次窗口不到 1 秒。要更长只能降采样率，或用分段/波形录制（帧间有死区，总点数仍受 50 Mpts 约束）。

**(b) 实时全量回传不可行**

实时回传 60.25 MSa/s 需要持续吞吐 = 采样率 × 每点字节数：

| 格式 | 所需持续吞吐 |
|---|---|
| BYTE（1 B/点） | 60.25 MB/s |
| WORD（2 B/点） | 120.5 MB/s |

对照项目记录的链路稳定上限（`server.py::max_supported_srate()`，**软件层保守起点、待实机确认**）：

| 链路 | 上限 | 对 BYTE 缺口 | 50 Mpts 回传耗时 | 采集占空比 |
|---|---|---|---|---|
| USB TMC | 6.25 MB/s | 9.6 倍 | 8 s | 9.4% |
| LAN Socket | 1.25 MB/s | 48 倍 | 40 s | 2.0% |

理论带宽（USB 2.0 ≈60 MB/s、千兆网 ≈125 MB/s）远高于此，但 TMC 块传输与 socket 往返的实测吞吐远低于理论值，达不到 60.25 MB/s 持续流。**结论：边采边全量传回当前链路不成立。**

**(c) 三种可选组合（按优先级）**

1. **本地录制（场景 4，推荐）**：60.25 MHz 下先采满采集内存 → `:STOP` → 落盘文件 A → 分块回传（可断点续传）。接受秒级延迟，是保住 60.25 MHz 采样率的唯一路径。
2. **远程录制降速**：把采样率压到链路可持续扛的范围（USB ≈≤6 MHz、LAN ≈≤1 MHz）才能近实时；6 MHz 对 UART 解码够用（≥16×波特率，覆盖到 390.625 kbps），但波形细节下降。
3. **需 60.25 MHz 且近实时**：只能由示波器端做压缩/抽取后回传摘要，而非原始点流——超出当前公开 SCPI 接口能力，不在首版范围。

**一句话**：60.25 MHz 不追求实时回传，走本地录制 + 采完再传；要实时，就得把采样率降到 MHz 级。

### 5.1.4 软件默认配置：LSULC 最佳解码 + USB 近实时回传

`examples/config.toml` 的默认组合已按此场景收敛，控制台默认值与之同步：

| 项 | 默认值 | 原因 |
|---|---|---|
| 连接方式 | `auto`（优先 USB） | USB 6.25 MB/s BYTE 预算高于 LAN 1.25 MB/s |
| 取数模式 | `RAW` | 可一次读 20000 点；NORMal 上限通常只有 1000 点 |
| SCPI 回传格式 | `BYTE` | 每点 1 字节，Word 的两倍带宽开销省掉 |
| 采样率 | `5 MHz` | ≥2 MHz 解码下限且有裕量，同时低于 USB BYTE 6.25 MB/s 上限 |
| 每帧点数 | `20000` | 5 MHz 下约 4 ms 时窗，足够覆盖一帧 1IN2 数据 |
| PC 轮询间隔 / 时长 | `200 ms / 10 s` | 约 5 帧/s，近实时；不是原始点流逐点流式传输 |
| 默认解析器 | `lsulc`，`pps="auto"` | 直接按 LSULC.c 的 1IN2 状态机解码 |

硬边界：

- USB + BYTE：连续原始点流上限 ≈6.25 MSa/s；5 MHz 可近实时。
- LAN/socket + BYTE：≈1.25 MSa/s，**低于 LSULC 2 MHz 解码下限**；界面会自动告警，此时只能改用 USB，或放弃 LSULC 实时解码。
- `WORD` 会把带宽翻倍：USB 最多 ≈3.125 MSa/s、LAN ≈0.625 MSa/s，因此默认不用。

### 5.2 路径 A（推荐）：按波形点分块读回，天然续传

不依赖“下载示波器文件”的私有协议：把 PC 目标文件当作文件 A 的本地副本，用公开 SCPI 命令按点区间分块读取。

```scpi
:STOP
:WAV:SOUR CHAN1
:WAV:MODE RAW
:WAV:FORM BYTE
:WAVeform:PREamble?
:WAV:STAR <next_point>
:WAV:STOP <next_point + chunk_points - 1>
:WAV:DATA?
```

要点：

1. `chunk_points` 默认 `10000`，LAN 可调大，USB TMC 建议偏小。
2. 每个 chunk 写入 `<A>.part` 后 `flush()` + `fsync()`，再更新 `.copy.json` 的 `next_point`。
3. `.copy.json` 记录 `preamble`、`format`、`total_points`、`next_point`、`chunk_points`、已写字节数、部分 SHA-256。
4. 进程重启或链路中断后读取 `.copy.json`，从 `next_point` 继续；已完成 chunk 不重传。
5. 全部完成后校验点数和 SHA-256，把 `<A>.part` 原子改名为 `<A>`，更新 `session.json`。
6. 多通道时每通道一个文件 A（通道名进入文件名），逐通道顺序传输。

这与“远程拷贝文件 A”的效果一致，且完全基于已公开、已验证的 `:WAVeform:*` 命令。

### 5.3 路径 B（待验证）：真实示波器文件 A → 网络共享

若产品要求示波器磁盘上必须留下物理文件 A，并且必须从这个文件本身回传，则需要先验证以下两条路之一：

| 方式 | 做法 | 状态 |
|---|---|---|
| SMB 客户端 | 配置 `:SAVe:SMB:SERVerpath \\<PC-IP>\Share` / `USERname` / `PASSword` / `CONNect`，确认 `:SAVe:SMB:CONState? = 1`，再 `:SAVE:MEMory:WAVeform I:/<session>/<A>` | 命令公开，共享盘在示波器显示为 `I:`；但这是 **示波器直写 PC**，不是 PC 拉取示波器 `C:` 文件 |
| Web Control 磁盘管理 | 浏览器登录 Web Control，在磁盘管理里下载 `C:/DHO_CAP/.../<A>` | 用户手册有图形操作，无公开 HTTP API；浏览器自动化不稳定，**不推荐作为默认实现** |

结论：路径 B 可作为后续可选项；场景 4 首版按路径 A 实施，同时仍执行 §5.1 把文件 A 写入示波器本地盘，满足“先保存本地”的要求。

---

## 6. 后端设计

### 6.1 新增模块

| 模块 | 职责 |
|---|---|
| `local_record.py` | `LocalRecordJob` 状态机、触发监听、保存命令序列、回传调度 |
| `local_transfer.py` | 分块读回、`.part` 写入、`.copy.json` 断点、SHA-256 校验、重试 |

可先放在 `server.py` 的 `ScopeService` 中，接口稳定后再拆文件，避免大范围重构。

### 6.2 状态机

```text
远程录制：IDLE ──点击远程录制──▶ REMOTE_RUNNING ──点停止录制或时长到──▶ IDLE
                                      │
                                      └──波形经 SDK 直接写入 PC captures/<session>/

本地录制：IDLE ──点击本地录制──▶ ARMED ──任一 Trigger 命中──▶ SAVING
                         │                                     │
                         │点停止录制/超时                       ▼
                         └────────────────────────────────── COPYING
                                                               │  ├─成功──▶ DONE
                                                               └─中断──▶ ERROR（可重试）

停止录制 = 统一入口：REMOTE_RUNNING → 停远程录制；ARMED/SAVING/COPYING → 停本地录制并保留断点。
```

### 6.3 Web API

| 接口 | 方法 | 用途 |
|---|---|---|
| `/api/v1/record/stop` | POST | **统一停止**：读取当前活动任务，自动转到 `/api/v1/record/screen/stop` 或 `/api/v1/record/local/stop`；无任务时返回 `noop` |
| `/api/v1/record/mode` | GET | 返回当前活动录制模式（`none` / `remote` / `local`）及各模式状态，供界面显示「当前任务」 |
| `/api/v1/record/local/start` | POST | 布防。参数：`trigger_source`、`source`（memory/screen）、`channels`、`chunk_points`、`timeout_s` |
| `/api/v1/record/local/stop` | POST | 撤销布防；若已在回传，标记取消并保留断点 |
| `/api/v1/record/local/status` | GET | 返回状态、命中来源、文件 A、已传点数 / 总点数、错误信息 |
| `/api/v1/record/local/retry` | POST | 从 `.copy.json` 的 `next_point` 续传 |
| `/api/v1/record/local/transfers` | GET | 列出当前 session 的 A 文件与回传进度 |

### 6.4 触发接入点

- 接收方：`ScopeService` 起一个轻量轮询线程，调用 `TriggerController.wait_trigger()`；命中后写入 `LocalRecordJob.hit`。
- 发送方：在 `CaptureWorker.handle()` / `SenderService` 规则命中处调用 `local_record.on_sender_hit()`；只在 `trigger_source != receiver` 时生效。
- 两侧同时命中：由 `LocalRecordJob._lock` + `hit_consumed` 保证只处理第一次。

### 6.5 远程录制与本地录制互斥、统一停止

`start_screen_recording()`（远程录制）与本地录制共用示波器，必须互斥：

- 本地录制布防时，禁用「远程录制」；远程录制运行中，禁用「本地录制」。
- 两个录制按钮在任一任务运行期间都禁用，避免出现两个抓拍线程同时操作设备。
- 「停止录制」只有一个按钮：前端统一调用 `POST /api/v1/record/stop`，后端按 `/api/v1/record/mode` 的当前值分发：
  - `remote` → 调用现有 `stop_screen_recording()`，已通过 SDK 写到 PC 的帧保留。
  - `local` → 调用 `stop_local_recording()`，撤销布防或取消回传，文件 A 与 `.copy.json` 保留以便续传。
  - `none` → 返回 `noop`，按钮本应保持禁用，属于异常兜底。
- 远程录制的数据路径是 **SDK → PC**；本地录制的数据路径是 **示波器本地文件 A → PC（可续传）**。两者只是停止入口共用，数据链路互不复用。

---

## 7. 实施步骤

| 步骤 | 内容 | 验收 |
|---|---|---|
| P0 | 「开始录制」文案改为「远程录制」（ID `btnStartRec` 不变）；新增 `btnLocalRec` / `localRecOut` / `recModeOut` / `localTrigSource` 与按钮状态同步 | 截图位置一致；远程/本地录制互斥；停止录制对两者都生效 |
| P1 | 实现 `LocalRecordJob` 状态机、first-hit-wins、命中后 `:STOP` | 发送方/接收方任一命中都能进入 `SAVING`，不重复触发 |
| P2 | 实现 `:SAVE:MEMory:WAVeform C:/...` + `:SAVE:STATus?` 轮询 | 示波器本地出现文件 A，名称含 session |
| P3 | 实现分块 `:WAVeform:DATA?` 回传、`.part`、`.copy.json`、SHA-256 | PC `captures/<session>/local/<A>` 生成，内容与示波器内存一致 |
| P4 | 实现中断/重试与 Web API | 人为拔网线/杀进程后续传，已传 chunk 不重复 |
| P5 | 新增统一 `POST /api/v1/record/stop`，更新 `session.json`、回放面板与测试 | 停止按钮可停两种录制；回放可识别本地录制文件；全量 pytest 通过 |

---

## 8. 测试计划

1. **单元测试（假 transport）**
   - 命中后命令顺序必须是 `:STOP` → `:SAVE:OVERlap ON` → `:SAVE:MEMory:WAVeform ...` → `:SAVE:STATus?`。
   - `:SAVE:STATus?` 返回 `0` 时继续轮询，返回 `1` 才进入回传。
   - 文件名包含 session、命中序号、通道缩写。
2. **续传测试**
   - 注入第 3 个 chunk 失败，检查 `.copy.json.next_point` 停在第 2 个 chunk 末尾。
   - 重启任务后从第 3 个 chunk 继续，最终 SHA-256 与一次性完整读取一致。
   - `.part` 在校验通过前不得改名为正式文件。
3. **触发测试**
   - 仅发送方命中、仅接收方命中、两侧同时命中三种情况；同时命中只生成一个 A。
4. **界面测试**
   - 按钮 ID/文案存在：`btnStartRec` 文案为「远程录制」，`btnLocalRec` 为「本地录制」，`btnStopRec` 为「停止录制」。
   - 远程录制运行中点停止 → 回到 `IDLE`，PC 已有帧不被删除。
   - 本地录制布防 / 保存 / 回传中点停止 → 回到 `IDLE`，`.part` 与 `.copy.json` 保留且可重传。
   - 两种录制尝试同时启动 → 后者被禁用拦截，不产生第二个任务。
5. **实机验证**
   - LAN 与 USB TMC 各跑一次；USB 大块读取触发 `recover_if_wedged()` 后能续传。
   - 60.25 MSa/s 下确认单次采集时长（单通道 50 Mpts ≈ 0.83 s）与回传耗时（USB ≈8 s / LAN ≈40 s），验证 §5.1.3 的链路上限假设；若实测吞吐显著高于保守值，更新 `max_supported_srate()` 的基准表。

---

## 9. 风险与待确认

| 风险 | 影响 | 处理 |
|---|---|---|
| DHO924S 无公开文件下载 API | 无法从 `C:` 直接拉文件 A | 首版用公开 `:WAVeform:*` 分块读回；文件 A 仍写入示波器本地 |
| USB TMC 读大块二进制会自锁 | 回传中断 | 复用 `ScopeService.recover_if_wedged()`，chunk 调小，优先 LAN |
| 发送方与接收方同时命中 | 产生两个文件或覆盖 | first-hit-wins + 任务锁 + 命中序号 |
| `:RECord:WRECord:ENABle` 为 ON | 触发行为异常、`:SINGle` 无效 | 布防前读状态并关闭；场景 4 不依赖机内录制缓冲区 |
| 断点元数据与实际 `.part` 不一致 | 续传后数据错位 | 校验 `bytes_written`、`next_point`、部分 SHA-256，不一致则丢弃 `.part` 全量重传 |
| 示波器文件系统中文路径 | 保存失败或文件名乱码 | 路径与文件名强制 ASCII |

---

## 10. 验收清单

1. 截图中的卡片出现「远程录制」（原「开始录制」改名）和「本地录制」两个按钮，共用一个「停止录制」。
2. 点击「远程录制」后，波形经 SDK 直接拷贝到 PC 的 `captures/<session>/`；运行中两个录制按钮禁用，停止录制可用。
3. 点击「本地录制」后按钮变灰，状态行显示布防中，停止录制可用。
4. 发送方或接收方任一 Trigger 命中，示波器 `C:/DHO_CAP/<session>/` 下出现 session 相关文件 A。
5. PC `captures/<session>/local/` 下出现同名文件 A，且点数、通道、`session.json` 记录一致。
6. 回传中途断开后重启，能从断点继续，已传数据不重复、不损坏。
7. 「停止录制」可分别终止远程录制和本地录制；终止本地录制后断点保留，仍可重传。
8. 场景 2、3 的行为不受影响；全量 `pytest -q` 通过，并按项目约定把本次新增/修复写入 `doc/bug.xlsx`。
