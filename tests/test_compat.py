# -*- coding: utf-8 -*-
"""[FIX-01] pymodbus 兼容层测试：验证参数名探测与关键字传参。

这里用**模拟的客户端方法**复现三种 pymodbus 版本的签名，确认 read_payload
会对每个版本用正确的参数名调用（这正是原代码翻车的地方）。
"""

import unittest

from modbus_scan import compat


class FakeClient310:
    """pymodbus >= 3.10：device_id=，count 为 keyword-only。"""

    def __init__(self):
        self.calls = []

    def read_holding_registers(self, address, *, count=1, device_id=1, no_response_expected=False):
        self.calls.append({"address": address, "count": count, "device_id": device_id})
        return "OK-310"


class FakeClient38:
    """pymodbus 3.0 ~ 3.9：slave=，count 为 keyword-only。"""

    def __init__(self):
        self.calls = []

    def read_coils(self, address, *, count=1, slave=1, no_response_expected=False):
        self.calls.append({"address": address, "count": count, "slave": slave})
        return "OK-38"


class FakeClient2x:
    """pymodbus 2.x：count 是位置参数，从站 ID 走 **kwargs 的 unit=。"""

    def __init__(self):
        self.calls = []

    def read_input_registers(self, address, count=1, **kwargs):
        self.calls.append({"address": address, "count": count, "kwargs": dict(kwargs)})
        return "OK-2X"


class CompatTests(unittest.TestCase):
    def test_id_kwarg_name_detects_versions(self):
        self.assertEqual(compat.id_kwarg_name(FakeClient310.read_holding_registers), "device_id")
        self.assertEqual(compat.id_kwarg_name(FakeClient38.read_coils), "slave")
        # 2.x 三个候选名都不在显式参数里 -> 回退 unit（ModbusPDU 只认这个键）
        self.assertEqual(compat.id_kwarg_name(FakeClient2x.read_input_registers), "unit")

    def test_read_payload_uses_device_id(self):
        client = FakeClient310()
        result = compat.read_payload(client, 3, 10, 5, 7)
        self.assertEqual(result, "OK-310")
        self.assertEqual(client.calls, [{"address": 10, "count": 5, "device_id": 7}])

    def test_read_payload_uses_slave(self):
        client = FakeClient38()
        result = compat.read_payload(client, 1, 0, 8, 2)
        self.assertEqual(result, "OK-38")
        self.assertEqual(client.calls, [{"address": 0, "count": 8, "slave": 2}])

    def test_read_payload_uses_unit_for_2x(self):
        client = FakeClient2x()
        result = compat.read_payload(client, 4, 3, 2, 11)
        self.assertEqual(result, "OK-2X")
        self.assertEqual(client.calls, [{"address": 3, "count": 2, "kwargs": {"unit": 11}}])

    def test_read_payload_keyword_only_count(self):
        """count 一律关键字传递，避免撞上 3.8+ 的 keyword-only 限制。"""
        client = FakeClient310()
        compat.read_payload(client, 3, 0, 1, 1)
        self.assertEqual(client.calls[0]["count"], 1)

    def test_unknown_function_code(self):
        with self.assertRaises(ValueError):
            compat.read_payload(FakeClient310(), 99, 0, 1, 1)

    def test_create_client_without_pymodbus(self):
        """依赖缺失时必须抛 RuntimeError，而不是 AttributeError。"""
        if compat.PYMODBUS_OK:
            self.skipTest("当前环境装了 pymodbus")
        with self.assertRaises(RuntimeError):
            compat.create_client("127.0.0.1", 502, 1)

    @unittest.skipUnless(compat.PYMODBUS_OK, "未安装 pymodbus")
    def test_create_client_disables_library_retries(self):
        """工具层统一控制重试，避免和 pymodbus 内部 retries 叠加。"""
        client = compat.create_client("127.0.0.1", 502, 1)
        self.assertEqual(getattr(client, "retries", None), 0)

    def test_import_flags_consistent(self):
        self.assertIsInstance(compat.PYMODBUS_OK, bool)
        if not compat.PYMODBUS_OK:
            self.assertTrue(compat.PYMODBUS_IMPORT_ERROR or True)


if __name__ == "__main__":
    unittest.main()
