# -*- coding: utf-8 -*-
"""
数据模型与输入校验  [FIX-10][FIX-21]
===================================

把"解析设备列表 / 校验读取配置 / 结果汇总"从 GUI 里抽出来，变成纯函数，
这样可以用单元测试覆盖（见 ``tests/test_models.py``），GUI 只负责收集输入。

修复点
------
[FIX-10] 原实现校验不足：
    - 端口没有 0-65535 校验，非法端口被**静默丢弃**（``continue``），用户不知道丢了几行；
    - IP 为空（例如输入 ``:502``）也能进列表；
    - 重复设备不合并；
    - 超时/并发数没有范围校验。
    现在 :func:`parse_devices` 返回 ``(devices, warnings)``，把每一行的处理结果讲清楚。

[FIX-21] 原实现把读取数量上限写死成 125。125 是**保持/输入寄存器**的限制，
    线圈和离散输入按 Modbus 规范可以一次读 2000 个。现在按功能码区分
    （:data:`MAX_COUNT_BY_CODE`），同时补上 ``起始地址 + 数量`` 不得越过 0xFFFF 的校验。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# 常量表  [FIX-21]
# --------------------------------------------------------------------------
#: 功能码 -> 显示名
CODE_NAMES: Dict[int, str] = {
    1: "01 线圈",
    2: "02 离散输入",
    3: "03 保持寄存器",
    4: "04 输入寄存器",
}

#: 功能码 -> 单次读取数量上限（Modbus 规范）
MAX_COUNT_BY_CODE: Dict[int, int] = {
    1: 2000,  # Read Coils
    2: 2000,  # Read Discrete Inputs
    3: 125,   # Read Holding Registers
    4: 125,   # Read Input Registers
}

MAX_ADDRESS = 0xFFFF          # 逻辑地址上限（0..65535）
DEFAULT_PORT = 502
MIN_SLAVE_ID = 0              # 0 = 广播（部分设备用 0 作为默认从站）
MAX_SLAVE_ID = 255

MIN_TIMEOUT = 0.1             # 秒
MAX_TIMEOUT = 120.0
MIN_WORKERS = 1
MAX_WORKERS = 200             # 并发过高会被目标设备拒绝连接
MAX_RETRIES = 5

DEFAULT_PORT_STR = str(DEFAULT_PORT)

_ADDR_MODE_LABELS = {0: "协议", 1: "手册"}

#: 寄存器值显示格式。dec/hex/signed16 按 16 位寄存器逐个显示；
#: u32_hi/u32_lo 把相邻两个寄存器合成 32 位无符号整数。
VALUE_FORMATS = ("dec", "hex", "signed16", "u32_hi", "u32_lo")
VALUE_FORMAT_LABELS = {
    "dec": "十进制(16位)",
    "hex": "十六进制(16位)",
    "signed16": "有符号(16位)",
    "u32_hi": "32位 高字在前",
    "u32_lo": "32位 低字在前",
}
_U32_FORMATS = ("u32_hi", "u32_lo")


# --------------------------------------------------------------------------
# 数据模型
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Device:
    """一台目标设备。``ip`` 允许是主机名（现场设备有时有域名）。"""
    ip: str
    port: int = DEFAULT_PORT

    @property
    def label(self) -> str:
        return f"{self.ip}:{self.port}"


@dataclass(frozen=True)
class ScanConfig:
    """一条读取配置。``start`` 永远是协议地址（0-based）。"""
    code: int
    start: int
    count: int
    slave_id: int = 1
    raw_start: Optional[int] = None   # 用户输入的原始地址（用于显示）
    addr_mode: int = 0                # 0=协议(0-based) 1=手册(1-based)
    value_format: str = "dec"         # 寄存器值显示格式，见 VALUE_FORMATS

    @property
    def code_name(self) -> str:
        return CODE_NAMES.get(self.code, str(self.code))

    @property
    def mode_label(self) -> str:
        return _ADDR_MODE_LABELS.get(self.addr_mode, "协议")

    @property
    def display_start(self) -> int:
        """界面上显示的起始地址（保持用户输入的口径）。"""
        return self.raw_start if self.raw_start is not None else self.start

    @property
    def group_label(self) -> str:
        """CSV 表头分组名 / 色条图例名。"""
        return f"{self.code_name} 从站{self.slave_id}"

    @property
    def list_label(self) -> str:
        """左侧配置列表里的一行文字。"""
        return (
            f"{self.code_name} | 起始 {self.display_start}({self.mode_label}) "
            f"| 从站{self.slave_id} | {self.count} 个"
        )

    @property
    def display_addresses(self) -> List[int]:
        """表头/CSV 使用的地址口径：跟用户在配置列表里看到的一致。"""
        base = self.display_start if self.addr_mode == 1 else self.start
        return [base + j for j in range(self.count)]

    @property
    def column_labels(self) -> List[str]:
        """该配置展开成 ``count`` 列时的表头文字。"""
        return [f"{self.code:02d}-{addr}" for addr in self.display_addresses]


@dataclass
class ScanResult:
    """一次 (设备, 配置) 读取的结果。"""
    status: str = "pending"      # ok / fail / timeout / error / cancelled
    elapsed: float = 0.0         # 秒
    values: List[str] = field(default_factory=list)    # 显示用
    raw: List[int] = field(default_factory=list)       # 原始数值（寄存器值 / 0|1）
    error: str = ""
    timestamp: float = 0.0       # time.time()，用于导出时间戳
    attempts: int = 0

    @property
    def ok(self) -> bool:
        return self.status == "ok"


# --------------------------------------------------------------------------
# 设备列表解析  [FIX-10]
# --------------------------------------------------------------------------
def parse_devices(text: str) -> Tuple[List[Device], List[str]]:
    """解析设备列表文本 -> ``(devices, warnings)``。

    规则：逗号或换行分隔；``ip:port`` 或 ``ip``（默认 502）；
    端口必须是 1-65535 的整数；空 token 忽略；完全重复的条目合并；
    非法条目**不再静默丢弃**，而是写进 warnings 交由界面提示。
    """
    devices: List[Device] = []
    warnings: List[str] = []
    seen = set()
    for lineno, token in enumerate(text.replace(",", "\n").splitlines(), start=1):
        token = token.strip()
        if not token:
            continue
        host, port = token, DEFAULT_PORT
        if ":" in token:
            host, _, port_text = token.rpartition(":")
            host = host.strip()
            port_text = port_text.strip()
            if not port_text.isdigit():
                warnings.append(f"第 {lineno} 行「{token}」：端口「{port_text}」不是数字，已跳过")
                continue
            port = int(port_text)
            if not (1 <= port <= 65535):
                warnings.append(f"第 {lineno} 行「{token}」：端口 {port} 超出 1-65535，已跳过")
                continue
        if not host:
            warnings.append(f"第 {lineno} 行「{token}」：IP/主机名为空，已跳过")
            continue
        if any(ch.isspace() for ch in host):
            warnings.append(f"第 {lineno} 行「{token}」：IP/主机名含空白字符，已跳过")
            continue
        device = Device(ip=host, port=port)
        if device in seen:
            warnings.append(f"第 {lineno} 行「{token}」：与前面重复，已合并")
            continue
        seen.add(device)
        devices.append(device)
    return devices, warnings


# --------------------------------------------------------------------------
# 读取配置校验  [FIX-10][FIX-21]
# --------------------------------------------------------------------------
def build_scan_configs(
    codes: Sequence[int],
    raw_start: int,
    count: int,
    slave_id: int,
    addr_mode: int = 0,
    value_format: str = "dec",
) -> Tuple[List[ScanConfig], List[str]]:
    """按界面输入构造一批读取配置。

    :returns: ``(configs, warnings)``，出错时抛 :class:`ValueError`（中文提示，
              GUI 直接把这个信息弹给用户）。
    """
    if not codes:
        raise ValueError("请至少勾选一个功能码")
    for code in codes:
        if code not in CODE_NAMES:
            raise ValueError(f"不支持的功能码: {code}")

    # 地址口径换算：手册地址(1-based) -> 协议地址(0-based)
    if addr_mode == 1:
        if raw_start < 1:
            raise ValueError("手册地址不能小于 1")
        start = raw_start - 1
    elif addr_mode == 0:
        if raw_start < 0:
            raise ValueError("协议地址不能小于 0")
        start = raw_start
    else:
        raise ValueError(f"未知的地址模式: {addr_mode}")

    if not isinstance(count, int) or isinstance(count, bool):
        raise ValueError("读取数量必须是整数")
    if not isinstance(slave_id, int) or isinstance(slave_id, bool):
        raise ValueError("从站ID必须是整数")
    if not (MIN_SLAVE_ID <= slave_id <= MAX_SLAVE_ID):
        raise ValueError(f"从站ID必须是 {MIN_SLAVE_ID}-{MAX_SLAVE_ID} 的数字")

    if value_format not in VALUE_FORMATS:
        raise ValueError(f"未知的显示格式: {value_format}")
    if count < 1:
        raise ValueError("读取数量必须大于 0")
    if value_format in _U32_FORMATS and count % 2 != 0:
        raise ValueError("32 位显示时读取数量必须是偶数（两个寄存器合成一个值）")

    warnings: List[str] = []
    configs: List[ScanConfig] = []
    for code in codes:
        limit = MAX_COUNT_BY_CODE[code]
        if count > limit:
            # [FIX-21] 上限按功能码区分，不再一刀切 125
            raise ValueError(
                f"「{CODE_NAMES[code]}」单次读取数量不能超过 {limit}（当前 {count}）"
            )
        if start + count - 1 > MAX_ADDRESS:
            raise ValueError(
                f"「{CODE_NAMES[code]}」起始地址 {start} + 数量 {count} 超出地址范围 0-{MAX_ADDRESS}"
            )
        configs.append(
            ScanConfig(
                code=code,
                start=start,
                count=count,
                slave_id=slave_id,
                raw_start=raw_start,
                addr_mode=addr_mode,
                value_format=value_format,
            )
        )
    if len(set(configs)) != len(configs):
        warnings.append("存在完全相同的重复配置，表头会自动加序号区分")
    return configs, warnings


# --------------------------------------------------------------------------
# 结果汇总  [FIX-06]
# --------------------------------------------------------------------------
_STATUS_ORDER = ("ok", "fail", "timeout", "error", "cancelled")


def aggregate_status(results: Sequence[ScanResult]) -> str:
    """把一台设备的多条结果汇总成一句状态文字。

    原实现的"状态"列会被**最后完成**的那条配置覆盖，多配置时看不出整体情况。
    """
    if not results:
        return ""
    done = [r for r in results if r.status != "pending"]
    if not done:
        return ""
    ok_count = sum(1 for r in done if r.ok)
    if ok_count == len(results):
        return f"ok {len(results)}/{len(results)}"
    # "ok n" 已经放在前缀里，明细里不再重复列出 ok
    parts = []
    for status in _STATUS_ORDER:
        if status == "ok":
            continue
        n = sum(1 for r in done if r.status == status)
        if n:
            parts.append(f"{status} {n}")
    prefix = f"{ok_count}/{len(results)} ok"
    return prefix + (" | " + ", ".join(parts) if parts else "")


def collect_errors(results: Sequence[ScanResult], max_items: int = 3) -> str:
    """收集去重后的错误信息，超出 ``max_items`` 条用 ``…`` 省略。"""
    errors: List[str] = []
    for r in results:
        if r.error and r.error not in errors:
            errors.append(r.error)
    if len(errors) > max_items:
        head = errors[:max_items]
        head.append(f"…共 {len(errors)} 条")
        errors = head
    return " / ".join(errors)


def total_elapsed(results: Sequence[ScanResult]) -> float:
    return sum(r.elapsed for r in results)
