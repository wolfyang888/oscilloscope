# 示波器采样数据解码与一致性验证方案（plan3）

> 目标：发送方 A 发送数据 A1，经链路传输后被示波器采样得到 B1，对 B1 解码得到 A11，比对 A1 与 A11 是否一致。
> 本方案基于现有 `plan.md` 的 DHO924S 远程采集能力（尤其是阶段 7 的波形导出），在其上增加"解码 + 比对"闭环。
> 调研日期：2026-12-09。

---

## 1. 目标与问题定义

### 1.1 场景数据流

```text
                       链路（电缆/PCB/连接器/电平转换）
  ┌──────────┐         ┌──────────────────────────────┐         ┌────────────┐
  │ 发送方 A  │  A1 ───▶│  传输通道（可能引入误码/畸变）  │───▶ B1 ─▶│  示波器    │
  │ (固件/   │         └──────────────────────────────┘         │ 采样存储   │
  │  信号源) │                                                  └─────┬──────┘
  └────┬─────┘                                                        │
       │                                                    导出 CSV/二进制
       │ A1 (Golden，已知发送字节序列，由固件/日志提供)                  │
       │                                                              ▼
       │                                                     ┌────────────────┐
       │                                                     │ 解码器 (Decoder) │
       │                                                     │ B1 → A11       │
       │                                                     └───────┬────────┘
       │                                                             │ A11
       └──────────────────────┬──────────────────────────────────────┘
                              ▼
                    ┌──────────────────────┐
                    │ 对齐 + 比对 + 判定     │
                    │ A1 == A11 ?          │
                    │ 误码定位 / 通过率统计  │
                    └──────────────────────┘
```

### 1.2 关键名词

| 符号 | 含义 | 来源 |
|---|---|---|
| A1 | 发送方实际发出的原始字节序列（Golden Reference） | 固件日志、上位机记录、或可控信号源 |
| B1 | 示波器采集到的模拟/数字采样序列 | 示波器 `:WAVeform:DATA?` 导出 |
| A11 | 对 B1 进行协议解码后还原的字节序列 | 解码器输出 |
| 比对 | 在**对齐**之后判断 A1 与 A11 是否逐字节一致，并定位差异 | 比对层 |

### 1.3 本方案要解决的核心问题

1. **采得到**：把示波器采样数据可靠导出为解码器可消费的格式（CSV / VCD / 二进制）。
2. **解得出**：从采样波形还原协议字节（UART / I2C / SPI / CAN 等）。
3. **对得上**：A1 与 A11 的**时间/起始帧对齐**——这是最容易出错、也最容易被忽略的一步。
4. **判得准**：区分"完全一致 / 填充差异 / 值等价 / 真误码"，并给出可复现的报告。

### 1.4 与现有 `plan.md` 的关系

`plan.md` 已完成采集链路（阶段 1~8）、HTTP 服务（阶段 9）、Web 界面（阶段 10）、串口联动（阶段 11）。
本方案**不修改**上述能力，只做增量：

- 复用阶段 7 的 `:WAVeform:DATA?` + preamble 换算导出 CSV。
- 新增解码模块、比对模块、Golden 数据管理、报告输出。
- 可选：复用阶段 9 的 HTTP Server 暴露"解码比对"接口。

---

## 2. GitHub 开源项目调研结果

### 2.1 调研结论速览

- **同时满足"离线解码"和"与原始数据比对"的现成项目很少**。绝大多数工具只做到"CSV → 解码结果"，比对由使用者自己写脚本完成。
- **唯一把"生成波形 → 解码 → 与原始数据比对"做成内建闭环**的是 **BusLens**（个人新项目，0 star，适合当框架参考）。
- **行业事实标准**是 **sigrok 生态**（`libsigrokdecode` / `sigrok-cli` / `PulseView`），220+ 解码器、活跃社区，主流协议首选，但比对逻辑需自写。
- **最贴合"示波器离线解码库 + 编解码往返"**的是 **Ripyl**（71 star，LGPL-3.0），自带协议仿真(编码)能力和自动波特率/电平分析，但已停更多年。
- **协议覆盖最广、输入格式最贴合本方案 CSV**的是 **WaveLogic MSO**（MIT，Streamlit），但大量协议仅合成/参考向量验证，硬件验证不足。

### 2.2 项目清单

| 项目 | 仓库 | 语言 / 许可 | 协议覆盖 | 比对闭环 | 贴合度 |
|---|---|---|---|---|---|
| **sigrok-cli / libsigrokdecode** | `sigrokproject/sigrok-cli`、`sigrokproject/libsigrokdecode` | C + Python / GPL-3.0 | 220+，最全 | 无（输出 JSON 自写 diff） | ★★★★★ 主力解码引擎 |
| **PulseView** | `sigrokproject/pulseview` | C++ / GPL-3.0，约 823 star | 复用 sigrok 解码器 | 无（GUI） | ★★★☆ 可视化验证 |
| **PXView / DSView** | `PXLogic/PXView` | C++/Qt / GPL-3.0，约 153 star | 220+，含 MCP/HTTP API | 无 | ★★★☆ 带 headless/API |
| **Ripyl** | `kevinpt/ripyl` | Python / LGPL-3.0，71 star | CAN/I2C/SPI/UART/USB2/LIN/ISO9141/PS2/红外 | 编解码互为参照，可做往返 | ★★★★ 自定义协议/自测 |
| **BusLens** | `18971181532/buslens` | 纯 Python 标准库 / MIT，0 star | I2C/SPI/UART(自动波特率)/PWM/WS2812 | **内建 30+ 往返比对测试** | ★★★★ 框架参考 |
| **WaveLogic MSO** | `KSHNKMRJHA/wavelogic-mso` | Python/Streamlit / MIT | UART/SPI/I2C/CAN/CAN-FD/LIN/1-Wire/Modbus/Manchester/USB2/USB3 等 | 无（可视化看差异） | ★★★★ CSV 格式吻合 |
| **onewirebusByteDecoder** | `camrtn/onewirebusByteDecoder` | C++ / 未标注 | 1-Wire | 无 | ★★ 最小可复现样例 |
| **Silvair UART Decoder** | `SilvairGit/silvair-uart-decoder` | Python / 未标注 | UART + CRC 校验 | 部分（CRC 自检） | ★★☆ 带校验思路 |
| **WaveRegression** | `Barry-Song6/...`（掘金介绍） | Windows 桌面 / 离线 | 波形级 diff（重采样+时间对齐+RMSE） | **波形级比对**（非字节级） | ★★★ 物理层比对 |
| **EA-SKILL scope** | `jzl-maker/EA-SKILL` | Python / pyvisa | SCPI 抓取 + TMC 解析 + numpy 分析 | 无 | ★★★ 采集侧参考 |
| **PyScopeRead** | `panda-alt/PyScopeRead` | Python / pyvisa | 优利德示波器批量采集 | 无 | ★★ 采集侧参考 |
| **Hantek Oscilloscope** | `adapt-to-it/hantek-oscilloscope` | Rust / Apache-2.0 | UART(自动波特率)/I2C/CAN/1-Wire/PWM/IR | 无 | ★★ 硬件直采参考 |

### 2.3 重点候选详评

#### 候选 1：sigrok 生态（推荐主力）

成熟、活跃、解码器最多。可直接对示波器导出的 CSV 离线解码，无需 `.sr` 会话文件：

```bash
# 对 Rigol DS1000Z 导出的 CSV 直接解码（官方文档示例）
sigrok-cli -I csv:samplerate=1000000 -i i2cdata.csv -P i2c > i2cdata.txt

# 通道映射 + 结构化输出（便于程序比对）
sigrok-cli -i capture.sr -P spi:clk=s0:mosi=s1:miso=s2:cs=s3 -O json -o spi_out.json

# 链式解码（SPI → Modbus RTU）
sigrok-cli -i capture.sr -P spi:clk=s0:mosi=s1:miso=s2:cs=s3,modbus -O json
```

- 解码结果是纯文本/JSON，天然适合接 Python 做逐字节 diff。
- 解码器是 Python 3 编写，可自行扩展自定义协议。
- **坑**：sigrok 的解码作用于**逻辑信号**，模拟采样需先做阈值/电平转换（见 6.2）。

#### 候选 2：Ripyl（编解码往返 + 参数自分析）

专为"示波器/逻辑分析仪采集的串行数据离线解码"而生，且**同时提供协议仿真（编码）能力**：

```python
import ripyl
import ripyl.protocol.uart as uart

raw_samples, sample_period = read_samples_from_your_oscilloscope()
txd = ripyl.streaming.samples_to_sample_stream(raw_samples, sample_period)
records = list(uart.uart_decode(txd, bits=8, parity='even', stop_bits=1))
```

- 特色：自动参数分析（逻辑电平、波特率）、协议分层、注释绘图。
- **坑**：2015 年前后停更，Python 2/3 过渡期代码，依赖旧版 SciPy/Numpy，需自行打补丁并在新 Python 上验证。

#### 候选 3：BusLens（闭环比对框架参考）

MIT、纯标准库零依赖，README 明确：45 个单元测试中 30+ 是"生成波形 → 解码 → 比对原始数据"的往返测试。

```bash
python run.py decode --csv samples.csv --protocol uart --baud 115200 --json
python run.py simulate --plan examples/i2c_eeprom_plan.json --device eeprom --clock 400000 --out cap.vcd
```

- 亮点：虚拟从机按电气语义生成波形（开漏线与、ACK 由从机决定），生成 `[0x10, 0xAA, 0xBB]` 后解码必须还原同一串字节——**这正是本方案 A1↔A11 的范式**。
- 亮点：`quality_score()` 把帧错误、NACK、建立时间余量折算成 0–100，可作为"链路健康度"指标。
- **坑**：0 star、2 次提交、协议面窄（无 CAN/LIN），不宜直接依赖，适合借鉴架构与判定粒度。

#### 候选 4：WaveLogic MSO（CSV 格式与可视化）

浏览器内运行的 CSV 示波器，输入格式与本方案阶段 7 导出几乎一致：

```text
Time(s),CH1,CH2
0.000000,3.3,1.20
0.000001,3.3,1.21
```

- 协议覆盖极广（含 CAN FD、LIN、Modbus、1-Wire、Manchester、USB2/USB3）。
- 能自动处理重复/非单调时间戳（逻辑分析仪常见），带 Schmitt 滞回逻辑提取。
- **坑**：大量协议为合成/参考向量验证，未做真实硬件验证；不适合作为唯一正确性依据。

### 2.4 为什么不直接用某一个

| 需求 | 单一项目能否满足 | 说明 |
|---|---|---|
| 解码主流协议 | sigrok 可以 | 但需自己接采集和比对 |
| 编解码往返自测 | Ripyl / BusLens 可以 | 但协议面窄或停更 |
| 与 A1 比对 | **没有一个开箱即用** | 必须自己写对齐 + 比对层 |
| 波形级物理比对 | WaveRegression 可以 | 与字节级比对互补，非替代 |

**结论：采用"采集（已有）+ 成熟解码引擎 + 自写比对层"的组合路线，而非押注单一项目。**

---

## 3. 技术路线选型

### 3.1 三种路线对比

| 路线 | 做法 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| **路线 1（推荐）** | DHO924S 导出 CSV → `sigrok-cli -O json` 解码 → 自写 Python 比对层 | 解码器成熟、协议多、结果机器可读、易进 CI | 需安装 sigrok；逻辑信号需阈值转换 | 主流协议、要长期维护 |
| 路线 2 | Ripyl / BusLens 作为库内嵌解码 + 自写比对 | 编解码一体、可做自测、纯 Python 易集成 | 停更/新项目、协议有限 | 自定义协议、需要往返自测 |
| 路线 3 | WaveLogic MSO 导入 CSV 可视化 + 人工/半自动比对 | 协议最广、可视化好、零安装 | 硬件验证不足、不易脚本化 | 探索性调试、协议探查 |

### 3.2 推荐组合

1. **主路线**：路线 1。`sigrok-cli` 负责主流协议解码（UART/I2C/SPI/CAN），输出 JSON。
2. **补充**：路线 2 的 `BusLens` 作为**对齐与判定粒度的设计参考**，其 `quality_score` 思路用于链路健康度。
3. **扩展**：遇到冷门/自定义协议时，用 `Ripyl` 的解码器写法或 `sigrokdecode` 自定义 PD 扩展。
4. **调试**：路线 3 用于人工核对解码结果是否正确。
5. **物理层**：若还需要"波形形状是否一致"（过冲、边沿、噪声），接 `WaveRegression` 思路做波形 diff。

### 3.3 依赖清单

```text
# 已有（plan.md）
pyvisa / pyvisa-py、numpy、pyserial

# 新增
sigrok-cli + libsigrokdecode      # 主力解码引擎（系统包，非 pip）
ripyl                              # 可选，自定义协议/往返自测
scipy                              # Ripyl 依赖
```

---

## 4. 系统架构

### 4.1 组件划分

```text
src/dho_capture/
  decode/                       # 新增：解码与比对子系统
    __init__.py
    golden.py                   # Golden 数据(A1)加载与管理
    capture.py                  # 复用 waveform.py，采样数据 → 归一化 CSV
    logic.py                    # 模拟采样 → 逻辑电平判决（阈值/滞回）
    decoder.py                  # 解码器统一接口 + sigrok-cli 后端
    decode_sigrok.py            # sigrok-cli 调用与 JSON 解析
    decode_ripyl.py             # 可选：Ripyl 后端
    align.py                    # A1 与 A11 的起始帧/时间对齐
    compare.py                  # 逐字节比对 + 判定粒度分类
    report.py                   # 结果 JSON + HTML 报告
    cli.py                      # dho-capture verify 子命令
```

### 4.2 数据契约（中间格式）

统一中间格式是整个闭环的关键，建议用带时间戳的 JSON：

```json
{
  "protocol": "uart",
  "params": {"baud": 115200, "bits": 8, "parity": "none", "stop": 1},
  "frames": [
    {"index": 0, "t_start": 0.000123, "t_end": 0.000220, "data": [0x48, 0x65, 0x6C, 0x6C, 0x6F]},
    {"index": 1, "t_start": 0.000310, "t_end": 0.000407, "data": [0x0D, 0x0A]}
  ]
}
```

Golden（A1）与解码结果（A11）都归一化成这个结构，比对层只处理这一种格式。

### 4.3 统一解码器接口

```python
class Decoder(Protocol):
    def decode(self, samples: Samples, params: dict) -> DecodeResult:
        """输入归一化采样，输出统一 DecodeResult（上面的 JSON 结构）"""
        ...
```

---

## 5. 分阶段实施步骤

### 阶段 A：打通采集 → 解码最小链路（1~2 天）

1. 复用 `plan.md` 阶段 7，导出 CH1/CH2 波形为 CSV（`index,time_s,raw,voltage_v`）。
2. 编写 `logic.py`：把模拟电压按阈值转成 0/1，输出 `t,ch1,ch2,...` 逻辑 CSV。
3. 调通 `sigrok-cli -I csv:samplerate=<实际采样率> -i logic.csv -P uart -O json`。
4. **完成标准**：一段已知 UART 波形能被解码出正确字节。

### 阶段 B：Golden 数据管理与对齐（1~2 天）

1. `golden.py` 支持三种 A1 来源：
   - 直接字节序列（配置文件里写 hex）；
   - 固件日志文件解析；
   - 由信号源发送脚本同步记录。
2. `align.py` 实现起始帧对齐：
   - 方案一：测试向量包含**固定同步头**（如 `0xAA 0x55`），在 A11 中搜索同步头定位起点；
   - 方案二：使用**周期性计数测试向量**（0x00~0xFF 循环），利用周期性对齐；
   - 方案三：无同步头时，用最长公共子串 / 滑动窗口相关估计偏移。
3. **完成标准**：A11 相对 A1 的偏移能被自动求出，偏移错误时能明确报错而非静默误判。

### 阶段 C：比对与判定（1~2 天）

1. `compare.py` 逐字节比对，输出四类判定（借鉴 `open-ships/n2k` 的 roundtrip 分类）：
   - `EXACT`：完全一致；
   - `PADDED`：仅帧间空闲/padding 差异；
   - `VALUE_EQUAL`：值等价（如大小端、符号位表示差异）；
   - `MISMATCH`：真误码。
2. 统计通过率、误码率（BER）、首个差异位置。
3. **完成标准**：人为注入 1 个比特翻转，能准确定位到帧索引和字节位置。

### 阶段 D：报告与 CLI（1 天）

1. `report.py` 输出 `verify_result.json` + `verify_report.html`。
2. 新增 CLI：`dho-capture verify --protocol uart --baud 115200 --golden a1.txt --waveform ch1.csv`。
3. **完成标准**：一条命令完成解码比对，输出 PASS/FAIL 和可审计报告。

### 阶段 E：多协议扩展（按需）

1. I2C：通道映射 `scl/sda`，处理 START/STOP、ACK/NACK、寄存器视图。
2. SPI：四线映射 `clk/mosi/miso/cs`，处理 CPOL/CPHA 四种模式、CS 分帧。
3. CAN：位定时、仲裁、CRC、错误帧。
4. 自定义协议：用 `Ripyl` 或 `sigrokdecode` PD 扩展。

### 阶段 F：集成与自动化（可选）

1. 复用 `plan.md` 阶段 9 的 HTTP Server，暴露 `POST /api/v1/verify`。
2. 接入 CI：批量回归测试，输出趋势（通过率、质量分）。
3. 接入 `WaveRegression` 思路做物理层波形比对。

---

## 6. 关键实现细节

### 6.1 采样数据获取与预处理

- 采样率要求：**≥ 信号波特率的 10 倍**（用于可靠判决边沿和中心采样）。DHO924S 最高 1.25 GSa/s，对 UART/I2C/SPI 远够用。
- 存储深度要覆盖完整一帧或多帧；必要时用示波器内部波形录制（plan.md 阶段 6）抓多帧。
- 导出优先 `WORD` 格式保留 12-bit 精度（plan.md 阶段 7）。

### 6.2 模拟采样 → 逻辑电平（最易踩坑）

sigrok 解码的是逻辑信号，而 DHO924S 导出的是电压值，必须先判决：

```python
# 简单阈值
logic = 1 if v > (v_high + v_low) / 2 else 0

# 更稳健：Schmitt 滞回（WaveLogic MSO 采用）
if v > v_th_high: state = 1
elif v < v_th_low: state = 0
```

- 阈值从采样数据统计得出（取高/低电平中位数），而非硬编码。
- 注意逻辑极性（UART 空闲为高、I2C 空闲为高、某些协议反相）。
- 边沿抖动/毛刺需要滤波，但不要滤掉真实窄脉冲（BusLens 保留原始时间分辨率的做法值得借鉴）。

### 6.3 解码

- 参数（波特率、CPOL/CPHA、位序）尽量**自动检测**（Ripyl/BusLens 都有自动波特率），检测失败时回退到配置值。
- UART 自动波特率思路（BusLens）：脉宽聚类取候选位宽 → 在 ±5% 内搜索，用"停止位合法帧数"评分。
- 解码结果统一转成 4.2 的中间格式。

### 6.4 对齐（最关键，决定比对是否可信）

A1 与 A11 只有在**相同起点**上逐字节比对才有意义。三种策略：

1. **同步头法（推荐）**：测试向量前置 `0xAA 0x55 0xAA 0x55`，在 A11 中滑动搜索该模式定位起点。
2. **周期向量法**：A1 用 0x00~0xFF 循环，利用周期性求最小偏移（互相关）。
3. **无头向量法**：滑动窗口计算 A1 与 A11 的最长公共子序列，估计偏移；偏移置信度低时**拒绝判定**并报告。

> 反例警示：不做对齐直接 `A1 == A11` 会因为一帧偏移导致全量误报，是最常见的错误。

### 6.5 比对判定粒度

不要只输出布尔值，建议分四类（借鉴 `open-ships/n2k` 与 BusLens）：

| 判定 | 含义 | 处理 |
|---|---|---|
| `EXACT` | 逐字节完全一致 | PASS |
| `PADDED` | 仅差帧间空闲/填充位 | PASS（可配置严格模式算 FAIL） |
| `VALUE_EQUAL` | 表示形式不同但值等价 | PASS（记录说明） |
| `MISMATCH` | 真误码 | FAIL，定位到帧/字节/比特 |

### 6.6 误码定位与报告

- 报告包含：总帧数、总字节数、通过率、BER、首个/全部差异位置、每帧时间、解码参数、采样质量分。
- 质量分（借鉴 BusLens `quality_score`）：帧错误、校验错、建立时间余量不足、抖动等折算成 0–100，作为链路健康度指标。
- 输出机器可读 JSON + 人可读 HTML，便于进 CI 和人工审计。

---

## 7. 测试向量设计

为确保对齐可靠、覆盖典型误码，建议 Golden 数据采用结构化测试向量：

```text
[同步头]  0xAA 0x55 0xAA 0x55          # 用于对齐
[递增段]  0x00 0x01 0x02 ... 0xFF      # 覆盖所有位模式，便于定位偏移
[固定段]  0x00*16, 0xFF*16, 0x55*16    # 极端占空比，考验判决门限
[载荷段]  实际业务数据                  # 真实验证目标
[校验段]  CRC32 / 累加和                # 完整性自检
```

---

## 8. 验证与验收

| 序号 | 验收项 | 标准 |
|---|---|---|
| 1 | UART 解码 | 115200 baud 已知波形解码出正确字节 |
| 2 | 一致性判定 | 正常链路 A1 == A11，判为 `EXACT` |
| 3 | 误码检测 | 人为翻转 1 bit，判为 `MISMATCH` 并定位正确 |
| 4 | 对齐 | 起始帧偏移时能自动校正；偏移不可靠时拒绝判定 |
| 5 | 多协议 | 至少 UART + I2C 两条链路通过 |
| 6 | 报告 | JSON 与 HTML 报告内容一致、可审计 |
| 7 | CLI | 一条 `dho-capture verify` 命令跑通全流程 |
| 8 | 可复现 | 同一 CSV 重复验证结果一致 |

---

## 9. 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| 解码器与采样率不匹配 | 解码全错 | 采样率 ≥ 10× 波特率；自动检测波特率 |
| 逻辑阈值设错 / 极性反 | 比特全反 | 从数据统计阈值；配置极性；用同步头自检 |
| A1 与 A11 未对齐 | 全量误报 | 强制同步头；偏移置信度低时拒绝判定 |
| sigrok-cli 安装受限 | 无法解码 | 备选 Ripyl/BusLens 纯 Python 后端 |
| Ripyl 停更、新版 Python 不兼容 | 运行报错 | 锁定 Python 版本 / 本地 fork 打补丁 / 优先 sigrok |
| 采样数据不覆盖完整帧 | 解码截断 | 增大存储深度；用示波器内部录制抓多帧 |
| 判定粒度过粗（只报布尔） | 无法定位问题 | 四类判定 + 质量分 + 差异位置 |
| 链路本身无码可比对（模拟信号） | 无法做字节比对 | 改用 WaveRegression 思路做波形级 diff |

---

## 10. 参考链接

**sigrok 生态**
- sigrok-cli 手册：https://sigrok.org/doc/sigrok-cli/manual/
- 用 sigrok-cli 控制示波器：https://sigrok.org/wiki/Using_sigrok-cli_with_an_oscilloscope
- sigrok CLI 解码 I2C CSV 示例：https://manuals.plus/m/1af5df9b69293e632a16a4da366c7d6f27752e5775087fb61e002a930a9875bd
- PulseView：https://github.com/sigrokproject/pulseview

**编解码往返 / 离线解码库**
- Ripyl：https://github.com/kevinpt/ripyl （文档：http://kevinpt.github.io/ripyl/）
- BusLens：https://github.com/18971181532/buslens
- WaveLogic MSO：https://github.com/KSHNKMRJHA/wavelogic-mso

**专项 / 参考样例**
- onewirebusByteDecoder：https://github.com/camrtn/onewirebusByteDecoder
- Silvair UART Decoder：https://github.com/SilvairGit/silvair-uart-decoder
- PXView / DSView：https://github.com/PXLogic/PXView
- Hantek Oscilloscope（Rust）：https://github.com/adapt-to-it/hantek-oscilloscope
- EA-SKILL scope（SCPI 采集参考）：https://github.com/jzl-maker/EA-SKILL/blob/main/commands/scope.md
- PyScopeRead：https://github.com/panda-alt/PyScopeRead
- WaveRegression（波形级比对）：https://juejin.cn/post/7680376509945364506

**本方案相关**
- 现有采集方案：`doc/plan.md`
- DHO924S 编程指南：https://www.rigol.com/dam/global/downloads/brochures/en/program-guide/oscilloscopes/DHO800900_ProgrammingGuide_EN.pdf
