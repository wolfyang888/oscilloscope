# 项目长期记忆：DHO924S Remote Capture

## 项目目录（重要）

**本项目目录固定为：`D:/work/code/gitee/oscilloscope`**

- Gitee remote：`git@gitee.com:wolfyang888/oscilloscope.git`
- 会话工作区可能被配置为 `D:/work/spaces/...`，但所有项目文件操作必须以 `D:/work/code/gitee/oscilloscope` 为准。
- 执行任何读写、测试、Git 操作前先 `cd D:/work/code/gitee/oscilloscope`。

## 运行环境

- 使用本机 Python：`/d/python/python`（Python 3.12.4），已带 pytest。
- WorkBuddy 内置 Python 3.13.12 的 pip 因代理 SSL 握手失败无法联网装包；本机 `/d/python/python` 的 pip 可联网（2026-12-08 验证可下载 pyvisa-py）。
- 项目测试命令：`cd D:/work/code/gitee/oscilloscope && /d/python/python -m pytest -q`
- CLI 运行：`PYTHONPATH=src /d/python/python -m dho_capture ...`
- 修改 `src/dho_capture/server.py` 后重启控制台前，先删 `src/dho_capture/__pycache__/server.cpython-312.pyc` 或用 `python -B` 启动；实测出现过 pyc 未失效导致页面仍返回旧 HTML。
- **`-B` 只阻止写 pyc，仍会读已存在的 pyc**：新增接口后若页面/API 仍是旧的，必须杀掉全部 `dho_capture serve` 进程（可能残留多个），再删 `__pycache__` 内 server/consistency/config 等 pyc 后用 `-B` 重启。仅重启不够。

## 项目状态

- 完整计划见 `doc/plan.md`，阶段 0~13。
- 已完成：阶段 1/2（项目骨架、配置模型、PyVISA 传输层）、阶段 3 部分（零依赖 LAN Socket 通道 + 截图 CLI）、阶段 2 补充（零依赖原生 USB TMC 通道：WinUSB ctypes + USBTMC 协议）。
- Git 历史：`c759eac first commit`（用户原有，含 readme.txt）→ `31ab269` → `361230a` → `33b5175`；USB 支持改动尚未提交。
- 策略：LAN Socket 与 Windows 原生 USB TMC（WinUSB）为零依赖路径；pyVISA 为可选后端（VXI-11 / NI-VISA 场景），`auto` 优先原生 USB → PyVISA → LAN Socket。USB 需 WinUSB 驱动（Zadig）。
- 一致性验证见 `doc/plan3.md`（v3.3）。P0 步骤 8 已完成：第三方协议解析器插件体系（`decoder_api.py` 注册表 + `uart_decoder.py` 内置适配 + `decoder_service.py` 离线解析 + `examples/decoders/modbus_rtu.py` 示例）。主流程只认 `WaveformDecoder`，UART 只是第一个实现；`consistency.run_consistency()` 的旧字段逐字段不变，新增 `decoder{}` 段。当前全量 **263 passed**，分支 v2.0。

## 约定：每个修复都要进 Bug 列表

- Bug 清单文件：`doc/bug.xlsx`（工作表 `Bug列表` + `状态统计`），列 = 序号/状态/严重程度/所属模块/发现日期/Bug 现象/根本原因/处理方式。
- **每修完一个 bug 就追加一行**，不要只在 commit message 里写。
- 追加脚本：`doc/.bug.ref/add_bugs.py`（通用版，把 BUGS 列表换成本次条目即可）。它会沿用上一行样式、自动编号、并把数据校验 / 条件格式 / 自动筛选 / `状态统计` 公式的范围从旧末行扩到新末行。
- 注意：`条件格式` 的 `ConditionalFormatting` 对象以 range 为哈希键，不能直接改 `.sqref`（会 KeyError 并写出损坏文件）——必须清空 `_cf_rules` 后用 `add()` 重建；保存失败会留下零字节/残缺 xlsx，改之前先 `cp doc/bug.xlsx doc/bug.xlsx.bak`。
- `doc/.bug.ref/build.py` 是从 `.sheet-materials/20261209_162820/bugs.json` 全量重建的旧入口，该 JSON 只到 #34，**已不是数据源**；`doc/.bug.ref/` 整体在 .gitignore 里，不提交脚本。

## 硬件关键行为（实测，2026-12-11 修正）

- DHO924S USB 自锁有两种表现：`Timeout while waiting for USB TMC response`（写进去不回头）和 `USBTMC bulk write timed out`（连写都超时）。
- **`UsbTmcTransport.device_clear()` 两种都能救回来**（新句柄发 USBTMC INITIATE_CLEAR + CHECK_CLEAR_STATUS + reset_pipes，约 0.2s），不需要拔插 USB 线或断电。
- 触发源通常是 USB 上读大块二进制（`:DISPlay:DATA? PNG`）。`ScopeService.recover_if_wedged()` 在 HTTP `_guard()` 里自动兜底并重试一次；诊断接口的 `recover_count` 记录次数。
- 文件路径注意：Git Bash 的 `/tmp` 与 `D:\python` 看到的 `/tmp` 不是同一目录，脚本落盘用工作目录内相对路径。

