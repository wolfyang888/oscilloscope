# 采样数据接口确认、libsigrok 评估与 K 线时序图方案

> 2026-12-09
> 数据来源：`doc/DHO900_ProgrammingGuide_CN.pdf`（418 页，第 3.28 节）、`doc/DHO900_DataSheet_ZH.pdf`（28 页，第 4/9 页），用 PyMuPDF 提取原文核对

---

## 1. 设备文档确认：能获取采样数据吗？

**能。官方编程手册第 3.28 节"波形读取命令子系统"给出了完整的 SCPI 接口。**

### 1.1 命令清单（编程手册 p.371-380）

| 命令 | 作用 | 关键参数/范围 |
|---|---|---|
| `:WAVeform:SOURce` | 设置读取通道源 | `CHANnel1~4` / `MATH1~4` / **`D0~D15`（仅 DHO900）** |
| `:WAVeform:MODE` | 读取模式 | `NORMal`（屏幕）/ `MAXimum` / `RAW`（内存） |
| `:WAVeform:FORMat` | 返回格式 | `WORD`（16-bit）/ `BYTE`（8-bit）/ `ASCii`（实际电压） |
| `:WAVeform:POINts` | 读取点数 | NORMal 1~1000；RAW 1~当前存储深度（最大 50 Mpts） |
| `:WAVeform:STARt` / `:STOP` | RAW 窗口起止点 | 1-based |
| `:WAVeform:DATA?` | **读取波形数据** | IEEE 488.2 块（WORD/BYTE）或逗号分隔 ASCII |
| `:WAVeform:PREamble?` | 一次返回 10 个参数 | 见下 |

### 1.2 数据格式（手册 p.369, p.373）

- **WORD/BYTE**：`#NXXXXXX + 波形点 + 结束符`，与截图同一 IEEE 488.2 块格式。例：`#9000001000` 表示 1000 字节。
- **ASCii**：各点实际电压值，逗号分隔（科学计数法）。
- **PREamble 10 字段**：`format,type,points,count,xincrement,xorigin,xreference,yincrement,yorigin,yreference`
  - 手册示例：`0,0,1000,1,1.000000E-8,-5.000000E-6,0.000000E-12,4.000000E-03,0,128`
  - 电压换算：`voltage = (code - yorigin - yreference) * yincrement`
  - 时间换算：`time = xorigin + (i - xreference) * xincrement`
  - NORMal: `xincrement = TimeScale/100`，`yincrement = Verticalscale/7500`
  - RAW: `xincrement = 1/SampleRate`

### 1.3 标准读取流程（手册 p.373）

```scpi
# 屏幕波形
:WAV:SOUR CHAN1
:WAV:MODE NORMal
:WAV:FORM BYTE
:WAV:DATA?

# 内存波形（必须先 STOP，读取中不可操作示波器）
:STOP
:WAV:SOUR CHAN1
:WAV:MODE RAW
:WAV:FORM BYTE
:WAV:STAR 1
:WAV:STOP 120000
:WAV:DATA?
```

### 1.4 ⚠️ 重要修正：DHO924S 有 16 路数字通道

数据手册 p.4 与 p.9 明确：
- "**标配 16 个数字通道（需选购逻辑探头）**"
- DHO924S 输入/输出通道："4 个模拟通道 + **16 个数字通道**"（需 PLA2216 逻辑分析探头，数字通道采样率 625 MSa/s）
- 编程手册 `:WAVeform:SOURce` 接受 `D0~D15`，说明注释为"参数 D0~D15 数字通道仅 DHO900 系列支持"

**这意味着：这台示波器本身就是一台 MSO。** 只要有 PLA2216 探头，就能直接从 `:WAVeform:DATA?` 读出 D0~D15 的数字电平——正是 sigrok 解码器需要的 `logic` 输入。

**前一版 `doc/protocol_decoder_integration.md` 中"DHO924S 没有数字通道、必须外接逻辑分析仪"的判断有误**，应以本节为准。修正后的接入路径：

1. 购买 PLA2216 探头 → `:LA:ENABle ON` → `:WAV:SOUR D0` → `:WAV:DATA?` 读数字波形 → 按阈值转 VCD → `sigrok-cli -P i2c,...`
2. 如果不买探头，`D0~D15` 无物理输入，只能走模拟通道软件判决（路径 C 自写解码）。

### 1.5 其他相关数据能力

- 硬件实时波形录制/回放：最高 **500,000 帧**（数据手册 p.9）
- 存储深度：50 Mpts（单通道）/ 25 Mpts（双通道）/ 10 Mpts（全通道）
- 显示：`:DISPlay:DATA?` 屏幕截图（已实现）
- 总线解码：`:BUS<n>:DATA?` 读取示波器**内置**解码事件表（I²C/SPI/UART/CAN 等，可省去自己解码）

---

## 2. libsigrok 能否实现问题 1？

**不能。** 结论来自 `doc/sigrok_comparison.md` 的核实：

1. **设备不支持**：sigrok 官方支持硬件列表（258 supported / 27 in progress / 144 planned）中，RIGOL 示波器只有 DS1000E/Z、DS2000、VS5000、DS1000D、DS4000、VS5000D，**DHO800/900/924S 完全不在列表**。libsigrok 的 `rigol-ds` 驱动只覆盖老 DS 系列。
2. **因此没有驱动**：没有驱动就没有 `sr_dev_open` / `sr_acquisition_start` 路径，`:WAVeform:DATA?` 这条 SCPI 命令在 libsigrok 里无人调用。
3. **即使强行写驱动也不划算**：
   - libsigrok GPL-3.0，本工程目前无 LICENSE，集成有传染风险；
   - 新增设备需理解驱动框架 + 上游合入周期不可控；
   - 本工程的传输层（PyVISA / 原生 WinUSB / Socket）已经等价于"libsigrok 传输层 + 单型号驱动"，重复建设。

**唯一务实的 libsigrok 用法**：把 DHO924S 读出的**数字通道数据**（需 PLA2216）转成 VCD，再用 `sigrok-cli -i data.vcd -P i2c` 离线解码——这是"用 libsigrokdecode，不是 libsigrok"，且不碰设备驱动。详见 `doc/protocol_decoder_integration.md`。

---

## 3. 采样数据 → 股票式 K 线时序图

### 3.1 为什么这个映射有意义

示波器 RAW 模式一次可读 50 Mpts，直接画折线会糊成一片。K 线的本质是**把一段时间窗口内的多个点压缩成 4 个统计量**，正好解决大数据量的可视化压缩问题：

| 股票 K 线 | 波形采样映射 | 物理含义 |
|---|---|---|
| 开盘价 Open | 窗口内第一个采样点 | 区间起始电压 |
| 收盘价 Close | 窗口内最后一个采样点 | 区间结束电压 |
| 最高价 High | 窗口内最大采样点 | 区间峰值 |
| 最低价 Low | 窗口内最小采样点 | 区间谷值 |
| 成交量 Volume | 窗口内过零次数 | 频率代理（信号越快过零越多） |
| 阳线（红） | Close ≥ Open | 电压区间内上升 |
| 阴线（绿） | Close < Open | 电压区间内下降 |

颜色遵循中国股市惯例：**涨红跌绿**。

### 3.2 已实现代码

新增 `src/dho_capture/waveform.py`：

- `Preamble` —— 解析 `:WAVeform:PREamble?` 的 10 个字段
- `read_waveform()` —— 完整 SCPI 流程 + IEEE 488.2 块解析 + 电压/时间换算，支持 BYTE/WORD/ASCii 三种格式
- `Candle` / `samples_to_candles()` —— 采样点聚合为 OHLC
- `candles_to_csv()` —— 导出 CSV，兼容常见图表库

新增 `tests/test_waveform.py`：覆盖 preamble 解析、BYTE/WORD 小端解析、K 线聚合、过零计数、CSV 导出、参数校验。**全部 78 个 pytest 通过**（原 42 + 新增 36）。

### 3.3 使用示例

```python
from dho_capture.waveform import read_waveform, samples_to_candles, candles_to_csv

# 从示波器读内存波形（须先 STOP）
wf = read_waveform(transport, channel="CHANnel1", mode="RAW",
                   fmt="BYTE", start=1, stop=120000)

# 每 100 个点聚合成一根 K 线
candles = samples_to_candles(wf, window=100)
print(candles_to_csv(candles))
```

输出 CSV 列：`index,t_start_s,t_end_s,open,high,low,close,zero_crossings,direction`

### 3.4 效果

用 4000 点模拟信号（5 kHz 载波 + 2 Hz 幅度包络 + 17 kHz 扰动，100 MSa/s）验证：每 40 点聚合成 100 根 K 线，包络起伏与过零次数（成交量）清晰可见，波形趋势一目了然。

### 3.5 适用场景与局限

**适合**：长时间录制的趋势总览、间歇性异常的定位（尖峰表现为长影线）、频率变化的粗略观察（成交量柱）。

**局限**：K 线是**降采样视图**，会丢失窗口内细节；不适合看单个边沿的精确时序；过零次数只在信号围绕 0V 时才代表频率，直流偏置大时失效（可改用围绕 `yorigin` 计数）。

---

## 4. 结论汇总

| 问题 | 结论 |
|---|---|
| 能获取采样数据？ | **能**，`:WAVeform:DATA?` + `:WAVeform:PREamble?`，支持 BYTE/WORD/ASCii，RAW 模式最大 50 Mpts |
| DHO924S 有逻辑通道吗？ | **有**，标配 16 路 D0~D15，需 PLA2216 探头，625 MSa/s |
| libsigrok 能实现吗？ | **不能**，sigrok 完全不支持 DHO924S，无驱动 |
| 解码器怎么用在这台设备？ | 买 PLA2216 → 读 D0~D15 数字波形 → 转 VCD → sigrok-cli 离线解码；或工程内自写轻量解码 |
| 能画成股票 K 线吗？ | **能**，已实现 `samples_to_candles()`，78 测试通过 |

---

## 5. 后续建议

1. **把阶段 7 波形读取接入 CLI**：`dho-capture waveform --channel CHANnel1 --mode RAW --output ch1.csv`（计划中，核心逻辑已就绪）。
2. **修正前版文档**：`protocol_decoder_integration.md` 中"DHO924S 无逻辑通道"的表述需按 §1.4 更新。
3. **评估购买 PLA2216**：若确实需要 I²C/SPI 等协议分析，这是让 131 个 sigrok 解码器派上用场的最短路径。
4. **探索 `:BUS<n>:DATA?`**：示波器内置总线解码，可能比软件解码更省事，值得单独验证。
