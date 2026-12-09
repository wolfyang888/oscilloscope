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

## 3. 关键约束：你的设备没有逻辑通道

libsigrokdecode 的解码器声明 `inputs = ['logic']`，输入必须是**数字逻辑通道 + 采样率**。DHO924S 是 4 通道模拟示波器，不是 MSO，没有数字逻辑输入。因此：

- 不能直接把 DHO924S 的 `.WAV` 屏幕截图或模拟波形喂给解码器；
- 解码器"从Analog波形判决出0/1"这一步需要你自己做（这正是逻辑分析仪硬件干的活）；
- 且当前工程阶段 7（波形读取 `:WAVeform:DATA?`）尚未实现，所有路径都以它为前置。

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

### 路径 D：外接逻辑分析仪 —— 信号质量最佳，完整享受 131 个解码器

用一台 sigrok 支持的 LA（如 fx2lafw 类、Saleae）采数字总线，DHO924S 只负责模拟观测；PC 上两路数据独立采集、时间上靠共同触发事件对齐。

- 优点：数字信号由硬件判决，时序准确；131 个解码器开箱即用；PulseView 可直接看波形+解码叠加。
- 缺点：多一台设备；两路数据的同步需要额外设计（共享触发信号或统一时间戳）。
- 与本工程结合：可作为可选的 `logic_source` 配置项，走 sigrok-cli subprocess；示波器仍由本工程独占控制。

---

## 5. 建议

1. **先做阶段 7**（`:WAVeform:DATA?` 波形读取与 CSV 导出），它是所有解码路径的前置。
2. **主线走路径 C**：在 `protocol/` 里实现 UART / PWM / I²C，输出 `Frame` 列表，复用到 HTTP `/api/v1/waveform/export` 和 Web 预览。
3. **路径 B 作为验证工具**：用 `sigrok-cli -i capture.vcd -P uart` 的结果当 golden reference，校验你自己写的解码器是否正确。
4. **只有当你确实需要 CAN / JTAG / SWD / 红外这类复杂协议时**，再走路径 D 添置逻辑分析仪——这些协议靠示波器模拟通道软件判决很难做对。
5. **许可边界**：`libsigrokdecode` 及其解码器是 GPLv3+。复制解码器源码进工程 = GPL 传染；subprocess 调用 sigrok-cli = 独立进程，风险低。工程目前还没有 LICENSE，建议在引入任何 sigrok 代码**之前**先定好许可策略。

---

## 6. 参考

- 解码器列表：<https://sigrok.org/wiki/Protocol_decoders>（131 个）
- 解码器 API：<https://sigrok.org/wiki/Protocol_decoder_API>
- UART 解码器源码：<https://github.com/sigrokproject/libsigrokdecode/blob/master/decoders/uart/pd.py>
- sigrok-cli manpage：`sigrok-cli -L`、`man sigrok-cli`
