# -*- coding: utf-8 -*-
"""modbus_scan —— Modbus TCP 批量读取工具的核心逻辑包。

模块划分（GUI 与逻辑分离，便于单元测试与后续维护）：

- ``compat`` : pymodbus 版本适配层        [FIX-01]
- ``models`` : 设备/配置/结果数据模型与校验 [FIX-10][FIX-21]
- ``worker`` : 扫描线程、连接复用、重试     [FIX-02][FIX-03][FIX-06][FIX-07][FIX-08]
- ``export`` : CSV 导出                    [FIX-23]

修复清单见仓库根目录的 ``FIXLOG.md``，每条修复都有编号 [FIX-xx]，源码里也能搜到。
"""

__version__ = "4.0.0"
