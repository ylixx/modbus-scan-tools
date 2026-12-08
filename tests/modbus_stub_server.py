# -*- coding: utf-8 -*-
"""最小 Modbus TCP 服务端桩（只实现 FC1/2/3/4 与异常响应）。

为什么要自己写而不是用 pymodbus 起服务端：pymodbus 的服务端 API 也随版本
变动很大，用它做测试对端会让"版本适配"的测试失去意义。这里直接讲**线协议**，
任何版本的客户端都能对上，因此可以真实验证 ``modbus_scan/compat.py``。

只用于测试，请勿用于生产。
"""

from __future__ import annotations

import socket
import struct
import threading
from typing import Dict, List, Tuple


class ModbusStubServer(threading.Thread):
    """单进程内的 Modbus TCP 服务端。

    :param registers: ``{address: value}`` 保持/输入寄存器（FC3/FC4 共用）
    :param coils: ``{address: bool}`` 线圈/离散输入（FC1/FC2 共用）
    :param fail_functions: 需要回异常码 0x01 的功能码集合
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        registers: Dict[int, int] = None,
        coils: Dict[int, bool] = None,
        fail_functions=None,
    ):
        super().__init__(daemon=True)
        self.registers = dict(registers or {})
        self.coils = dict(coils or {})
        self.fail_functions = set(fail_functions or ())
        self.requests: List[Tuple[int, int, int, int]] = []  # (unit_id, func, start, count)
        self.connections = 0
        self._stop_event = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, port))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(16)
        self._sock.settimeout(0.2)

    # ---- 生命周期 ----
    def stop(self):
        self._stop_event.set()
        try:
            self._sock.close()
        except OSError:
            pass

    def run(self):
        while not self._stop_event.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections += 1
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    # ---- 协议 ----
    def _handle(self, conn: socket.socket):
        conn.settimeout(5)
        buffer = b""
        try:
            while not self._stop_event.is_set():
                chunk = conn.recv(1024)
                if not chunk:
                    break
                buffer += chunk
                while len(buffer) >= 7:
                    _tid, _pid, length, unit_id = struct.unpack(">HHHB", buffer[:7])
                    if len(buffer) < 6 + length:
                        break
                    pdu = buffer[7 : 6 + length]
                    buffer = buffer[6 + length :]
                    response = self._respond(unit_id, pdu)
                    conn.sendall(
                        struct.pack(">HHHB", _tid, _pid, len(response) + 1, unit_id)
                        + response
                    )
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _respond(self, unit_id: int, pdu: bytes) -> bytes:
        if not pdu:
            return b""
        func = pdu[0]
        if len(pdu) < 5:
            return bytes([func | 0x80, 0x03])
        start, count = struct.unpack(">HH", pdu[1:5])
        self.requests.append((unit_id, func, start, count))

        if func in self.fail_functions:
            return bytes([func | 0x80, 0x01])  # 非法功能码

        if func in (3, 4):
            if not (1 <= count <= 125):
                return bytes([func | 0x80, 0x03])
            if start + count > 0x10000:
                return bytes([func | 0x80, 0x02])  # 非法数据地址
            data = b"".join(
                struct.pack(">H", int(self.registers.get(start + j, 0)) & 0xFFFF)
                for j in range(count)
            )
            return bytes([func, len(data)]) + data

        if func in (1, 2):
            if not (1 <= count <= 2000):
                return bytes([func | 0x80, 0x03])
            if start + count > 0x10000:
                return bytes([func | 0x80, 0x02])  # 非法数据地址
            packed = 0
            for j in range(count):
                if self.coils.get(start + j, False):
                    packed |= 1 << j
            nbytes = (count + 7) // 8
            return bytes([func, nbytes]) + packed.to_bytes(nbytes, "little")

        return bytes([func | 0x80, 0x01])
