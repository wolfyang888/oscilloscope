# 示波器采样数据解码与一致性验证方案（plan3，v3.3）

> 目标：发送方 A 发送数据 A1，经链路传输后被示波器采样得到 B1，对 B1 解码得到 A11，比对 A1 与 A11 是否一致。
> v1 初稿于 2026-12-09 16:16 生成；v2 于同日 16:50 起逐条对照工程源码、本机 RIGOL 编程手册、sigrok 源码和 GitHub API 审核后改写；v3 于 2026-12-10 新增「发送方 / 接收方角色抽象、多接入方式适配、Web 控制台界面重构」需求；v3.1 于 2026-12-11 按用户确认结果修订（USB、LAN VXI-11、独立日志源模块、一致性面板延后）；v3.2 于 2026-12-11 确认接收方界面设计，并补充取数模式的采样率默认值规则（normal / raw 均默认取 DHO924S SDK 支持的最高采样率，而非硬件 RAW 采样率）；v3.3 于 2026-12-11 新增「第三方波形协议解析器插件化与展示」需求，并将其提升为剩余工作的 **P0 最高优先级**（§0.3、§4.8、§5 步骤 8、§6.9）。
> 与 `plan2.md` 的区别：plan2 解决「串口日志与波形如何对齐并组成证据链」；本方案解决「发送的原始字节与解码出的字节是否逐一相同」。
> **v3.3 当前状态：接收方界面设计已确认，采样率默认值规则已补入；2026-12-11 在 `v2.0` 分支上完成步骤 0（端点/日志源/串口泛化/网络与 USB 适配器/界面重构）与步骤 1~4（RAW 采集、双引擎解码、对齐比对、报告与 CLI），以及 P0 步骤 8（第三方协议解析器插件化与展示：decoder_api 注册表 + 内置 UART 适配 + CLI/config + 离线 API + Web 面板 + Modbus RTU 示例插件），全量 263 项测试通过。步骤 5（sigrok）、6（多协议）、7（证据链接入）与步骤 0.7 的真机端到端联调仍未做。LAN VXI-11 上一版本已实测通过，当前实现未改动。**

---

## 0. 版本修订记录

### 0.1 v3 需求变更（2026-12-10）

| 序号 | 新增 / 变更 | 落到文档的位置 |
|---|---|---|
| 1 | 引入发送方 A（嵌入式设备或信号发生器）与接收方（示波器）两端角色，明确三条通道：下行控制、事件源、电气链路 | §1.1、§1.5 |
| 2 | 发送方接入方式：串口、网络、USB 口（需求原文写「UWB」，2026-12-11 已确认为 USB 笔误） | §1.5、§3.4、§4.4 |
| 3 | 接收方接入方式：USB 或网络，网络确定为 LAN VXI-11 | §1.5、§4.4、§6.8 |
| 4 | 原界面「串口日志规则触发（证据链）」改为「发送方配置面板」，顶部加接入方式下拉；选串口时配置 COM 口和波特率，选网络时配置网络参数，选 USB 时配置接口类型与 VID/PID | §4.5 |
| 5 | 截图 1（采集模式、规则公共设置、规则表、测试匹配）归入**发送方的事件触发配置**区 | §4.5、§1.6 |
| 6 | 截图 2（录制波形数据）、截图 3（触发设置）连同「设备连接（USB / LAN）」合并归入**接收方配置**；一致性验证面板本版本不做界面 | §4.5 |
| 7 | 新增端点适配层、日志源模块、配置模型、Web API 变更与兼容策略 | §3.4、§4.1、§4.4、§4.6、§4.7 |
| 8 | 新增前置实施阶段「步骤 0」，以及验收、风险、待确认项 | §5、§8、§9、§10 |
| 9 | 明确区分两个同名概念：发送方**事件触发**（规则命中）与接收方**触发设置**（示波器硬件触发） | §1.6 |

### 0.1.1 2026-12-11 用户确认结果

| 序号 | 确认项 | 结论 | 对文档的影响 |
|---|---|---|---|
| 1 | 接入方式第三项 | **是 USB**，需求原文的「UWB」为笔误 | 全文改为 USB；参数为接口类型（CDC / USBTMC / 厂商）+ VID / PID / 序列号；CDC 走串口驱动，参数等同串口 |
| 2 | 接收方网络接入 | **LAN VXI-11** | `[receiver] mode` 主选 `vxi11`；LAN Socket 保留为兼容备选；需要 pyVISA 运行时，上一版本已实测可用，当前实现未改动 |
| 3 | 触发与 A1 | 无文本日志的场景（信号发生器）**改用发送完成状态或接收方同步头触发**；新增**独立日志源模块**，处理文本日志与测试向量文件两类输入，统一调用事件触发器 | 新增 `log_source.py`；§1.1 通道②改为事件源；§6.7 重写 |
| 4 | 一致性验证面板 | **本版本不改界面**，只保留 CLI 路径 | §4.5 删除面板；§4.6 相关接口标为延后；§5 步骤 0.7 取消 |

### 0.1.2 v3.2 用户确认结果（2026-12-11）

| 序号 | 确认项 | 结论 | 对文档的影响 |
|---|---|---|---|
| 1 | 接收方界面设计 | **设计通过**，按 §4.5 接收方配置面板实施 | 接收方三块合并与触发设置保持不变，不新增一致性面板 |
| 2 | 发送方接入方式第三项 | 仍为 **USB**（接 v3.1 确认），需求原文「UWB」是笔误 | 全文无 UWB 功能项，仅在修订记录中保留「笔误」说明 |
| 3 | 取数模式 `NORMal`（连续）的采样率默认值 | 默认为 **DHO924S SDK 自身支持的最高采样率**，不是硬件 RAW 采样率 | §4.4、§4.5、§6.1、§10.1 新增采样率默认值规则 |
| 4 | 取数模式 `RAW`（冻结全采样）的采样率默认值 | 同样默认为 **DHO924S SDK 自身支持的最高采样率**，与 NORMal 一致 | 同上；删除硬编码的 6.25 MHz 默认值 |

> 用户明确：这里的「SDK」指 **DHO924S 的 SDK**，不是泛指的采集层。「DHO924S SDK 支持的最高采样率」与「硬件 RAW 采样率」是两个不同概念，定义见 §6.1：前者是该 SDK 针对 DHO924S 在当前接入方式下可稳定采集并读回的上限，后者是示波器前端 ADC 的理论上限（单通道 1.25 GSa/s）；两者不可混用。
>
> **事实核对（2026-12-11）**：RIGOL 官方并未为 DHO 系列单独发布独立语言 SDK，实际落地的 SDK 是 SCPI 命令集 + UltraSigma / VISA 驱动；且 `:WAVeform:MODE NORMal/RAW` 决定的是**读取范围**（屏幕缓冲区 vs 采集存储器），本身不改变采样率。采样率由开启的通道数决定且只读。因此「SDK 支持的最高采样率」在本工程语境下指 SDK 在当前接口（USB TMC / LAN VXI-11）下对 DHO924S 能稳定传输的最高采样率，作为默认输入建议；最终实际值仍以 `:ACQuire:SRATe?` 回读为准。

### 0.3 v3.3 需求变更：第三方协议解析器插件化（2026-12-11，P0）

| 序号 | 新增 / 变更 | 结论 | 落到文档的位置 |
|---|---|---|---|
| 1 | 当前是否支持针对波形的协议解析 | **仅 UART / RS232 有完整链路**：示波器内置 BUS RS232（引擎 S）+ 自研离线 UART 解码（引擎 R），见 `bus_decode.py` / `uart_replay.py` / `consistency.py` | §1.4、§3.1、§4.8 |
| 2 | 支持了哪些协议 | 工程内：UART / RS232；示波器固件还支持 PARallel / SPI / IIC / LIN / CAN，但工程尚未接入；sigrok 131 个解码器仅做过评估，未实现 | §3.1、§5 步骤 6、§4.8 |
| 3 | 是否支持第三方扩展协议解析器 | **当前不支持**。现有 `BusTransport` / `SenderEndpoint` / `ReceiverEndpoint` 是设备传输接口，`log_source.py` 是日志源接口，都不是波形协议解析器插件接口 | §4.8、§5 步骤 8 |
| 4 | 第三方协议解析器接口 | 新增 `decoder_api.py`：统一 `WaveformDecoder` 协议、`ParamSpec` / `DecodedFrame` / `Annotation` 数据类、能力声明与注册表；支持 entry point 与本地目录两种发现方式 | §4.8、§6.9 |
| 5 | 怎么展示 | 新增 Web「协议解析」面板：解析器下拉、按 `params_schema()` 自动生成参数表单、波形叠加标注、解码帧表格、报告页协议段；补 `/api/v1/decoders`、`/api/v1/decode/*` | §4.5、§4.6、§6.9 |
| 6 | 优先级 | **提升为 P0 最高优先级**，在剩余工作中排在步骤 0.7、5、6、7 之前；不改变已完成步骤 0~4 的交付物 | §5、§8、§12 |

> 用户原话要点：「能放到一行的放到一行」属于界面紧凑化，已完成；本需求指**协议解析器的可扩展能力与展示**，是新的功能需求，不能只改文案。

### 0.2 v2 审核修订记录

| 序号 | v1 的问题 | v2 的处理 |
|---|---|---|
| 1 | 称 `plan.md` 阶段 1~11「已完成」，依赖写成 numpy、pyserial、pyvisa | 与源码不符。工程实际是标准库实现（仅 pyvisa、pyserial 为可选依赖），HTTP 服务是 `server.py` 内嵌控制台，没有 FastAPI/Vue。已按真实模块重写 §1.4 |
| 2 | 完全没有提到工程里已有的 `uart_replay.py`、`bus_decode.py`、`waveform.py`，另起炉灶设计了一套 `decode/` 子包 | 改为在现有模块上扩展，见 §4 |
| 3 | 没有使用示波器自带的硬件解码器 | 手册 p.47 确认 DHO900 内置 `PARallel/RS232/SPI/IIC/LIN/CAN` 解码，`bus_decode.py` 已能读 `:BUS<n>:DATA?`。v2 把它列为首选解码引擎之一 |
| 4 | 只讲了「模拟通道先做阈值判决」，没提本机还有 16 路数字通道 | 手册 p.426 确认 `:WAVeform:SOURce` 支持 D0~D15（DHO900 系列，需逻辑探头）。已补入 §6.1 |
| 5 | sigrok「220+ 解码器」 | 数字有误。libsigrokdecode 实际为 131 个解码器目录（GitHub API 清点，132 个目录含 1 个公共库）。220+ 是 PXView 自述的数字（含其 C 实现） |
| 6 | Ripyl「2015 年前后停更」 | 无依据。GitHub API 显示最后一次推送为 2019-02-07 |
| 7 | sigrok 命令 `sigrok-cli ... -O json`，以及 `uart:baud-rate=...` 式写法 | **命令本身不可用**。libsigrok 源码的输出模块中没有 json（只有 analog/ascii/binary/bits/csv/hex/vcd/wav/wavedrom 等）；UART 解码器选项名是 `baudrate`、`data_bits`、`stop_bits`、`tx`、`rx`、`format`。已按源码改正，见 §2.4 |
| 8 | CLI 写成 `dho-capture verify` | 工程实际入口是 `python -m dho_capture`，且 `serial-sync verify` 已被证据链校验占用。新子命令改名为 `consistency` |
| 9 | 采集步骤没写必须用 RAW 模式 | 屏幕模式（NORMal）最多 1000 点，是抽稀过的数据，不能用于解码。已把「先 `:STOP` 再读 RAW」写成硬性前置条件 |
| 10 | 采样率要求写「≥10×波特率」 | 与现有 `uart_replay.sample_rate_ok()` 的 16 倍门槛不一致，统一为 16 倍 |
| 11 | 判定只有 EXACT/PADDED/VALUE_EQUAL/MISMATCH 四类，没有「无法判定」 | 四类不足以覆盖丢字节、多字节、解码失败、对齐失败。改为「结论 + 差异类型」两层，见 §6.5 |
| 12 | JSON 示例里写了 `0x48` 这种非法 JSON | 改为十进制 |
| 13 | 各阶段标注了「1~2 天」工期 | 已删除 |
| 14 | 把 BusLens 称为「唯一」内建往返比对的项目 | 结论只来自一轮检索，改为「本轮调研中发现的唯一一个」 |
| 15 | 没有讨论「A1 从哪里来」对比对结论的影响，也没有讨论不一致时如何归因 | 新增 §1.3 |
| 16 | 项目清单遗漏 DSView、ngscopeclient/scopehal、`staxs78/uart-decode` 等相关项目 | 已用 GitHub 搜索接口补查并列入 §2.2 |

---

## 1. 目标与问题定义

### 1.1 场景数据流（v3 扩展为三通道模型）

v2 只画了「发送 → 采样 → 解码 → 比对」一条线。v3 明确 PC 侧同时存在三条通道，A1 与 B1 **不同源**，因此不能用时间戳对齐，只能靠同步头对齐（§6.4）。

```text
                       ┌── ① 下行控制（可选）────────────────────────┐
  PC / 本工具 ─────────┤ USB / 网络 / 串口：下发码型 A1 或启动发送      ├──▶ 发送方 A
                       └─────────────────────────────────────────┘   （嵌入式设备 /
                       ┌── ② 事件源（日志 / 向量 / 发送完成状态）────┐    信号发生器）
  PC / 本工具 ◀────────┤ 日志源模块解析后统一送给事件触发器            ├──── 发送方 A
                       └─────────────────────────────────────────┘        │
                                                                          │ ③ 电气链路
  发送方 A ─── A1 ───▶ 链路 / 探头 ───▶ 接收方（示波器，USB 或 LAN VXI-11 接入 PC）
                                              │
                                              ▼ B1（RAW 波形）
                                          解码（引擎 S / R / G）──▶ A11
                                                                     │
   A1（Golden，来自 ① 下发码型 / 测试向量文件；旁路字节可选）──────┐     ▼
                                                                  └──▶ 同步头对齐 ──▶ 逐字节比对 ──▶ 结论 + 差异定位
```

三条通道说明：

| 通道 | 方向 | 承载 | 是否必需 |
|---|---|---|---|
| ① 下行控制 | PC → 发送方 | 下发要发送的码型 A1、启动 / 停止发送、配置信号发生器 | 可选；采用「PC 下发码型」作为 A1 来源时必需 |
| ② 事件源 | 发送方 → PC | 三类输入：**文本日志**（串口 / 网络 / USB CDC 的行）、**测试向量文件**（逐条 / 逐帧）、**发送完成状态**（状态查询） | 可选；没有事件源时改用接收方同步头触发（§6.7） |
| ③ 电气链路 | 发送方 → 示波器 | 实际电信号，被采样为 B1 | 必需 |

**日志源模块是通道②的唯一入口。** 它把不同类型日志解析成统一事件，再交给事件触发器判定，见 §3.4 与 §4.1。这样「文本日志」和「测试向量文件」走同一套触发逻辑，后续增加新日志格式不用改触发器。

### 1.2 关键名词

| 符号 | 含义 | 来源 |
|---|---|---|
| A1 | 发送方实际发出的字节序列（基准数据，Golden） | 测试向量文件、PC 下发码型、旁路字节（可选），见 §1.3 |
| B1 | 示波器采集到的采样序列 | `:WAVeform:DATA?`，RAW 模式导出 |
| A11 | 对 B1 解码得到的字节序列 | 解码引擎输出 |
| 对齐 | 找到 A1 在 A11 中的起始位置 | §6.4 |
| 比对 | 对齐之后逐字节比较，并给出差异位置和类型 | §6.5 |
| 发送方（Sender） | 产生 A1 的设备：嵌入式设备或信号发生器 | §1.5 |
| 接收方（Receiver） | 采集 B1 的设备：示波器（本工程为 DHO924S），USB 或 LAN VXI-11 接入 | §1.5 |
| 端点（Endpoint） | 一类接入方式的统一抽象，屏蔽串口 / 网络 / USB 差异 | §3.4 |
| 日志源（Log source） | 把文本日志、测试向量文件、发送完成状态解析为统一事件的模块 | §3.4、§4.1 |
| 事件触发器 | 对日志源输出的事件做规则判定，命中后触发抓拍的组件 | `rules.py`、§1.6 |
| 事件触发 | 发送方日志 / 向量 / 状态命中规则后触发抓拍，属于发送方配置 | §1.6 |
| 硬件触发 | 示波器按边沿 / 电平冻结波形，属于接收方配置 | §1.6 |

### 1.3 A1 的来源决定「比对通过」能证明什么

这一步决定结论的可信度，实施前必须先确定。

| A1 的来源 | 比对一致能说明什么 | 局限 |
|---|---|---|
| PC 下发的码型（信号发生器 / 嵌入式设备） | PC 下发内容与示波器解码结果逐一相同，链路与解码无差错 | 需要确认发送方没有对码型重编码；下发与启动发送之间要有明确确认 |
| 预先约定的测试向量文件（推荐用于回归测试） | 链路与解码在测试条件下无差错 | 只覆盖向量包含的字节模式，不等于业务数据无误；发送方必须加载同一份文件 |
| 固件发送缓冲区的原始字节 | 从发送引脚到探测点的链路传输与解码均无差错 | 需要被测固件配合导出发送内容 |
| 旁路字节（可选，PC 同线接收） | 示波器解码结果与旁路接收结果一致 | A1 本身也是一次接收解码的结果，两者同时出错时会漏检；接线要求高 |

比对不一致时，原因有三种，工具本身不能自动区分，只能给出证据：

1. 发送端实际发出的内容与 A1 不同（固件问题）。
2. 链路造成了误码（信号完整性问题）。
3. 解码出错（阈值、波特率、采样率设置不当）。

区分办法是让两个相互独立的解码引擎同时解码 B1（§3.2）：两者结果不同，优先怀疑解码设置；两者一致而不等于 A1，则在报告里附上差异位置附近的原始波形，供人工判断是 1 还是 2。

**v3.1 补充：A1 来源与发送方接入方式的对应关系**

| 发送方接入方式 | A1 的主要来源 | 事件触发输入 | 说明 |
|---|---|---|---|
| 串口（含 USB 转串口 / CDC 虚拟串口） | PC 下发码型，或测试向量文件 | 文本日志源（同一连接的行） | 文本行用于触发，A1 用下发内容或向量文件；不要从日志文本反推 A1 |
| 网络 | PC 下发码型，或测试向量文件 | 文本日志源或状态源 | 要求发送方固件把「同一份缓冲区」既送电气输出又发网络副本；TCP 需长度前缀定界 |
| USB（CDC / USBTMC / 厂商） | PC 下发码型（SCPI / 厂商协议），或测试向量文件 | 文本日志源（CDC）或发送完成状态源（USBTMC / 厂商） | USBTMC / 厂商接口拿不到原始字节流，A1 以「下发内容」最可靠 |
| 信号发生器（任意接入方式） | PC 下发的码型 / 波形文件 | **发送完成状态**，或改用接收方同步头触发 | 信号发生器没有文本日志，规则触发会静默失效；见 §6.7 |

### 1.4 与现有工程的关系

本方案只做增量，不改动现有功能。工程中可以直接复用的部分：

| 现有模块 | 已具备的能力 | 本方案如何使用 |
|---|---|---|
| `waveform.py` | `read_waveform()` 读取 `:WAVeform:DATA?`，解析前导码，换算电压与时间；支持 CHANnel1~4 和 D0~D15；`write_waveform()`/`read_waveform_file()` 导出与回读 | 直接用，不修改 |
| `uart_replay.py` | `decode_uart_stream()` 按 8N1 解码 UART；`sample_rate_ok()` 校验采样率不低于 16 倍波特率 | 作为解码引擎 R，按 §4.2 扩展 |
| `bus_decode.py` | `configure_rs232()` 配置示波器内置 RS232 解码；`query_bus_table()` 读取 `:BUS<n>:DATA?` 事件表 | 作为解码引擎 S，按 §4.2 扩展 |
| `trigger.py` | 触发配置、单次采集、运行与停止 | 接收方硬件触发，用于同步头触发和采集冻结 |
| `server.py` | 本地 HTTP 服务和内嵌网页控制台（标准库实现） | 界面按 §4.5 重构 |
| `evidence.py`、`report.py` | 证据链哈希、离线 HTML 报告 | 可选：把验证结果纳入证据链 |
| `transport.py` / `socket_transport.py` / `usb_transport.py` / `usbtmc.py` | 示波器侧传输：pyVISA、LAN Socket、原生 WinUSB USBTMC | 接收方端点适配层直接复用；LAN VXI-11 依赖 pyVISA |
| `serial_link.py` / `serial_service.py` / `rules.py` | 串口日志读取、规则匹配、联动抓拍 | 作为日志源与事件触发器的实现基础，按 §3.4 泛化 |

需要注意：现有 `cross_check_three_way()` 比对的是文本流，并且会忽略空白字符和不可打印字符，因此发现不了回车换行错误或非 ASCII 字节错误。本方案的比对是逐字节严格比较，不复用该函数的归一化逻辑。

### 1.5 发送方 / 接收方角色与接入方式矩阵（v3 新增）

| 角色 | 设备类型 | PC 侧接入方式 | PC 侧协议 / 驱动 | 可复用的现有模块 | 工程状态 |
|---|---|---|---|---|---|
| 发送方 | 嵌入式设备 | 串口（UART / RS232 / USB 转串口） | pyserial，COMx + 波特率 | `serial_link.py`、`rules.py` | **已实现**，v3 归入发送方配置面板 |
| 发送方 | 嵌入式设备 / 信号发生器 | 网络 | TCP / UDP 套接字，IP + 端口 + 帧定界 | `socket_transport.py` 的收包与行读取思路 | **新增适配器** |
| 发送方 | 嵌入式设备 / 信号发生器 | **USB** | 三种接口类型：CDC 虚拟串口（表现为 COMx）/ USBTMC / 厂商自定义 | `usb_transport.py`、`usbtmc.py`、`platforms.py` | **新增适配器**；CDC 参数等同串口 |
| 接收方 | 示波器 DHO924S | USB TMC | WinUSB 原生（零依赖） | `usb_transport.py` + `usbtmc.py` | **已实现且实测可用**，当前唯一实测可用的控制通道 |
| 接收方 | 示波器 DHO924S | **网络：LAN VXI-11** | VXI-11 over TCP（pyVISA） | `transport.py`（pyvisa 可选依赖） | 代码已具备；上一版本已实测可用，当前实现未改动（§6.8） |
| 接收方 | 示波器 DHO924S | 网络：LAN Socket（兼容备选） | TCP 5025 | `socket_transport.py` | 保留，不作为主选 |
| 接收方 | 任意示波器 / 逻辑分析仪 | 离线文件 | CSV / WFM 波形文件 | `waveform.py` | 离线路径，不属于在线接入 |

两点容易混淆，实施时按下面规则处理：

1. **发送方的 USB 与接收方的 USB TMC 不是一回事。** 发送方 USB 有 CDC / USBTMC / 厂商三种接口类型：CDC 在 PC 上表现为 COMx，参数等同串口；USBTMC / 厂商走原生 USB 与 SCPI / 厂商命令。接收方 USB TMC 是示波器控制通道，两者各自独立配置。
2. **接收方的网络接入与发送方的网络接入是两条独立的连接。** 前者是示波器的 SCPI 控制通道（LAN VXI-11），后者是发送方的数据 / 日志通道，IP / 端口 / 协议各自独立配置，不能共用一套参数。

### 1.6 两种「触发」必须分开命名（v3 新增）

用户把截图 1 所在区域称为「发送方的 trigger 配置」，而截图 3 是示波器的「触发设置」。两者同名但完全不同，界面和配置里必须显式区分，否则参数会被误填到错误的对象上。

| | 发送方：事件触发（Event trigger） | 接收方：触发设置（Scope trigger） |
|---|---|---|
| 界面归属 | 发送方配置面板 → 「事件触发配置」区（截图 1） | 接收方配置面板 → 「触发设置」区（截图 3） |
| 输入 | **日志源模块输出的统一事件**：文本日志行 / 测试向量条目 / 发送完成状态 | 示波器通道电平 |
| 判定 | `RuleEngine` 的关键字 / 正则命中 | 边沿 + 电平 + 扫描方式 |
| 作用 | 决定**何时**冻结波形、抓拍、生成证据 | 决定示波器**把哪一段**波形写进存储器 |
| 参数 | 采集模式 freeze / rearm、自动恢复采集、规则表、冷却、忽略大小写 | 触发源、边沿、电平、扫描方式、强制触发 |
| 现有代码 | `rules.py`、`serial_service.py`、`capture_worker.py` | `trigger.py`、`models.TriggerConfig` |
| 配置段 | `[sender.events]` + `[sender.logs]` | `[receiver.trigger]`（由 `[trigger]` 迁移） |

---

## 2. GitHub 开源项目调研结果

### 2.1 结论

1. 本轮调研没有发现能够直接完成「采样数据解码，再与原始发送数据逐字节比对」的开源项目。现有项目都只做到「波形文件 → 解码结果」，比对部分需要自己编写。
2. sigrok 是解码器数量最多、使用最广的方案，但它是独立安装的桌面软件，与本项目「零依赖」的方向不一致，适合作为可选的外部引擎。
3. 本机示波器自带硬件解码器，工程里也已经有自研的 UART 解码器，这两者组合即可完成 UART 的完整验证，不必依赖外部项目。
4. 多数个人维护的小项目（星标个位数、创建时间很近）只适合参考写法，不适合作为依赖。

v3 说明：以上调研针对「解码与比对」环节，与发送方 / 接收方采用哪种物理接入方式无关，因此 §2 结论保持不变。

### 2.2 项目清单

星标数、最近推送日期和许可证均取自 GitHub API（2026-12-09 查询）。「用途」一栏是本项目对它的定位。

| 项目 | 星标 / 最近推送 | 语言 / 许可证 | 能力 | 在本方案中的用途 |
|---|---|---|---|---|
| sigrokproject/libsigrokdecode | 151 / 2024-10（只读镜像） | C、Python / GPL-3.0 | 131 个协议解码器 | 可选外部解码引擎 |
| sigrokproject/sigrok-cli | 99 / 2024-10（只读镜像） | C / GPL-3.0 | 命令行离线解码 | 同上，通过子进程调用 |
| sigrokproject/pulseview | 833 / 2025-11 | C++ / GPL-3.0 | 图形界面 | 人工核对解码结果 |
| DreamSourceLab/DSView | 1458 / 2024-11 | C++ / GPL-3.0 | 基于 sigrok 的图形界面 | 同上 |
| PXLogic/PXView | 161 / 2026-12 | C++ / GPL-3.0 | 基于 sigrok，带无界面模式和 HTTP 接口 | 参考 |
| ngscopeclient/scopehal | 291 / 2026-11 | C++ / BSD-3-Clause | 仪器抽象库和协议解码 | 参考；是否支持 DHO900 未核实 |
| kevinpt/ripyl | 71 / 2019-02 | Python / LGPL-3.0 | 示波器波形离线解码，带协议仿真和波特率自动分析 | 自研解码器的写法参考 |
| 18971181532/buslens | 0 / 2026-10 | Python / MIT | I2C、SPI、UART 解码；编码器与解码器互相校验 | 对齐和判定思路的参考 |
| KSHNKMRJHA/wavelogic-mso | 0 / 2026-09 | Python / MIT | 浏览器中的 CSV 示波器，协议数量多 | 人工查看；自述多数协议未经真实硬件验证 |
| staxs78/uart-decode | 0 / 2026-10 | Python / MIT | 零依赖 UART 解码，自动恢复波特率 | 参考 |
| aleksat90/oscilloscope_signal_decoder | 3 / 2017-11 | Python / LGPL-3.0 | 从示波器信号解码 UART、LIN | 参考 |
| SilvairGit/silvair-uart-decoder | 2 / 2024-06 | Python / MIT | UART 解码，带 CRC 校验 | 参考 |
| camrtn/onewirebusByteDecoder | 0 / 2025-04 | C++ / 无许可证声明 | 解码示波器 CSV 中的 1-Wire 字节 | 最小示例 |
| adapt-to-it/hantek-oscilloscope | 4 / 2026-12 | Rust / Apache-2.0 | USB 示波器软件，含协议解码 | 参考 |
| panda-alt/PyScopeRead | 0 / 2024-10 | Python / MIT | 示波器批量采集 | 采集部分参考 |
| jzl-maker/EA-SKILL（scope 命令） | 15 / 2026-10 | Python / MIT | SCPI 抓取波形并做采样域分析 | 采集部分参考 |
| MasterJubei/pydho800 | 14 / 2024-05 | Python / BSD-3-Clause | Rigol DHO800 的 Python 接口 | 采集部分参考 |
| mriscoc/Sparrow-Extended-UI-for-RIGOL-DHO800_DHO900 | 183 / 2026-10 | C / GPL-3.0 | 运行在 DHO800/900 本机上的界面 | 不直接相关，仅作了解 |

说明：

- sigrokproject 在 GitHub 上的仓库是只读镜像，「最近推送」日期不代表实际开发活跃度。
- 检索摘要中提到的 WaveRegression（比较两段示波器 CSV 波形是否一致的 Windows 桌面工具），没有查到确切的仓库地址，本方案不引用它。如果需要「波形级」比较，可以在工程内自写。

### 2.3 重点项目说明

**sigrok 生态**

- libsigrokdecode 的解码器是 Python 编写，覆盖 UART、I2C、SPI、CAN、LIN、1-Wire、Modbus 等常见总线。
- libsigrok 的设备驱动不支持 DHO800/900，所以只能把示波器导出的数据转成文件后交给 `sigrok-cli` 离线解码，不能让 sigrok 直接控制本机示波器。
- 许可证是 GPL-3.0。通过子进程调用 `sigrok-cli` 不影响本工程的许可证；如果把解码器源码复制进工程，整个工程都需要按 GPL 发布。本工程目前还没有声明许可证，复制任何第三方代码之前应先确定许可证。

**Ripyl**

- 专门用于解码示波器和逻辑分析仪采集的串行数据，支持 UART、I2C、SPI、CAN、LIN、USB 2.0 等。
- 自带协议仿真功能，可以用「编码生成波形，再解码回来」的方式验证解码器本身。
- 最后一次推送是 2019 年 2 月，在新版 Python 上能否直接运行没有验证过。

**BusLens**

- 本轮调研中发现的唯一一个把「生成波形 → 解码 → 与原始数据比对」做成内置测试的项目。
- 支持的协议只有 I2C、SPI、UART、PWM、WS2812，仓库创建于 2026 年 10 月，只有一个作者。

### 2.4 sigrok-cli 的 CSV 输入规则（依据 libsigrok 源码 `src/input/csv.c`）

| 选项 | 含义 | 本方案的使用方式 |
|---|---|---|
| `column_formats` | 各列的数据格式，`t` 为时间戳，`l` 为单比特逻辑 | `t,l`：第一列时间，第二列逻辑值 |
| `header` | 是否把第一行当作通道名，默认关闭 | 打开，表头写通道名 |
| `samplerate` | 采样率（Hz）；用户指定的值优先于从时间戳推算的值 | 显式指定为 `:ACQuire:SRATe?` 读到的值 |
| `comment_leader` | 注释行的起始字符，默认为分号 | 本工程波形 CSV 的注释以 `#` 开头，导出逻辑 CSV 时不写注释 |
| `start_line` | 从第几行开始处理 | 不需要 |

UART 解码器的选项名（依据 `decoders/uart/pd.py`）：`tx`、`rx`、`baudrate`、`data_bits`、`parity`、`stop_bits`、`bit_order`、`format`、`invert_tx`、`invert_rx`、`sample_point`。

调用示意（选项名和输出模块已对照源码；注解文本的具体排版需在本机安装后确认）：

```bash
sigrok-cli -I csv:column_formats=t,l:header=1:samplerate=1843200 \
  -i logic.csv -P uart:tx=TX:baudrate=115200:format=hex
```

输出格式可选 `bits`、`hex`、`ascii`、`csv`、`vcd` 等，没有 JSON 输出。程序比对时解析默认的注解文本，或者使用 `-O csv`。

---

## 3. 技术路线

### 3.1 解码引擎对比

| 引擎 | 实现方式 | 优点 | 局限 |
|---|---|---|---|
| S：示波器内置解码 | `:BUS<n>:MODE` 配置，`:BUS<n>:DATA?` 读取事件表 | 硬件解码，不依赖 PC 端软件；`bus_decode.py` 已支持 RS232 | 解码参数由示波器固件决定；事件表覆盖的时间范围是否等于整个存储深度尚未实测 |
| R：工程内自研解码 | `uart_replay.py` 从原始采样逐位还原 | 零依赖，算法透明，可输出每一位的时间位置 | 目前只支持 8 数据位、无校验位；需要先扩展 |
| G：sigrok-cli | 导出逻辑 CSV，子进程调用 | 协议最多 | 需要单独安装；增加一个外部依赖 |

### 3.2 推荐做法

1. UART 以引擎 S 和引擎 R 同时解码，两者结果一致才给出结论；不一致时结论为「无法判定」，并提示检查解码设置（依据见 §1.3）。
2. 默认不依赖 sigrok-cli。需要解码自研解码器尚未支持的协议时，再把引擎 G 作为可选项接入。
3. I2C、SPI、CAN、LIN 优先使用引擎 S，因为示波器固件已经支持；自研解码器按需逐个补充。
4. PulseView、DSView、WaveLogic MSO 只在人工核对时使用，不进入自动化流程。

### 3.3 依赖

- 默认路径不新增任何依赖，继续使用 Python 标准库。
- 引擎 G 需要本机安装 sigrok-cli（随 PulseView 安装包分发），属于可选依赖。
- 发送方串口路径沿用已有的 pyserial 可选依赖；网络 / USB 路径全部用标准库与现有 WinUSB ctypes 实现，不新增依赖。
- 接收方 LAN VXI-11 依赖 pyVISA（已在工程的可选依赖中）与 VISA 运行时。

### 3.4 端点适配层与日志源（v3 新增）

**目的**：让「发送方接入方式」「接收方接入方式」「日志类型」都成为可替换的配置项，而解码、对齐、比对流程完全不感知底层是串口、网络、USB，还是文本日志 / 向量文件 / 状态。

统一接口（放在 `src/dho_capture/endpoints.py`，平铺结构，不新建子包）：

```python
class SenderEndpoint:
    def open(self) -> None: ...
    def close(self) -> None: ...
    def read_bytes(self) -> bytes: ...      # 原始字节，作为 A1（可选能力）
    def read_lines(self) -> list[str]: ...  # 文本行，交给文本日志源
    def send_pattern(self, data: bytes) -> None: ...  # 下行控制 / 下发码型
    def status(self) -> dict: ...           # 含发送完成状态
    def capabilities(self) -> set[str]: ... # 能力声明，见下表

class ReceiverEndpoint:
    def open(self) -> None: ...
    def close(self) -> None: ...
    def write(self, cmd: str) -> None: ...        # SCPI
    def query(self, cmd: str) -> str: ...
    def query_binary(self, cmd: str) -> bytes: ...
    def status(self) -> dict: ...
```

**日志源抽象**（`log_source.py`，与端点层解耦）：

```python
class LogSource:
    def open(self) -> None: ...
    def close(self) -> None: ...
    def events(self) -> Iterator[Event]: ...   # 统一事件：kind / text / payload / ts

class TextLogSource(LogSource):      # 文本日志：按行切分，支持时间戳前缀与编码配置
class VectorLogSource(LogSource):    # 测试向量文件：逐条 / 逐帧产生事件
class StatusLogSource(LogSource):    # 发送完成状态：轮询 SCPI / 状态寄存器
```

统一事件交给现有 `RuleEngine`（`rules.py`）判定，命中后走 `capture_worker` 的 freeze 流程。新增日志格式只需实现一个 `LogSource`，事件触发器与抓拍逻辑不变。

适配器清单与能力矩阵：

| 适配器 | 角色 | 实现方式 | `read_bytes` | `read_lines` | `send_pattern` | 优先级 |
|---|---|---|---|---|---|---|
| `SerialEndpoint` | 发送方 | 包装现有 `SerialReader`（pyserial） | 支持 | 支持（现有行为） | 支持（写串口） | P0，先做 |
| `SocketEndpoint` | 发送方 | `socket`，TCP / UDP、长度前缀或换行定界 | 支持 | 支持（按行定界） | 支持（回写） | P1 |
| `UsbEndpoint` | 发送方 | CDC 复用串口；USBTMC 复用 `UsbTmcTransport`；厂商自定义留接口 | 视接口而定 | 视接口而定 | 支持（SCPI / 厂商命令） | P2 |
| `ScopeTransport`（现有） | 接收方 | auto → 原生 USB TMC → pyVISA（LAN VXI-11 / VXI-11） → LAN Socket | 不适用 | 不适用 | 不适用 | 已有 |

设计约束：

1. **能力不等价时显式降级，不静默失败。** 例如 USBTMC 拿不到文本行，界面上的「事件触发配置」应提示改用「发送完成状态」或接收方同步头触发（§6.7），而不是让规则永远不命中。
2. **所有设备操作仍在同一把锁内**（沿用现有约束），发送方与接收方各自一把锁，避免互相阻塞。
3. **接收方端点不重新实现**：`ScopeTransport` 已满足 `ReceiverEndpoint` 的语义，只需补一层薄适配，把 `[receiver]` 配置映射到它。
4. **发送方事件触发泛化**：`SerialSyncService` 更名为 `SenderService` 的语义，内部把 `SerialReader` 换成「`SenderEndpoint` + `LogSource`」组合；对外保留 `/api/v1/serial/sync/*` 路由与旧配置段别名，保证 plan2 的功能不回归（§4.7）。

---

## 4. 系统设计

### 4.1 模块划分

源码目录 `src/dho_capture/` 保持现有的平铺结构，不新建子包。v3 在 v2 基础上新增端点层、日志源与界面重构相关条目（标 ★ 的为 v3 新增）。

| 模块 | 状态 | 职责 |
|---|---|---|
| ★ `endpoints.py` | 新增 | `SenderEndpoint` / `ReceiverEndpoint` 接口、能力声明、配置 → 适配器工厂 |
| ★ `sender_adapters.py` | 新增 | 串口 / 网络 / USB 三种发送方适配器（USB 含 CDC / USBTMC / 厂商三种接口类型） |
| ★ `log_source.py` | 新增 | 日志源抽象与实现：`TextLogSource`、`VectorLogSource`、`StatusLogSource`；统一输出 `Event` |
| ★ `sender_service.py` | 新增（由 `serial_service.py` 泛化） | 事件触发调度、抓拍、A1 采集；旧模块保留兼容别名 |
| `logic.py` | 新增 | 电压采样转逻辑位：自动计算阈值、滞回、极性处理；导出逻辑 CSV |
| `golden.py` | 新增 | 加载 A1：十六进制文本、二进制文件、带种子的测试向量生成；★ v3.1 增加「PC 下发码型」「旁路字节」来源 |
| `consistency.py` | 新增 | 对齐、逐字节比对、差异分类、给出结论 |
| `consistency_report.py` | 新增 | 输出结果 JSON 和离线 HTML 报告 |
| `uart_replay.py` | 扩展 | 增加校验位、帧错误和校验错误事件、每个字节的时间范围 |
| `bus_decode.py` | 扩展 | 增加解析 IIC、SPI 事件表（按需） |
| `config.py` | ★ 扩展 | 新增 `[sender]`、`[receiver]` 配置段，保留 `[serial]` / `[connection]` / `[trigger]` 别名 |
| `cli.py` | 扩展 | 新增 `consistency run` 和 `consistency report` 子命令 |
| `server.py` | ★ 扩展 | 按 §4.5 重构控制台面板；新增端点配置与日志源配置接口 |

**本版本不做**：一致性验证的 Web 面板（§4.5 已删除该区）。一致性验证仍只走 CLI（§5 步骤 4），界面面板留到后续版本。

### 4.2 对现有解码器的扩展

`uart_replay.py` 现状与本方案的需要之间有三处差距：

1. 不支持校验位，只按 8 数据位、1 停止位解码。
2. 停止位为低的字节会被直接丢弃，不留记录。链路上的一个坏字节在结果里表现为「少了一个字节」，无法与「线上根本没发这个字节」区分。
3. 只输出字节值和起始时间，没有每个数据位的时间位置，无法把差异定位到具体的位。

扩展时保留 `decode_uart_stream()` 和 `cross_check_three_way()` 的现有签名和行为，新增参数使用默认值，保证 `plan2` 的调用方和现有测试不受影响。

### 4.3 数据约定

A1、A11 以及比对结果统一使用下面的结构（JSON 示例，数值为十进制）：

```json
{
  "protocol": "uart",
  "params": {"baudrate": 115200, "data_bits": 8, "parity": "none", "stop_bits": 1},
  "bytes": [
    {"index": 0, "value": 72, "t_start_s": 0.000123, "t_end_s": 0.000210, "status": "ok"},
    {"index": 1, "value": 101, "t_start_s": 0.000211, "t_end_s": 0.000298, "status": "ok"}
  ]
}
```

`status` 取值：`ok`（正常）、`framing_error`（停止位不是高电平）、`parity_error`（校验位不对）。出错字节的 `value` 仍然记录线上实际的电平组合，比对时按差异处理。

### 4.4 配置模型（v3 新增）

采用「新段为主、旧段兼容」的方式，避免一次性打断现有 CLI、测试和用户已有的 `config.toml`。

```toml
[sender]
device_type = "embedded"        # embedded（嵌入式设备）| generator（信号发生器）
mode = "serial"                 # serial | network | usb
golden_source = "file"          # file（测试向量文件）| downlink（PC 下发码型）| tap（旁路字节，可选）
golden_file = "vectors/a1.hex"  # golden_source=file 时使用
sync_header = "AA 55 A6 5A"     # 对齐用同步头，见 §6.4

[sender.serial]                # mode=serial 时生效
port = "COM5"
baudrate = 115200
bytesize = 8
parity = "N"
stopbits = 1

[sender.network]               # mode=network 时生效，与接收方网络参数完全独立
role = "server"                # server（PC 监听）| client（PC 主动连设备）
host = "192.168.1.50"
port = 9000
protocol = "tcp"               # tcp | udp
framing = "length_prefix"      # raw | line | length_prefix
encoding = "raw"               # raw（原始字节）| hex（十六进制文本）
timeout_ms = 2000

[sender.usb]                   # mode=usb 时生效
interface = "cdc"              # cdc | usbtmc | vendor
port = "COM7"                  # interface=cdc 时使用，参数等同串口
baudrate = 115200              # interface=cdc 时使用
vid = "0x1AB1"
pid = "0x044C"
serial = ""
scpi_pattern_cmd = ""          # interface=usbtmc/vendor 时，下发码型的命令模板

[sender.logs]                  # 日志源（通道②）
kind = "text"                  # text（文本日志）| vector（测试向量文件）| status（发送完成状态）
# --- kind=text ---
line_encoding = "utf-8"
strip_timestamp = false        # 行首是否带时间戳，解析时去掉
# --- kind=vector ---
vector_file = "vectors/a1.hex"
vector_format = "hex"          # hex | bin | ascii
frame_interval_ms = 0          # 0 表示按文件顺序立即产生事件
# --- kind=status ---
poll_cmd = ":SYSTem:STATus?"   # 按实际设备填写；信号发生器用发送完成查询
poll_interval_ms = 50

[sender.events]                # 事件触发配置（截图 1，原 serial.sync 字段）
capture_mode = "freeze"        # freeze | rearm
resume_after_capture = true
action = "trigger_capture"
ignore_case = false
cooldown_ms = 2000
rules = []                     # 与现有 [serial.rules] 结构相同

[receiver]                     # 由 [connection] 迁移；旧段仍可读
mode = "auto"                  # auto | usb | vxi11 | lan_socket（lan_socket 为兼容备选）
ip = ""
port = 5025
vid = "0x1AB1"
pid = "0x044C"
resource = "TCPIP0::192.168.1.100::inst0::INSTR"   # VXI-11 资源字符串
timeout_ms = 10000

[receiver.acquire]             # 截图 2，由 [record_screen] / [serial.sync] 相关字段迁移
interval_ms = 500
duration_s = 10
waveform_mode = "NORMal"       # NORMal（连续）| RAW（冻结全采样）；一致性验证强制 RAW，见 §6.1
# 采样率默认值：留空（0）表示由程序填「DHO924S SDK 自身支持的最高采样率」，见 §6.1。
# 不论 waveform_mode 是 NORMal 还是 RAW，默认都取该值，不是硬件 RAW 采样率；
# 显式填写非 0 值时才用用户指定值覆盖。
srate_hz = 0
points = 1000
waveform_channels = ["CHANnel1"]
record_screen = false

[receiver.trigger]             # 截图 3，由 [trigger] 迁移
source = "CHANnel1"
slope = "POSitive"
level_v = 1.0
sweep = "AUTO"
```

字段映射到现有代码：

| 新段 | 现有对应 | 处理方式 |
|---|---|---|
| `[sender]` + `[sender.events]` + `[sender.logs]` | `[serial]` + `[serial.sync]` + `[serial.rules]` | 新段优先；旧段存在时按别名读入并给出一次弃用提示 |
| `[receiver]` | `[connection]` | 新段优先，`ConnectionConfig` 字段不变 |
| `[receiver.trigger]` | `[trigger]` | `TriggerConfig` 字段不变 |
| `[receiver.acquire]` | `[record_screen]`、`[serial.sync].waveform_*` | 复用现有 dataclass，避免重复定义 |

### 4.5 Web 控制台界面设计（v3 新增，待开发）

**重构原则**：不推翻现有两列 `<main>` 布局，只做卡片改名、合并与插入，保证改动范围可控。现有卡片与截图的对应关系：

| 现有卡片（server.py 行号） | 对应截图 | v3 归属 |
|---|---|---|
| 「设备连接（USB / LAN）」（1302） | — | 并入 **接收方配置** |
| 「屏幕预览 / 波形数据」（1315） | — | 中立，保持独立 |
| 「触发设置」（1351） | 截图 3 | 并入 **接收方配置** |
| 「串口日志规则触发（证据链）」（1360） | 截图 1 | 改名为 **发送方配置** |
| 「录制（波形数据）」（1385） | 截图 2 | 并入 **接收方配置** |

**目标布局（ASCII 线框）**

```text
┌─ DHO924S 控制台 ────────────────────────────────────────────────────────────┐
│ ● 已连接  采样率 —  带宽 —  IDN ...                        [远程控制]        │
├──────────────────────────── 左列 ────────────────────┬──────────── 右列 ───┤
│ ┌ 发送方配置 ─────────────────────────────────────┐ │ ┌ 接收方配置 ─────┐ │
│ │ 设备类型  [嵌入式设备 ▾]                        │ │ │ ─ 设备连接 ─     │ │
│ │ 接入方式  [串口 ▾]  (串口 / 网络 / USB)        │ │ │ 接入方式[auto▾]  │ │
│ │ ── 接入参数（随下拉动态切换）──────────────── │ │ │   USB TMC / LAN  │ │
│ │ ▸串口: COM[COM5] 波特率[115200] 8N1           │ │ │   VXI-11 / Socket│ │
│ │ ▸网络: 角色 IP 端口 TCP/UDP 帧定界 编码 超时   │ │ │ IP[      ] 端口  │ │
│ │ ▸USB:  接口[CDC▾] COM/波特率 或 VID/PID/序列号│ │ │ VID/PID 扫描/连接│ │
│ │ ── 日志源 ─────────────────────────────────── │ │ │ ─ 采集/录制 ─    │ │
│ │ 类型[文本日志▾] 行编码 时间戳 或 向量文件     │ │ │ 间隔 时长 模式   │ │
│ │ 或 状态轮询命令/间隔                          │ │ │ 采样率 点数 通道 │ │
│ │ ── Golden（A1）────────────────────────────── │ │ │ 应用/读取/开始   │ │
│ │ 来源[测试向量文件▾] 文件[      ] 同步头[     ] │ │ │ ─ 触发设置 ─     │ │
│ │ ── 事件触发配置（原截图 1）────────────────── │ │ │ 源 边沿 电平 扫描│ │
│ │ 采集模式 [freeze ▾]  ☑抓拍后自动恢复采集       │ │ │ 应用/强制/等待   │ │
│ │ 动作[trigger_capture▾] ☐忽略大小写 冷却[2000] │ │ └──────────────────┘ │
│ │ 规则表 名称|匹配|关键字|删除   +添加规则       │ │ ┌ 文件 ─────────────┐ │
│ │ 测试匹配 [样例日志…] [测试匹配]                │ │ │ 文件列表          │ │
│ │ [启动联动] [停止并生成报告] [证据报告] [校验]  │ │ │                   │ │
│ └───────────────────────────────────────────────┘ │ └──────────────────┘ │
│ ┌ 屏幕预览 / 波形数据（中立，保持原样）───────┐ │                        │
│ │ 截图 / 波形数据 tabs、通道勾选、画布、会话回放 │ │                        │ │
│ └───────────────────────────────────────────────┘ │                        │
└───────────────────────────────────────────────────────────────────────────┘
```

**发送方配置面板控件表**

| 区块 | 控件 | 取值 / 行为 |
|---|---|---|
| 顶部 | 设备类型 | 嵌入式设备 / 信号发生器；选信号发生器时提示「无文本日志时用发送完成状态或接收方同步头触发」 |
| 顶部 | 接入方式 | **串口 / 网络 / USB** |
| 接入参数 | 串口（选中时显示） | COM 口、波特率、数据位、校验位、停止位；复用现有 `syPort` / `syBaud` |
| 接入参数 | 网络（选中时显示） | 角色（PC 监听 / PC 连接）、IP、端口、协议（TCP/UDP）、帧定界（整包/换行/长度前缀）、编码（原始字节/hex 文本）、超时 |
| 接入参数 | USB（选中时显示） | 接口类型（CDC / USBTMC / 厂商）；CDC 显示 COM 口 + 波特率；USBTMC / 厂商显示 VID、PID、序列号、下发命令模板 |
| 日志源 | 类型 | 文本日志 / 测试向量文件 / 发送完成状态；切换后下方参数联动显隐 |
| 日志源 | 文本日志参数 | 行编码（utf-8 / gbk / hex）、是否去时间戳前缀 |
| 日志源 | 测试向量文件参数 | 文件路径、格式（hex / bin / ascii）、帧间隔（0 = 立即） |
| 日志源 | 发送完成状态参数 | 轮询命令、轮询间隔；用于信号发生器或无文本日志场景 |
| Golden | 来源 | 测试向量文件 / PC 下发码型 / 旁路字节（可选）；切换后文件选择框与下发按钮联动显隐 |
| 事件触发配置 | 截图 1 全部内容 | 采集模式 freeze/rearm、自动恢复、规则公共设置（动作 / 忽略大小写 / 冷却）、规则表、测试匹配、启动/停止/报告/校验，**控件 ID 与文案保持不变** |
| 状态 | 端点状态行 | 接入方式、连接状态、A1 已收字节数、日志源已收事件数、最近命中时间 |

**接收方配置面板控件表**

| 区块 | 控件 | 来源 |
|---|---|---|
| 设备连接 | 接入方式（auto / USB TMC / LAN VXI-11 / LAN Socket）、IP、端口、VXI-11 资源字符串、VID、PID、扫描设备、应用并连接、USB 复位、状态 | 原「设备连接（USB / LAN）」卡片 |
| 采集 / 录制 | 间隔、时长、取数模式、采样率、点数、应用采样率、读取采集设置、波形通道勾选、同时录屏、开始/停止录制、回放会话 | 截图 2 原「录制（波形数据）」卡片；取数模式下拉为 `NORMal（连续）` / `RAW（冻结全采样）`。采样率输入框的默认值为 **DHO924S SDK 自身支持的最高采样率**，两种取数模式共用该默认值（§6.1） |
| 触发设置 | 触发源、边沿、电平、扫描方式、应用触发设置、强制触发、等待触发并截图 | 截图 3 原「触发设置」卡片 |

**本版本不做**：一致性验证面板（运行按钮、结论徽章、差异数、报告入口）。该功能只保留 CLI，后续版本再加界面。

**动态显隐与校验规则**

1. 接入方式下拉变化时，只显示对应的一组参数控件，其余隐藏；切换时保留各组已填值，不互相清空。
2. 切换到「网络」时，若 IP 或端口为空，「启动联动」禁用并给出提示；切换到「串口」时校验 COM 口格式与波特率范围。
3. 切换到「USB」且接口类型为 CDC 时，显示 COM 口与波特率；为 USBTMC / 厂商时，显示 VID / PID / 序列号，并提示「该接口通常拿不到文本日志，建议日志源用发送完成状态」。
4. 日志源切换时，文本日志 / 向量文件 / 状态三组参数互斥显示；选择「发送完成状态」时提示「事件将由状态轮询触发，规则表中的关键字不生效」。
5. 两个触发区在标题上分别写「事件触发配置（发送方）」和「触发设置（接收方 / 示波器）」，不使用同一个「trigger」字样（§1.6）。
6. 采集 / 录制的取数模式默认 NORMal；一致性验证走 CLI 时由程序强制 RAW（§6.1），界面不提供联动开关。
7. 采样率输入框默认值由程序填入「DHO924S SDK 支持的最高采样率」（§6.1），不写死 6.25 MHz；切换取数模式（NORMal ↔ RAW）时**保持该默认值不变**，两种模式共用同一上限。用户手动改过的值在切换模式时予以保留，不被重置。
8. 「应用采样率」按钮沿用现有 `set_sample_rate()`：DHO924S 忽略直接写 `:ACQuire:SRATe`，实际由时基换算；点击后回读 `:ACQuire:SRATe?` 显示真实值。SDK 最高采样率是默认输入值，不保证设备在该值下一定能达到，最终以回读值为准。

**v3.3 界面新增（P0）**：新增独立的「协议解析」面板，不复用旧一致性验证面板。面板包含：解析器下拉（来自注册表）、按 `params_schema()` 自动生成参数表单、「解析预览 / 保存到报告」按钮、波形画布 Annotation 叠加层、解码帧表格（时间 / 类型 / 值 / 状态 / 位 / 子帧）。点击 Annotation 或表格行应定位波形时间轴；错误状态使用醒目样式并显示 `status` 文案。

### 4.6 Web API 变更（v3 新增）

| 接口 | 方法 | 用途 | 兼容策略 |
|---|---|---|---|
| `/api/v1/sender/config` | GET / POST | 读取 / 切换发送方接入方式与参数 | 新增 |
| `/api/v1/sender/devices` | GET | 按当前接入方式扫描可用设备（串口列表 / 网络端点 / USB 设备） | 新增 |
| `/api/v1/sender/logs` | GET / POST | 读取 / 设置日志源类型与参数，返回已收事件数 | 新增 |
| `/api/v1/sender/golden` | GET / POST | 查看 / 设置 A1 来源，上传测试向量文件 | 新增 |
| `/api/v1/serial/sync/*` | 全部保留 | 证据链联动原有接口 | **不改路径**，内部转发到 `SenderService` |
| `/api/v1/connection/*` | 全部保留 | 接收方连接原有接口 | **不改路径**，映射到 `[receiver]` |
| `/api/v1/consistency/*` | — | 一致性验证 | 仍不在本版本范围，CLI 保留（§5 步骤 4） |
| `/api/v1/decoders` | GET | 列出已注册解析器：名称、版本、能力、参数 schema | v3.3 新增，P0 |
| `/api/v1/decode/config` | GET / POST | 读取 / 设置当前解析器与参数 | v3.3 新增，P0 |
| `/api/v1/decode/preview` | POST | 对已加载波形做离线解析，返回 `DecoderResult`（不落盘、不触发设备） | v3.3 新增，P0 |
| `/api/v1/decode/run` | POST | 触发一次完整采集 + 解析 + 比对，返回会话 ID | v3.3 新增，P0 |
| `/api/v1/decode/sessions/<id>` | GET | 读取 `result.json`、帧列表与 Annotations | v3.3 新增，P0 |
| `/api/v1/decode/sessions/<id>/report` | GET | 打开带协议段的 `report.html` | v3.3 新增，P0 |

原则：**只增不改**。plan2 的所有前端调用、CLI 与测试无需修改即可继续工作。

### 4.7 兼容与迁移策略（v3 新增）

1. `SerialSyncService` 保留类名与公开方法；新增 `SenderService` 作为泛化实现，旧类名作为别名指向它。
2. `[serial]`、`[connection]`、`[trigger]` 三个旧配置段继续可读，读取时若发现新段与旧段同时存在，以新段为准并在日志中提示一次。
3. 现有 179 项测试全部保持通过；重构后先跑原测试，再补充端点层与日志源测试（§8 验收 12、16）。
4. 界面卡片改名与合并只动 `CONSOLE_HTML` 的结构，`switchTab` / `refreshSnaps` / `loadSession` 等 JS 函数名与 DOM ID 尽量保持不变，避免再次出现「整个 script 失效」的问题（2026-12-10 已发生过一次，由 Python 字符串转义引起）。
5. 新增 `tests/test_console_html.py` 的守卫要同步扩展到新面板：关键函数存在性、`<script>` 内无裸控制字符、下拉切换函数可解析。
6. 一致性验证接口与面板延后，不影响现有 `/api/v1/serial/sync/*` 与 `/api/v1/connection/*`。
7. v3.3 新增的「协议解析面板」与旧「一致性验证面板」是两件事：前者是 P0，负责解析器选择、参数、波形标注与帧表；后者仍延后。不要复用旧面板的「本版本不做」结论来阻塞 P0。

### 4.8 第三方协议解析器插件接口（v3.3 新增，P0）

**目标**：把「协议解析」从 UART 硬编码改造成可注册、可配置、可展示的能力。第三方只需实现 §4.8.2 的接口并注册，就能出现在控制台协议下拉框中；主流程不感知具体协议。

#### 4.8.1 模块划分

| 模块 | 状态 | 职责 |
|---|---|---|
| `decoder_api.py` | 新增 | `WaveformDecoder` 协议、`ParamSpec` / `DecodedFrame` / `Annotation` / `DecoderResult` 数据类、能力常量、注册表与发现逻辑 |
| `builtin/uart_decoder.py` 或 `uart_decoder.py` | 新增适配层 | 把现有 `decode_uart_records()` 与 `query_bus_table()` 包装成 `WaveformDecoder`，保持 UART 行为不变 |
| `decoder_plugins/` | 新增目录（可选） | 本地插件目录；放 `*.py` 或带 `manifest.toml` 的包，开发期免安装 |
| `config.py` | 扩展 | 新增 `[decode]`：`protocol`、`params`、`plugin_dirs`、`enabled_plugins` |
| `consistency.py` | 重构 | 从直接调 UART 函数改为经注册表取 decoder；双引擎比对、A1/A11 比对 logic 不变 |
| `cli.py` | 扩展 | `consistency run --decoder NAME --decoder-param KEY=VALUE`，`--protocol` 保留为 UART 兼容别名 |
| `server.py` | 扩展 | 协议解析面板、解析器列表/参数/预览/运行 API、波形标注渲染 |
| `consistency_report.py` | 扩展 | 报告增加协议段：解析器名称/版本、参数、帧摘要、Annotations、哈希 |

#### 4.8.2 第三方解析器必须实现的接口

```python
class WaveformDecoder(Protocol):
    name: str                  # 唯一标识，如 "modbus_rtu"
    version: str
    description: str

    def capabilities(self) -> set[str]: ...

    def params_schema(self) -> list[ParamSpec]: ...

    def validate_params(self, params: dict) -> dict: ...

    def decode_logic(
        self, levels: list[int], t0_s: float, dt_s: float, params: dict
    ) -> DecoderResult: ...

    def annotations(self, result: DecoderResult) -> list[Annotation]: ...
```

可选能力（通过 `capabilities()` 声明，未声明时 UI 与主流程不得调用）：

| 能力 | 方法 | 用途 |
|---|---|---|
| `scope_bus` | `configure_scope(scope, params) -> list[str]` | 下发 `:BUS<n>:*` 配置，返回实际命令供报告记录 |
| `scope_bus` | `parse_bus_table(raw, params) -> DecoderResult` | 解析 `:BUS<n>:DATA?`，作为引擎 S |
| `byte_compare` | `canonical_bytes(result) -> bytes` | 把帧还原为可比较的 A11 字节流 |
| `stacked` | `children_of(frame) -> list[DecodedFrame]` | 支持 UART→Modbus、I2C→EEPROM 等堆栈解码 |
| `custom_report` | `render_summary(result) -> dict` | 向报告追加协议专属摘要 |

#### 4.8.3 统一数据类

```python
@dataclass(frozen=True)
class ParamSpec:
    key: str
    label: str
    type: str                 # int | float | str | bool | enum | bytes
    default: object
    options: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    help: str = ""

@dataclass(frozen=True)
class DecodedFrame:
    index: int
    protocol: str
    kind: str                 # byte | frame | event | error
    start_s: float
    end_s: float
    value: int | bytes | dict
    status: str = "ok"        # ok | framing_error | parity_error | crc_error | ...
    bits: tuple[int, ...] = ()
    fields: dict = field(default_factory=dict)
    children: tuple["DecodedFrame", ...] = ()

@dataclass(frozen=True)
class Annotation:
    start_s: float
    end_s: float
    label: str
    kind: str                 # address | data | crc | start | stop | error | ...
    severity: str = "info"    # info | warning | danger

@dataclass(frozen=True)
class DecoderResult:
    frames: list[DecodedFrame]
    params: dict
    engine: str               # R | S | G
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
```

兼容约束：`DecodedFrame` 必须能转成现有 `ByteRecord` 所需字段（`index/value/t_start_s/t_end_s/status/bits`）；字节型协议用 `canonical_bytes()` 提供 A11，非字节型协议也要给出可复验的规范化载荷，否则比对结论只能是 `INCONCLUSIVE`。

#### 4.8.4 注册与发现

1. 内置 UART 解码器在 `decoder_api` 初始化时注册。
2. 第三方包通过 `pyproject.toml` 的 entry point 注册：

```toml
[project.entry-points."dho_capture.decoders"]
modbus_rtu = "my_package.modbus_rtu:create_decoder"
```

3. 开发期支持 `[decode].plugin_dirs` 指向本地目录，扫描 `decoder.toml`（`module` / `factory` / `enabled`）。
4. 注册表校验 `name` 唯一、接口完整、能力声明与方法存在；重复名称报错并列出来源。
5. 插件是**进程内可信代码**，只加载用户显式启用的插件；不从网络自动下载，不默认执行未知目录里的代码。
6. 每个插件记录 `name/version/source` 到 `result.json`，保证报告可复现。

---

## 5. 实施步骤

> v3 增加前置「步骤 0」。原 v2 的步骤 1~7 编号保持不变，但都依赖步骤 0 的 0.1~0.3 完成。建议先把**串口路径**打通完整闭环，再扩展到网络 / USB，不要一次性铺开。
>
> **v3.3 优先级调整（2026-12-11）**：步骤 8「第三方协议解析器插件化与展示」为 **P0 最高优先级**。步骤 0~4 已完成，不再调整；剩余工作中执行顺序为 **8 → 0.7 → 5 → 6 → 7**。步骤 8 不依赖真机，使用已有会话波形即可完成绝大部分开发与验收。

### 步骤 0：端点抽象、日志源与界面重构（v3 新增前置）

| 子步骤 | 内容 | 完成标准 |
|---|---|---|
| 0.1 | 新增 `endpoints.py` 接口与配置段（`config.py`），保留旧段别名 | 现有 179 项测试全部通过；旧 `config.toml` 无需改动即可启动 |
| 0.2 | 按 §4.5 重构控制台卡片：改名、合并、插入接入方式与日志源下拉、动态参数区，区分两种触发命名 | Playwright 冒烟：三种接入方式与三种日志源切换后参数区正确显隐；所有原有按钮仍可点击且无 JS 错误 |
| 0.3 | `SerialEndpoint` 等价迁移现有串口行为到 `SenderService` | 原证据链抓拍、规则命中、freeze/rearm 行为与重构前逐项一致 |
| 0.4 | `SocketEndpoint`：TCP/UDP、长度前缀 / 换行定界、编码 | 本机回环模拟发送方，能稳定采集事件与 A1，无粘包 / 丢包误判 |
| 0.5 | `UsbEndpoint`：CDC 复用串口、USBTMC 复用现有传输层、厂商自定义留接口 | 信号发生器可通过 SCPI 下发码型并读取发送完成状态 |
| 0.6 | `log_source.py`：文本日志 / 测试向量文件 / 发送完成状态三类，统一事件交给 `RuleEngine` | 三类日志源都能驱动同一条规则命中并触发抓拍；新增格式不改触发器 |
| 0.7 | 端到端联调（不含一致性面板） | 串口 + 文本日志、网络 + 向量文件、USB + 状态源三条组合都能完成「事件 → 冻结 → 采集」 |

**本版本不做**：一致性验证面板接入（延后）。

### 步骤 1：采集固化

1. 配置触发源、时基和存储深度，使单次采集能覆盖一段完整的数据帧。
2. 用同步头触发（RS232 触发，条件 `DATA`，数据值取同步头的第一个字节），执行单次采集。
3. 等待采集完成后发送 `:STOP`，把波形冻结在存储器中。
4. 读取 `:ACQuire:SRATe?`、`:ACQuire:MDEPth?`、`:ACQuire:TYPE?`，并做前置检查：
   - 采样率不低于 16 倍波特率；
   - 采集类型为 NORMal（平均值模式和峰值模式会改变采样点，不适合解码）；
   - 实际读到的点数与存储深度一致。
5. 用 `read_waveform()` 以 RAW、WORD 格式读取被测通道。
6. 全部读取完成后恢复 `:RUN`。
7. `logic.py` 把电压序列转成逻辑位，并记录采用的阈值和滞回参数。

完成标准：一段已知的 115200 波特 UART 信号，导出的原始波形和逻辑 CSV 可以重复得到相同结果。

### 步骤 2：双引擎解码

1. 按 §4.2 扩展 `uart_replay.py`。
2. 采集前调用 `configure_rs232()` 配置示波器内置解码，采集后调用 `query_bus_table()` 取得事件表。
3. 两个引擎的结果都转换成 §4.3 的结构。
4. 两个引擎逐字节比较，一致则合并为 A11；不一致则记录分歧位置。

完成标准：对同一段波形，两个引擎的输出一致；人为改动阈值使其中一个引擎出错时，系统能报告「引擎结果不一致」。

### 步骤 3：基准数据、对齐与比对

1. `golden.py` 支持 A1 的来源（§1.3），v3.1 明确为「PC 下发码型 / 测试向量文件」，旁路字节作为可选。
2. `consistency.py` 在 A11 中查找同步头，确定 A1 的起始位置（§6.4）。
3. 从该位置开始逐字节比对，记录差异（§6.5）。
4. 给出总结论。

完成标准：A11 的开头比 A1 多出若干字节时，仍能正确对齐；在 A11 中人为改掉一个字节，能定位到该字节及其对应的位。

### 步骤 4：报告与命令行

1. 新增子命令：

```bash
python -m dho_capture consistency run --protocol uart --channel CHANnel3 --baudrate 115200 --golden a1.hex
python -m dho_capture consistency report
```

2. `consistency run` 依次执行采集、解码、比对，结果写入 `captures/consistency/<会话>/`。
3. `consistency_report.py` 生成 `result.json` 和 `report.html`。

完成标准：一条命令完成整个流程并给出结论；离线打开 `report.html` 能看到结论、差异列表和差异位置附近的波形。

### 步骤 5：sigrok-cli 外部引擎（可选）—— 已通过插件实现（2026-12-11）

1. 导出逻辑 VCD（保留采样时基，由 `dt` 反推 `$timescale`，避免位宽失真）。
2. 通过子进程调用 `sigrok-cli -I vcd -P <protocol>`，解析 `起-止 解码器: 文本` 注解输出。
3. 以 `examples/decoders/sigrok_bridge.py` 第三方插件形式落地，不侵入主流程、不链接 GPL 库；
   不声明 `byte_compare`（sigrok 注解是展示文本，不是无损字节流），故不直接参与 A1/A11 比对。
4. 未安装 sigrok-cli 时插件仍注册、Web 下拉可见，decode 返回明确中文错误而非崩溃。

### 步骤 6：多协议（按需）

1. I2C、SPI：使用引擎 S，扩展 `bus_decode.py` 解析对应事件表。
2. CAN、LIN：使用引擎 S。LIN 解码仅 DHO900 系列支持。
3. 需要逐位定位的协议，再补充自研解码器。

### 步骤 7：证据链（可选）

1. 把 A1 文件的哈希、波形文件哈希和比对结果写入现有证据链。
2. 一致性验证的 Web 面板留到后续版本（本版本不做）。

### 步骤 8：第三方协议解析器插件化与展示（v3.3 新增，P0 最高优先级）

| 子步骤 | 内容 | 完成标准 |
|---|---|---|
| 8.1 | 新增 `decoder_api.py`：数据类、能力常量、注册表、entry point / 本地目录发现 | 单元测试覆盖重复注册、缺接口、能力与方法不匹配、禁用插件不加载 |
| 8.2 | 把现有 UART 包装成内置 decoder；`consistency.py` 改为按名称取 decoder | 现有 `consistency run --protocol uart` 全部测试通过，输出与改造前逐字段一致 |
| 8.3 | `config.py` 增加 `[decode]`，CLI 增加 `--decoder` / `--decoder-param` | 命令行可切换已注册解析器并传参；旧 `--protocol uart` 仍可用 |
| 8.4 | 抽象 `decode_logic` / `parse_bus_table` / `canonical_bytes`，让引擎 S、R、比对流程与协议解耦 | 新增一个测试协议时无需修改 `consistency.py` |
| 8.5 | `result.json` / `report.html` 增加协议段：解析器名/版本、参数、帧摘要、Annotations、插件来源 | 离线报告能独立看到协议解析结果；旧字段不删 |
| 8.6 | HTTP API：`/api/v1/decoders`、`/api/v1/decode/config|preview|run|sessions` | 不接设备时也能用历史波形做 preview；越界路径仍拒绝 |
| 8.7 | Web「协议解析」面板：下拉、动态参数、预览、Annotation 叠加、帧表、点击定位 | `tests/test_console_html.py` + `node --check` + 无头截图通过；参数切换不破坏其他面板 |
| 8.8 | 提供 1 个第三方示例插件（建议 Modbus RTU over UART），含测试与 README | 示例插件通过 entry point 注册，界面可选中并显示中文标签、帧表与错误状态 |
| 8.9 | 文档与验收：更新 §8/§9/§10/§12，跑全量测试 | 全量测试通过；Bug 表记录每个修复；本步骤先于 0.7/5/6/7 完成 |

**完成定义**：用户能在界面选任意已注册解析器、填参数、对历史/实时波形解析，看到波形标注与帧表；第三方按 §4.8.2 实现后无需改主流程即可接入。

---

## 6. 关键实现细节

### 6.1 采集

**必须使用 RAW 模式。** 屏幕模式最多返回 1000 个点，是抽稀后的显示数据，用于解码会大量出错。正确顺序是：单次采集完成 → `:STOP` → `:WAVeform:MODE RAW` → 读取。

**采样率与数据量的关系。** 每个字节占 10 位（8 数据位加起始位和停止位），按每位 16 个采样点计算：

| 数据长度 | 需要的采样点数 | 115200 波特时的时长 | 921600 波特时的时长 |
|---|---|---|---|
| 64 字节 | 10240 | 5.6 ms | 0.69 ms |
| 256 字节 | 40960 | 22.2 ms | 2.78 ms |
| 1024 字节 | 163840 | 88.9 ms | 11.1 ms |

**三个采样率概念必须区分**（v3.2 澄清）：

| 概念 | 定义 | 取值来源 |
|---|---|---|
| 硬件最高采样率（硬件 RAW 采样率） | DHO924S 前端 ADC 的理论上限，与读取模式无关，只由开启通道数决定：单通道 1.25 GSa/s、双通道 625 MSa/s、3~4 通道 312.5 MSa/s | 硬件规格 / 用户手册 §7.3；**不作为默认值** |
| **DHO924S SDK 支持的最高采样率** | DHO924S SDK（SCPI + UltraSigma/VISA）在当前接入方式（USB TMC / LAN VXI-11）下，能稳定采集并读回的最高采样率，是软件层可驾驭的上限 | SDK 能力查询；作为采样率输入框与配置的**默认值** |
| 实际采样率 | 某次采集真实生效的采样率，由时基和存储深度共同决定，与读取模式（NORMal/RAW）无关 | 每次采集后回读 `:ACQuire:SRATe?` |

> 注意区分两组同名概念，不可混为一谈：
> - **采集类型** `:ACQuire:TYPE`（NORMal / PEAK / AVERage / ULTRa）与**读取模式** `:WAVeform:MODE`（NORMal / RAW）是两套命令。界面「取数模式」下拉的「NORMal（连续）/ RAW（冻结全采样）」对应**读取模式**：前者读屏幕缓冲区（约 1000 点），后者读采集存储器（最多 50 Mpts）。两者都**不改变采样率**，只改变能读回多少点。
> - 「SDK 支持的最高采样率」≠「硬件 RAW 采样率」：前者是软件层在给定接口下可稳定输出的上限（受 USB / LAN 带宽约束），后者是 ADC 理论上限（单通道 1.25 GSa/s）。

**采样率默认值规则（v3.2 确认）**：取数模式选 `NORMal（连续）` 或 `RAW（冻结全采样）` 时，采样率默认值**都取「DHO924S SDK 支持的最高采样率」**，不选硬件 RAW 采样率。理由：一致性解码只要求采样率 ≥ 16 倍波特率（§4.2），不必用满硬件上限；以 SDK 可稳定输出的值为默认，可避免接口带宽不足导致的丢点。两种取数模式共用该默认值，不因模式切换而改变。

实现要点：

1. DHO924S SDK 层提供 `max_supported_srate()` 能力查询，返回当前接入方式下该 SDK 能稳定支持的最高采样率；接入方式变化时该值可能不同（USB 与 LAN 的带宽上限不同）。由于官方未提供独立 SDK，本工程以 SCPI 能力探测 + 接入方式带宽表实现该查询（具体数值见 §10.3 待实测）。
2. `config.toml` 的 `srate_hz = 0` 或界面采样率输入框为空时，程序用该查询结果填入；显式填写非 0 值才覆盖。
3. DHO924S 忽略直接写 `:ACQuire:SRATe`，`set_sample_rate()` 实际按时基换算（现有行为不变）；点击「应用采样率」或 CLI 设置后，必须回读实际采样率。
4. 默认值只是输入建议，**不等于设备实际能达到的采样率**；采集后仍以 `:ACQuire:SRATe?` 回读值做 16 倍波特率的门槛检查（§5 步骤 1、§6.5）。若回读值低于门槛，判为 `INCONCLUSIVE` 而非静默解码。

本机在目标波特率下 SDK 最高采样率的具体数值，以及设备能否达到，需要在设备上实测（§10.3）。

**数字通道。** 如果信号是逻辑电平，并且配有逻辑探头，可以直接采集 D0~D15，省去阈值判决这一步。只有模拟探头时，按 §6.2 处理。

**设备操作注意事项**（均来自本机实测记录）：

1. 每条 SCPI 命令单独发送，不使用 `:RUN;:STOP` 这类复合命令，否则会报错并使后续应答错位。
2. 波形数据较大时，pyvisa 的 `read_raw()` 每次最多返回 20480 字节，需要循环读取直到收满。
3. 示波器不支持多线程并发访问，所有设备操作放在同一把锁内。
4. `:RECord:WRECord:ENABle` 为 ON 时 `:SINGle` 无效，采集前要关闭机内录制。
5. USB 是本机当前唯一实测可用的控制通道，LAN VXI-11 在本机固件下尚未验证通（§6.8）。

### 6.2 电压采样转逻辑位

```python
# 阈值取高电平与低电平的中点；两个门限形成滞回，避免噪声在门限附近产生多次翻转
threshold = (v_high + v_low) / 2
if v > threshold + hysteresis:
    level = 1
elif v < threshold - hysteresis:
    level = 0
# 其余情况保持上一次的电平
```

- 高、低电平从采样数据中统计得到（例如取第 95 和第 5 百分位），不写死为 1.65 V。本机实测的 UART 信号幅度只有约 30 mV（CH3 为 -0.039 V 至 -0.0075 V），默认阈值完全不在信号范围内。
- 极性可配置。常见 UART 空闲电平为高。
- 滞回宽度默认取信号幅度的十分之一，并在报告中记录。
- 不要对采样做滤波或降采样，解码直接在原始采样点上进行。

### 6.3 解码

- 波特率默认使用配置值。自研解码器可以增加波特率自动估计：对脉宽做统计，取最短脉宽作为位宽，再用「停止位全部为高的帧数」作为评分在附近搜索。
- 每个数据位在该位的中心位置采样。
- 两个引擎使用相同的配置参数（波特率、数据位、校验、停止位、阈值），否则它们之间的差异没有可比性。

### 6.4 对齐

A1 与 A11 必须从同一个字节开始比较，否则会整帧错位、全部报错。

1. **同步头对齐（默认）**：A1 以固定的同步头开始（例如 `AA 55 A6 5A` 四个字节），在 A11 中查找这四个字节第一次出现的位置作为起点。同步头的字节序列应当在 A1 的其余部分和空闲期间的数据中不出现。
2. **起始位置对齐**：A1 就是从采集窗口的第一个字节开始发送的，直接从 A11 的第一个字节开始比较。这种方式要求触发点位于帧的起点，可靠性低于前一种。
3. 同步头在 A11 中找不到，或者找到多处且各处的比对结果互相矛盾时，不做比对，结论为「无法判定」。

### 6.5 比对与结论

比对从对齐位置开始，用标准库 `difflib.SequenceMatcher` 对两段字节序列做配对，然后逐对比较。

**结论**有三种：

| 结论 | 条件 |
|---|---|
| `PASS` | 对齐之后，A1 的每个字节在 A11 中都有对应的相同字节，并且没有多出的字节 |
| `FAIL` | 存在差异，并且采集条件满足要求 |
| `INCONCLUSIVE` | 采样率不足、采集被截断、同步头未找到、两个解码引擎结果不一致、A11 为空 |

**差异**有四种：

| 类型 | 含义 |
|---|---|
| `VALUE` | 同一位置的字节值不同 |
| `MISSING` | A1 中有、A11 中没有的字节 |
| `EXTRA` | A11 中有、A1 中没有的字节 |
| `DECODE_ERROR` | 该字节在解码时报告帧错误或校验错误 |

每处 `VALUE` 差异同时给出不同的位号（两个字节异或后为 1 的位）和该字节在波形上的时间范围。报告为每处差异附上前后各两个字节的原始波形片段。

如果 A1 的末尾超出了采集窗口覆盖的时间范围，标记为「采集被截断」，结论为 `INCONCLUSIVE`，不作为 `FAIL`。

可以配置的放宽项（默认全部关闭，开启时在报告中注明）：忽略回车换行差异、忽略帧尾填充字节。

### 6.6 报告内容

1. 结论，以及结论为 `INCONCLUSIVE` 时的原因。
2. 采集参数：采样率、存储深度、采集类型、触发方式、通道、阈值、滞回。
3. 解码参数和两个引擎是否一致。
4. 比对统计：比较的字节数、各类型差异的数量、第一处差异的位置。
5. 差异列表及对应的波形片段。
6. 输入文件的 SHA-256：A1 文件、原始波形文件。
7. **v3 新增**：发送方 / 接收方的接入方式与参数、A1 的采集来源、日志源类型与事件命中记录，用于复现实验接线。

### 6.7 日志源、事件触发与 A1 采集时序（v3.1 重写）

**日志源模块负责「把不同日志变成同一种事件」。** 这是本次确认的重点：文本日志、测试向量文件、发送完成状态三种输入走同一个事件接口，事件触发器（`RuleEngine`）只认事件，不认日志格式。

| 日志源 | 输入 | 事件生成方式 | 适用场景 |
|---|---|---|---|
| `TextLogSource` | 串口 / 网络 / USB CDC 的文本行 | 按行切分，可选去掉时间戳前缀，按配置编码解码 | 嵌入式设备有串口日志的常规场景 |
| `VectorLogSource` | 测试向量文件（hex / bin / ascii） | 按文件顺序逐条或按帧间隔产生事件，事件文本为该条目的十六进制表示 | 无实时日志、用固定向量回归测试 |
| `StatusLogSource` | 发送完成状态（SCPI 查询 / 状态寄存器） | 轮询状态，状态由「忙」变「完成」时产生一条事件 | 信号发生器、USBTMC / 厂商接口等拿不到文本日志的场景 |

**A1 不从日志文本反推。** A1 由 `golden.py` 提供，来源是「PC 下发的码型」或「测试向量文件」；旁路字节只作为可选辅助。日志与状态只决定「何时抓拍」。

**信号发生器没有文本日志，事件触发用两种替代方案：**

1. **发送完成状态**：PC 下发码型后轮询状态，发送完成即触发冻结。这是 `StatusLogSource` 的标准用法。
2. **接收方同步头触发**：完全跳过事件触发，示波器配置 RS232 触发（条件 `DATA`，数据值为同步头首字节），命中即冻结，再采集解码。这条路径不依赖发送方任何日志。

界面在「设备类型 = 信号发生器」或「USB 接口类型 = USBTMC / 厂商」时要主动提示这两条替代路径，避免规则表静默失效。

**A1 与 B1 不同源，禁止用时间戳对齐。** PC 收到事件 / 状态的时刻与示波器采到该字节对应电平的时刻之间隔着不确定的传输与调度延迟，只能按 §6.4 的同步头对齐。

**freeze 时序要求随接入方式变化。** 现有约束是「时基窗口 > 命中 → `:STOP` 延迟（0.1~0.5 s），建议 ≥ 200 ms/div」。该延迟由「事件到达 PC」+「PC 经接收方控制通道下发 `:STOP`」两段组成：

| 事件源 | 接收方控制通道 | 延迟估计 | 建议 |
|---|---|---|---|
| 文本日志（串口，本机） | USB TMC（本机） | 0.1~0.5 s（现有实测） | 沿用 ≥ 200 ms/div |
| 文本日志（网络） | USB TMC | 增加一次网络往返 | 实测后相应增大时基 |
| 发送完成状态（轮询） | USB TMC | 轮询间隔 + 命令往返 | 轮询间隔越小越好，需实测 |
| 任意事件源 | LAN VXI-11 | 网络往返 + 设备调度 | 必须先实测；不满足时降级为同步头触发 |

### 6.8 接收方接入方式差异与已知限制（v3.1 更新）

| 接入方式 | 现有实现 | 注意事项 |
|---|---|---|
| USB TMC | `usb_transport.py` + `usbtmc.py`（WinUSB 原生，零依赖），当前实测可用 | 句柄独占，所有设备操作加锁；`read_raw` 每次最多 20480 字节需循环；命令不能复合；`USB 复位` 用于清理停滞 Bulk 管道 |
| **LAN VXI-11** | `transport.py` 的 `ScopeTransport`，经 pyVISA 连接（资源字符串如 `TCPIP0::192.168.1.100::inst0::INSTR`） | 上一版本已实测可用，当前实现未改动；界面不再标注「未实测」。连接失败时仍需检查网口、IP、固件版本与 VXI-11 服务是否开启，不得静默当作默认可用通道 |
| LAN Socket（兼容备选） | `socket_transport.py`，TCP 5025 | 保留但不作为主选；部分固件可能未开放 5025 |
| 离线波形文件 | `waveform.py` 的 `read_waveform_file()` | 不属于在线接入，但可作为「接收方不可用」时的降级路径，用已有 CSV / JSON 波形做解码比对 |

**网络接入时的额外风险**：网络抖动会放大「命中 → `:STOP`」延迟（§6.7）；大波形数据传输耗时更长；建议把「等待触发并截图」这类交互操作与一致性验证分开，验证流程走一次性 RAW 读取并在结束后统一恢复 `:RUN`。

### 6.9 第三方协议解析器接入细节（v3.3 新增，P0）

**核心原则**：主流程只认 `WaveformDecoder`，不认具体协议；UART 只是第一个内置实现。

#### 6.9.1 数据流

```text
RAW 波形 / 历史会话波形
    → logic.py（电压 → 逻辑位；已有）
    → decoder.decode_logic(levels, t0_s, dt_s, params)   [必选]
    → DecoderResult(frames, annotations, warnings, errors)
    → canonical_bytes(result) → A11                      [byte_compare 能力]
    → consistency.compare_bytes(A1, A11)                 [已有]
    → result.json + report.html + Web 标注/帧表           [扩展]
```

示波器内置解码器是可选旁路：

```text
scope BUS configured by decoder.configure_scope(scope, params)
    → :BUS<n>:DATA?
    → decoder.parse_bus_table(raw, params)
    → 引擎 S，与引擎 R 比对
```

#### 6.9.2 与现有 UART 的兼容边界

1. `decode_uart_stream()`、`cross_check_three_way()`、`decode_uart_records()`、`bus_events_to_records()` 的现有签名和行为**保持不变**，内置 UART decoder 只是新外壳。
2. `ByteRecord` 继续存在；`DecodedFrame.to_byte_record()` 兼容旧字段。
3. `result.json` 保留 `protocol: "uart"`、`decode.engine_s/engine_r`、`compare` 等旧键；新增 `decoder`、`frames`、`annotations` 键。
4. CLI 默认仍为 UART；`--protocol` 仅接受 `uart`，多协议从 `--decoder` 开始。

#### 6.9.3 参数与配置

```toml
[decode]
protocol = "uart"              # 兼容旧字段
decoder = "uart"               # v3.3 主字段
params = {}                    # 解析器专属参数
plugin_dirs = []               # 本地插件目录，默认空
enabled_plugins = []           # 白名单；空表示只加载内置
```

`params_schema()` 决定 Web 表单与 CLI 参数校验；`validate_params()` 在 UI 保存和 CLI 运行前都调用，错误必须给出字段级提示，不允许把 `NaN` / 空字符串静默传给解码器。

#### 6.9.4 展示细节

- 波形画布：Annotations 按 `start_s/end_s` 映射到 x 轴，画在波形下方独立轨道；`kind` 决定标签文案，`severity` 决定样式；同一时刻多 Annotation 垂直错开。
- 帧表：列 = 序号、协议、类型、起止时间、值、状态、差异位、子帧数；点击行高亮 Annotation 并把波形光标移到 `start_s`。
- 报告页：在现有「解码与双引擎」之前插入「协议解析」段，显示解析器名/版本/来源、参数、帧统计、错误/告警；差异表继续沿用现有 A1/A11 表格。
- 无 Annotation 能力的解析器：仍显示帧表和 `fields` JSON，不强行画图。
- 无 `byte_compare` 能力的解析器：比对结论只能为 `INCONCLUSIVE`，报告写明「该协议未提供规范化 A11」。

#### 6.9.5 错误与降级

| 情况 | 处理 |
|---|---|
| 插件重复名称 / 缺方法 | 注册失败，控制台列出错误插件名与来源，不影响其他插件 |
| `decode_logic` 抛异常 | 捕获到 `DecoderResult.errors`，结论 `INCONCLUSIVE`，不崩溃 |
| 参数校验失败 | 界面按钮禁用并标红字段；CLI 非零退出并列出字段 |
| `scope_bus` 未声明 | 只跑引擎 R，报告注明「引擎 S 跳过：解析器不支持」 |
| 插件版本变化 | `result.json` 记录版本；报告可提示与上次结果版本不同 |

---

## 7. 测试向量

用于回归测试的 A1 建议由固定的种子生成，内容可重复：

```text
同步头    AA 55 A6 5A                用于对齐，后续各段中不出现这四个字节
遍历段    00 01 02 ... FF            覆盖全部 256 种字节值
固定段    00 连续 16 个，FF 连续 16 个，55 连续 16 个    考验阈值和位定时
随机段    以固定种子生成的随机字节    模拟业务数据
校验段    前面全部字节的 CRC-32       供接收端自行校验
```

业务数据的验证直接使用固件实际发送的内容作为 A1，在数据前面加同步头即可。

---

## 8. 验收标准

| 序号 | 验收项 | 通过条件 |
|---|---|---|
| 1 | 解码正确 | 115200 波特的已知信号，自研解码器输出与发送内容一致 |
| 2 | 双引擎一致 | 示波器内置解码与自研解码器输出一致 |
| 3 | 一致判定 | A1 与 A11 相同时结论为 `PASS` |
| 4 | 差异定位 | A11 中改动 1 个字节，结论为 `FAIL`，并给出正确的字节序号和位号 |
| 5 | 丢字节 | A11 中删除 1 个字节，报告 1 处 `MISSING`，其余字节不误报 |
| 6 | 对齐 | A11 开头多出若干无关字节时仍能正确对齐 |
| 7 | 无法判定 | 同步头缺失、采样率不足时结论为 `INCONCLUSIVE`，不是 `FAIL` |
| 8 | 采集模式 | 屏幕模式数据被拒绝用于解码，并给出明确提示 |
| 9 | 命令行 | `consistency run` 一条命令完成全流程 |
| 10 | 可重复 | 同一份波形文件重复比对，结果完全相同 |
| ★ 11 | 接入方式切换 | 下拉切到串口 / 网络 / USB 时，参数区正确显隐（USB 再分 CDC / USBTMC / 厂商），必填项缺失时按钮禁用并给出原因 |
| ★ 12 | 串口路径等价 | 界面与端点层重构后，原证据链 179 项测试与串口抓拍行为不变 |
| ★ 13 | 网络路径闭环 | 本机回环模拟发送方，能采集事件与 A1、生成 A11 并给出 `PASS`；长度前缀定界下无粘包误判 |
| ★ 14 | 接收方 VXI-11 | 在支持 LAN VXI-11 的设备上能连接并读取 RAW 波形；连接失败时明确提示原因，不静默当作可用通道 |
| ★ 15 | 两种触发不混淆 | 界面标题、配置段、API 中事件触发与示波器触发分别命名且各自生效 |
| ★ 16 | 日志源三类可插拔 | 文本日志、测试向量文件、发送完成状态都能驱动同一条规则命中并触发抓拍；新增日志格式不改触发器 |
| ★ 17 | 无文本日志降级 | 选择信号发生器 / USBTMC 时，界面提示发送完成状态或同步头触发，规则表失效有明确说明 |
| ★ 18 | UART 内置化不改行为 | 包装成 `WaveformDecoder` 后，`consistency run --protocol uart` 的输出字段与改造前逐字段一致 |
| ★ 19 | 第三方注册 | 一个外部包通过 entry point 注册后，界面下拉框出现该协议；未启用插件不加载、不执行 |
| ★ 20 | 参数驱动展示 | 解析器声明的参数 schema 自动生成 Web 表单；缺少必填参数时按钮禁用并给出字段级提示 |
| ★ 21 | 波形标注与帧表 | 历史波形解析后，画布显示 Annotation 轨道，帧表显示时间/值/状态；点击行定位到对应时间 |
| ★ 22 | 协议段报告 | `result.json` / `report.html` 含解析器名/版本/来源、参数、帧统计与错误/告警；旧字段仍可被旧测试读取 |

★ 为 v3 新增验收项；★18~★22 为 v3.3 P0 验收项，必须先于步骤 0.7/5/6/7 完成。

---

## 9. 风险与对策

| 风险 | 后果 | 对策 |
|---|---|---|
| 误用屏幕模式数据 | 解码大量出错 | 程序检查点数和采样率，不满足条件时拒绝解码 |
| 阈值不在信号范围内 | 全部解码错误 | 阈值从数据统计得到；用同步头是否被正确解出作为自检 |
| 示波器实际采样率不足 | 无法判定 | 采集后读取采样率并检查，不满足时缩短数据长度或降低波特率 |
| 采集窗口没有覆盖整帧 | 误报为不一致 | 用同步头触发；判断 A1 的时长是否超出窗口，超出则判为无法判定 |
| 两个解码引擎使用了不同的参数 | 引擎分歧被误认为链路问题 | 两个引擎共用同一份配置 |
| 内置解码事件表的时间范围小于存储深度 | 引擎 S 的结果偏短 | 实测确认事件表范围；范围不足时以引擎 R 为主，并在报告中说明 |
| 自研解码器扩展时影响 plan2 的调用方 | 已有功能回归 | 新参数全部带默认值，运行现有测试 |
| 设备并发访问导致服务崩溃或设备无响应 | 验证中断 | 所有设备操作放在同一把锁内 |
| 复制第三方解码器代码 | 许可证冲突 | 默认不复制；需要复制时先确定本工程许可证 |
| sigrok-cli 未安装或版本不同 | 外部引擎不可用 | 外部引擎为可选项，缺失时跳过并注明 |
| ★ 本机 LAN VXI-11 连接失败原因不明确 | 需求「接收方支持网络」无法验收 | 上一版本已实测可用；失败时按 IP / 端口 / 固件 / VXI-11 服务逐项提示，不静默降级 |
| ★ 旁路监听接线改变信号完整性 | 链路负载、电平变化导致 B1 失真 | 高阻探头、共地、必要时电平转换；接线方式写入报告 |
| ★ 网络副本与电气输出不是同一份字节 | A1 与 B1 天然不一致，误报为链路误码 | 发送方固件保证「同一缓冲区双发」；或改用 `downlink` 模式；报告注明 A1 来源 |
| ★ 文本日志格式多样（时间戳、编码、多行） | 解析错误导致事件漏检或误触发 | 日志源模块集中处理，行编码 / 时间戳可配置；解析失败记录原始行并告警 |
| ★ 多行日志被按行拆分 | 一条业务事件被拆成多条，重复抓拍 | 日志源支持「续行合并」规则；必要时按冷却时间合并 |
| ★ 发送完成状态语义不明或不可用 | 信号发生器事件触发失效 | 优先确认 SCPI 查询命令与返回值；不可用时改用接收方同步头触发 |
| ★ USBTMC 拿不到文本日志 | 规则永远不命中，静默失效 | 界面按接口类型提示，日志源默认切「发送完成状态」 |
| ★ 网络链路放大命中 → STOP 延迟 | freeze 预触发窗口不够，抓到帧尾或下一帧 | 实测延迟并增大时基；不满足时降级为同步头触发 |
| ★ 重构 `CONSOLE_HTML` 再次引入 JS 转义错误 | 整个控制台按钮静默失效 | 沿用 `tests/test_console_html.py` 守卫，并扩展到新面板；`node --check` 与 Playwright 冒烟双重验证 |
| ★ 一致性面板延后造成预期偏差 | 用户以为界面可直接验证 | 文档与界面明确「旧一致性面板仍延后」；v3.3 新增的是独立「协议解析」P0 面板（§4.5） |
| ★ 插件接口设计不当导致每次新增协议都要改主流程 | P0 目标失败，第三方无法扩展 | 先冻结 `WaveformDecoder` / `DecodedFrame` / `Annotation` 契约，再写示例插件反向验证；`consistency.py` 禁止 import 具体协议模块 |
| ★ 插件重复名称或接口不完整 | 应用启动失败或解析结果错乱 | 注册时校验唯一性与能力/方法匹配；失败插件隔离，错误列在 API 与报告中 |
| ★ 进程内插件执行不可信代码 | 本地文件/命令被滥用 | 只加载白名单插件；不从网络下载；插件来源写入报告；提供禁用开关 |
| ★ 插件 Error 导致整批数据丢失 | 报告无结论 | `decode_logic` 异常转 `DecoderResult.errors` 与 `INCONCLUSIVE`，不吞异常也不崩溃 |
| ★ 非字节协议强行给出 PASS | 比对结论失真 | 无 `byte_compare`/`canonical_bytes` 时只允许 `INCONCLUSIVE`，报告说明原因 |

★ 为 v3 新增风险项。

---

## 10. 待确认事项

### 10.1 已确认结论（2026-12-11）

| 序号 | 事项 | 结论 |
|---|---|---|
| 1 | 接入方式第三项 | **USB**（原文「UWB」为笔误）；接口类型分 CDC / USBTMC / 厂商，CDC 参数等同串口 |
| 2 | 接收方网络接入 | **LAN VXI-11**；Socket 保留为兼容备选 |
| 3 | 无文本日志场景 | 改用**发送完成状态**或**接收方同步头触发**；日志处理独立成模块，支持文本日志与测试向量文件，统一调用事件触发器 |
| 4 | 一致性验证面板 | **本版本不做界面**，只保留 CLI |
| 5 | 接收方界面设计（v3.2） | **设计通过**，按 §4.5 接收方配置面板实施 |
| 6 | 取数模式采样率默认值（v3.2） | `NORMal` 与 `RAW` **都默认取 DHO924S SDK 自身支持的最高采样率**，不是硬件 RAW 采样率；配置留空时由程序填入，两种模式共用该默认值（§6.1） |
| 7 | 波形协议解析扩展（v3.3） | 当前仅 UART/RS232；新增第三方解析器插件接口 + Web 展示，并提升为 **P0 最高优先级**，执行顺序 8 → 0.7 → 5 → 6 → 7（§0.3、§5、§12） |
| 8 | LAN VXI-11 文案（v3.3） | 上一版本已实测可用，当前实现未改；界面与文档去掉「未实测」标记（§6.8） |

### 10.2 剩余待确认（不影响步骤 0 开工）

1. **网络参数细节**：PC 作为 server 还是 client？TCP 还是 UDP？帧定界用长度前缀 / 换行 / 整包？编码是原始字节还是 hex 文本？是否需要重连策略？
2. **文本日志格式**：行首是否带时间戳（格式示例）？编码是 UTF-8 还是 GBK？是否存在多行续行（如 Python traceback）需要合并？
3. **测试向量文件格式**：hex 文本（每行一条还是整段）？bin 原始文件？是否需要帧间隔字段？
4. **发送完成状态的查询命令**：信号发生器的具体 SCPI 命令与「完成」返回值是什么？不同厂商是否需要可配置模板？
5. **兼容周期**：`[serial]` / `[connection]` / `[trigger]` 旧配置段与 `/api/v1/serial/sync/*` 旧接口保留多久？
6. **界面细节**：左列发送方、右列接收方的两列布局是否认可？「屏幕预览 / 波形数据」保留在左列下方是否合适？

### 10.3 需要在设备上确认的事项（仍未验证）

以下事项来自文档和源码，尚未在本机示波器上验证：

1. `:BUS<n>:DATA?` 返回的事件表中，RS232 模式下是每个字节一条记录，还是起始位、数据位、停止位各一条记录（plan2 中已记录的待验证项）。
2. 内置解码事件表覆盖的时间范围：是整个存储深度，还是只有屏幕显示的部分。
3. RS232 触发（条件 `DATA`）是否要求先配置对应的 `:BUS<n>`，以及触发源通道的设置命令。
4. 在 115200 和 921600 波特对应的数据长度下，DHO924S SDK 支持的最高采样率具体数值、以及示波器实际能达到的采样率和存储深度（§6.1 默认值规则依赖此实测值）。
5. `sigrok-cli` 在本机的安装，以及注解文本的实际格式。
6. D0~D15 数字通道是否配有逻辑探头；没有的话，这一项不适用。
7. **LAN VXI-11**：本机固件是否开启 VXI-11 服务、资源字符串格式、网口与 IP 配置；需要 pyVISA 与 VISA 运行时的具体版本。
8. **v3 新增**：各事件源（文本日志 / 状态轮询）下「事件到达 PC → `:STOP`」的实际延迟，用于确定时基窗口建议值。

---

## 12. 实施进度（2026-12-11，分支 v2.0）

| 步骤 | 状态 | 交付物 / 说明 |
|---|---|---|
| 0.1 | 完成 | `endpoints.py` 接口 + `config.py` 的 `[sender]` / `[receiver]` 段，旧段别名保留；新增 `tests/test_config_plan3.py`、`tests/test_endpoints.py` 覆盖 |
| 0.3 | 完成 | `sender_service.py` 泛化为 `SenderEndpoint + LogSource`；`serial_service.SerialSyncService` 保留为别名；原串口证据链测试全部通过 |
| 0.4 / 0.5 | 完成 | `sender_adapters.py`：`SerialEndpoint`、`SocketEndpoint`（TCP/UDP、三种帧定界、raw/hex）、`UsbEndpoint`（CDC / USBTMC / vendor）；回环测试见 `tests/test_sender_adapters.py` |
| 0.6 | 完成 | `log_source.py`：文本日志 / 测试向量 / 发送完成状态三类统一 `Event`；三类事件都驱动同一 `RuleEngine` |
| 0.2 | 完成 | 控制台合并为「发送方配置」与「接收方配置」卡片；新增接入方式 / 日志源 / Golden 动态参数区；采样率默认值改为后端 `max_supported_srate()` 填入，移除界面硬编码 6.25 MHz |
| 1 | 完成 | `capture_raw.py` + `logic.py`：`:STOP → RAW → 读波形 → :RUN`，采样率 / 采集类型 / 点数前置检查，阈值与滞回由信号统计得到 |
| 2 | 完成 | `uart_replay.py` 扩展校验位、帧/校验错误事件、每字节时间范围与位位置；`bus_events_to_records()` 统一内置解码器输出；双引擎分歧判 `INCONCLUSIVE` |
| 3 | 完成 | `golden.py` + `consistency.py`：A1 加载 / 可复现测试向量、同步头对齐、`difflib` 逐字节比对、`PASS/FAIL/INCONCLUSIVE` 与四类差异 |
| 4 | 完成 | `consistency_report.py` + CLI `consistency run/report`：结果写入 `captures/consistency/<会话>/`，输出 `result.json` 与离线 `report.html` |
| 0.7、6、7 | 待做，优先级低于步骤 8 | 真机端到端联调；I2C/SPI/CAN/LIN 多协议；证据链接入 |
| **5（插件形式）** | **已完成（2026-12-11）** | sigrok-cli 外部引擎：`examples/decoders/sigrok_bridge.py`，VCD 导出 + 子进程调用 + 注解解析 + 缺失降级；8 项测试（VCD 格式/时基/解析/降级/发现/无白名单/端到端假 CLI/本地加载回归）|
| **8（P0）** | **已完成（2026-12-11）** | 第三方协议解析器插件化与展示：§4.8 / §5 步骤 8 / §6.9。新增 `decoder_api.py`（数据类/能力/注册表/entry point + 本地目录发现）、`uart_decoder.py`（内置适配）、`decoder_service.py`（离线 preview/run）；`consistency.py` 改为按名称取解析器且旧字段逐字段不变；`config.py` 增 `[decode]`；CLI 增 `--decoder/--decoder-param`（`--protocol uart` 兼容）；报告增协议段；HTTP 增 `/api/v1/decoders` 与 `/api/v1/decode/config\|preview\|run\|sessions`；Web 面板含动态参数表单/标注轨道/帧表/点击定位；Modbus RTU 示例插件（README + 7 项测试）。已解除对 0.7/5/6/7 的阻塞 |

验收：全量 **270 passed**；`tests/test_console_html.py` 在存在 `node` 时执行 `node --check` 且通过。步骤 8 的 8.1~8.9 完成定义已达成：界面可选已注册解析器、填参数、对历史波形解析并看到标注与帧表；Modbus RTU 第三方插件经本地目录发现注册成功、中文标签与 CRC 错误状态在帧表可见（截图 `captures/ui_decode_panel.png`）。LAN VXI-11 上一版本已实测通过，SDK 最高采样率实测值仍按 §10.3 待设备确认。

## 11. 参考链接

- 本工程文档：`doc/plan.md`（采集工具）、`doc/plan2.md`（串口日志与波形证据链）、`doc/protocol_decoder_integration.md`（解码器接入分析）、`README.md`（控制台使用说明与 USB 排查）
- 本工程源码参考：`src/dho_capture/server.py`（`CONSOLE_HTML`，卡片位于 1302~1408 行）、`config.py`（配置 dataclass）、`serial_link.py`、`serial_service.py`、`rules.py`、`transport.py`、`socket_transport.py`、`usb_transport.py`、`waveform.py`、`uart_replay.py`、`bus_decode.py`
- RIGOL DHO800/900 编程手册：`doc/DHO800900_ProgrammingGuide_EN.pdf`（`:BUS<n>:MODE` 见 p.47，`:BUS<n>:DATA?` 见 p.50，RS232 触发见 p.383，`:WAVeform:SOURce` 见 p.426）；在线版 https://download.rigol.com/en/Manual/Digital%20Oscilloscope/DHO800/DHO800900_ProgrammingGuide_EN.pdf
- DHO900 用户手册 §7.3 Sample Rate：单通道 1.25 GSa/s / 双通道 625 MSa/s / 全通道 312.5 MSa/s（采样率与读取模式无关，由通道数决定）；https://www.manualslib.com/manual/3292263/Rigol-Dho900-Series.html?page=71
- RIGOL UltraSigma / VISA 驱动（DHO 系列实际「SDK」载体）：https://www.rigolna.com/products/digital-oscilloscopes/DHO900/multi-domain-debug/
- sigrok 命令行手册：https://sigrok.org/doc/sigrok-cli/manual/
- libsigrokdecode：https://github.com/sigrokproject/libsigrokdecode
- libsigrok（CSV 输入模块在 `src/input/csv.c`）：https://github.com/sigrokproject/libsigrok
- PulseView：https://github.com/sigrokproject/pulseview
- DSView：https://github.com/DreamSourceLab/DSView
- PXView：https://github.com/PXLogic/PXView
- ngscopeclient/scopehal：https://github.com/ngscopeclient/scopehal
- Ripyl：https://github.com/kevinpt/ripyl
- BusLens：https://github.com/18971181532/buslens
- WaveLogic MSO：https://github.com/KSHNKMRJHA/wavelogic-mso
- uart-decode：https://github.com/staxs78/uart-decode
- oscilloscope_signal_decoder：https://github.com/aleksat90/oscilloscope_signal_decoder
- silvair-uart-decoder：https://github.com/SilvairGit/silvair-uart-decoder
- onewirebusByteDecoder：https://github.com/camrtn/onewirebusByteDecoder
- pydho800：https://github.com/MasterJubei/pydho800
- EA-SKILL：https://github.com/jzl-maker/EA-SKILL
