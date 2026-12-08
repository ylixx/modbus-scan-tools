# -*- coding: utf-8 -*-
"""[FIX-23] CSV 导出测试。"""

import csv
import os
import tempfile
import unittest

from modbus_scan.export import build_rows, export_csv, format_timestamp
from modbus_scan.models import Device, ScanConfig, ScanResult


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.devices = [Device("192.168.1.10", 502), Device("192.168.1.11", 502)]
        self.configs = [
            ScanConfig(3, 0, 2, slave_id=1, raw_start=0, addr_mode=0),
            ScanConfig(4, 10, 1, slave_id=2, raw_start=10, addr_mode=0),
        ]
        self.results = {
            (0, 0): ScanResult(status="ok", values=["1", "2"], raw=[1, 2],
                               elapsed=0.012, timestamp=1770000000.0),
            (0, 1): ScanResult(status="ok", values=["3"], raw=[3],
                               elapsed=0.034, timestamp=1770000001.0),
            (1, 0): ScanResult(status="timeout", values=[], error="超时: timed out",
                               elapsed=3.0, timestamp=1770000002.0),
            (1, 1): ScanResult(status="fail", values=[], error="02 非法数据地址 (功能码 04)",
                               elapsed=0.01, timestamp=1770000003.0),
        }

    def test_rows_shape(self):
        rows = build_rows(self.devices, self.configs, self.results)
        # 2 行表头 + 2 行数据
        self.assertEqual(len(rows), 4)
        header1, header2 = rows[0], rows[1]
        # 列数：设备 + 2 + 1 个数据列 + 4 列元信息
        self.assertEqual(len(header1), 1 + 3 + 4)
        self.assertEqual(len(header2), len(header1))
        for row in rows:
            self.assertEqual(len(row), len(header1), "每行列数必须一致")

    def test_header_structure(self):
        rows = build_rows(self.devices, self.configs, self.results)
        header1, header2 = rows[0], rows[1]
        self.assertEqual(header1[0], "设备")
        self.assertEqual(header1[1], "03 保持寄存器 从站1")   # 分组名只在组首
        self.assertEqual(header1[2], "")
        self.assertEqual(header1[3], "04 输入寄存器 从站2")
        self.assertEqual(header2[1], "0")     # 协议地址
        self.assertEqual(header2[2], "1")
        self.assertEqual(header2[3], "10")
        self.assertEqual(header1[-4:], ["状态", "耗时(ms)", "错误", "采集时间"])

    def test_values_in_right_cells(self):
        rows = build_rows(self.devices, self.configs, self.results)
        row0 = rows[2]
        self.assertEqual(row0[0], "192.168.1.10:502")
        self.assertEqual(row0[1:4], ["1", "2", "3"])
        self.assertIn("ok 2/2", row0[-4])
        self.assertIn("46.0", row0[-3])       # 12ms + 34ms
        self.assertEqual(row0[-2], "")        # 无错误

    def test_errors_and_missing_values(self):
        rows = build_rows(self.devices, self.configs, self.results)
        row1 = rows[3]
        self.assertEqual(row1[1:4], ["", "", ""])   # 失败的读取没有值
        self.assertIn("超时", row1[-2])
        self.assertIn("非法数据地址", row1[-2])

    def test_status_aggregation_not_last_overwrite(self):
        """[FIX-06] 多配置时状态要汇总，不能只显示最后一条。

        这台设备的两条结果是 timeout + fail（最后一条是 fail），汇总必须
        同时体现两者，而不是只显示最后那条。"""
        rows = build_rows(self.devices, self.configs, self.results)
        status = rows[3][-4]
        self.assertIn("timeout 1", status)
        self.assertIn("fail 1", status)
        self.assertIn("0/2 ok", status)
        # 对照组：全部成功的那台
        self.assertIn("ok 2/2", rows[2][-4])

    def test_timestamp_formatted(self):
        rows = build_rows(self.devices, self.configs, self.results)
        self.assertEqual(rows[2][-1], format_timestamp(1770000001.0))
        self.assertEqual(format_timestamp(0), "")

    def test_export_writes_file(self):
        fd, path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        try:
            export_csv(path, self.devices, self.configs, self.results)
            with open(path, "r", encoding="utf-8-sig") as handle:
                parsed = list(csv.reader(handle))
            self.assertEqual(parsed[0][0], "设备")
            self.assertEqual(len(parsed), 4)
            self.assertEqual(parsed[2][1], "1")
        finally:
            os.remove(path)

    def test_partial_results_uneven_columns(self):
        """结果缺失时不能崩，空位留空。"""
        rows = build_rows(self.devices, self.configs, {})
        self.assertEqual(rows[2][1:4], ["", "", ""])
        self.assertEqual(len(rows[2]), len(rows[0]))


if __name__ == "__main__":
    unittest.main()
