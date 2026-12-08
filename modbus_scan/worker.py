# -*- coding: utf-8 -*-
"""
扫描线程：并发读取、连接复用、重试、可中断
===========================================

修复点
------
[FIX-02] ``_parse_error`` 原来读 ``rr.code``，但 pymodbus 的 ``ExceptionResponse``
    只有 ``exception_code`` / ``function_code``（3.16 实测），于是每次都走
    ``except`` 分支，那段"01 非法功能码 / 02 非法数据地址"的中文解释**从来没显示过**，
    用户只看到 ``ExceptionResponse(dev_id=1, f_code=131, exception=2)``。
    现在用 :func:`describe_exception`，并且对 ``function_code`` 做 ``& 0x8F``
    （异常响应里它被 ``| 0x80``，直接显示会变成"功能码131"）。

[FIX-03] "停止"原来不生效：任务一次性全部 submit，``stop()`` 只置一个标志，
    而 ``with ThreadPoolExecutor`` 退出时 ``shutdown(wait=True)`` 会等**所有**任务
    跑完，``finished`` 信号被无限延后，界面卡在"正在停止…"。
    现在：``stop_event`` 置位后，未开始的任务立刻返回 ``cancelled``，
    正在执行的任务读完当前这一条就退出，``finished`` 在 ``finally`` 里保证必发，
    且一定是最后一条消息。

[FIX-06] 一台设备多个配置时，"状态"列会被最后完成的那条覆盖。现在每台设备
    汇总显示（``aggregate_status``）。

[FIX-07] 原来每个 (设备, 配置) 都新建一条 TCP 连接：100 台设备 × 4 个配置 = 400 次
    握手。Modbus 网关/串口服务器通常限制并发连接数，容易被误判成"连接失败"。
    现在**以设备为任务单位**，一台设备一条连接，顺序读完所有配置。

[FIX-08] 新增重试（默认 1 次重试）。注意重试语义：
    - 协议异常（非法地址/非法数据值）**不重试**——设备已经明确拒绝，重试没意义；
    - 超时/连接异常才重试。

[FIX-16] ``rr.bits`` 会按字节补齐（读 10 个线圈可能返回 16 个 bit），
    现在统一截断到 ``count``。

消息协议（``result_queue``，GUI 按这个消费）::

    ("log",      msg)                  # 普通日志行
    ("result",   di, ci, ScanResult)   # 一条 (设备, 配置) 的结果
    ("progress", done, total)          # 进度
    ("finished",)                      # 一定最后一条

日志约定：worker 只往队列发 ``("log", msg)``；写文件由 GUI 的 ``_append_log``
统一负责（它同时写日志文件和界面日志区），避免同一条日志在文件里出现两次。
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, List, Optional, Sequence

from . import compat
from .models import ScanConfig, ScanResult, aggregate_status, collect_errors

logger = logging.getLogger("modbus_scan.worker")

#: Modbus 异常响应码 -> 中文解释  [FIX-02]
EXCEPTION_MEANINGS = {
    0x01: "01 非法功能码 - 设备不支持该功能码",
    0x02: "02 非法数据地址 - 地址超出范围",
    0x03: "03 非法数据值 - 数量超出范围",
    0x04: "04 从站设备故障",
    0x05: "05 确认 - 需等待后重试",
    0x06: "06 从站忙",
    0x08: "08 存储器奇偶校验错",
    0x0A: "0A 网关路径不可用",
    0x0B: "0B 网关目标设备无响应",
}

#: 判定"超时"的关键词
_TIMEOUT_MARKERS = ("timed out", "timeout", "no response", "超时")
#: 判定"连接失败"的关键词
_CONNECT_MARKERS = ("refused", "unreachable", "reset", "connect", "connection", "连接")

DEFAULT_RETRY_DELAY = 0.2  # 秒


# --------------------------------------------------------------------------
# 错误解析  [FIX-02]
# --------------------------------------------------------------------------
def describe_exception(rr) -> str:
    """把 pymodbus 的错误响应转成可读文字。

    ``ExceptionResponse`` 有 ``exception_code``；其它错误响应（IO 错误、
    无响应等）没有，就退回 ``str(rr)``。
    """
    try:
        exc_code = getattr(rr, "exception_code", None)
        if exc_code is None:
            return str(rr) or rr.__class__.__name__
        meaning = EXCEPTION_MEANINGS.get(exc_code, f"未知异常码 0x{exc_code:02X}")
        func = getattr(rr, "function_code", None)
        if isinstance(func, int):
            # 异常响应里 function_code 被 |0x80，显示前要还原  [FIX-02]
            return f"{meaning} (功能码 {func & 0x7F:02d})"
        return meaning
    except Exception:  # pragma: no cover - 兜底
        return str(rr)


def is_protocol_exception(rr) -> bool:
    """是不是"设备明确拒绝"的协议异常（这类重试没有意义）。"""
    return getattr(rr, "exception_code", None) is not None


def classify_failure(message: str) -> str:
    """按错误文字归类状态：``timeout`` / ``fail`` / ``error``。"""
    low = (message or "").lower()
    if any(marker in low for marker in _TIMEOUT_MARKERS):
        return "timeout"
    if any(marker in low for marker in _CONNECT_MARKERS):
        return "fail"
    return "error"


def extract_values(rr, code: int, count: int, value_format: str = "dec"):
    """把响应转成 ``(显示值列表, 原始值列表)``，长度不超过 ``count``。 [FIX-16]

    线圈/离散输入固定显示 ON/OFF；寄存器按 ``value_format`` 显示：
    dec / hex / signed16 为 16 位口径，u32_hi / u32_lo 把相邻两个寄存器
    合成 32 位无符号整数（此时显示值数量约为寄存器数的一半）。
    """
    if code in (1, 2):
        bits = list(getattr(rr, "bits", []) or [])[:count]
        return ["ON" if b else "OFF" for b in bits], [1 if b else 0 for b in bits]
    regs = [int(v) for v in list(getattr(rr, "registers", []) or [])[:count]]
    if value_format == "hex":
        return [f"0x{v:04X}" for v in regs], regs
    if value_format == "signed16":
        return [str(v - 0x10000 if v & 0x8000 else v) for v in regs], regs
    if value_format in ("u32_hi", "u32_lo"):
        combined = []
        for i in range(0, len(regs) - 1, 2):
            first, second = regs[i], regs[i + 1]
            hi, lo = (first, second) if value_format == "u32_hi" else (second, first)
            combined.append((hi << 16) | lo)
        return [str(v) for v in combined], combined
    return [str(v) for v in regs], regs


# --------------------------------------------------------------------------
# 扫描线程
# --------------------------------------------------------------------------
class ScanWorker(threading.Thread):
    """后台批量读取线程。

    :param devices: 设备快照（列表，创建后 worker 不会修改）
    :param configs: 配置快照  [FIX-04] GUI 必须传 ``list(...)`` 拷贝进来
    :param timeout: 单次读取超时（秒）
    :param workers: 并发设备数
    :param retries: 失败重试次数（0 = 不重试）  [FIX-08]
    :param result_queue: 结果队列，事件格式见模块 docstring
    :param client_factory: ``(host, port, timeout) -> client``，测试可注入假客户端
    :param stop_event: 外部停止信号；不传则自建，可用 :meth:`stop` 触发
    """

    def __init__(
        self,
        devices: Sequence,
        configs: Sequence[ScanConfig],
        timeout: float,
        workers: int,
        result_queue,
        retries: int = 1,
        retry_delay: float = DEFAULT_RETRY_DELAY,
        client_factory: Optional[Callable] = None,
        stop_event: Optional[threading.Event] = None,
    ):
        super().__init__(daemon=True)
        self.devices = list(devices)
        self.configs = list(configs)
        self.timeout = timeout
        self.workers = max(1, int(workers))
        self.retries = max(0, int(retries))
        self.retry_delay = retry_delay
        self._queue = result_queue
        self._client_factory = client_factory or compat.create_client
        self._stop_event = stop_event or threading.Event()
        self._results: dict = {}  # (di, ci) -> ScanResult，收尾汇总用  [FIX-06]

    # ---- 控制 ----
    def stop(self):
        """请求停止：未开始的任务立刻结束，进行中的任务读完当前这条就退出。 [FIX-03]"""
        self._stop_event.set()

    @property
    def stopped(self) -> bool:
        return self._stop_event.is_set()

    # ---- 主流程 ----
    def run(self):
        total = len(self.devices) * len(self.configs)
        self._log(
            f"[开始] 共 {len(self.devices)} 设备 x {len(self.configs)} 配置 = {total} 任务, "
            f"并发={self.workers}, 超时={self.timeout}s, 重试={self.retries}"
        )
        done = 0
        pool = ThreadPoolExecutor(max_workers=self.workers)
        try:
            futures = {
                pool.submit(self._read_device, di, device): di
                for di, device in enumerate(self.devices)
            }
            for future in as_completed(futures):
                di = futures[future]
                try:
                    emitted = future.result()
                except Exception as exc:  # 单台设备出错不能拖垮整个扫描
                    logger.exception("设备 %s 任务异常", di)
                    emitted = 0
                    self._log(f"  -> 设备 #{di + 1} 任务异常: {type(exc).__name__}: {exc}")
                done += emitted
                self._queue.put(("progress", min(done, total), total))
        except Exception:  # pragma: no cover - 防御性
            logger.exception("扫描主循环异常")
            self._log("[错误] 扫描主循环异常，详见日志文件")
        finally:
            # [FIX-03] 不等残留任务慢慢跑完：未开始的已快速返回，进行中的已被
            # stop_event 打断。这里显式 shutdown，保证线程池回收。
            try:
                pool.shutdown(wait=True, cancel_futures=True)
            except TypeError:  # Python 3.8 没有 cancel_futures 参数
                pool.shutdown(wait=True)
            if self.stopped:
                self._log("[停止] 用户中断扫描")
            summary = aggregate_status(list(self._results.values()))
            self._log(f"[结束] 完成 {done}/{total} 项。状态汇总: {summary or '无结果'}")
            self._queue.put(("finished",))  # 一定是最后一条  [FIX-03]

    # ---- 单台设备：一条连接读完所有配置  [FIX-07] ----
    def _read_device(self, di: int, device) -> int:
        """读一台设备的全部配置；固定发出 ``len(self.configs)`` 条结果，
        返回值等于该数，用于进度统计。"""
        label = device.label
        n_cfg = len(self.configs)
        if self.stopped:
            # [FIX-03] 未开始的任务快速返回，但要把进度补齐
            for ci in range(n_cfg):
                self._emit_result(di, ci, ScanResult(status="cancelled", attempts=0))
            return n_cfg

        self._log(f"[{di + 1}/{len(self.devices)}] {label} 读取 {n_cfg} 项 ...")
        client = None
        try:
            client = self._client_factory(device.ip, device.port, self.timeout)
        except Exception as exc:
            message = f"创建连接失败: {type(exc).__name__}: {exc}"
            self._log(f"  -> {message}")
            for ci in range(n_cfg):
                self._emit_result(di, ci, ScanResult(status="error", error=message))
            return n_cfg

        try:
            try:
                connected = bool(client.connect())
            except Exception as exc:
                connected = False
                connect_error = f"连接异常: {type(exc).__name__}: {exc}"
            else:
                connect_error = "连接失败 (connect failed)"
            if not connected:
                self._log(f"  -> {connect_error}")
                for ci in range(n_cfg):
                    self._emit_result(
                        di,
                        ci,
                        ScanResult(
                            status="fail" if not connect_error.startswith("连接异常") else "error",
                            error=connect_error,
                        ),
                    )
                return n_cfg

            for ci, cfg in enumerate(self.configs):
                if self.stopped:
                    self._emit_result(di, ci, ScanResult(status="cancelled"))
                    continue
                result = self._read_config(client, di, ci, cfg)
                self._emit_result(di, ci, result)
        finally:
            try:
                client.close()
            except Exception:  # pragma: no cover
                pass
        return n_cfg

    # ---- 单条读取（含重试） [FIX-08] ----
    def _read_config(self, client, di: int, ci: int, cfg: ScanConfig) -> ScanResult:
        attempts_allowed = 1 + self.retries
        last = ScanResult(status="error", error="未知错误")
        total_elapsed = 0.0  # 含所有重试耗时与重试间隔，不能只算最后一次
        for attempt in range(1, attempts_allowed + 1):
            if self.stopped and attempt > 1:
                return ScanResult(
                    status="cancelled", attempts=attempt - 1, elapsed=total_elapsed
                )
            if attempt > 1:
                time.sleep(self.retry_delay)
                total_elapsed += self.retry_delay
            started = time.monotonic()
            try:
                rr = compat.read_payload(
                    client, cfg.code, cfg.start, cfg.count, cfg.slave_id
                )
            except (socket.timeout, TimeoutError) as exc:
                attempt_elapsed = time.monotonic() - started
                total_elapsed += attempt_elapsed
                last = ScanResult(
                    status="timeout",
                    elapsed=total_elapsed,
                    error=f"超时: {exc}",
                    timestamp=time.time(),
                    attempts=attempt,
                )
                self._log(
                    f"  -> {cfg.group_label} 地址{cfg.start} 第{attempt}次超时 "
                    f"({attempt_elapsed * 1000:.0f}ms, 累计 {total_elapsed * 1000:.0f}ms)"
                )
                continue
            except Exception as exc:
                attempt_elapsed = time.monotonic() - started
                total_elapsed += attempt_elapsed
                message = f"{type(exc).__name__}: {exc}"
                status = classify_failure(message)
                last = ScanResult(
                    status=status,
                    elapsed=total_elapsed,
                    error=message,
                    timestamp=time.time(),
                    attempts=attempt,
                )
                self._log(f"  -> {cfg.group_label} 第{attempt}次失败: {message}")
                if status == "fail":
                    break  # 连接层面的问题，重试意义不大
                continue

            attempt_elapsed = time.monotonic() - started
            total_elapsed += attempt_elapsed
            if rr is None:  # 3.12+ 的 no_response_expected 会返回 None
                last = ScanResult(
                    status="error",
                    elapsed=total_elapsed,
                    error="设备返回空响应",
                    timestamp=time.time(),
                    attempts=attempt,
                )
                continue
            is_error = bool(getattr(rr, "isError", lambda: False)())
            if is_error:
                message = describe_exception(rr)  # [FIX-02]
                # 设备明确拒绝（回了异常码）属于“读取失败” fail；
                # 通信层意外才归 error/timeout。
                status = "fail" if is_protocol_exception(rr) else classify_failure(message)
                last = ScanResult(
                    status=status,
                    elapsed=total_elapsed,
                    error=message,
                    timestamp=time.time(),
                    attempts=attempt,
                )
                self._log(f"  -> {cfg.group_label} 异常: {message}")
                if is_protocol_exception(rr):
                    break  # [FIX-08] 非法地址/数据值，重试不会变
                continue

            values, raw = extract_values(rr, cfg.code, cfg.count, cfg.value_format)
            preview = " ".join(values[:10]) + (" ..." if len(values) > 10 else "")
            self._log(
                f"  -> {cfg.group_label} 成功 {attempt_elapsed * 1000:.0f}ms "
                f"(累计 {total_elapsed * 1000:.0f}ms, {attempt} 次尝试) 值={preview}"
            )
            return ScanResult(
                status="ok",
                elapsed=total_elapsed,
                values=values,
                raw=raw,
                timestamp=time.time(),
                attempts=attempt,
            )
        return last

    # ---- 内部 ----
    def _emit_result(self, di: int, ci: int, result: ScanResult):
        self._results[(di, ci)] = result  # [FIX-06] 收尾汇总用
        self._queue.put(("result", di, ci, result))

    def _log(self, msg: str):
        self._queue.put(("log", msg))


class ResultCollector:
    """汇总 worker 的结果，供界面刷新与导出使用。 [FIX-06][FIX-23]

    用字典 ``(di, ci) -> ScanResult`` 存储，这样：
      - 界面状态列可以按设备汇总（而不是被最后一条覆盖）；
      - 导出 CSV 时可以拿到耗时/错误/时间戳（原实现只能从表格取显示文本）。
    """

    def __init__(self):
        self.results: dict = {}

    def store(self, di: int, ci: int, result: ScanResult):
        self.results[(di, ci)] = result

    def device_results(self, di: int, n_cfg: int) -> List[ScanResult]:
        return [self.results.get((di, ci), ScanResult()) for ci in range(n_cfg)]

    def device_status(self, di: int, n_cfg: int) -> str:
        return aggregate_status(self.device_results(di, n_cfg))

    def device_errors(self, di: int, n_cfg: int) -> str:
        return collect_errors(self.device_results(di, n_cfg))

    def device_elapsed(self, di: int, n_cfg: int) -> float:
        return sum(r.elapsed for r in self.device_results(di, n_cfg))
