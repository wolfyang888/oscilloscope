# 协议解码器接入方案

> 2026-12-09，配套 `doc/sigrok_comparison.md`
> 目标：评估 libsigrokdecode 的 131 个协议解码器能否、以及如何接入本工程

---

## 1. 解码器是什么，能做什么

libsigrokdecode 是 C 库 + Python 解码器。它把**数字逻辑电平序列**按协议规则翻译成结构化事件。以 UART 为例：

- 输入：`rx` 逻辑通道 + 采样率 + `baudrate=115200` 等选项
- 处理：`decode()` 主循环用 `self.wait(conds)` 等起始位下降沿，按 `samplerate / baudrate` 算每位中心采样
- 输出三类：
  - `OUTPUT_ANN`：注解（Start bit / RX data / Stop bit），供 GUI 显示
  - `OUTPUT_PYTHON`：Python 对象，如 `['FRAME', 0, (0x41, True)]`，供程序消费
  - `OUTPUT_BINARY`：原始字节流 `b'\x41'`

真实解码器（UART）的骨架：

```python
import sigrokdecode as srd

class Decoder(srd.Decoder):
    api_version = 3
    id = 'uart'
    name = 'UART'
    longname = 'Universal Asynchronous Receiver/Transmitter'
    desc = 'Asynchronous, serial bus.'
    license = 'gplv2+'
    inputs = ['logic']          # 关键：吃逻辑通道，不吃模拟波形
    outputs = ['uart']
    tags = ['Embedded/industrial']

    channels = (
        {'id': 'rx', 'name': 'RX', 'desc': 'UART receive line'},
        {'id': 'tx', 'name': 'TX', 'desc': 'UART transmit line'},
    )
    options = (
        {'id': 'baudrate', 'desc': 'Baud rate', 'default': 115200},
        {'id': 'data_bits', 'desc': 'Data bits', 'default': 8,
         'values': (5, 6, 7, 8, 9)},
    )
    annotations = (('rx-data', 'RX data'), ('rx-start', 'RX start bit'))
    annotation_rows = (('rx-vals', 'RX values', (0, 1)),)

    def start(self):
        self.out_ann = self.register(srd.OUTPUT_ANN)
        self.out_python = self.register(srd.OUTPUT_PYTHON)

    def metadata(self, key, value):
        if key == srd.SRD_CONF_SAMPLERATE:
            self.samplerate = value
            self.bit_width = float(value) / self.options['baudrate']

    def decode(self):
        while True:
            rx, tx = self.wait([{0: 'f'}, {1: 'f'}])   # 等下降沿
            if self.matched[0]:
                self.put(self.samplenum, self.samplenum + 1,
                         self.out_ann, [0, ['RX data']])
```

**注意**：解码器不能独立运行，必须依赖 libsigrokdecode 的 C 库加载器；这也是它整体 GPLv3+ 的原因。

---

## 2. 能解析哪些协议（131 个）

| 类别 | 代表协议 |
|---|---|
| 嵌入式总线 | I²C、SPI、UART、1-Wire、Microwire、I²S、Microwire |
| 汽车/工业 | CAN、LIN、FlexRay、SAE J1850 VPW/PWM、Modbus RTU |
| 调试追踪 | JTAG、cJTAG、SWD、ARM ITM、ARM ETMv3 |
| 音视频/显示 | I²S、S/PDIF、HDMI-CEC、EDID、WS281x、RGB LED (SPI) |
| 存储 | 24xx EEPROM、93xx EEPROM、SPI flash/EEPROM、SD card (SD/SPI) |
| 传感器/无线 | DHTxx、LM75、MLX90614、ADXL345、nRF24L01、CC1101、IR NEC/RC-5/RC-6、EM4100/EM4305、Qi |
| 工具辅助 | PWM、Morse、Gray code、Jitter、Guess bitrate、Numbers and State |

支持**堆栈**：`-P i2c,eeprom24xx` 在 I²C 结果上继续解 EEPROM；`-P uart:baudrate=31250,midi` 从 UART 字节解 MIDI。
支持**并行**：`-P uart:tx=D0:rx=D1 -P timing:data=D2` 同时跑两个独立解码栈。

完整列表：`sigrok-cli -L`，或在线 <https://sigrok.org/wiki/Protocol_decoders>。

---

## 3. 关键约束与重要修正

> **2026-12-09 修正**：本节早期版本称"DHO924S 没有数字通道"，这是**错误的**。经核对 `DHO900_DataSheet_ZH.pdf` p.4/p.9 与编程手册 p.393，DHO924S **标配 16 路数字通道 D0~D15**（需选购 PLA2216 逻辑探头，数字通道采样率 625 MSa/s），`:WAVeform:SOURce` 明确支持 D0~D15。详见 `doc/waveform_kline_analysis.md` §1.4。

libsigrokdecode 的解码器声明 `inputs = ['logic']`，输入必须是**数字逻辑通道 + 采样率**。因此：

- **有 PLA2216 探头时**：可直接用 `:WAV:SOUR D0` + `:WAV:DATA?` 读出数字电平，转 VCD 后交给 sigrok 解码器——本设备本身就是 MSO，不需要额外逻辑分析仪。
- **没有探头时**：D0~D15 无物理输入，只能从模拟通道软件判决 0/1（路径 C），或走路径 B 的模拟→数字转换层。
- 当前工程阶段 7（波形读取 `:WAVeform:DATA?`）核心逻辑已实现于 `src/dho_capture/waveform.py`（78 测试通过），CLI 接入仍待完成。

---

## 4. 四条接入路径

### 路径 A：把 DHO924S 包装成 sigrok 设备 —— 不可行

sigrok 官方支持列表完全没有 DHO800/900，包装需要给 libsigrok 写驱动并合入上游，周期不可控；且 `doc/plan.md` 第 1.2 节已明确排除这条路。

### 路径 B：离线转换 CSV → VCD → sigrok-cli —— 可行，能复用 131 个解码器

思路：从示波器导出电压波形（阶段 7 的 CSV），用脚本按阈值判成 0/1，生成 VCD，再交给 sigrok-cli 解码。

```bash
# 1. 列出所有可用解码器与输入输出格式
sigrok-cli -L

# 2. 从 VCD 离线解码（格式自动识别）
sigrok-cli -i capture.vcd -P uart:baudrate=115200 \
  -o uart.txt

# 3. 解码器堆栈：I2C -> EEPROM
sigrok-cli -i capture.vcd -P i2c,eeprom24xx -A i2c=data-read:data-write

# 4. 指定通道映射（数字编号）
sigrok-cli -i capture.vcd \
  -P spi:wordsize=9:miso=1:mosi=5:clk=3:cs=0

# 5. 指定注解类别、输出 CSV
sigrok-cli -i capture.vcd -P i2c -A i2c -O csv:dedup:header=false -o decoded.csv

# 6. 裸二进制输入需显式给通道数与采样率
sigrok-cli -i logic.bin -I binary:numchannels=4:samplerate=1mhz \
  -P uart:baudrate=9600
```

- 优点：零代码复用 131 个解码器；CLI 可 subprocess 调用，与你现有 Python 工程解耦。
- 缺点：要写模拟→数字的转换层；VCD 时间戳精度影响解码正确性；高频信号下采样率要求高（一般 ≥ 信号速率 10 倍）。
- 许可：以**独立进程**调用 sigrok-cli，不链接其库，GPL 传染风险低（但分发时要一并带上 GPL 二进制并遵守其条款）。

### 路径 C：工程内实现轻量解码 —— 推荐，最贴合现有架构

不引入 libsigrokdecode，直接在 `src/dho_capture/` 加一个 `protocol/` 模块，从阶段 7 的波形数据里解常用低速协议：

```text
src/dho_capture/protocol/
  __init__.py
  base.py        # Frame 数据类：start_sample, end_sample, value, label
  uart.py        # 阈值判决 + 起始位同步 + 按 bit_width 中心采样
  i2c.py         # SDA/SCL 边沿状态机
  spi.py         # CLK 边沿采样 MISO/MOSI
  pwm.py         # 周期/占空比测量
```

判据示例（UART）：

```python
def decode_uart(voltage, samplerate, baudrate=115200, threshold_v=1.65):
    bit_samples = samplerate / baudrate
    falling = find_falling_edges(voltage, threshold_v)
    frames = []
    for edge in falling:
        center = edge + bit_samples / 2
        bits = [int(sample_at(voltage, center + i * bit_samples) > threshold_v)
                for i in range(8)]
        value = sum(b << i for i, b in enumerate(bits))  # LSB first
        frames.append(Frame(edge, edge + 9 * bit_samples, value))
    return frames
```

- 优点：无新增 GPL 依赖；与工程的波形导出、HTTP API、Web 预览共用一条数据管线；可按需只实现你真正用的 2~3 种协议。
- 缺点：覆盖面窄（自己写 4 种 ≈ 几百行），要自行处理噪声、采样点漂移、帧错误。
- 建议：先做 UART + PWM + I²C 三种；验证方法是用 sigrok 的样例数据或已知激励交叉比对。

### 路径 D：用本机 D0~D15 数字通道（首选）—— 无需外接设备

**修正**：DHO924S 标配 16 路数字通道，购置 PLA2216 探头即可直接用。用 `:LA:ENABle ON` 开启，`:WAV:SOUR D0` 选通道，`:WAV:DATA?` 读数字波形，转成 VCD 后交给 sigrok-cli。

```scpi
:LA:ENABle ON
:WAV:SOUR D0
:WAV:MODE RAW
:WAV:FORM BYTE
:WAV:DATA?
```

- 优点：数字信号由示波器硬件判决（625 MSa/s），时序准确；完整享受 131 个解码器；模拟与数字通道时间天然对齐，无需额外同步设计。
- 缺点：需选购 PLA2216 逻辑探头。
- 备选：若确实需要多台设备联合观测，才考虑外接 sigrok 支持的 LA（fx2lafw / Saleae），此时两路数据需靠共享触发信号对齐。

---

## 5. 建议

1. **阶段 7 核心已完成**：`src/dho_capture/waveform.py` 实现 `:WAVeform:DATA?` 读取与 CSV 导出，待接入 CLI。
2. **需要协议分析就买 PLA2216，走路径 D**：本机 D0~D15 数字通道是最佳数据源，无需外接设备。
3. **无探头时走路径 C**：在 `protocol/` 里实现 UART / PWM / I²C，输出 `Frame` 列表，复用到 HTTP `/api/v1/waveform/export` 和 Web 预览。
4. **路径 B 作为验证工具**：用 `sigrok-cli -i capture.vcd -P uart` 的结果当 golden reference，校验自写解码器。
5. **探索 `:BUS<n>:DATA?`**：示波器内置总线解码，可直接读事件表，可能比软件解码更省事。
6. **许可边界**：`libsigrokdecode` 及其解码器是 GPLv3+。复制解码器源码进工程 = GPL 传染；subprocess 调用 sigrok-cli = 独立进程，风险低。工程目前还没有 LICENSE，建议在引入任何 sigrok 代码**之前**先定好许可策略。

---

## 6. 参考

- 解码器列表：<https://sigrok.org/wiki/Protocol_decoders>（131 个）
- 解码器 API：<https://sigrok.org/wiki/Protocol_decoder_API>
- UART 解码器源码：<https://github.com/sigrokproject/libsigrokdecode/blob/master/decoders/uart/pd.py>
- sigrok-cli manpage：`sigrok-cli -L`、`man sigrok-cli`
