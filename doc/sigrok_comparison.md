# 当前工程 vs sigrokproject 生态：功能对比与优劣势分析

> 调研日期：2026-12-09
> 对比对象：`D:/work/code/gitee/oscilloscope`（DHO924S Remote Capture）与 <https://github.com/sigrokproject> 下全部 14 个公开仓库
> 数据来源：GitHub 组织页 / GitHub REST API、sigrok.org 官方 Wiki（Supported hardware / Protocol decoders）、各仓库 README、本工程 `doc/plan.md` 与源码

---

## 0. 结论先行（TL;DR）

**两者不是同一赛道的竞品，而是互补关系。** 核心事实有三条：

1. **sigrok 不支持 DHO924S。** 官方支持硬件列表共 258 项 supported / 27 项 in progress / 144 项 planned，其中 RIGOL 示波器只有 DS1000E/Z、DS2000、VS5000，混合信号只有 DS1000D、DS4000、VS5000D（MSO5000 仅"进行中"）。**DHO800 / DHO900 / DHO924S 完全不在列表中**。
2. **sigrok 的数据模型里没有"屏幕截图"。** sigrok 做的是"采样数据 acquisition → 协议解码 → 数据分析"，`:DISPlay:DATA?` 这类厂商屏幕截图不属于它的采样数据模型；PC 端连续录屏、示波器内部波形录制、串口日志联动触发也没有对应概念。
3. **本工程目前只实现了计划的前 1/4。** 已实现阶段 1~3（配置、三种传输通道、设备识别、截图、CLI），`42 passed`；阶段 4~13（触发、录屏、波形录制与导出、HTTP API、Web UI、串口规则）仍停留在 `doc/plan.md` 设计阶段。

**一句话定位：**
- sigrok = **跨品牌、跨设备类型的通用信号分析平台**（广度取胜）。
- 本工程 = **针对单一型号 DHO924S 的深度远程采集与自动化测试工具**（深度取胜）。

---

## 1. sigrokproject 组织项目全览（14 个仓库）

> 注意：这 14 个仓库都是 `git://sigrok.org/...` 官方仓库的**只读镜像**，主线在 sigrok.org，PR 收、Bug 报 sigrok.org/bugzilla。

| 仓库 | 定位 | 语言 | 许可 | Star | 与本工程相关性 |
|---|---|---|---|---:|---|
| **pulseview** | LA/示波器/MSO 的 Qt 图形界面，波形浏览 + 协议解码叠加 | C++ | GPL-3.0 | 833 | 中（GUI 形态参考） |
| **libsigrok** | 核心 C 库：硬件抽象、驱动、采样采集、多格式输入输出 | C | GPL-3.0 | 455 | **高（同类能力对照）** |
| **libserialport** | 跨平台串口访问库（枚举/元数据/参数/读写） | C | LGPL-3.0 | 258 | 中（可替代 pyserial） |
| **libsigrokdecode** | C 库 + Python 协议解码器，当前 **131 个解码器** | Python | GPL-3.0 | 151 | 中（思路可借鉴） |
| **sigrok-cli** | 命令行工具，封装 libsigrok + libsigrokdecode，便于脚本化 | C | GPL-3.0 | 99 | **高（CLI 形态对照）** |
| **sigrok-firmware-fx2lafw** | Cypress FX2LP 逻辑分析仪固件，含 Hantek 6022BE / Sainsmart DDS120 | C | LGPL-2.1/GPL-2.0 | 65 | 低 |
| **sigrok-dumps** | 各设备采集样例数据（供回归测试） | RTF/数据 | 无 | 23 | 低 |
| **sigrok-util** | 构建、打包、发布、固件安装等辅助脚本 | Shell | GPL-2.0 | 20 | 低 |
| **sigrok-meter** | 慢速测量设备专用 GUI（万用表/数据记录仪），明确不支持示波器 | Python | GPL-3.0 | 8 | 低 |
| **sigrok-androidutils** | Android 平台辅助工具类 | Java | GPL-3.0 | 5 | 低 |
| **sigrok-test** | 硬件测试用例集 | C | GPL-3.0 | 5 | 低 |
| **sigrok-firmware** | 各类设备固件的汇总分发 | Makefile | Other | 5 | 低 |
| **sigrok-build** | 整体构建脚本 | Shell | GPL-3.0 | 5 | 低 |
| **libsigrokflow** | C++ 数据流处理库，**Work in progress** | C++ | GPL-3.0 | 4 | 低 |

---

## 2. 四个核心项目功能拆解

### 2.1 libsigrok —— 硬件抽象与采集核心

- 统一 API 访问 logic analyzer / oscilloscope / multimeter / LCR / 频谱仪 / 电源 / 温度计等 20+ 类设备。
- 驱动模型：每个设备一个 driver；示波器相关有 `rigol-ds` 等（路径 `src/hardware/rigol-ds`），**仅覆盖 DS 系列老型号**。
- I/O 传输支持：libusb、libserialport、VXI/tirpc、re- VISA、GPIB、HID、蓝牙、FTDI、并口等。
- 提供 C / C++ / Python / Ruby / Java 绑定（后三者经 SWIG + C++ binding）。
- 统一数据模型（`sr_datafeed_*`）与输入/输出格式（sigrok `.sr` session、CSV、VCD、SRZIP 等）。
- 依赖偏重：glib、libzip、libusb、libftdi、hidapi、bluez、nettle 等（多数可选）。
- **许可 GPL-3.0+**（请注意：链接进其他软件会传染）。

**对本工程的对照意义**：本工程的 `transport.py` + `socket_transport.py` + `usb_transport.py` + `usbtmc.py` 相当于"libsigrok 的传输层 + 单型号驱动"，但只做 DHO924S 一台设备。

### 2.2 libsigrokdecode —— 131 个协议解码器

- C 库提供运行框架，**解码器本身用 Python 编写**，作为库的内部组成部分（不是外部插件）。
- 能力：把逻辑电平序列翻译成 I²C 地址、SPI 数据、UART 字节、CAN 帧、JTAG/SWD 调试事件、I²S/S/PDIF 音频、红外 NEC、RFID、PWM、抖动分析等高层语义。
- 由 sigrok-cli / PulseView 调用，sigrok 生态最有不可替代性的资产之一。
- **本工程完全没有对应能力**，也不打算有：DHO924S 是示波器而非逻辑分析仪，协议解码需要数字通道数据。

### 2.3 sigrok-cli —— 脚本化命令行入口

- 典型流程：`--scan` 枚举设备 → `-d <driver>` 选择 → `--channels` 配置 → `--time`/`--samples` 采集 → `-O csv` 输出；可叠加 `-P i2c` 做协议解码。
- 纯 C，依赖 libsigrok + libsigrokdecode + glib。
- **与本工程 CLI 对照**：本工程是 `probe` / `capture` / `list-usb` 三个命令；sigrok-cli 是通用的"发现-配置-采集-解码-导出"管线。

### 2.4 PulseView —— 图形界面

- Qt/C++ 的 LA/示波器/MSO GUI，可直接驱动 sigrok 支持的所有设备实时采集。
- 支持波形缩放/游标/测量、协议解码器叠加与注解、导入 `.sr`/VCD 等文件。
- 833★，是组织内最受欢迎项目，也是普通用户接触 sigrok 的主要入口。
- **与本工程规划的 Web UI 对照**：PulseView 面向交互式信号分析（GUI 桌面程序）；本工程 Web UI 面向远程自动化控制（浏览器 → HTTP API → 单台设备）。

### 2.5 其余支撑项目

`libserialport`（跨平台串口抽象）、`sigrok-firmware-fx2lafw`（开源逻辑分析仪固件）、`sigrok-util`/`sigrok-build`（构建打包）、`sigrok-test`/`sigrok-dumps`（测试与样例）、`sigrok-meter`（慢速仪表 GUI）、`sigrok-androidutils`、`sigrok-firmware`、`libsigrokflow`（WIP）均非通用采集工具本体。

---

## 3. 当前工程功能与实现状态（实事求是版）

| 能力 | 状态 | 依据 |
|---|---|---|
| TOML 配置模型与校验 | ✅ 已实现 | `config.py`、`models.py` |
| IEEE 488.2 块解析/构造 | ✅ 已实现 | `utils/ieee488.py`（含 `find_binary_block`） |
| PyVISA 传输（USB / VXI-11 / SOCKET） | ✅ 已实现 | `transport.py` |
| 零依赖 LAN Socket SCPI | ✅ 已实现 | `socket_transport.py` |
| 零依赖原生 USB TMC（Windows WinUSB） | ✅ 已实现（**未经真机复验**） | `usbtmc.py`、`usb_transport.py` |
| 跨平台 USB 解析（Win/Linux/macOS） | ✅ 已实现 | `platforms.py`、`cli.py::make_transport` |
| `*IDN?` 识别 + DHO924S 型号校验 | ✅ 已实现 | `scope.py` |
| `:DISPlay:DATA?` 截图 + manifest.json | ✅ 已实现 | `screenshot.py`、`cli.py` |
| CLI：`list-usb` / `probe` / `capture` | ✅ 已实现 | `cli.py` |
| pytest 自动化测试 | ✅ 42 passed | `tests/` 6 个文件 |
| 触发配置/等待/强制触发 | ❌ 仅计划 | 阶段 4 |
| PC 端连续截图录制 / MP4 | ❌ 仅计划 | 阶段 5 |
| 示波器内部波形录制 `:RECord:*` | ❌ 仅计划 | 阶段 6 |
| 波形数据读取与 CSV 导出 | ❌ 仅计划 | 阶段 7 |
| HTTP Server（REST + SSE + 鉴权） | ❌ 仅计划 | 阶段 9 |
| Web 控制界面（Vue 3） | ❌ 仅计划 | 阶段 10 |
| 串口日志捕获与规则联动 | ❌ 仅计划 | 阶段 11 |
| 完整 CLI 子命令集 | ❌ 仅 3/11 | 阶段 8 |

> ⚠️ 真机风险：DHO924S 曾因原生 USB 通道调试进入卡死态（bulk write timeout），需物理插拔 USB 线后才能复验；LAN 远控走 VXI-11/LXI 而非裸 5025 Socket。相关细节见 `.workbuddy/memory/2026-12-08.md`。

---

## 4. 功能对比矩阵

| 维度 | 当前工程（DHO924S Remote Capture） | sigrok 生态 | 谁更强 |
|---|---|---|---|
| **支持设备广度** | 仅 DHO924S 一款 | 258 已支持 + 27 进行中 + 144 计划，覆盖 20+ 设备类别 | **sigrok（压倒性）** |
| **DHO924S 可用性** | ✅ 原生支持（含截图、SCPI） | ❌ 完全不支持 | **本工程（唯一解）** |
| **屏幕截图** | ✅ `:DISPlay:DATA?` PNG/BMP/JPG + manifest | ❌ 不在 sigrok 数据模型中 | **本工程** |
| **采样波形数据获取** | 🔶 核心已实现（`waveform.py`，CLI 待接入）；DHO924S 还支持 16 路数字通道 | ✅ 统一的 `sr_datafeed` 采集管线，但不支持 DHO924S | 相当（本工程设备专属） |
| **协议解码** | ❌ 无 | ✅ 131 个解码器（I²C/SPI/UART/CAN/JTAG…） | **sigrok（压倒性）** |
| **触发控制** | ❌ 计划中（阶段 4） | 部分驱动支持（主要是 LA 触发） | 相当/均有限 |
| **PC 连续录屏** | ❌ 计划中（阶段 5） | ❌ 无此概念 | **本工程（规划）** |
| **示波器内部波形录制** | ❌ 计划中（阶段 6，`:RECord:*`） | ❌ 无此能力 | **本工程（规划）** |
| **HTTP REST API** | ❌ 计划中（阶段 9，20+ 端点） | ❌ 无（sigrok-cli 是本地 CLI） | **本工程（规划）** |
| **Web 控制界面** | ❌ 计划中（阶段 10，Vue 3） | ❌ 只有桌面 Qt GUI（PulseView） | **本工程（规划）** |
| **串口日志→自动触发联动** | ❌ 计划中（阶段 11，规则引擎） | ❌ 无（libserialport 只是传输库） | **本工程（规划）** |
| **图形化交互分析** | ❌ 规划中是 Web 远程控制，非波形分析 GUI | ✅ PulseView 成熟桌面 GUI | **sigrok** |
| **数据格式生态** | PNG + manifest.json + CSV（规划） | `.sr`/SRZIP、VCD、CSV 等标准格式 | **sigrok** |
| **依赖与安装** | pip 为主；零依赖通道可选；原生 WinUSB 需 Zadig | C 工具链 + glib/libusb/Qt 等，打包体积大 | **本工程（轻量）** |
| **开发语言/迭代速度** | Python，快速迭代 | C/C++ + Autotools/CMake，门槛高 | **本工程（灵活）** |
| **跨平台** | Win/Linux/macOS（部分通道受限） | ✅ 全平台成熟 | **sigrok（成熟度）** |
| **许可** | 项目尚未声明 LICENSE ⚠️ | GPL-3.0（libserialport LGPL-3.0） | 各有顾虑 |
| **社区/文档/生态** | 个人项目，无社区 | 15 年积累，Wiki/邮件列表/IRC/发行版包 | **sigrok（压倒性）** |
| **自动化/脚本化** | CLI（当前 3 命令）+ HTTP API（规划） | sigrok-cli 成熟管线 | sigrok 当前更强，本工程规划更强 |

---

## 5. 优劣势分析

### 5.1 当前工程的优势

1. **唯一能用 DHO924S 的方案**：sigrok 生态对他完全空白，官方也没有专用 Python SDK；这是本工程存在的核心价值。
2. **厂商特有功能覆盖深**：屏幕截图、示波器内部 `:RECord:*` 波形录制、SCPI 触发状态机、按厂商编程手册定制（12-bit WORD 导出、小端解析）——这些 sigrok 的通用抽象层根本不提供。
3. **面向自动化而非交互式分析**：规划中的 HTTP API + Web UI + 串口规则联动，把示波器变成"可被外部系统远程调用的服务"，适合产线测试/长时间无人值守抓波形。sigrok 完全不覆盖这个场景。
4. **依赖轻量、路径灵活**：PyVISA / 原生 WinUSB / 裸 Socket 三通道自动fallback；其中两条路线可零外部依赖运行，Windows 下无需装 NI-VISA。
5. **Python 开发效率高**：配置、解析、任务状态机、SSE/WebSocket 等在 Python 中都是成熟套路，迭代速度远快于 C/C++ 生态。
6. **问题 domain 收敛**：只对准一台设备，不需要抽象 20 类仪器，代码简单、出错面小。

### 5.2 当前工程的劣势

1. **硬件绑定过重，可复用性低**：换一台示波器（哪怕是 RIGOL DS/MSO 系列）基本要重写驱动层；sigrok 换个 `-d` 参数就行。
2. **进度严重滞后**：计划 13 个阶段只完成 3 个；触发/录屏/HTTP/Web/串口联动全部是纸面设计，规划 vs 现实差距大。
3. **无协议解码能力**：无法把采集到的数字信号翻译成 I²C/SPI/UART 等语义事件，这恰恰是 sigrok 最强的护城河（131 个解码器）。
4. **无统一数据格式**：`.sr`/VCD 等标准格式缺失，采集结果难与其他工具链互通；manifest.json 只是自用清单。
5. **无成熟 GUI 与波形分析**：规划中的 Web UI 是"控制面板"而非"信号分析视图"，没有游标、测量、解码叠加等能力。
6. **社区/文档/长期维护风险**：个人项目，无人共创；sigrok 有 15 年积累和发行版分发。
7. **真机验证不充分**：USB 通道曾把设备搞到卡死、LAN 曾连错协议（5025 vs VXI-11）；目前 42 个测试全是 mock，真实硬件链路尚未闭环。
8. **License 空白**：`pyproject.toml` 与仓库均无 LICENSE 声明，后续若想开源/商用存在不确定性。
9. **GPL 集成风险**：若未来想直接借鉴 libsigrok / libsigrokdecode 代码，其 GPL-3.0 具有传染性，需要提前确定本项目的许可策略。

### 5.3 sigrok 的优势

1. **设备覆盖广**：258 款已支持设备，20+ 类别，跨品牌跨接口，且都遵循统一 API。
2. **131 个协议解码器**：生态最核心的资产，从 I²C/SPI/UART 到 JTAG/SWD、CAN、红外、RFID、音频，无可替代。
3. **成熟稳定**：15 年+、6000+ commits（libsigrok）、官方 tarball 发布、各 Linux 发行版打包、活跃邮件列表与 IRC。
4. **统一数据模型与标准格式**：`.sr`/SRZIP/VCD/CSV，采集数据可导入 PulseView 再分析，工具链无缝。
5. **PulseView GUI**：833★，桌面交互分析体验成熟，波形浏览、游标、测量、解码叠加一应俱全。
6. **真正跨平台**：Windows/Linux/macOS/FreeBSD/Android 均有支持路径。

### 5.4 sigrok 的劣势（针对本需求）

1. **不支持 DHO924S（致命）**：连"进行中/计划"都不是，想在 sigrok 里用这台示波器必须自己写驱动并推动上游合并。
2. **没有屏幕截图概念**：`:DISPlay:DATA?` 不在其采样数据模型中，PulseView 里也拿不到"示波器当前屏幕画面"。
3. **没有 HTTP/Web/远程自动化**：sigrok-cli 是本地命令行，缺少任务管理、并发控制、SSE 进度、文件下载等现代远程接口。
4. **没有串口日志联动触发**：libserialport 只是串口读写库，不含规则引擎，更不会"日志命中 → 示波器截图"。
5. **不具备示波器内部波形录制**：`:RECord:*` 这类厂商特性与 sigrok 的"立即采样"模型不兼容。
6. **C/C++ 工程门槛高**：Autotools/CMake + 一堆可选系统库，在 Windows 上尤其难搭建；新增设备需理解驱动框架和上游流程，周期长。
7. **维护节奏偏慢**：核心仓库最近更新多为 2024~2025 年，libsigrokdecode 最近更新 2024-10；新设备合入周期不可控。

---

## 6. 可借鉴 / 可集成点（含许可提醒）

| 可借鉴对象 | 具体做法 | 风险 |
|---|---|---|
| **sigrok-cli 参数设计** | `-d/--driver`、`--channels`、`--time/--samples`、`-O <format>` 的"发现→配置→采集→导出"分段式 CLI 风格，可用于规划阶段 8 的完整命令集 | 无 |
| **`.sr` / SRZIP 数据容器** | 为波形导出设计带元数据的归档格式（多通道 + 时间戳 + 采样率），而非裸 CSV | 无（格式是公开规范） |
| **libserialport（LGPL-3.0）** | 阶段 11 的串口监听如需更一致的跨平台枚举与元数据，可考虑替代 pyserial | LGPL 相对宽松，静态链接需注意 |
| **libsigrokdecode 解码器思路** | 若未来采集数字通道，可参考"解码器 = 类 + start/report/put 回调"的架构 | ⚠️ GPL-3.0，不要直接复制代码 |
| **sigrok-dumps 样例数据** | 模仿其"设备样例数据 + 回归测试"做法，为本工程建立 golden sample 集 | 无 |

**明确不建议：把 DHO924S 包装成 sigrok 设备。** `doc/plan.md` 第 1.2 节已明确"不修改 PulseView / 不修改 libsigrok / 不把 DHO924S 包装成 sigrok 设备"。理由：① sigrok 数据模型无法表达屏幕截图与内部录制；② 上游合入周期长且不受控；③ 本工程价值恰在于"不依赖 sigrok 也能用"。

---

## 7. 建议

1. **路线不变**：维持独立工具定位，与 sigrok 互补而非竞争；不要为了"接入生态"牺牲已经规划好的截图/录制/自动化能力。
2. **先补完真机闭环，再谈功能扩展**：优先级应是"让 `probe` + `capture` 在真机 USB/VXI-11 上稳定跑通" > 阶段 4~7 的触发与波形 > 阶段 9~11 的 HTTP/Web/串口。当前 42 个测试全 mock，真机风险是最大短板。
3. **尽早确定 LICENSE**：基于 Python 生态与个人项目现实，MIT/Apache-2.0 更易被集成；若要借鉴 GPL 项目代码则需同步调整策略。
4. **把"唯一性"写进 README**：明确告诉用户"sigrok 不支持 DHO924S，本工具填补该空白"，这是最好的定位说明。
5. **选择性借鉴而非集成**：只借鉴 CLI 设计、数据格式与测试样例思路，不引入 GPL 依赖、不改 sigrok 源码。

---

## 8. 参考来源

- GitHub 组织与仓库列表：<https://github.com/sigrokproject>，<https://api.github.com/orgs/sigrokproject/repos>
- sigrok 支持硬件：<https://sigrok.org/wiki/Supported_hardware>（258 supported / 27 in progress / 144 planned）
- 协议解码器列表：<https://sigrok.org/wiki/Protocol_decoders>（131 个）
- libsigrok / libsigrokdecode / sigrok-cli / PulseView / libserialport / sigrok-firmware-fx2lafw / sigrok-meter / libsigrokflow 各仓库 README
- 本工程：`doc/plan.md`、`README.md`、`src/dho_capture/`、`tests/`、`.workbuddy/memory/2026-12-08.md`
