# 示波器采样数据解码与一致性验证方案（plan3，v3）

> 状态：实施方案。首版范围限定为 UART 8N1、离线可重复分析和示波器 RAW 波形采集；其他 UART 参数、外部解码器、多协议、Web 面板均为后续扩展，不作为首版交付阻塞项。
>
> 目标：发送端给出基准字节 A1，示波器在探测点采集波形 B1，将 B1 解码得到 A11，并在满足采集与解码质量条件时，对 A1 与 A11 做对齐和逐字节比对，输出结论、差异位置及可复核证据。
>
> 与 `plan2.md` 的边界：plan2 处理串口日志与波形如何对齐并组成证据链；本方案处理基准字节与波形解码字节是否一致。复用现有模块，保持既有命令和调用兼容。

---

## 1. 目标、范围与结论边界

### 1.1 数据流与术语

```text
发送端 ──发送字节 A1──▶ 链路 ──▶ 探测点 ──▶ RAW 波形 B1
   │                                             │
   └──独立记录/测试向量 Golden                   ├──▶ 引擎 R：工程 UART 解码器
                                                 └──▶ 引擎 S：示波器 RS232 事件表（可用时）
                                                        │
                                             质量门禁 → 对齐 → 比对 → 结论与证据
```

| 名称 | 定义 |
|---|---|
| A1 / Golden | 预期字节序列。必须附来源、生成/导出方式及 SHA-256。 |
| B1 | 示波器从明确通道采集的原始采样及其完整前导码/采集元数据。 |
| A11 | 从 B1 解码出的有序 UART 字节记录。不同引擎输出分别保存，不覆盖彼此。 |
| 引擎 R | 工程内解码器，输入实际采样数据或逻辑采样数据。 |
| 引擎 S | 示波器硬件 RS232 解码事件表；不是独立于仪器设置的真值。 |
| 有效比对 | 采集完整性、参数和对齐均通过门禁之后进行的比对。 |

### 1.2 首版范围

**首版必须实现：** UART、8 数据位、无校验、1 停止位（8N1）；可复现的波形文件输入；RAW 模式采集；逻辑判决；引擎 R；A1 加载；唯一对齐判定；差异分类；JSON 与离线 HTML 报告；自动化单元/集成测试。

**首版条件性实现：** 引擎 S 的事件表读取与规范化。其覆盖范围、格式、时间戳和状态语义须在设备实测确认后启用。无法确认或不可用时，R 可单独解码并比对，但报告必须写明 `engine_s: unavailable/not_verified`；不能声称通过“双引擎验证”。

**明确延期：** sigrok CLI、I2C/SPI/CAN/LIN、Web API、自动波特率、校验位/多停止位、自适应同步协议。接口设计可预留，但不得扩大首版验收范围。

### 1.3 A1 来源与可证明范围

| A1 来源 | 通过可支持的结论 | 主要局限 |
|---|---|---|
| 固件发送缓冲区/发送前日志 | 发送端提交的字节与探测点解码结果一致 | 需要固件提供可信、同一发送事务的日志；不证明固件意图等于业务预期 |
| 固定测试向量 | 在该测试向量、波特率和采集条件下链路与解码结果一致 | 只覆盖测试条件，不代表所有业务内容 |
| PC 串口接收记录 | 示波器解码与另一接收路径的结果一致 | A1 也经过接收/解码，存在共同模式错误，不可称为发送端真值 |

若 A1 不是发送端独立记录或已知测试向量，报告必须降低结论措辞。波形比对工具可以发现差异，但不能仅凭波形自动判定差异来自固件、物理链路、探头/示波器还是解码参数。

### 1.4 结论不等于根因

- **双引擎一致不是正确性证明。** 两引擎可能共享错误波特率、错误通道、错误极性、错误触发/采集窗口，或硬件解码表只覆盖部分窗口。
- R 与 S 不一致时，结论是 `INCONCLUSIVE`，保留各自输出，不自动选一方作为 A11。
- R 与 S 一致且与 Golden 不同，只能报告“观测解码字节与 Golden 不同”；不得断言是链路误码。
- 只有采集有效、引擎输出可解释、对齐唯一、覆盖完整，才允许给出 `PASS` 或 `FAIL`。

---

## 2. 与现有工程的集成约束

保持 `src/dho_capture/` 现有平铺结构，不新建子包。当前可复用模块（以实施时源码为准）：

| 模块 | 复用/增量职责 |
|---|---|
| `waveform.py` | `read_waveform()`、波形文件导出/回读；保留 RAW 前导码与采样元信息。 |
| `uart_replay.py` | 现有 `decode_uart_stream()`、`sample_rate_ok()`；为一致性功能增加新结果类型/包装器，不破坏旧签名和旧返回行为。 |
| `bus_decode.py` | 复用 `configure_rs232()`、`query_bus_table()`；按设备实测规范化事件表。 |
| `trigger.py` | 复用单次采集、运行/停止和触发配置；设备操作继续遵守项目串行化/锁规则。 |
| `evidence.py`、`report.py` | 可复用哈希和报告能力，但一致性会话必须保留自己的输入、配置和结果快照。 |
| `cli.py` / `__main__.py` | 增加 `consistency` 命令，不改动已有命令语义。 |

现有 `cross_check_three_way()` 是文本流检查，忽略空白或不可打印字符的行为不适用于二进制一致性；本功能不得调用它作为字节比对器。

**兼容性要求：** 不改变现有函数的位置参数、默认行为、CLI 输出和既有测试。新行为使用新函数/新选项；在扩展旧解码器时，新增参数必须有默认值，并增加回归测试。不要把 `plan2` 的文本证据链规则套用到原始字节数据。

---

## 3. 质量模型与判定状态

### 3.1 三层状态

结果采用 `overall`、`gates`、`differences` 三层，不把原因和差异类型混为一类。

`overall`：

- `PASS`：所有必需门禁通过、比对覆盖完整、A1 与选定解码结果逐字节一致。
- `FAIL`：所有必需门禁通过、对齐唯一、覆盖完整，并存在可确认的字节差异或解码错误。
- `INCONCLUSIVE`：数据不足、参数不合格、解码器分歧、对齐不唯一、采集/帧被截断或任何情况使差异无法可靠归因。
- `ERROR`：工具、设备通信、输入解析或报告生成发生运行错误；附机器可读错误码，不能伪装成 `FAIL`。

`gates` 每项为 `pass/fail/unknown`，至少包括：`input_valid`、`capture_complete`、`raw_mode`、`sample_rate`、`channel_valid`、`logic_quality`、`decoder_quality`、`engine_agreement`、`alignment_unique`、`golden_coverage`。

### 3.2 差异类型

| 类型 | 含义 |
|---|---|
| `VALUE` | 已对齐的一帧中，Golden 与解码值不同；记录 XOR 位掩码及不同位号。 |
| `MISSING` | Golden 有一帧且观测序列缺少对应帧；仅在边界和帧完整性允许时判定。 |
| `EXTRA` | 观测序列有额外完整帧，且不属于同步/窗口前后数据。 |
| `DECODE_ERROR` | 解码器明确记录帧错误、校验错误或不确定电平；数据仍保留。 |
| `TRUNCATED` | 波形窗口或 UART 帧在边界处截断；通常使总体结论为 `INCONCLUSIVE`，不能记为 `MISSING`。 |

差异区间应合并表示连续错位/连续错误，避免单字节删除后把全部后续字节误报成 `VALUE`。每处差异保存 Golden 索引、解码索引、时间范围、原始采样索引及邻近波形引用（若有）。

---

## 4. 输入、数据结构与持久化约定

### 4.1 Golden 输入

首版支持：

1. 二进制文件（原样字节）。
2. 十六进制文本：空格/换行分隔的两位十六进制字节；允许 `#` 行注释；严格拒绝奇数位、非十六进制字符和隐式截断。解析规则写入帮助文档和测试。
3. 固定种子测试向量由测试工具生成；生产 CLI 不在未提示的情况下随机生成 Golden。

每个 Golden 元信息需有 `source_type`、`source_description`、`sha256`、`byte_length`。同步头是对齐元数据，不应悄悄拼进数据正文；若测试协议规定其属于发送内容，应明确用 `sync_prefix_length`/字段标记。

### 4.2 规范化解码记录

每个引擎单独生成相同 schema 的记录。时间用秒为单位的有限浮点数；JSON 不含 NaN/Infinity。索引从 0 开始，位号采用 UART 数据位 LSB-first 语义，并在文档中明确编号从 bit 0 开始。

```json
{
  "schema_version": 1,
  "protocol": "uart",
  "params": {"baudrate": 115200, "data_bits": 8, "parity": "none", "stop_bits": 1, "idle_level": 1},
  "bytes": [
    {
      "index": 0,
      "value": 72,
      "status": "ok",
      "sample_start": 120,
      "sample_end": 280,
      "t_start_s": 0.000123,
      "t_end_s": 0.000210,
      "bit_values": [0, 0, 0, 1, 0, 0, 1, 0, 0, 1]
    }
  ]
}
```

首版 `bit_values` 至少保留 start、8 个 data、stop 位；对于无效/边界位使用 `null` 并标记状态，不丢弃该字节。`value` 是观测到的数据位组合，即使停止位错误也保留。引擎 S 没有位级数据时用 `null`，不得伪造位值或时间。

另有 `decoder` 元数据，包含引擎名称/版本、解析器版本、全部参数、原始事件表哈希与适配器状态。R 的每个字节必须能追溯至 B1 样本范围；S 时间戳只有设备确实提供时才记录。

### 4.3 会话目录与不可变证据

一次运行写入唯一目录 `captures/consistency/<session-id>/`；已有目录不得覆盖。至少包含：

```text
manifest.json             输入、设备、软件、配置、版本及文件清单
result.json               规范化结论、门禁、差异与统计
report.html               离线报告（引用相对路径，不依赖网络）
golden.bin                本次实际使用的 Golden 原始字节
capture/raw-waveform.bin  原始波形载荷或项目现有无损波形格式
capture/preamble.json     原始前导码、通道、采样率、点数、模式等
capture/logic.csv         若成功判决，记录时间/逻辑值；不作为原始证据替代品
engine-r.json             工程解码输出
engine-s.json             若引擎 S 可用，保留原始响应及规范化输出
```

每个文件计算 SHA-256；manifest 记录文件相对路径、大小、哈希。写文件先写临时文件、flush/close 后原子重命名；失败时保留错误状态，不发布 `PASS`。HTML 对文本做转义，禁止把输入内容当 HTML 执行。对于敏感业务数据，报告不应默认嵌入完整波形/Golden，提供可配置脱敏，但哈希和长度仍保留。

`manifest.json` 至少记录：schema 版本、会话 ID、开始/结束时间（UTC）、工具版本、Python 版本、仓库版本（可得时）、仪器型号/固件/连接资源、通道/探头/耦合/衰减（可得时）、采集类型、采样率、点数、存储深度、时基、触发设置、波特率/极性/阈值/滞回、引擎参数、Golden 来源/哈希、所有门禁及错误信息。

---

## 5. 采集、逻辑判决与解码规则

### 5.1 采集流程

1. 获取设备锁，确认设备连接并读取身份信息；读取/保存当前相关设置。
2. 校验通道有效、波特率为正、Golden 非空、采样/存储配置可覆盖目标数据；若 CLI 指定的设置无法在设备上核实，标为 unknown，不假装通过。
3. 配置协议、通道、触发和采集参数；RS232 DATA 触发仅在具体型号/固件验证通过时使用。默认优先可复现的边沿/单次触发，不依赖未验证的设备行为。
4. 单次采集，确认完成后执行单独的 `:STOP`，冻结数据；按仪器手册要求设置 RAW 模式和源，再读取前导码与数据。SCPI 命令按项目已验证方式逐条发出，不组合命令。
5. 验证响应格式、点数、字节数、前导码换算、通道一致性和数据完整性；不匹配即记录失败并停止后续 `PASS/FAIL` 比对。
6. 先持久化原始数据和元数据，再运行离线判决/解码。设备操作始终串行化；异常路径也尝试恢复采集运行状态并释放锁。
7. 仅在整个 RAW 数据成功读取并保存后恢复 `:RUN`（若操作流程要求）；恢复失败记录为设备错误，不改变已保存证据。

必须用 RAW，而不是屏幕抽取/显示数据。NORMal/屏幕模式等术语必须按 RIGOL 手册区分：**采集类型 NORMal 不等于 WAVeform 传输模式 NORMal**。程序检查的是实际 `WAVeform:MODE` 和返回点数，不能仅凭“正常采集”名称判断数据适合解码。RAW/WORD 命令、块读取和终止符规则须以本机型号/固件实测结果为准；不得把未经验证的 SCPI 行为写成已支持。

### 5.2 采样与完整性门禁

- 首版最低采样率门槛沿用 `sample_rate_ok()` 的 16 samples/bit，但这只是准入下限，不是解码正确保证。报告同时输出实际 samples/bit。首版低于���槛为 `INCONCLUSIVE`，不进入字节 `FAIL` 判定。
- 用实际 `:ACQuire:SRATe?` 返回值和波形前导码交叉核对。单位、时间间隔和点数不一致时拒绝解码；不得单独依赖用户输入采样率。
- 存储点数必须与本次模式/深度预期和实际读取长度一致。分段/拼接、峰值检测、平均、显示抽取数据不能无标记地作为连续等间隔波形。
- 存储深度估算：`N_required = ceil(sample_rate × (prefix_time + payload_bits / baudrate + suffix_time))`。默认保留至少 2 个字符时间的前后余量；实际是否覆盖 Golden 的完整时段以观测窗口和完整 UART 帧边界确认。
- 16 倍门槛不解决模拟带宽、信噪比、时基精度和地线问题。报告记录可获取的带宽/探头信息；缺失不伪造数值。必要时用已知向量做设备端校验。

### 5.3 电压转逻辑

模拟通道使用可配置判决：从有效波形区间估计低/高电平分布，初始实现可用低/高百分位数（默认 5/95）估计，但当分布重叠、幅度接近噪声或有效区间不够时必须判 `logic_quality=fail/unknown`，不能强行自动定阈值。

```text
low = percentile(samples, 5)
high = percentile(samples, 95)
threshold = (low + high) / 2
hysteresis = configured_value_or((high - low) * 0.1)
若 v > threshold + hysteresis：判为 1
若 v < threshold - hysteresis：判为 0
其他：沿用前值并标记为 ambiguous（不得默认为可靠样点）
```

极性/空闲电平可配置；UART 常见空闲高，但不能硬编码假设。自动极性只可作为诊断候选，最终使用值必须明确写入结果。输出每个阈值参数、估计电平、歧义样点数量/比例、转换后的边沿索引。数字通道无需电压阈值，但仍需记录源和采样率。

不在首版自动滤波或降采样。任何滤波都可能移动边沿，应作为显式、可版本化的预处理功能单独设计。

### 5.4 UART 解码

- 首版仅 8N1，固定用户波特率；自动波特率、校验位和多停止位延期。
- 在起始边沿检测后，以位中心采样；校验起始位中心为有效起始电平，校验停止位。字节按 LSB-first 组合。
- 每个尝试帧都保留：帧起止 sample/time、各位采样点和值、状态及错误原因。停止位错误、歧义采样、窗口边界不足均保留记录，不静默丢字节。
- 时间换算以验证过的波形前导码为准；样点索引是主定位依据，秒值为派生值。
- 解码器记录开始和结束时间，报告帧间隙、无效起始边沿、歧义帧数。无数据或只有部分帧不能解释成“Golden 全丢失”。

---

## 6. 对齐、引擎比较与字节比对

### 6.1 对齐策略

A1 可以有显式同步头 `sync_bytes`（独立于 payload），也可以由调用方明确指定 `alignment=window_start`。首版不扫描并自动猜测任意协议边界。

同步头对齐必须满足：

1. 配置同步头至少 2 字节；建议使用 4 字节以上且在测试 payload 中不重复。记录同步头在整个 Golden 中是否唯一。
2. 在观测字节中枚举所有候选出现位置，不能只取第一次。
3. 对每个候选，验证对应字节均为完整帧、无 `DECODE_ERROR`，并比较完整 payload 覆盖长度和帧边界时间。
4. 候选只有一个且覆盖条件通过才算 `alignment_unique=pass`。多个候选若无法由独立边界信息唯一排除，结果为 `INCONCLUSIVE`。
5. 若同步头中的字节本身可能误码或其出现不唯一，不做模糊匹配自动定论。可输出候选位置供人工复核，但不得据此 PASS。

对于“采集窗口从发送起点开始”的模式，必须显式要求使用者确认，并由采集/触发时间证据支持；否则 `alignment=window_start` 只能作为诊断，不可默认启用。

### 6.2 引擎一致性

规范化比较使用字节值、状态和可比覆盖区间；S 无位级时间信息时不比较不存在的字段。比较结果报告：共同覆盖窗口、字节数量、第一处分歧、状态差异、事件表截断/解析失败。

- 两引擎一致：仅 `engine_agreement=pass`，不代表 Golden 通过或解码正确。
- 两引擎不一致：`engine_agreement=fail`，整体 `INCONCLUSIVE`；分别保存 R/S 与 Golden 的比较结果，不合并为单一 A11。
- S 不可用/未验证：记录原因。允许按配置以 R 单引擎执行，但结果需标明“单引擎”，不能满足双引擎验收项。
- S 事件表覆盖范围小于 B1 时，按共同覆盖区间比较；只有覆盖 Golden 全部字节时才可用于整帧一致性门禁。不得把事件表缺少的尾部事件视为丢字节。

### 6.3 字节比对算法

在唯一对齐后对完整帧序列比对。先使用公共前缀/后缀和窗口内的序列对齐算法生成候选 edit 区间，再结合完整帧状态与位置分类；`difflib.SequenceMatcher` 可用于候选生成，但不得将它的 opcode 直接当成根因或差异真值。

规则：

- 同一对应帧值不相同：`VALUE`，给出 `golden_value`、`observed_value`、`xor_mask`、bit indices（LSB=bit 0）、样点和时间范围。
- Golden 字节没有对应完整观测帧，且该处波形窗口确实完整覆盖：`MISSING`。
- 观测存在多出的完整帧：`EXTRA`。
- 错误帧仍保留值并额外记 `DECODE_ERROR`；不能通过丢弃错误帧制造 MISSING。
- 起始/停止帧落在窗口边界、记录不完整或尾部未覆盖：`TRUNCATED`，整体 `INCONCLUSIVE`。
- 连续删除/插入形成区间时，报告区间及对齐后的首个可靠锚点，避免下游全部字节被错误标成 VALUE。

默认不忽略 CR/LF、不忽略填充、不做大小写/文本转换。若未来提供放宽选项，必须在比较前明确展示转换规则和原始/归一化哈希，并将结果标为带放宽条件的 PASS，不与严格 PASS 混淆。

### 6.4 PASS/FAIL 门禁

`PASS` 条件：输入有效；RAW/连续采样及元数据验证通过；采样率门槛通过；逻辑质量通过；覆盖完整；对齐唯一；解码没有未处理错误；所有必需引擎一致（仅在该运行配置明确要求双引擎时）；完整 payload 字节数相等且逐字节相同。

`FAIL` 条件：上述相关采集、质量、覆盖、对齐门禁均通过，且至少存在一个可确认的 `VALUE`、`MISSING`、`EXTRA` 或 `DECODE_ERROR`。若错误本身使该帧值不可确定，则设 `INCONCLUSIVE`，并在差异列表保留错误证据。

其他情形为 `INCONCLUSIVE`；运行/解析/设备异常为 `ERROR`。禁止把未覆盖尾部、事件表短缺、空解码输出或对齐失败作为普通 `FAIL`。

---

## 7. CLI 与模块实施设计

### 7.1 建议新增/扩展模块

| 模块 | 职责 |
|---|---|
| `golden.py`（新增） | 二进制/Hex 输入解析、严格校验、SHA-256、来源元信息。 |
| `logic.py`（新增） | 模拟采样的电平估计/判决、质量指标、逻辑 CSV 导出；不负责 UART 字节解码。 |
| `consistency.py`（新增） | 参数/门禁、唯一对齐、引擎比较、差异区间、整体状态。 |
| `consistency_report.py`（新增） | schema 校验、JSON/离线 HTML、文件哈希和路径安全。 |
| `uart_replay.py`（扩展或新包装函数） | 保持旧接口；新增可追踪的帧/位记录 API。 |
| `bus_decode.py`（小幅扩展） | 已验证的 RS232 事件表适配；保存原始响应，不承担整体结论。 |
| `cli.py` | `consistency` 子命令与错误码。 |

首版不要把所有流程放在 `server.py`，也不先做 Web API。设备采集编排应调用现有采集/锁机制；离线分析可不连接设备。

### 7.2 命令接口

沿用真实入口 `python -m dho_capture`。建议：

```bash
# 离线流程：可重复运行，不依赖示波器
python -m dho_capture consistency analyze \
  --waveform capture.bin --golden a1.hex --baudrate 115200 \
  --channel CHANnel3 --sync-hex "AA 55 A6 5A" --output captures/consistency

# 设备采集流程：实施时只暴露已在目标型号/固件上验证的采集参数
python -m dho_capture consistency capture \
  --golden a1.bin --baudrate 115200 --channel CHANnel3 \
  --output captures/consistency

# 查看已有结果；不重新连接设备、不重新采集
python -m dho_capture consistency report --session <session-id>
```

CLI 参数需通过 `--help`、非法输入、设备不可用、输出目录冲突测试。退出码建议：`0 PASS`、`1 FAIL`、`2 INCONCLUSIVE`、`3 ERROR`；具体与现有 CLI 约定冲突时，应遵循现有约定并在文档中固定。`analyze` 必须完全离线，能够用保留的波形复现同一 `result.json`（排除明确标注的运行时间/会话 ID 字段）。

### 7.3 运行流程伪代码

```text
parse args
create unique session directory
validate Golden and config; persist input/config/hash
if capture mode:
    acquire device lock
    save device identity/settings
    configure and single-acquire
    stop; read preamble + complete RAW payload
    validate lengths; persist raw data
    restore/cleanup device; release lock
else:
    load persisted waveform and metadata
validate waveform preamble / actual sample rate / mode / coverage
convert analog samples to logic (or read digital logic samples)
run R; if configured and device data available, run/parse S
compare engines without discarding either result
if engine/quality/capture gates permit:
    find unique alignment
    compare complete frames and classify differences
write result.json, manifest hashes and offline report atomically
return outcome exit code
```

---

## 8. 实施阶段与交付物

### 阶段 0：源码盘点和设备能力确认

- 核对 `waveform.py`、`uart_replay.py`、`bus_decode.py`、`trigger.py`、CLI 与测试的真实签名/单位/兼容约束。
- 在无设备条件下先完成离线输入/分析的数据契约。
- 用目标 DHO 型号/固件确认 RAW 数据模式、前导码换算、完整块读取、采集停止/恢复和实际点数。
- 记录 RS232 事件表字段、每字节/位事件语义、时间范围、错误状态和覆盖范围。未确认前将 S 标成未验证，不阻塞 R 离线功能。

交付：能力清单、设备实测记录、SCPI 命令测试记录、未知项清单。

### 阶段 1：纯 Python 离线核心

- 实现 Golden 解析、哈希和参数校验。
- 增加结构化 UART 帧记录，不破坏旧 `decode_uart_stream()` 行为。
- 实现逻辑质量门禁、对齐候选枚举、差异区间和状态模型。
- 增加 `consistency analyze`、版本化 `result.json`。

交付：不依赖设备的可重复核心与单元测试。

### 阶段 2：采集固化

- 基于现有锁和采集模块实现单次 RAW 采集、元数据/原始数据原子保存、失败清理。
- 对点数、采样率、模式、完整块响应进行校验。
- 设备功能只在经过目标机实测后启用；能力未知必须清晰报告。

交付：`consistency capture` 与设备实测记录。

### 阶段 3：示波器事件表适配

- 保留原始 `:BUS<n>:DATA?` 响应。
- 将已确认的事件格式映射到规范结构；验证字节值、错误标记、时间和覆盖区间。
- 增加 S/R 差异处理；不一致时不作合并结论。

交付：带设备/固件条件的适配器测试和实测样例。

### 阶段 4：报告与证据

- 生成自包含离线 HTML 与规范 JSON；报告展示结论、门禁、引擎状态、参数、统计、差异和波形引用。
- 验证 HTML 不依赖网络、不执行用户数据；哈希清单可重算。
- 如需接入现有 evidence 链，使用独立新增字段，且不改变现有证据校验行为。

交付：离线报告、完整会话目录和哈希校验工具/测试。

### 阶段 5：扩展（非首版）

依次评估校验位/多停止位、数字通道、sigrok 外部引擎、多协议、Web 接口。每项必须有协议规范、输入模型、状态语义、独立测试向量和设备验证，不因“示波器菜单支持”就直接宣称软件已支持。

---

## 9. 测试与验收标准

### 9.1 自动化测试

1. Golden：空文件、二进制任意字节、合法 Hex、奇数位/非法字符/注释、哈希稳定。
2. UART 解码：已知 8N1 合成采样、LSB 顺序、噪声边界、无起始边沿、坏停止位、窗口内截帧、低于采样率门槛。
3. 对齐：唯一头、头缺失、头重复、同步头在正文中重复、头部额外噪声字节、候选分歧、窗口起点模式显式确认。
4. 比对：严格相等、单 bit/byte VALUE、单字节插入/删除、连续差异、错误帧、额外帧、头尾截断；验证不会把移位后的全段错误标为 VALUE。
5. 引擎：完全一致、值分歧、状态分歧、S 事件表短于波形、S 不可用；验证分别保留结果且不误报 PASS。
6. 门禁：屏幕/抽取模式、错误采样率、点数不匹配、无效前导码、逻辑电平分布重叠、空结果、采集不完整均不得 PASS。
7. 证据/报告：哈希可复算、结果 JSON schema、原子写入失败、路径安全、HTML 转义、离线打开、重复分析结果稳定。
8. 兼容：运行全部现有测试，验证 `plan2` 相关命令/调用输出保持不变。

### 9.2 验收矩阵

| 验收项 | 通过条件 |
|---|---|
| 离线确定性 | 相同 RAW、前导码、Golden 和配置产生相同的规范化结果与哈希。 |
| 解码正确性 | 合成信号覆盖所有 256 个字节值并含固定边界模式；R 输出精确匹配已知数据。 |
| 已知向量端到端 | 目标设备采集的向量完整、门禁全通过、字节一致时为 PASS；此测试不替代链路故障归因。 |
| 差异定位 | 单字节修改给出正确索引、值、XOR 位号、样点/时间范围。 |
| 丢/插字节 | 完整窗口内删除/插入一个帧，分别报告一个 MISSING/EXTRA 区间，其余数据不整体误报。 |
| 截断保护 | 缺少边界样点或不完整帧时报告 TRUNCATED/INCONCLUSIVE，不报告普通 MISSING/FAIL。 |
| 多候选保护 | 重复同步头且不能唯一判定时为 INCONCLUSIVE。 |
| 引擎分歧 | R/S 不同为 INCONCLUSIVE，二者原始及规范输出均保留。 |
| 采集模式 | 非 RAW/抽取波形被拒绝用于正式比对并说明原因。 |
| 报告证据 | 每个输入/输出文件哈希可复算；离线报告包含门禁、参数、差异和数据来源。 |
| 向后兼容 | 既有测试全通过，旧接口行为不变。 |

### 9.3 固定测试向量

固定种子向量建议：独特同步头；遍历 `00..FF`；连续 `00`、`FF`、`55`、`AA`；固定种子伪随机 payload；末尾可选 CRC-32。同步头不应被假定“后续永不出现”，测试中必须另加一组故意包含重复同步头的数据，以验证歧义处理。CRC 只验证测试载荷，不取代逐字节比对。

---

## 10. 风险、设备待验证项与运维要求

### 10.1 风险控制

| 风险 | 控制措施 |
|---|---|
| R/S 共享配置错误而一致 | 已知向量、门禁和来源说明；一致不作为正确性证明。 |
| 屏幕抽取数据被误用 | 读取实际模式、前导码及点数；门禁失败即不作正式结论。 |
| 阈值/极性估计失败 | 输出分布和歧义比例；失败时停止，不强行解码。 |
| 波形/事件表窗口不足 | 以样点索引、时间窗口和完整帧判定；尾部截断为 INCONCLUSIVE。 |
| 对齐头重复 | 枚举全部候选；不能唯一确定则拒绝比对。 |
| 大波形读取不全 | 分块读取并校验预期长度/结束条件；不依赖一次 `read_raw()`。具体块大小以 VISA/仪器实测为准，不写死某个通用上限。 |
| 设备并发访问 | 复用同一把设备锁；禁止并发 SCPI 会话。 |
| 失败时设备状态未恢复 | `try/finally` 清理，分别记录采集失败和恢复失败。 |
| 报告篡改/路径注入 | 哈希清单、相对路径、HTML 转义、原子写入、禁止覆盖会话。 |
| 依赖/许可证增加 | 首版标准库路径；外部引擎单独可选、单独记录版本和许可证。 |

### 10.2 必须在设备实测确认后才能启用的能力

1. DHO 具体型号/固件的 RAW/WORD/数据源命令及前导码缩放、偏移、时间换算。
2. `:ACQuire:SRATe?`、存储深度、实际返回点数与数据块长度之间的对应关系。
3. 大数据 VISA 块的结束条件、终止符和超时处理。
4. `:BUS<n>:DATA?` 响应格式、RS232 一字节对应的事件行、错误状态及事件表时间覆盖范围。
5. RS232 数据触发是否可用、是否依赖 BUS 配置、触发通道设置命令及固件差异。
6. NORMal/RAW/采集类型各自语义，避免把采集类型与波形传输模式混淆。
7. D0–D15 可用条件、逻辑探头配置及对应数据格式。
8. 目标时基/数据长度下的实际采样率、存储深度和传输耗时。

每项设备结论需保存型号、固件、日期、实际命令/响应（去除敏感内容）、测试波形哈希和结果。未完成项显示 `not_verified`，不得作为验收通过条件。

---

## 11. 参考资料

- 本工程：`doc/plan.md`、`doc/plan2.md`、`doc/protocol_decoder_integration.md`。
- RIGOL DHO800/900 编程手册：`doc/DHO800900_ProgrammingGuide_EN.pdf`。具体命令和页码以该文件及目标设备固件为准。
- sigrok CLI 手册：<https://sigrok.org/doc/sigrok-cli/manual/>。
- libsigrokdecode：<https://github.com/sigrokproject/libsigrokdecode>。
- libsigrok：<https://github.com/sigrokproject/libsigrok>。
- PulseView：<https://github.com/sigrokproject/pulseview>；DSView：<https://github.com/DreamSourceLab/DSView>。
- ngscopeclient/scopehal：<https://github.com/ngscopeclient/scopehal>；Ripyl：<https://github.com/kevinpt/ripyl>。
- BusLens：<https://github.com/18971181532/buslens>；uart-decode：<https://github.com/staxs78/uart-decode>。

> 外部项目版本、功能、许可证和维护状态会变化。其清单仅供选型调研，不构成本方案的运行依赖或正确性依据。
