# -*- coding: utf-8 -*-
"""
pymodbus 版本适配层  [FIX-01]
=============================

为什么需要这一层
----------------
pymodbus 同步客户端的读接口在不同主版本之间改过参数名，而且 3.8 起改成
keyword-only（位置传参会被拒绝）。原实现把参数写死成 ``slave=``：

    rr = client.read_holding_registers(start, count, slave=slave_id)

导致三种结果（均已用官方 wheel 实测核对）：

===================  ==========================================  =========================
pymodbus 版本         read_coils 签名                              原代码的结果
===================  ==========================================  =========================
2.5.3（2.x 兜底）     (self, address, count=1, **kwargs)           ``slave=`` 被静默忽略，
                                                                   请求发往默认从站(unit=0)，
                                                                   **不报错但数据是错的**
3.8.2                 (self, address, *, count=1, slave=1, ...)    count 位置传参 -> TypeError
3.10+（3.16.0）       (self, address, *, count=1, device_id=1,...)  slave= 已移除 -> TypeError
===================  ==========================================  =========================

也就是说：``pip install pymodbus``（现在装到 3.16.x）之后，**每一次读取都会失败**；
而 2.x 分支更危险——不报错，读的是错的从站。

本模块统一做三件事
------------------
1. 导入兼容：3.x 的 ``pymodbus.client`` 与 2.x 的 ``pymodbus.client.sync``；
2. :func:`read_payload`：探测目标方法的真实参数名，用**全关键字参数**发起读取；
3. :func:`create_client`：统一构造 TCP 客户端。

排查提示
--------
换了 pymodbus 版本后出现 "TypeError: takes N positional arguments"、"unexpected
keyword argument 'slave'"，或者读到的从站数据不对，**先看这里**。
如果 pymodbus 又改了参数名，在 :data:`ID_KWARG_CANDIDATES` 里加上新名字即可。
"""

from __future__ import annotations

import inspect
import logging

logger = logging.getLogger("modbus_scan.compat")

# --------------------------------------------------------------------------
# 1. 导入兼容（2.x / 3.x）
# --------------------------------------------------------------------------
try:  # pymodbus >= 3
    from pymodbus.client import ModbusTcpClient  # type: ignore
    from pymodbus.exceptions import ModbusException  # type: ignore

    PYMODBUS_OK = True
    PYMODBUS_IMPORT_ERROR = ""
except Exception as _exc_3x:  # pragma: no cover - 取决于运行环境
    try:  # pymodbus 2.x
        from pymodbus.client.sync import ModbusTcpClient  # type: ignore
        from pymodbus.exceptions import ModbusException  # type: ignore

        PYMODBUS_OK = True
        PYMODBUS_IMPORT_ERROR = ""
    except Exception as _exc_2x:  # 依赖缺失：GUI 会据此弹窗提示
        ModbusTcpClient = None  # type: ignore
        ModbusException = Exception  # type: ignore
        PYMODBUS_OK = False
        PYMODBUS_IMPORT_ERROR = str(_exc_2x) or repr(_exc_2x)

#: 功能码 -> 客户端读方法名
READ_METHODS = {
    1: "read_coils",
    2: "read_discrete_inputs",
    3: "read_holding_registers",
    4: "read_input_registers",
}

#: 从站 ID 参数的候选名，按优先级排列。
#:   device_id  -> pymodbus >= 3.10
#:   slave_id   -> 个别 3.10.x 过渡版本
#:   slave      -> pymodbus 3.0 ~ 3.9
#:   unit       -> pymodbus 2.x（经 **kwargs 传给 ModbusPDU，见 pdu.py:
#:                 self.unit_id = kwargs.get('unit', Defaults.UnitId)）
ID_KWARG_CANDIDATES = ("device_id", "slave_id", "slave", "unit")

_id_kw_cache: dict = {}


# --------------------------------------------------------------------------
# 2. 参数名探测
# --------------------------------------------------------------------------
def id_kwarg_name(func) -> str:
    """返回 ``func`` 接受从站 ID 的那个参数名（带缓存）。

    探测失败（例如 C 实现、签名不可读）时回退到 ``unit``：2.x 能识别，
    3.x 至少会抛出明确的 TypeError 而不是把请求发去错误的从站。
    """
    key = getattr(func, "__qualname__", None) or getattr(func, "__name__", None) or id(func)
    cached = _id_kw_cache.get(key)
    if cached:
        return cached
    name = "unit"
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):  # pragma: no cover
        params = {}
    for candidate in ID_KWARG_CANDIDATES:
        if candidate in params:
            name = candidate
            break
    _id_kw_cache[key] = name
    return name


def read_payload(client, code: int, address: int, count: int, device_id: int):
    """按功能码读取一次，返回 pymodbus 响应对象（不做错误判断）。

    所有参数一律关键字传递，避免撞上 3.8+ 的 keyword-only 限制。
    """
    method_name = READ_METHODS.get(code)
    if method_name is None:
        raise ValueError(f"不支持的功能码: {code}")
    method = getattr(client, method_name)
    return method(address=address, count=count, **{id_kwarg_name(method): device_id})


# --------------------------------------------------------------------------
# 3. 客户端构造
# --------------------------------------------------------------------------
def create_client(host: str, port: int, timeout: float):
    """创建 ModbusTcpClient。host 位置传参在 2.x / 3.x 都可用。

    pymodbus 3.x 默认 ``retries=3``，会和工具层的"重试"参数叠加，
    导致超时预期失控。这里检测到该参数时显式置 0，重试统一由
    :class:`~modbus_scan.worker.ScanWorker` 控制；2.x 没有该参数则跳过。
    """
    if not PYMODBUS_OK:
        raise RuntimeError("pymodbus 未安装")
    kwargs = {"port": port, "timeout": timeout}
    try:
        if "retries" in inspect.signature(ModbusTcpClient.__init__).parameters:
            kwargs["retries"] = 0
    except (TypeError, ValueError):  # pragma: no cover - 签名不可读时按老版本处理
        pass
    return ModbusTcpClient(host, **kwargs)


def pymodbus_version() -> str:
    """返回已安装 pymodbus 的版本号（拿不到就返回 unknown），用于日志排障。"""
    try:
        from importlib import metadata

        return metadata.version("pymodbus")
    except Exception:  # pragma: no cover
        return "unknown"
