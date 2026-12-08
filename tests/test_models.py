# -*- coding: utf-8 -*-
"""[FIX-10][FIX-21] 设备解析 / 配置校验 / 结果汇总测试。"""

import unittest

from modbus_scan.models import (
    MAX_COUNT_BY_CODE,
    Device,
    ScanResult,
    aggregate_status,
    build_scan_configs,
    collect_errors,
    parse_devices,
)


class ParseDevicesTests(unittest.TestCase):
    def test_basic_split(self):
        devices, warnings = parse_devices("192.168.1.10\n192.168.1.11:503, 10.0.0.1")
        self.assertEqual(
            devices,
            [Device("192.168.1.10", 502), Device("192.168.1.11", 503), Device("10.0.0.1", 502)],
        )
        self.assertEqual(warnings, [])

    def test_invalid_port_warns_not_silent(self):
        """原实现会静默丢弃非法端口（FIX-10）。"""
        devices, warnings = parse_devices("192.168.1.10:abc\n192.168.1.11:70000")
        self.assertEqual(devices, [])
        self.assertEqual(len(warnings), 2)

    def test_empty_host_rejected(self):
        devices, warnings = parse_devices(":502")
        self.assertEqual(devices, [])
        self.assertEqual(len(warnings), 1)

    def test_duplicate_merged(self):
        devices, warnings = parse_devices("192.168.1.10\n192.168.1.10:502")
        self.assertEqual(devices, [Device("192.168.1.10", 502)])
        self.assertEqual(len(warnings), 1)
        self.assertIn("重复", warnings[0])

    def test_hostname_allowed(self):
        devices, _ = parse_devices("plc-line-1")
        self.assertEqual(devices[0].ip, "plc-line-1")

    def test_label(self):
        self.assertEqual(Device("1.2.3.4", 502).label, "1.2.3.4:502")


class BuildScanConfigsTests(unittest.TestCase):
    def test_protocol_mode(self):
        configs, warnings = build_scan_configs([3], 10, 5, 1, 0)
        self.assertEqual(len(configs), 1)
        self.assertEqual(configs[0].start, 10)
        self.assertEqual(configs[0].display_start, 10)
        self.assertEqual(warnings, [])

    def test_manual_mode_converts_to_zero_based(self):
        configs, _ = build_scan_configs([3], 1, 1, 1, 1)
        self.assertEqual(configs[0].start, 0)
        self.assertEqual(configs[0].display_start, 1)

    def test_manual_mode_rejects_zero(self):
        with self.assertRaises(ValueError):
            build_scan_configs([3], 0, 1, 1, 1)

    def test_count_limit_per_code(self):
        """[FIX-21] 线圈允许 2000，寄存器只允许 125。"""
        self.assertEqual(MAX_COUNT_BY_CODE[1], 2000)
        self.assertEqual(MAX_COUNT_BY_CODE[3], 125)
        configs, _ = build_scan_configs([1], 0, 2000, 1, 0)
        self.assertEqual(configs[0].count, 2000)
        with self.assertRaises(ValueError):
            build_scan_configs([1], 0, 2001, 1, 0)
        with self.assertRaises(ValueError) as ctx:
            build_scan_configs([3], 0, 126, 1, 0)
        self.assertIn("125", str(ctx.exception))

    def test_address_overflow_rejected(self):
        with self.assertRaises(ValueError):
            build_scan_configs([3], 65535, 2, 1, 0)

    def test_slave_id_range(self):
        with self.assertRaises(ValueError):
            build_scan_configs([3], 0, 1, 256, 0)
        with self.assertRaises(ValueError):
            build_scan_configs([3], 0, 1, -1, 0)

    def test_no_codes_rejected(self):
        with self.assertRaises(ValueError):
            build_scan_configs([], 0, 1, 1, 0)

    def test_multiple_codes(self):
        configs, _ = build_scan_configs([1, 3], 0, 2, 5, 0)
        self.assertEqual([c.code for c in configs], [1, 3])
        self.assertTrue(all(c.slave_id == 5 for c in configs))

    def test_column_labels(self):
        configs, _ = build_scan_configs([3], 7, 3, 1, 0)
        self.assertEqual(configs[0].column_labels, ["03-7", "03-8", "03-9"])

    def test_list_label_mentions_mode(self):
        configs, _ = build_scan_configs([3], 1, 1, 2, 1)
        self.assertIn("手册", configs[0].list_label)
        self.assertIn("起始 1", configs[0].list_label)


class AggregateTests(unittest.TestCase):
    def test_all_ok(self):
        results = [ScanResult(status="ok"), ScanResult(status="ok")]
        self.assertEqual(aggregate_status(results), "ok 2/2")

    def test_mixed(self):
        results = [ScanResult(status="ok"), ScanResult(status="timeout", error="超时")]
        self.assertEqual(aggregate_status(results), "1/2 ok | timeout 1")

    def test_pending_not_counted_as_ok(self):
        results = [ScanResult(status="ok"), ScanResult(status="pending")]
        self.assertEqual(aggregate_status(results), "1/2 ok")

    def test_empty(self):
        self.assertEqual(aggregate_status([]), "")

    def test_collect_errors_dedup_and_limit(self):
        results = [
            ScanResult(status="fail", error="e1"),
            ScanResult(status="fail", error="e1"),
            ScanResult(status="fail", error="e2"),
            ScanResult(status="fail", error="e3"),
            ScanResult(status="fail", error="e4"),
        ]
        text = collect_errors(results, max_items=2)
        self.assertIn("e1", text)
        self.assertIn("…共 4 条", text)


class DisplayFormatTests(unittest.TestCase):
    def test_manual_mode_column_labels_use_manual_addresses(self):
        configs, _ = build_scan_configs([3], 40001, 2, 1, 1)
        self.assertEqual(configs[0].column_labels, ["03-40001", "03-40002"])
        self.assertEqual(configs[0].display_addresses, [40001, 40002])

    def test_protocol_mode_column_labels_unchanged(self):
        configs, _ = build_scan_configs([3], 7, 2, 1, 0)
        self.assertEqual(configs[0].column_labels, ["03-7", "03-8"])

    def test_value_format_stored_and_validated(self):
        configs, _ = build_scan_configs([3], 0, 2, 1, 0, "hex")
        self.assertEqual(configs[0].value_format, "hex")
        with self.assertRaises(ValueError):
            build_scan_configs([3], 0, 2, 1, 0, "bogus")

    def test_u32_format_requires_even_count(self):
        with self.assertRaises(ValueError):
            build_scan_configs([3], 0, 3, 1, 0, "u32_hi")
        configs, _ = build_scan_configs([3], 0, 4, 1, 0, "u32_hi")
        self.assertEqual(configs[0].value_format, "u32_hi")


if __name__ == "__main__":
    unittest.main()
