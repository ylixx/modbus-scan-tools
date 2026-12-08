# FIXLOG.md —— 修复记录（给后续维护者 / AI 的排查手册）

> 本文件是**改动索引**：每条修复都有唯一编号 `[FIX-xx]`，源码里能直接搜到这个标记。
> 想知道"某段代码为什么这么写"，先搜标记号，再看这里对应的条目。
>
> 分析报告（问题清单原文）见 `ANALYSIS.md`（工作区根目录 `modbus-scan-tools-改进分析.md` 是同一份）。
> 测试：`python -m unittest discover -s tests -v`（不需要网络、不需要 pymodbus）。
> **当前状态：66 条测试全绿**（其中 7 条是需要 pymodbus 的真机集成测试，没装依赖时自动跳过）。
> 真机验证：pymodbus **2.5.3 / 3.8.2 / 3.16.3** 三个版本各 7/7 通过，见文末第 5 节。

---

## 0. 这次改动的结构

原来是单文件 `main.py`(557 行)。现在拆成：

```
modbus-scan-tools/
├── main.py                 # 只做 GUI 与交互（约 560 行）
├── modbus_scan/
│   ├── compat.py           # pymodbus 版本适配            [FIX-01]
│   ├── models.py           # 数据模型 / 输入校验 / 汇总     [FIX-10][FIX-21]
│   ├── worker.py           # 扫描线程 / 重试 / 错误解析     [FIX-02][FIX-03][FIX-06][FIX-07][FIX-08][FIX-16]
│   └── export.py           # CSV 导出                     [FIX-23]
├── tests/                  # 单元测试（59 条）
├── requirements.txt        # [FIX-13]
├── README.md               # [FIX-13][FIX-26]
├── FIXLOG.md               # 本文件
└── 启动.bat                 # [FIX-12]
```

**为什么拆**：原来 GUI 和协议逻辑揉在一起，无法写单元测试，改 pymodbus 版本就全盘崩。
现在协议相关的行为（兼容层、重试、错误解析、导出）都有测试覆盖，GUI 只做展示。

**日志约定**（新增，容易踩坑）：
`ScanWorker._log()` 只往队列发 `("log", msg)`；**写日志文件由界面的 `_append_log` 统一完成**
（它同时写界面日志区和 `.temp/modbus-scan.log`）。这样同一条日志在文件里只出现一次。
如果你在 worker 里改用 `logger.info()`，日志会绕过界面但仍然进文件——调试时可以用。

**队列消息协议**（`worker.py` 模块 docstring 里也有）：

```
("log",      msg)                  普通日志行
("result",   di, ci, ScanResult)   一条 (设备序号, 配置序号) 的结果
("progress", done, total)          进度
("finished",)                      一定是最后一条
```

---

## 1. P0 阻断性问题

### [FIX-01] pymodbus 版本不兼容 —— 新装环境读取全部失败

| | |
|---|---|
| **现象** | 全新机器 `pip install pymodbus` 后，每次读取都失败，错误里出现 `TypeError: read_holding_registers() takes 2 positional arguments but 3 were given` 或 `unexpected keyword argument 'slave'` |
| **根因** | 调用写死成 `client.read_holding_registers(start, count, slave=slave_id)`。pymodbus 的读接口参数名改过两次：2.x 用 `unit=`、3.0-3.9 用 `slave=`、3.10+ 用 `device_id=`；而且 3.8 起 `count` 变成 keyword-only（位置传参被拒）。最危险的是 2.x：`slave=` 被 **静默忽略**，请求发往默认从站，**不报错但数据是错的** |
| **实测依据** | 解包官方 wheel 核对签名：<br>2.5.3 `read_coils(self, address, count=1, **kwargs)` → `ModbusPDU.__init__` 取 `kwargs.get('unit')`<br>3.8.2 `read_coils(self, address, *, count=1, slave=1, ...)`<br>3.16.0 `read_coils(self, address, *, count=1, device_id=1, ...)` |
| **修复** | 新增 `modbus_scan/compat.py`：<br>· `id_kwarg_name(func)` 用 `inspect.signature` 探测真实参数名（带缓存），候选顺序 `device_id → slave_id → slave → unit`<br>· `read_payload()` **全关键字传参**（`address=` / `count=` / 探测到的 ID 参数），绕开 keyword-only 限制<br>· 导入兼容 3.x `pymodbus.client` 与 2.x `pymodbus.client.sync` |
| **验证** | `tests/test_compat.py` 用三种签名的假客户端验证参数名选择与传参；`python -m unittest tests.test_compat -v` |
| **后续排查** | 如果 pymodbus 再改参数名，只需在 `compat.ID_KWARG_CANDIDATES` 里加一个名字。换版本后读到的从站不对 → 先查这里 |

### [FIX-02] Modbus 异常提示是死代码，用户只看到原始对象串

| | |
|---|---|
| **现象** | 读取失败时日志显示 `ExceptionResponse(dev_id=1, f_code=131, exception=2)`，看不到"非法数据地址"这类中文解释 |
| **根因** | `_parse_error()` 里写 `code = rr.code`，但 pymodbus 的 `ExceptionResponse` 只有 `exception_code` / `function_code`（3.16.0 `pymodbus/pdu/exceptionresponse.py` 实测），于是每次抛 `AttributeError` 走 `except: return str(rr)`，那段异常码中文表**从来没生效过** |
| **修复** | `worker.describe_exception()`：改读 `getattr(rr, "exception_code", None)`；`function_code` 在异常响应里被 `\| 0x80`，显示前 `& 0x7F` 还原（注意别写成 `& 0x8F`，那样还是会显示成 131——这个 bug 在开发中被单测抓到过一次） |
| **验证** | `tests/test_worker.py::DescribeExceptionTests` |
| **后续排查** | 如果显示"未知异常码 0xNN"，说明设备返回了非标准异常码，查 Modbus 规范附录或设备手册 |

### [FIX-03] "停止"按钮无效，界面卡在"正在停止…"

| | |
|---|---|
| **现象** | 点停止后界面长时间停留在"正在停止…"，日志还在继续滚，最后才结束 |
| **根因** | 任务一次性全部 `submit` 进 `ThreadPoolExecutor`，`stop()` 只置一个布尔标志；`with` 块退出时 `shutdown(wait=True)` 会等**所有**任务跑完，而 `("finished",)` 在 `with` 之后才发 |
| **修复** | `worker.py`：<br>· 改用 `threading.Event`（`stop_event`）<br>· **未开始的任务**立刻返回 `cancelled` 结果（进度照常补满）<br>· **进行中的任务**读完当前这一条就退出<br>· `finished` 挪进 `finally`，保证必发且是最后一条<br>· `pool.shutdown(wait=True, cancel_futures=True)`，3.8 上自动降级 |
| **验证** | `tests/test_worker.py::test_stop_before_start_marks_cancelled`、`test_stop_during_scan_returns_quickly` |
| **已知限制** | 停止后仍需等**正在进行的那一条读取**返回（最多一个超时周期，默认 3s）。想更快就调小超时 |

### [FIX-04] 扫描中可修改配置 → 结果写进错误的列 / IndexError

| | |
|---|---|
| **现象** | 扫描过程中删掉一条配置，之后的结果错位；清空配置则静默不刷新 |
| **根因** | `ScanWorker` 持有 `self.configs` 的**引用**，而扫描期间"添加/删除/清除"按钮没有禁用。删一条后索引整体前移，`_fill_result` 把 A 配置的结果写进 B 配置的列；清空后 `self.configs[ci]` 抛 `IndexError`，又被 `except Exception: pass` 吞掉 |
| **修复** | · `_on_start` 里做快照 `self._scan_configs = list(self.configs)` / `self._scan_devices = list(devices)`，worker 与表格都只认快照<br>· `_set_scanning(True)` 期间禁用设备列表与配置编辑控件<br>· 表格刷新用 `self.table.exists(iid)` 判空，异常走 `logger.exception` 而不是静默 |
| **验证** | `tests/test_worker.py::test_worker_uses_config_snapshot` |

### [FIX-05] 重复配置产生重复表头 → Treeview 列冲突

| | |
|---|---|
| **现象** | 添加两次相同的配置（比如两条"03 起始 0 数量 1"）后，表格数据写飞/丢列 |
| **根因** | 表头用 `f"{code}-{start+j}"` 生成，重复配置会得到重复列名；`ttk.Treeview` 的 `columns` **不允许重复 ID**，第二个被静默吞掉，列数与 `values` 长度对不上 |
| **修复** | `_build_table()` 改用**唯一列 ID**（`dev`, `c0`, `c1`, …, `status`, `elapsed`, `error`），显示标题（heading）允许重复。这样重复配置天然不冲突，也不用给标题加 `#2` 后缀 |
| **验证** | `tests/test_gui_static.py`（列 ID/属性接线检查）+ 手工添加两条相同配置观察表格 |

---

## 2. P1 功能正确性 / 健壮性

### [FIX-06] 状态列被"最后完成的那条配置"覆盖
- **现象**：一台设备配了 3 个功能码，状态列只显示其中一条的结果。
- **修复**：新增 `models.aggregate_status()` / `collect_errors()` 和 `worker.ResultCollector`
  （`results[(di, ci)] -> ScanResult`），状态列按设备汇总显示 `1/2 ok | ok 1, fail 1`，
  耗时列累加，错误列去重合并。
- **验证**：`tests/test_models.py::AggregateTests`、`tests/test_export.py::test_status_aggregation_not_last_overwrite`。

### [FIX-07] 每个 (设备, 配置) 都新建 TCP 连接
- **现象**：100 设备 × 4 配置 = 400 次握手；Modbus 网关/串口服务器常限制并发连接数，容易误判"连接失败"。
- **修复**：任务单位从 (设备 × 配置) 改为**设备**，一台设备一条连接，顺序读完所有配置再 `close()`。
- **验证**：`tests/test_worker.py::test_connection_reuse`（断言 connect 只调用 1 次、close 1 次、read 3 次）。
- **注意**：并发数的语义随之变成"同时连接多少台设备"，不是"同时发起多少次读取"。

### [FIX-08] 无重试机制
- **修复**：界面新增"重试"参数（默认 1，范围 0-5）。重试语义**不是**无脑重来：
  - 协议异常（非法地址 0x02 / 非法数据值 0x03 等，`exception_code` 存在）→ **不重试**，设备已明确拒绝；
  - 超时、连接异常、IO 错误 → 重试，重试间隔 0.2s。
- **验证**：`tests/test_worker.py::test_protocol_exception_not_retried`、`test_timeout_retried`、`test_timeout_exhausted`。

### [FIX-09] 日志区无限增长导致界面卡顿
- **修复**：`_append_log()` 超过 `MAX_LOG_LINES = 2000` 行就删掉最旧的一半区间。
- **想改**：`main.py` 顶部 `MAX_LOG_LINES`。

### [FIX-10] 输入校验不足
- **现象**：端口非法被**静默丢弃**（用户不知道少了几行）；`:502` 这种空 IP 能进列表；重复设备不合并；超时/并发没有范围校验。
- **修复**：校验逻辑集中到 `models.parse_devices()` / `models.build_scan_configs()`，
  返回 `warnings` 让界面逐条提示；端口限定 1-65535，起始地址 + 数量不得越过 0xFFFF，
  从站 ID 0-255，超时 0.1-120s，并发 1-200，重试 0-5。
- **验证**：`tests/test_models.py::ParseDevicesTests` / `BuildScanConfigsTests`。

### [FIX-11] 导入设备清单只按 UTF-8 读，GBK 文件必失败
- **修复**：`_on_import()` 按 `utf-8-sig → gbk → gb18030 → latin-1` 回退读取。

### [FIX-12] `启动.bat` 硬编码了别人的 Python 绝对路径
- **现象**：`set "PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"`，换机器必挂。
- **修复**：改成 `py -3` → `python` 的查找链，找不到就提示安装；顺带检测 pymodbus 是否已安装并给出安装命令（**不自动执行 pip**，避免脚本未经授权联网装包）。

### [FIX-13] 缺 requirements.txt / README
- **修复**：新增 `requirements.txt`（`pymodbus>=3.6,<4`）与 `README.md`（安装、使用、版本要求、排障）。
- **未做**：`LICENSE` 没有加——**许可证要作者自己决定**，不要替仓库主人选。

### [FIX-14] 关窗时扫描中直接退出
- **修复**：`root.protocol("WM_DELETE_WINDOW", self._on_close)`，扫描中弹确认框，确认后 `stop()` 再销毁。

### [FIX-15] `root.state("zoomed")` 在非 Windows 抛 TclError
- **修复**：包在 `try/except tk.TclError` 里，回退 `geometry("1280x820")`。

### [FIX-16] `rr.bits` 含字节补齐位
- **现象**：读 10 个线圈可能返回 16 个 bit（按字节补齐），日志和导出语义含糊。
- **修复**：`worker.extract_values()` 统一截断到 `count`。
- **验证**：`tests/test_worker.py::ExtractValuesTests`。

### [FIX-17] 新增工程保存/加载（JSON）
- **说明**：这是新增能力，不是 bug 修复。左侧"保存工程 / 加载工程"，
  存设备列表、全部读取配置、超时/并发/重试参数，方便复用同一套点表。
- **格式**：`{"tool": "modbus-scan-tools", "version": 1, "devices_text": ..., "configs": [...], ...}`。
- **容错**：加载时单条非法配置跳过并记日志，不整体失败。

---

## 3. P2 代码质量

### [FIX-18] 代码分层 + 单元测试
见第 0 节。测试入口：`python -m unittest discover -s tests -v`。
**GUI 本身没有自动化测试**（本机无 tkinter），由 `tests/test_gui_static.py` 做 AST 级检查兜底。

### [FIX-19] 未使用的 `import sys`
已删除。建议后续跑 `ruff` 或 `pyflakes`。

### [FIX-20] `except Exception: pass` 吞异常
- **现象**：表格刷新失败、轮询异常被静默吞掉，问题无法定位。
- **修复**：改为 `logger.exception(...)`（会写进 `.temp/modbus-scan.log`）。

### [FIX-21] 魔法数字 / 读取数量上限一刀切
- **现象**：数量上限写死 125——那是**保持/输入寄存器**的限制，线圈和离散输入按规范可读 2000。
- **修复**：`models.MAX_COUNT_BY_CODE = {1: 2000, 2: 2000, 3: 125, 4: 125}`，校验按功能码区分；
  其余常量（超时/并发/地址上限等）也集中到 `models.py` 顶部。

### [FIX-22] 状态颜色被功能码配色覆盖 / 色条不对齐
- **现象**：行 tag 同时设置 `background` 和 `foreground`，状态红/绿很可能被功能码前景色盖掉；
  色条用固定像素 `place()` 拼出来，列一拖动/一滚动就错位。
- **修复**：
  1. 配色拆开——**背景只表示功能码，前景只表示状态**，两者不争同一个选项，行为确定；
  2. 色条改用 `tk.Canvas` 绘制，`scrollregion` 用各列**当前实际宽度**求和，
     `_on_xview()` 里 `xview_moveto` 与表格横向滚动联动；列宽调整后 `ButtonRelease-1` 触发重画。
- **已知限制**：拖动列宽的过程中色条不会实时跟（松手才重画）；一行混多种功能码时，行背景取最后写入的那个配置。

### [FIX-23] CSV 导出缺信息
- **现象**：原导出是从表格控件里抄显示文本，拿不到耗时/错误/时间戳。
- **修复**：改从 `ResultCollector` 的结果模型导出（`export.py`），两行表头（分组 + 地址），
  末尾附 `状态 | 耗时(ms) | 错误 | 采集时间`；编码仍为 `utf-8-sig`（Excel 不乱码）。
- **验证**：`tests/test_export.py`。

### [FIX-24] 命名 `sp_*` → `ent_*`
原命名是 Spinbox 语义但实际是 `Entry`，已统一。

### [FIX-25] 缺日志文件
新增 `.temp/modbus-scan.log`（`RotatingFileHandler`，单文件 1MB，保留 3 份）。
`.temp/` 已在 `.gitignore` 里。

### [FIX-26] 合规与安全提示
- README 增加**仅用于已授权设备**的声明；
- 默认并发数从 10 降到 5（并发过高会被目标设备拒绝连接，也降低误伤）；
- 目标数超过 50 台时弹二次确认，并提示确认已获授权。
- **刻意没做**：不提供网段自动发现 / 全网段扫描能力。设备清单必须由用户显式给出。

---

## 4. 已知限制 / 后续待办

1. **GUI 没有自动化测试**。本机（Linux 容器）无 tkinter，`main.py` 只做了 AST 级检查。
   在 Windows 上手工验证时建议覆盖：
   - 启动（含未装 pymodbus 的弹窗）
   - 添加 3 个功能码 + 2 台设备，扫描、停止、再扫描
   - 扫描中尝试点"删除选中"（应为禁用态）
   - 两条完全相同的配置（表头不应冲突）
   - 导入 GBK 的 txt / 加载保存的工程 / 导出 CSV 用 Excel 打开
2. **数据类型解析**未做：目前只显示原始 16 位寄存器值。要显示 float32/int16/字符串，
   建议加在 `models.ScanResult.raw`（已保留原始整数值）之上，不要只用 `values` 字符串。
3. **地址段扫描 / 从站 ID 自动发现**未做（属功能增强）。若要加"自动发现"，
   请务必保留 [FIX-26] 的授权确认，避免被当成网段扫描工具滥用。
4. **一行多配置时的行配色**只反映最后一个配置（见 FIX-22 已知限制）。
5. **pymodbus 版本**：`requirements.txt` 锁 `>=3.6,<4`。若要支持 2.x，
   `compat.py` 已兼容，但建议同时补 2.x 的集成测试。
6. **`启动.bat` 未在 Windows 上实测**（开发环境是 Linux）。语法是保守写法，
   如果 `where py` 分支有问题，直接改回显式 `python` 即可。

---

## 5. 验证记录

### 5.1 测试总览

```bash
# 基础套件（不需要网络、不需要 pymodbus）
python -m unittest discover -s tests -v
# -> 66 tests OK（其中 7 条集成测试因未装 pymodbus 跳过）

# 真机集成测试（需要 pymodbus）
python -m unittest tests.test_integration_pymodbus -v
```

### 5.2 [FIX-01] 跨版本真机验证（本次修复的核心）

用 `tests/modbus_stub_server.py`（自己写的最小 Modbus TCP 服务端，**直接讲线协议**，
避免用 pymodbus 服务端又引入一套版本差异）+ 真实 TCP 连接 + 真实 pymodbus 客户端验证：

| pymodbus 版本 | 探测到的参数名 | 集成测试 | 关键断言 |
|---|---|---|---|
| 2.5.3  | `unit`       | 7/7 ✅ | 从站 ID 真的出现在请求里（原代码会被静默忽略） |
| 3.8.2  | `slave`      | 7/7 ✅ | 同上 + count 关键字传参不报错 |
| 3.16.3 | `device_id`  | 7/7 ✅ | 同上 + 多配置/连接复用/异常解析 |

复现方法（`pip --target` 隔离安装，不污染环境）：

```bash
python3 -m pip install --target /tmp/site38 pymodbus==3.8.2
PYTHONPATH=/tmp/site38 python3 -m unittest tests.test_integration_pymodbus -v
```

### 5.3 测试过程中抓到的开发期 bug（留个记录）

这两处都是**新写的代码里的 bug**，被单测/集成测试抓住并已修复：

1. **异常码掩码写错**：`func & 0x8F` 应为 `func & 0x7F`。`0x8F` 把异常位 `0x80` 留着，
   界面会显示成"功能码 131"。对应测试 `test_protocol_exception_readable`。
2. **重构时丢了参数**：把状态分类提成变量时，`ScanResult(...)` 里的 `status=status`
   参数被漏掉，结果全是 `pending`。对应测试 `test_unsupported_function_code_gives_exception`。
3. **分类语义修正**（集成测试提出的产品逻辑问题）：设备明确返回异常码
   （非法功能码/非法数据地址等）应归类为 `fail`（读取失败），而不是 `error`；
   `error` 留给意外异常。

> 经验：这次如果不是先写测试再改，这三个问题都会直接跑到用户机器上。
> 后续改 `worker.py` 请先跑 `python -m unittest tests.test_worker -v`。

### 5.4 未验证项

* **GUI 行为**：开发环境是 Linux 容器，无 tkinter，界面逻辑只做了 AST 静态检查
  （`tests/test_gui_static.py`）。**上线前请在 Windows 上按第 4 节的清单手工验证**。
* **`启动.bat`**：未在 Windows 实测，语法为保守写法。
* **超大设备列表（数千台）** 的内存/耗时未压测。

---

## 6. 改代码前的检查清单（给后续 AI）

1. 改协议/版本相关 → `modbus_scan/compat.py`，跑 `python -m unittest tests.test_compat -v`
2. 改扫描/重试/停止语义 → `modbus_scan/worker.py`，跑 `tests.test_worker`
3. 改校验规则 → `modbus_scan/models.py`，跑 `tests.test_models`
4. 改导出格式 → `modbus_scan/export.py`，跑 `tests.test_export`
5. 改界面 → `main.py`，跑 `tests.test_gui_static`（抓拼写错误），**并在 Windows 上手工验证**
6. 全量回归：`python -m unittest discover -s tests -v`
7. 新增修复请同时：源码里加 `[FIX-xx]` 标记 + 在本文件登记条目
   （`tests/test_gui_static.py::test_fixlog_mentions_every_fix_tag_in_code` 会强制检查两边对得上）

---

## 7. 2026-12-08 使用体验增强（未新增 FIX 编号）

本轮按代码走查结果做了以下调整，均已补测试并全量回归：

* **扫描期间锁定更多入口**：`从文件导入 / 保存工程 / 加载工程` 及新增的配置编辑按钮
  加入 `_edit_widgets`，并在对应 callback 里二次判断 `self._scanning`。
  原来 Tk 禁用控件的 `insert/delete` 会被静默忽略，但 Python 侧的 `self.configs`
  仍会被 `_on_load_project` 改写，导致界面与内部状态脱节。
* **重试口径统一**：`compat.create_client()` 检测到 pymodbus 支持 `retries` 时显式置 0，
  取消库内部 3 次重试与工具层重试的叠加。
* **耗时累计**：`ScanWorker._read_config()` 的 `elapsed` 现在是所有尝试 + 重试间隔的总和。
* **地址口径统一**：`ScanConfig.display_addresses` 让表格列头与 CSV 第二行表头跟随
  "协议/手册"模式，和配置列表显示一致。
* **多配置配色**：同一行含多种功能码时不再用最后一条配置给整行上底色，
  改由上方的列色条标识功能码，避免误导。
* **配置管理**：新增功能码全选/全不选、配置编辑回填、上移/下移。
* **数值显示格式**：新增十进制/十六进制/有符号 16 位/32 位高低字组合，
  随工程文件一起保存；32 位格式要求读取数量为偶数。
* **自动重扫**：新增间隔与轮数（0=无限），手动停止后不再继续；每轮覆盖上一轮结果。
* **导入编码**：去掉 `latin-1` 无脑兜底，增加 UTF-16 与文本特征校验。
* **日志路径**：基于 `__file__` 的绝对路径 `.temp`，避免换工作目录后日志散落。
* **批量确认**：除设备数外，总任务数超过 200 也要求确认。
* **扫描中导出**：会提示当前是部分结果。
* **状态文案**：`1/2 ok | ok 1` 简化为 `1/2 ok`。
