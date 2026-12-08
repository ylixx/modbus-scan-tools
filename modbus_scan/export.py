# -*- coding: utf-8 -*-
"""
CSV 导出  [FIX-23]
==================

原实现的导出是**从表格控件里读显示文本**再写出来，因此拿不到耗时、错误原因、
采集时间，多配置时的状态也被"最后完成的那条"覆盖。

现在改成从 :class:`~modbus_scan.worker.ResultCollector` 的结果模型导出，
每台设备一行，末尾附上 4 列元信息：状态汇总 / 耗时(ms) / 错误 / 采集时间。

CSV 结构（前两行是表头，方便 Excel 直接看）::

    设备 | 03 保持寄存器 从站1 |            | 04 输入寄存器 从站2 |            | 状态 | 耗时(ms) | 错误 | 采集时间
    设备 | 0                  | 1          | 0                  |            |      |          |      |
    192.168.1.10:502 | 123 | 456 | 789 | | ok 2/2 | 12.3 | | 2026-12-08 20:44:01

编码用 ``utf-8-sig``：Excel 双击打开中文不乱码。
"""

from __future__ import annotations

import csv
import time
from typing import Dict, List, Optional, Sequence, Tuple

from .models import ScanConfig, ScanResult

META_HEADERS = ["状态", "耗时(ms)", "错误", "采集时间"]


def format_timestamp(ts: float) -> str:
    """时间戳 -> ``YYYY-MM-DD HH:MM:SS``；0/空 返回空串。"""
    if not ts:
        return ""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def build_rows(
    devices: Sequence,
    configs: Sequence[ScanConfig],
    results: Dict[Tuple[int, int], ScanResult],
    status_of=None,
    errors_of=None,
    elapsed_of=None,
) -> List[List[str]]:
    """构造 CSV 的二维表（纯函数，方便单测）。

    ``status_of / errors_of / elapsed_of`` 是 ``(di) -> str/float`` 形式的汇总函数，
    默认按 :mod:`modbus_scan.models` 的规则汇总。
    """
    from .models import aggregate_status, collect_errors, total_elapsed

    status_of = status_of or (
        lambda di: aggregate_status([results.get((di, ci), ScanResult()) for ci in range(len(configs))])
    )
    errors_of = errors_of or (
        lambda di: collect_errors([results.get((di, ci), ScanResult()) for ci in range(len(configs))])
    )
    elapsed_of = elapsed_of or (
        lambda di: total_elapsed([results.get((di, ci), ScanResult()) for ci in range(len(configs))])
    )

    # 第一行：分组表头
    header1: List[str] = ["设备"]
    for cfg in configs:
        header1.append(cfg.group_label)
        header1.extend([""] * (cfg.count - 1))
    header1.extend(META_HEADERS)

    # 第二行：地址表头
    header2: List[str] = ["设备"]
    for cfg in configs:
        header2.extend(str(cfg.start + j) for j in range(cfg.count))
    header2.extend([""] * len(META_HEADERS))

    rows: List[List[str]] = [header1, header2]
    for di, device in enumerate(devices):
        row: List[str] = [device.label]
        for ci, cfg in enumerate(configs):
            result = results.get((di, ci))
            values: List[str] = list(result.values) if result else []
            for j in range(cfg.count):
                row.append(values[j] if j < len(values) else "")
        elapsed = elapsed_of(di)
        row.append(status_of(di))
        row.append(f"{elapsed * 1000:.1f}" if elapsed else "0.0")
        row.append(errors_of(di))
        # 采集时间取该设备最后一条结果的时间戳
        stamps = [
            results[(di, ci)].timestamp
            for ci in range(len(configs))
            if (di, ci) in results and results[(di, ci)].timestamp
        ]
        row.append(format_timestamp(max(stamps)) if stamps else "")
        rows.append(row)
    return rows


def export_csv(
    path: str,
    devices: Sequence,
    configs: Sequence[ScanConfig],
    results: Dict[Tuple[int, int], ScanResult],
    status_of=None,
    errors_of=None,
    elapsed_of=None,
) -> str:
    """写 CSV 文件，返回写入路径。"""
    rows = build_rows(
        devices,
        configs,
        results,
        status_of=status_of,
        errors_of=errors_of,
        elapsed_of=elapsed_of,
    )
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerows(rows)
    return path
