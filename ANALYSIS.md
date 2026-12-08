# modbus-scan-tools 改进分析报告

> **📌 状态：文中列出的问题已逐条修复完毕**（2026-12-08）。
> 修复详情、代码位置、验证方法见仓库内 `modbus-scan-tools/FIXLOG.md`，
> 每条修复在源码里都有 `[FIX-xx]` 标记可搜索。本文件保留作为“问题清单原文”。

- 分析对象：<https://github.com/ylixx/modbus-scan-tools.git>（最新 commit `e085237`）
- 代码规模：`main.py` 557 行 + `启动.bat` + `.gitignore`，无 README / LICENSE / requirements.txt / 测试
- 工具定位：Windows 下的 Modbus TCP 批量读取工具（tkinter GUI，多功能码、多设备并发、CSV 导出）
- 核对方式：完整通读源码 + 解包 pymodbus 2.5.3 / 3.8.2 / 3.16.0 三个 wheel 比对实际函数签名

---

## 一、总体评价

工程骨架思路是对的：GUI 与后台线程用 `Queue` 解耦（Tk 只在主线程更新界面）、
`ThreadPoolExecutor` 并发、CSV 用 `utf-8-sig`（Excel 打开不乱码）、支持协议/手册地址偏移、
从站 ID 按配置区分——这些都值得肯定。

但**当前代码在"全新安装"的环境下基本无法工作**（详见 P0-1），另外有若干会导致
结果错乱或界面卡死的确定性 Bug。建议先修 P0，再做工程化。

---

## 二、P0：阻断性问题（必须先修）

### P0-1 【致命】与当前 pymodbus API 不兼容，新装环境全部读取失败

源码调用方式（`_read_one`）：

```python
rr = client.read_holding_registers(start, count, slave=slave_id)
```

实测各版本签名（从官方 wheel 中提取）：

| pymodbus 版本 | `read_coils` 签名 | 现有调用结果 |
|---|---|---|
| 2.5.3（`client.sync` 兜底路径） | `read_coils(self, address, count=1, **kwargs)`，参数名为 `unit` | `slave=` 被 **静默忽略**，读成默认从站 → **数据错乱且无报错** |
| 3.8.2 | `read_coils(self, address, *, count=1, slave=1, ...)` | `count` 为 **keyword-only** → `TypeError: takes 2 positional arguments but 3 were given` |
| 3.10.0+（3.16.0 实测） | `read_coils(self, address, *, count=1, device_id=1, ...)` | `slave=` **已被移除**（3.10 起改为 `device_id=`）→ `TypeError` |

也就是说：`pip install pymodbus`（现在会装 3.16.x）后，**每一次读取都会抛 TypeError**，
被 `except Exception` 捕获后显示成 `fail / TypeError: ...`，工具看起来"什么都读不到"。
而 2.x 兜底分支更危险——不报错，但读的是错的从站。

另：3.8.0 起 `ModbusTcpClient` 参数已强制 keyword-only，`ModbusTcpClient(ip, port=port, timeout=...)`
恰好因为 `host` 仍可位置传参而侥幸可用，属于踩在悬崖边，应一并规范化。

**建议修法**（兼容 2.x / 3.0-3.9 / 3.10+，同时固定语义）：

```python
import inspect

_ID_KW = None
def _id_kwarg(func):
    params = inspect.signature(func).parameters
    for name in ("device_id", "slave", "slave"):
        if name in params:
            return name
    return "unit"

# 统一读取入口
def _do_read(client, code, start, count, slave_id):
    fn = {1: client.read_coils, 2: client.read_discrete_inputs,
          3: client.read_holding_registers, 4: client.read_input_registers}[code]
    kw = {"count": count, _id_kwarg(fn): slave_id}
    return fn(start, **kw)
```

同时建议补 `requirements.txt` 并锁定主版本，避免下次再被上游 API 变更打断：

```
pymodbus>=3.6,<4
```

并在启动时做一次**自检读取/版本探测**，不兼容直接弹窗提示版本要求，而不是静默全红。

### P0-2 `_parse_error()` 的友好错误提示是死代码

```python
code = rr.code        # AttributeError！
```

pymodbus 的 `ExceptionResponse` 只有 `function_code` 和 `exception_code`，没有 `code` 属性
（3.16.0 `pymodbus/pdu/exceptionresponse.py` 实测）。于是每次都走 `except: return str(rr)`，
那段"01 非法功能码 / 02 非法数据地址……"的中文解释**从来不会显示**，用户只看到
`ExceptionResponse(dev_id=1, f_code=131, exception=2)` 这类原始串。

**修法**：

```python
def _parse_error(self, rr):
    code = getattr(rr, "exception_code", None)      # 原来这里写的是 rr.code
    func = getattr(rr, "function_code", None) & 0x8F  # 去掉 0x80 异常位
    meaning = EXCEPTION_MEANINGS.get(code, f"未知异常码 {code}")
    return f"{meaning} (功能码{func:02d})"
```

注意 `function_code` 在异常响应里已被 `| 0x80`，直接显示会变成"功能码131"，需掩码。

### P0-3 "停止"按钮不生效，界面会卡在"正在停止…"

`ScanWorker.run()` 在 `with ThreadPoolExecutor(...)` 里一次性 submit 了**全部**任务，
`stop()` 只是把 `_stop=True`，主循环 `break` 后：

- `with` 退出时 `shutdown(wait=True)` 会**等所有已提交任务跑完**（每个任务还有 3s 超时的连接尝试）；
- `("finished",)` 在 `with` 之后才 put，所以"完成"信号被无限延后；
- 用户点停止后界面长时间保持"正在停止…"，且期间仍在往队列里塞日志。

**修法**：改用 `threading.Event` 控制；停止时 `pool.shutdown(wait=False, cancel_futures=True)`
（Python 3.9+，可取消尚未开始的任务），并在 `_read_one` 开头检查事件提前返回；
`finished` 用 `try/finally` 保证必发。

### P0-4 扫描过程中可修改配置 → 列错位 / 潜在 IndexError

扫描时"添加 / 删除选中 / 清除全部"三个按钮**没有禁用**，而 `ScanWorker` 持有的是
`self.configs` 的**引用**。用户中途删一条配置：

- `self.configs[ci]` 索引整体前移 → `_fill_result` 把 A 配置的结果写进 B 配置的列（**结果错乱**）；
- `configs` 被清空时 `self.configs[ci]` 抛 IndexError（被 `except Exception: pass` 吞掉）。

**修法**：`_on_start` 时做一次**深拷贝快照** `configs = list(self.configs)` 传给 worker，
并在扫描期间禁用配置编辑按钮（或至少让 `_fill_result` 使用快照）。

### P0-5 重复配置会产生重复表头 → tkinter 列冲突

`headers` 由每个配置的 `f"{code}-{start+j}"` 拼成。若用户添加两次同样的
"03 保持 | 起始 0 | 1 个"，就会出现两个 `03-0` 列名；`ttk.Treeview` 的 columns **不允许重复**
（第二个会静默覆盖第一个），导致列数与 `row_vals` 长度不匹配、数据写飞。

**修法**：表头加配置序号去重（如 `03-0 #1` / `03-0 #2`），或在 `_on_add_config` 时拒绝完全重复的配置。

---

## 三、P1：功能正确性 / 健壮性

| # | 问题 | 影响 | 建议 |
|---|---|---|---|
| P1-1 | "状态"列被**最后完成**的配置覆盖 | 一个设备配了 3 个功能码时，状态列只反映其中一条 | 汇总为 `2 ok / 1 fail`，或每个配置独立一列 |
| P1-2 | 每个任务新建 TCP 连接（设备数 × 配置数 次握手） | 100 设备 × 4 配置 = 400 次建连；Modbus 网关常限制并发连接数，容易误判"连接失败" | 以**设备**为任务单位，一台设备复用一条连接顺序读完所有配置 |
| P1-3 | 无重试机制 | 现场总线偶发丢包很常见，一次超时就标红 | 增加"重试次数"参数（默认 1~2 次） |
| P1-4 | 日志无限增长 | 上千任务 × 3 行日志，`tk.Text` 持续插入会明显卡顿 | 限制保留最近 N 行（如 2000）；增加"简洁模式"只记失败 |
| P1-5 | 输入校验不足 | 端口无 0–65535 校验、非法 IP/`":502"` 空 IP 直接进列表、并发数无上限（填 10000 会炸线程）、超时可填 0/负数 | 统一 `_validate()`；并发限 1–200；重复设备去重 |
| P1-6 | `_on_import` 只按 UTF-8 读 | 中文 Windows 上 GBK/GB2312 编码的设备清单必失败 | `utf-8` 失败后回退 `gbk` |
| P1-7 | `启动.bat` 硬编码 `C:\Users\Administrator\...\Python312\python.exe` | 换任何一台机器都起不来（这还是别人的绝对路径） | 回退链：`py -3` → `python` → 找不到再提示；或提供 `requirements.txt` + venv |
| P1-8 | 缺 `requirements.txt` / `README.md` / `LICENSE` | 无法复现环境、无法分发、协议条款不明 | 补齐三件套；README 写清用途、安装、pymodbus 版本要求 |
| P1-9 | 关窗时扫描中直接退出 | daemon 线程被杀，连接/半截结果丢失，无提示 | `WM_DELETE_WINDOW` 拦截并确认，先 `stop()` 再销毁 |
| P1-10 | `root.state("zoomed")` 非 Windows 抛 `TclError` | 跨平台直接启动失败 | `try/except tk.TclError`，回退 `geometry("1280x800")` |
| P1-11 | `rr.bits` 含字节补齐位 | `count=10` 时 pymodbus 可能返回 16 个 bit，日志/导出语义含糊 | 统一 `values = rr.bits[:count]` |
| P1-12 | 无设备/配置持久化 | 每次启动重填 | 加"保存/加载工程（JSON）" |

---

## 四、P2：代码质量与可维护性

1. **单文件 557 行，无分层**。建议拆为：
   ```
   modbus_scan/
     __init__.py
     compat.py     # pymodbus 版本适配（P0-1）
     models.py     # Device / ScanConfig / ScanResult 数据类
     worker.py     # ScanWorker、并发与重试
     export.py     # CSV/Excel 导出
     gui/          # MainWindow 及各面板
   main.py         # 入口
   ```
   这样 worker/compat/export 才能写单元测试（目前 **0 测试**）。

2. **未使用导入**：`import sys` 从未使用（已验证）。同理建议跑一次 `ruff`/`pyflakes`。

3. **`except Exception: pass` 吞异常**（`_poll_results`、`_fill_result`）：
   真 bug 被静默掩盖，P0-4 的 IndexError 就是这么被吞掉的。至少 `logging.exception` 落盘。

4. **魔法数字硬编码**：列宽 `65`、设备列 `140`、状态列 `70`、超时 `3`、并发 `10`、
   数量上限 `125`（线圈/离散输入 Modbus 上限其实是 **2000**，125 是保持寄存器的限制，
   当前统一限制偏保守）→ 收敛为常量表并按功能码区分上限。

5. **状态颜色可能不生效**：`tags=(str(code), status)` 里功能码 tag 同时设置了
   `background` 和 `foreground`，与状态 tag 的 `foreground` 冲突时按 tag 顺序取值，
   红/绿状态色很可能被功能码色盖掉。建议：状态色单独放"状态"列，或把状态 tag 排在前面。

6. **CSV 导出细节**：`header2` 重复写 "设备/状态"；缺**采集时间戳、耗时(ms)、错误原因、
   多配置的分区合并表头**。建议导出三段式：配置清单 + 明细 + 失败汇总。

7. **命名与文案**：`sp_start`/`sp_count` 是 `Entry` 却用 `sp_`（Spinbox）前缀；
   "扫描"与"批量读取"混用（项目名叫 scan-tools，但实际只做读取）。

8. **缺少日志文件**：`.temp/run_err.log` 只捕获 stderr，GUI 日志不落盘。
   建议 `logging` + `TimedRotatingFileHandler`，方便现场问题回溯。

---

## 五、功能增强方向（对应 "scan-tools" 的名字）

当前严格说是"批量读取工具"，离 "scan tools" 还有距离。可考虑：

1. **地址段扫描**：给定区间 + 步长，自动找出有效寄存器区（跳过异常码 02），
   生成地址映射表——这对拿到陌生设备时最有用。
2. **从站 ID / Unit ID 自动发现**：1–247 轮询探测。
3. **数据类型解析**：raw 16 位寄存器 → int16 / uint16 / float32（ABCD/DCBA 等 4 种字节序）/
   long / 字符串，是现场调试的刚需。
4. **写入功能**（05/06/15/16），但必须带**二次确认 + 危险地址警示**（写错可能停机）。
5. **Modbus RTU over TCP / Modbus UDP** 支持（pymodbus 都支持，只需 framer 参数）。
6. **实时轮询/监控模式**：定时刷新关注的寄存器并画趋势，便于观察波动。
7. **导出 Excel（.xlsx）** 与导出时保留配色。

---

## 六、合规与安全提示（重要）

这是一个面向**网络上其他主机**的批量采集工具。建议：

1. README 明确声明**仅用于你拥有或已获授权的设备**，禁止用于未授权探测；
2. 默认并发数从 10 调低（如 5），并在 UI 上提示"过高的并发可能导致目标设备拒绝连接"；
3. 增加目标网段提示/确认框，避免误把 `10.0.0.0/8` 整段粘进设备列表就开扫；
4. 不要加入任何"自动发现网段/网段扫描"式的全网段探测能力（避免被滥用），
   设备清单应显式由用户给出。

---

## 七、建议的落地顺序

| 优先级 | 动作 | 预估工作量 |
|---|---|---|
| 1 | P0-1 pymodbus 兼容层 + requirements.txt | 0.5 天 |
| 2 | P0-2 错误码解析修复 | 0.2 天 |
| 3 | P0-3 停止逻辑、P0-4 配置快照、P0-5 表头去重 | 0.5 天 |
| 4 | P1-2 连接复用 + P1-3 重试（现场稳定性关键） | 1 天 |
| 5 | P1-6/7/8/9/10 工程化（编码回退、启动脚本、README、关窗处理、跨平台） | 0.5 天 |
| 6 | 代码分层 + 针对 compat/worker/export 的单元测试 + ruff | 1 天 |
| 7 | 功能增强（地址扫描、数据类型解析、RTU over TCP…） | 按需 |

总计约 **3–4 人天** 可把项目从"能跑在作者本机"提升到"可分发、可维护、现场可靠"。
