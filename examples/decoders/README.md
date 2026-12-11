# Modbus RTU 解码器插件示例

这是 plan3 v3.3 步骤 8.8 的第三方协议解析器示例。它演示了如何在**不修改主流程代码**的前提下，把一个新的协议接入控制台的「协议解析」面板。

## 它做了什么

`modbus_rtu` 在内置的 UART 字节回放之上做协议堆叠：

1. 复用 `UartDecoder` 把 RAW 波形还原成字节流；
2. 按 Modbus RTU 帧格式分组（地址 + 功能码 + 数据 + CRC16）；
3. 校验 CRC，错误帧标记 `crc_error`；
4. 输出 `DecodedFrame`、`Annotation`（波形标注）与规范化 A11（除 CRC 外的 payload）。

它实现的接口见 `modbus_rtu.py`：

- 必选：`name/version/description`、`capabilities()`、`params_schema()`、`validate_params()`、`decode_logic()`、`annotations()`；
- 可选能力：`byte_compare`（`canonical_bytes`）、`stacked`（`children_of`）、`custom_report`（`render_summary`）。
  刻意不声明 `scope_bus`：它不直接配置示波器 BUS，只做上层堆叠。

## 注册方式（二选一）

### 方式 1：本地目录（免安装，开发期）

在 `config.toml` 增加：

```toml
[decode]
plugin_dirs = ["examples/decoders"]
enabled_plugins = ["modbus_rtu"]
```

插件是进程内可信代码：只有列在 `enabled_plugins` 里的插件才会被导入，
`plugin_dirs` 只被扫描、不会自动执行未知目录里的代码。

### 方式 2：entry point（安装后自动发现）

```bash
pip install -e examples/decoders
```

`pyproject.toml` 声明了：

```toml
[project.entry-points."dho_capture.decoders"]
modbus_rtu = "modbus_rtu:create_decoder"
```

安装后同样需要把 `modbus_rtu` 加入 `enabled_plugins` 白名单才会加载。

## 界面使用

1. 打开控制台 http://127.0.0.1:8765/ → 左侧「协议解析」面板；
2. 解析器下拉会出现「Modbus RTU（UART 之上，含 CRC16 校验）」；
3. 参数区自动生成波特率 / 数据位 / 停止位 / 校验表单；
4. 选择历史波形快照，点「预览解析」，波形下方出现标注轨道、下方帧表显示功能码与 CRC 状态；
5. 点击帧表某行可把波形光标定位到该帧起始时间。

## 实测说明

示例插件的单元测试用合成的 UART 电平序列验证 CRC 正确帧与错误帧；
不接示波器也能跑（`pytest tests/test_decoder_plugin.py`）。

---

# sigrok_bridge 插件（路线 D）

`sigrok_bridge.py` 用**子进程**调用 `sigrok-cli`，把主流程给出的逻辑电平写成临时 VCD，解析 sigrok 注解输出回填为 `DecodedFrame` / `Annotation`。它不 import、不链接 libsigrokdecode，因此没有 GPL 传染与 Python 版本耦合问题。

## 它能做什么

- 通过 sigrok 的 131 个解码器解析 I²C / SPI / CAN / LIN / 1-Wire 等协议；
- 输出的时间坐标与原始波形对齐（VCD timescale 由采样间隔 `dt` 反推）；
- 注解按 `起样点-止样点 解码器: 文本` 解析，含 error/NACK/CRC 的标为 `danger`；
- 声明 `custom_report`，报告页显示按解码器分组的注解统计；
- 刻意**不声明** `byte_compare`：sigrok 注解是展示文本，不是无损字节流，A1/A11 严格比对应交给内置 UART decoder。

## 安装 sigrok-cli

| 平台 | 方式 |
|---|---|
| Windows | 下载 sigrok-cli 的 x86_64 installer（sigrok.org/downloads），把 `sigrok-cli.exe` 绝对路径填入参数 `cli` |
| Debian/Ubuntu | `sudo apt install sigrok-cli` |
| macOS | `brew install sigrok-cli` 或下载官方 dmg |

验证：`sigrok-cli --version` 和 `sigrok-cli -L`（列出全部可用解码器 id）。

## 启用插件

```toml
[decode]
plugin_dirs = ["examples/decoders"]
enabled_plugins = ["modbus_rtu", "sigrok_bridge"]
```

也可在 Web 面板调用 `POST /api/v1/decode/config` 动态启用，注册表会立即重建。

## Web 面板参数

| 参数 | 含义 | 示例 |
|---|---|---|
| `protocol` | sigrok 解码器 id（`-P`） | `uart` / `i2c` / `spi` / `can` |
| `cli` | 可执行文件；支持「解释器 + 包装脚本」 | `C:/.../sigrok-cli.exe` |
| `signal` | VCD 逻辑通道名 | `RX` / `SDA` |
| `options` | 冒号分隔选项 | `baudrate=9600:rx=RX` |
| `annotations` | `-A` 注解选择，留空全部 | `uart=rx-data` |
| `timeout_s` / `max_lines` | 超时与输出上限 | `30` / `2000` |
| `samples_per_tick` | VCD 时间精度 | `10`（越小越精确、文件越大） |

## 未安装 sigrok-cli 时

插件仍会注册、Web 下拉可见；点「预览解析」会返回明确的中文错误：

```
找不到 sigrok-cli（'sigrok-cli'）。请安装 sigrok-cli 并在参数中给出绝对路径，
或在 [decode].enabled_plugins 中移除 sigrok_bridge。
```

不会崩溃、不会影响其他解码器。测试用 `tests/test_sigrok_bridge.py` 里的假 CLI 脚本验证完整子进程链路（8 项测试）。
