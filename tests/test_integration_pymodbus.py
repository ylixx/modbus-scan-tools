# -*- coding: utf-8 -*-
"""真机验证：用真实 pymodbus 客户端 + 真实 TCP 连接跑一遍扫描。

这是 [FIX-01]（pymodbus 版本适配）最重要的验证：前面的单元测试用假客户端
验参数名，这里再用**真的 pymodbus** 走一遍 TCP 线协议，确保三种版本的
``unit= / slave= / device_id=`` 都能读到正确数据。

环境没装 pymodbus 时本文件会整体跳过（保证 ``python -m unittest discover``
在干净环境下仍然全绿）。验证方法见 FIXLOG.md [FIX-01]。
"""

import queue
import unittest

try:
    import pymodbus  # noqa: F401

    HAS_PYMODBUS = True
except Exception:
    HAS_PYMODBUS = False

from modbus_scan import compat
from modbus_scan.models import Device, ScanConfig
from modbus_scan.worker import ScanWorker, describe_exception

try:
    from modbus_stub_server import ModbusStubServer
except ImportError:  # pragma: no cover
    from tests.modbus_stub_server import ModbusStubServer


def run_scan(devices, configs, retries=0, timeout=3.0):
    q = queue.Queue()
    worker = ScanWorker(
        devices,
        configs,
        timeout=timeout,
        workers=2,
        result_queue=q,
        retries=retries,
        retry_delay=0.05,
        client_factory=compat.create_client,
    )
    worker.start()
    worker.join(timeout=20)
    events = []
    while True:
        try:
            events.append(q.get_nowait())
        except queue.Empty:
            break
    results = {(e[1], e[2]): e[3] for e in events if e[0] == "result"}
    return events, results


@unittest.skipUnless(HAS_PYMODBUS, "未安装 pymodbus，跳过真机集成测试")
class RealPymodbusTests(unittest.TestCase):
    def setUp(self):
        self.server = ModbusStubServer(
            registers={0: 111, 1: 222, 5: 333, 6: 444},
            coils={0: True, 1: False, 2: True},
        )
        self.server.start()
        self.addCleanup(self.server.stop)

    def test_read_registers_and_coils(self):
        """多配置 + 多功能码，值必须一字不差。"""
        configs = [
            ScanConfig(3, 0, 2, slave_id=7),   # 保持寄存器 0..1
            ScanConfig(3, 5, 2, slave_id=7),   # 保持寄存器 5..6
            ScanConfig(1, 0, 3, slave_id=7),   # 线圈 0..2
        ]
        events, results = run_scan([Device("127.0.0.1", self.server.port)], configs)

        self.assertEqual(events[-1][0], "finished")
        self.assertEqual(results[(0, 0)].status, "ok", results[(0, 0)].error)
        self.assertEqual(results[(0, 0)].values, ["111", "222"])
        self.assertEqual(results[(0, 1)].values, ["333", "444"])
        self.assertEqual(results[(0, 2)].values, ["ON", "OFF", "ON"])
        self.assertEqual(results[(0, 2)].raw, [1, 0, 1])

    def test_slave_id_actually_sent(self):
        """[FIX-01] 核心断言：从站 ID 必须真的出现在请求里（原代码在 2.x 下会被忽略）。"""
        configs = [ScanConfig(3, 0, 1, slave_id=7)]
        _, results = run_scan([Device("127.0.0.1", self.server.port)], configs)
        self.assertEqual(results[(0, 0)].status, "ok", results[(0, 0)].error)
        self.assertTrue(self.server.requests, "服务端没收到请求")
        unit_ids = {req[0] for req in self.server.requests}
        self.assertEqual(unit_ids, {7}, f"从站 ID 不对: {self.server.requests}")

    def test_connection_reuse_over_real_tcp(self):
        """[FIX-07] 一台设备只建立一条 TCP 连接。"""
        configs = [
            ScanConfig(3, 0, 1, slave_id=1),
            ScanConfig(3, 5, 1, slave_id=1),
            ScanConfig(4, 6, 1, slave_id=1),
        ]
        run_scan([Device("127.0.0.1", self.server.port)], configs)
        self.assertEqual(self.server.connections, 1, "应当只建立一条 TCP 连接")
        self.assertEqual(len(self.server.requests), 3)

    def test_protocol_exception_readable(self):
        """[FIX-02] 真实异常响应要能解析出中文提示。"""
        configs = [ScanConfig(3, 65534, 4, slave_id=1)]  # 越界 -> 服务端回异常码 0x02
        _, results = run_scan([Device("127.0.0.1", self.server.port)], configs)
        result = results[(0, 0)]
        self.assertEqual(result.status, "fail")
        self.assertIn("非法数据地址", result.error)
        self.assertIn("功能码 03", result.error)

    def test_unsupported_function_code_gives_exception(self):
        configs = [ScanConfig(3, 0, 1, slave_id=1)]
        server = ModbusStubServer(registers={0: 1}, fail_functions={3})
        server.start()
        self.addCleanup(server.stop)
        _, results = run_scan([Device("127.0.0.1", server.port)], configs)
        result = results[(0, 0)]
        self.assertEqual(result.status, "fail")
        self.assertIn("非法功能码", result.error)
        self.assertIn("功能码 03", result.error)

    def test_describe_exception_on_real_response(self):
        """直接对真实 pymodbus 异常响应对象调用解析函数。"""
        try:  # pymodbus 3.x
            from pymodbus.pdu import ExceptionResponse
        except ImportError:  # pymodbus 2.x
            from pymodbus.pdu import ExceptionResponse  # noqa: F811

        rr = ExceptionResponse(function_code=0x03, exception_code=0x02)
        text = describe_exception(rr)
        self.assertIn("非法数据地址", text)
        self.assertNotIn("131", text)

    def test_multiple_devices(self):
        configs = [ScanConfig(3, 0, 1, slave_id=1)]
        devices = [Device("127.0.0.1", self.server.port)] * 3
        events, results = run_scan(devices, configs)
        self.assertEqual(len(results), 3)
        self.assertTrue(all(r.status == "ok" for r in results.values()))
        progress = [e for e in events if e[0] == "progress"]
        self.assertEqual(progress[-1], ("progress", 3, 3))


if __name__ == "__main__":
    unittest.main()
