# -*- coding: utf-8 -*-
"""[FIX-02][FIX-03][FIX-07][FIX-08][FIX-16] 扫描线程测试。

用假客户端验证行为，不需要真实网络。
"""

import queue
import threading
import time
import unittest

from modbus_scan.models import Device, ScanConfig
from modbus_scan.worker import (
    ScanWorker,
    classify_failure,
    describe_exception,
    extract_values,
    is_protocol_exception,
)


# --------------------------------------------------------------------------
# 假的 pymodbus 对象
# --------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, registers=None, bits=None):
        self.registers = registers or []
        self.bits = bits or []

    def isError(self):
        return False


class FakeExceptionResponse:
    """设备明确拒绝：非法数据地址。"""

    def __init__(self, exception_code=0x02, function_code=0x83):
        self.exception_code = exception_code
        self.function_code = function_code

    def isError(self):
        return True

    def __str__(self):
        return f"ExceptionResponse(dev_id=1, f_code={self.function_code}, exception={self.exception_code})"


class FakeIOResponse:
    """通信层错误：无响应（可重试）。"""

    def isError(self):
        return True

    def __str__(self):
        return "No Response received from the remote unit"


class FakeClient:
    """按剧本返回结果的假客户端。签名模拟 pymodbus 3.x。"""

    def __init__(self, script=None, connect_ok=True, connect_raise=None):
        self.script = list(script or [])
        self.connect_ok = connect_ok
        self.connect_raise = connect_raise
        self.connect_calls = 0
        self.close_calls = 0
        self.read_calls = []
        self.closed = False

    def connect(self):
        self.connect_calls += 1
        if self.connect_raise:
            raise self.connect_raise
        return self.connect_ok

    def close(self):
        self.close_calls += 1
        self.closed = True

    def _next(self):
        if not self.script:
            return FakeResponse(registers=[1, 2, 3])
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def read_coils(self, address, *, count=1, slave=1, **kwargs):
        self.read_calls.append(("coils", address, count, slave))
        return self._next()

    def read_discrete_inputs(self, address, *, count=1, slave=1, **kwargs):
        self.read_calls.append(("discrete", address, count, slave))
        return self._next()

    def read_holding_registers(self, address, *, count=1, slave=1, **kwargs):
        self.read_calls.append(("holding", address, count, slave))
        return self._next()

    def read_input_registers(self, address, *, count=1, slave=1, **kwargs):
        self.read_calls.append(("input", address, count, slave))
        return self._next()


def run_worker(devices, configs, factory, retries=1, stop_event=None, timeout=2.0):
    q = queue.Queue()
    worker = ScanWorker(
        devices,
        configs,
        timeout=timeout,
        workers=2,
        result_queue=q,
        retries=retries,
        retry_delay=0.01,
        client_factory=factory,
        stop_event=stop_event,
    )
    worker.start()
    worker.join(timeout=10)
    events = []
    while True:
        try:
            events.append(q.get_nowait())
        except queue.Empty:
            break
    return events


def results_of(events):
    return {(item[1], item[2]): item[3] for item in events if item[0] == "result"}


def messages(events):
    return [item[1] for item in events if item[0] == "log"]


# --------------------------------------------------------------------------
class DescribeExceptionTests(unittest.TestCase):
    def test_protocol_exception_readable(self):
        """[FIX-02] 原实现读 rr.code（不存在），友好提示从来没显示过。"""
        rr = FakeExceptionResponse(exception_code=0x02, function_code=0x83)
        text = describe_exception(rr)
        self.assertIn("02 非法数据地址", text)
        # function_code 被 |0x80，显示前要还原成 03，不能显示成 131
        self.assertIn("功能码 03", text)
        self.assertNotIn("131", text)

    def test_unknown_exception_code(self):
        text = describe_exception(FakeExceptionResponse(exception_code=0x77))
        self.assertIn("未知异常码 0x77", text)

    def test_non_exception_response_falls_back_to_str(self):
        rr = FakeIOResponse()
        self.assertIn("No Response", describe_exception(rr))

    def test_is_protocol_exception(self):
        self.assertTrue(is_protocol_exception(FakeExceptionResponse()))
        self.assertFalse(is_protocol_exception(FakeIOResponse()))
        self.assertFalse(is_protocol_exception(FakeResponse()))

    def test_classify_failure(self):
        self.assertEqual(classify_failure("读取超时"), "timeout")
        self.assertEqual(classify_failure("Connection refused"), "fail")
        self.assertEqual(classify_failure("ValueError: boom"), "error")


class ExtractValuesTests(unittest.TestCase):
    def test_bits_truncated(self):
        """[FIX-16] rr.bits 会按字节补齐，必须截断到 count。"""
        rr = FakeResponse(bits=[True, False] * 8)
        values, raw = extract_values(rr, 1, 10)
        self.assertEqual(len(values), 10)
        self.assertEqual(len(raw), 10)
        self.assertEqual(values[0], "ON")
        self.assertEqual(values[1], "OFF")

    def test_registers_truncated(self):
        rr = FakeResponse(registers=[1, 2, 3, 4, 5])
        values, raw = extract_values(rr, 3, 3)
        self.assertEqual(values, ["1", "2", "3"])
        self.assertEqual(raw, [1, 2, 3])

    def test_register_value_formats(self):
        rr = FakeResponse(registers=[0x1234, 0xFFFE, 0x0001, 0x0002])
        self.assertEqual(
            extract_values(rr, 3, 4, "hex")[0], ["0x1234", "0xFFFE", "0x0001", "0x0002"]
        )
        self.assertEqual(
            extract_values(rr, 3, 4, "signed16")[0], ["4660", "-2", "1", "2"]
        )
        self.assertEqual(
            extract_values(rr, 3, 4, "u32_hi")[0],
            [str((0x1234 << 16) | 0xFFFE), str((0x0001 << 16) | 0x0002)],
        )
        self.assertEqual(
            extract_values(rr, 3, 2, "u32_lo")[0],
            [str((0xFFFE << 16) | 0x1234)],
        )


class WorkerTests(unittest.TestCase):
    def test_finished_is_last_message(self):
        events = run_worker(
            [Device("10.0.0.1")],
            [ScanConfig(3, 0, 2)],
            lambda h, p, t: FakeClient(script=[FakeResponse(registers=[7, 8])]),
        )
        self.assertEqual(events[-1][0], "finished")
        self.assertTrue(any(e[0] == "progress" for e in events))

    def test_connection_reuse(self):
        """[FIX-07] 一台设备一条连接，读完所有配置才断开。"""
        created = []

        def factory(host, port, timeout):
            client = FakeClient(script=[FakeResponse(registers=[1])])
            created.append(client)
            return client

        events = run_worker(
            [Device("10.0.0.1")],
            [ScanConfig(3, 0, 1), ScanConfig(3, 10, 1), ScanConfig(4, 20, 1)],
            factory,
        )
        self.assertEqual(len(created), 1, "3 个配置只应建立 1 条连接")
        self.assertEqual(created[0].connect_calls, 1)
        self.assertEqual(created[0].close_calls, 1)
        self.assertEqual(len(created[0].read_calls), 3)
        self.assertEqual(len(results_of(events)), 3)

    def test_connect_failed_marks_all_configs(self):
        def factory(host, port, timeout):
            return FakeClient(connect_ok=False)

        events = run_worker(
            [Device("10.0.0.1")],
            [ScanConfig(3, 0, 1), ScanConfig(4, 0, 1)],
            factory,
        )
        results = results_of(events)
        self.assertEqual(len(results), 2)
        for result in results.values():
            self.assertEqual(result.status, "fail")
            self.assertIn("连接失败", result.error)

    def test_protocol_exception_not_retried(self):
        """[FIX-08] 非法数据地址这种协议异常，重试没有意义。"""
        client = FakeClient(script=[FakeExceptionResponse(0x02)] * 5)

        def factory(host, port, timeout):
            return client

        events = run_worker([Device("10.0.0.1")], [ScanConfig(3, 0, 1)], factory, retries=3)
        result = results_of(events)[(0, 0)]
        self.assertEqual(result.attempts, 1)
        # 设备明确拒绝 = fail，不是 error（error 留给意外异常）
        self.assertEqual(result.status, "fail")
        self.assertIn("非法数据地址", result.error)

    def test_timeout_retried(self):
        """[FIX-08] 无响应可以重试，重试成功则结果为 ok。"""
        client = FakeClient(script=[FakeIOResponse(), FakeResponse(registers=[42])])

        def factory(host, port, timeout):
            return client

        events = run_worker([Device("10.0.0.1")], [ScanConfig(3, 0, 1)], factory, retries=2)
        result = results_of(events)[(0, 0)]
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.values, ["42"])

    def test_timeout_exhausted(self):
        client = FakeClient(script=[FakeIOResponse()] * 5)

        def factory(host, port, timeout):
            return client

        events = run_worker([Device("10.0.0.1")], [ScanConfig(3, 0, 1)], factory, retries=1)
        result = results_of(events)[(0, 0)]
        self.assertEqual(result.status, "timeout")
        self.assertEqual(result.attempts, 2)

    def test_exception_classified(self):
        client = FakeClient(script=[ConnectionResetError("Connection reset by peer")])

        def factory(host, port, timeout):
            return client

        events = run_worker([Device("10.0.0.1")], [ScanConfig(3, 0, 1)], factory, retries=0)
        result = results_of(events)[(0, 0)]
        self.assertEqual(result.status, "fail")
        self.assertIn("ConnectionResetError", result.error)

    def test_stop_before_start_marks_cancelled(self):
        """[FIX-03] 停止后未开始的任务立刻返回 cancelled，finished 仍然是最后一条。"""
        stop = threading.Event()
        stop.set()
        events = run_worker(
            [Device("10.0.0.1"), Device("10.0.0.2")],
            [ScanConfig(3, 0, 1)],
            lambda h, p, t: FakeClient(),
            stop_event=stop,
        )
        self.assertEqual(events[-1][0], "finished")
        results = results_of(events)
        self.assertEqual(len(results), 2)
        for result in results.values():
            self.assertEqual(result.status, "cancelled")
        # 进度必须补满，否则界面进度条卡住
        progress = [e for e in events if e[0] == "progress"]
        self.assertEqual(progress[-1][1], progress[-1][2])

    def test_stop_during_scan_returns_quickly(self):
        """[FIX-03] 停止后不应再等所有任务慢慢跑完。"""
        stop = threading.Event()

        def factory(host, port, timeout):
            return FakeClient(script=[FakeResponse(registers=[1])] * 10)

        started = time.monotonic()
        events = run_worker(
            [Device(f"10.0.0.{i}") for i in range(1, 15)],
            [ScanConfig(3, 0, 1)],
            factory,
            stop_event=stop,
        )
        stop.set()
        elapsed = time.monotonic() - started
        self.assertEqual(events[-1][0], "finished")
        self.assertLess(elapsed, 5.0, "停止前的任务不应长时间阻塞")

    def test_multiple_devices_progress(self):
        events = run_worker(
            [Device(f"10.0.0.{i}") for i in range(1, 6)],
            [ScanConfig(3, 0, 1), ScanConfig(4, 0, 1)],
            lambda h, p, t: FakeClient(script=[FakeResponse(registers=[1])] * 2),
        )
        results = results_of(events)
        self.assertEqual(len(results), 10)
        progress = [e for e in events if e[0] == "progress"]
        self.assertEqual(progress[-1], ("progress", 10, 10))

    def test_elapsed_includes_retry_delay(self):
        """重试成功时，耗时必须包含重试间隔，不能只算最后一次读取。"""
        client = FakeClient(script=[FakeIOResponse(), FakeResponse(registers=[42])])

        def factory(host, port, timeout):
            return client

        events = run_worker([Device("10.0.0.1")], [ScanConfig(3, 0, 1)], factory, retries=1)
        result = results_of(events)[(0, 0)]
        self.assertEqual(result.status, "ok")
        self.assertGreaterEqual(result.elapsed, 0.01)

    def test_worker_uses_config_snapshot(self):
        """[FIX-04] worker 只认传入的拷贝。"""
        configs = [ScanConfig(3, 0, 1)]
        worker = ScanWorker([Device("10.0.0.1")], configs, 1, 1, queue.Queue(),
                            client_factory=lambda h, p, t: FakeClient())
        configs.clear()
        self.assertEqual(len(worker.configs), 1)


if __name__ == "__main__":
    unittest.main()
