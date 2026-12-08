# -*- coding: utf-8 -*-
"""
Modbus TCP 批量读取工具 v3
- GUI: tkinter (Python 标准库自带，零 DLL 依赖，兼容老 Windows)
- 多功能码批量读取（01/02/03/04）
- 一个 IP 占一行，功能码用背景色区分
- 地址偏移：协议地址(0-based) / 手册地址(1-based)
"""
import sys
import time
import csv
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from queue import Queue, Empty

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    from pymodbus.client import ModbusTcpClient
    from pymodbus.exceptions import ModbusException
    PYMODBUS_OK = True
except Exception:
    try:
        from pymodbus.client.sync import ModbusTcpClient
        from pymodbus.exceptions import ModbusException
        PYMODBUS_OK = True
    except Exception:
        PYMODBUS_OK = False


CODE_NAMES = {1: "01 线圈", 2: "02 离散输入", 3: "03 保持寄存器", 4: "04 输入寄存器"}
CODE_BG = {1: "#e3f2fd", 2: "#e0f7fa", 3: "#e8f5e9", 4: "#f3e5f5"}
CODE_FG = {1: "#1565c0", 2: "#00838f", 3: "#2e7d32", 4: "#6a1b9a"}
STATUS_FG = {"ok": "#2e7d32", "fail": "#c62828", "timeout": "#ef6c00", "error": "#c62828"}


class ScanWorker(threading.Thread):
    """后台批量读取线程"""
    def __init__(self, devices, configs, timeout, workers, result_queue):
        super().__init__(daemon=True)
        self.devices = devices
        self.configs = configs
        self.timeout = timeout
        self.workers = workers
        self._stop = False
        self._queue = result_queue

    def stop(self):
        self._stop = True

    def run(self):
        total = len(self.devices) * len(self.configs)
        done = 0
        self._queue.put(("log", f"[开始] 共 {len(self.devices)} 设备 x {len(self.configs)} 配置 = {total} 任务, 并发={self.workers}"))
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = {
                pool.submit(self._read_one, di, ci, ip, port): (di, ci)
                for di, (ip, port) in enumerate(self.devices)
                for ci in range(len(self.configs))
            }
            for fut in as_completed(futures):
                if self._stop:
                    self._queue.put(("log", "[停止] 用户中断扫描"))
                    break
                di, ci = futures[fut]
                try:
                    status, elapsed, values, err = fut.result()
                except Exception as e:
                    status, elapsed, values, err = "error", 0.0, [], str(e)
                self._queue.put(("result", di, ci, status, elapsed, values, err))
                done += 1
                self._queue.put(("progress", done, total))
        self._queue.put(("finished",))

    def _read_one(self, di, ci, ip, port):
        code, start, count, slave_id = self.configs[ci]
        t0 = time.time()
        code_name = CODE_NAMES.get(code, str(code))
        self._queue.put(("log", f"[{di+1}/{len(self.devices)}] {ip}:{port} -> {code_name} 地址{start} 从站{slave_id} 数量{count} ..."))
        client = ModbusTcpClient(ip, port=port, timeout=self.timeout)
        try:
            if not client.connect():
                self._queue.put(("log", f"  -> 连接失败"))
                return "fail", time.time() - t0, [], "connect failed"
            if code == 1:
                rr = client.read_coils(start, count, slave=slave_id)
            elif code == 2:
                rr = client.read_discrete_inputs(start, count, slave=slave_id)
            elif code == 3:
                rr = client.read_holding_registers(start, count, slave=slave_id)
            else:
                rr = client.read_input_registers(start, count, slave=slave_id)
            if rr.isError():
                err_msg = self._parse_error(rr)
                self._queue.put(("log", f"  -> 异常: {err_msg}"))
                return "fail", time.time() - t0, [], err_msg
            if code in (1, 2):
                values = ["ON" if b else "OFF" for b in rr.bits]
            else:
                values = [str(v) for v in rr.registers]
            elapsed = time.time() - t0
            val_str = " ".join(values[:10]) + (" ..." if len(values) > 10 else "")
            self._queue.put(("log", f"  -> 成功 {elapsed*1000:.0f}ms  值={val_str}"))
            return "ok", elapsed, values, ""
        except ModbusException as e:
            self._queue.put(("log", f"  -> Modbus异常: {e}"))
            return "fail", time.time() - t0, [], f"modbus: {e}"
        except Exception as e:
            self._queue.put(("log", f"  -> 错误: {type(e).__name__}: {e}"))
            return "fail", time.time() - t0, [], f"{type(e).__name__}: {e}"
        finally:
            try:
                client.close()
            except Exception:
                pass

    def _parse_error(self, rr):
        """解析 Modbus 异常响应，返回可读信息"""
        try:
            code = rr.code
            EXCEPTION_MEANINGS = {
                0x01: "01 非法功能码 - 设备不支持该功能码",
                0x02: "02 非法数据地址 - 地址超出范围",
                0x03: "03 非法数据值 - 数量超出范围",
                0x04: "04 从站设备故障",
                0x05: "05 确认 - 需等待后重试",
                0x06: "06 从站忙",
            }
            meaning = EXCEPTION_MEANINGS.get(code, f"未知异常码 {code}")
            func = getattr(rr, 'function_code', None)
            func_info = f"功能码{func}" if func else ""
            return f"{meaning} ({func_info})"
        except Exception:
            return str(rr)


class MainWindow:
    def __init__(self, root):
        self.root = root
        root.title("Modbus TCP 批量读取工具 v3")
        root.state("zoomed")
        self.worker = None
        self.configs = []
        self.col_offsets = {}
        self.status_col = 0
        self._build_ui()
        if not PYMODBUS_OK:
            messagebox.showwarning("依赖缺失", "未检测到 pymodbus，请先安装：pip install pymodbus")

    # ---- 界面构建 ----
    def _build_ui(self):
        # 左右分栏
        left_frame = ttk.Frame(self.root)
        left_frame.pack(side=tk.LEFT, fill=tk.Y, padx=8, pady=8)
        left_frame.configure(width=360)
        left_frame.pack_propagate(False)

        right_frame = ttk.Frame(self.root)
        right_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=8, pady=8)

        # ===== 左侧 =====
        # 设备列表
        gb_dev = ttk.LabelFrame(left_frame, text="设备列表 (IP:端口，每行一个或逗号分隔)")
        gb_dev.pack(fill=tk.X, pady=(0, 8))
        self.txt_devices = tk.Text(gb_dev, height=10, width=42)
        self.txt_devices.pack(fill=tk.X, padx=4, pady=4)
        h1 = ttk.Frame(gb_dev)
        h1.pack(fill=tk.X, padx=4, pady=(0, 4))
        ttk.Button(h1, text="从文件导入…", command=self._on_import).pack(side=tk.LEFT)
        self.lbl_dev_count = ttk.Label(h1, text="设备数: 0")
        self.lbl_dev_count.pack(side=tk.LEFT, padx=8)
        self.txt_devices.bind("<<Modified>>", lambda e: self._update_dev_count())

        # 功能码配置区
        gb_cfg = ttk.LabelFrame(left_frame, text="读取配置 (勾选功能码 → 填地址/数量 → 添加)")
        gb_cfg.pack(fill=tk.X, pady=(0, 8))

        # 功能码：一行 01 02 03 04
        cfg_row1 = ttk.Frame(gb_cfg)
        cfg_row1.pack(fill=tk.X, padx=4, pady=4)
        ttk.Label(cfg_row1, text="功能码:").pack(side=tk.LEFT)
        self.var_codes = []
        for i, name in enumerate(["01 线圈", "02 离散", "03 保持", "04 输入"]):
            var = tk.BooleanVar(value=False)
            self.var_codes.append(var)
            ttk.Checkbutton(cfg_row1, text=name, variable=var).pack(side=tk.LEFT, padx=3)

        # 起始地址 + 地址模式
        cfg_row3 = ttk.Frame(gb_cfg)
        cfg_row3.pack(fill=tk.X, padx=4, pady=4)
        ttk.Label(cfg_row3, text="起始地址:").pack(side=tk.LEFT)
        self.sp_start = ttk.Entry(cfg_row3, width=10)
        self.sp_start.insert(0, "0")
        self.sp_start.pack(side=tk.LEFT, padx=4)
        ttk.Label(cfg_row3, text="地址模式:").pack(side=tk.LEFT, padx=(8, 0))
        self.cb_addr_mode = ttk.Combobox(cfg_row3, width=20, state="readonly")
        self.cb_addr_mode["values"] = ("协议地址(0-based)", "手册地址(1-based)")
        self.cb_addr_mode.current(0)
        self.cb_addr_mode.pack(side=tk.LEFT, padx=4)

        # 读取数量 + 从站ID
        cfg_row4 = ttk.Frame(gb_cfg)
        cfg_row4.pack(fill=tk.X, padx=4, pady=4)
        ttk.Label(cfg_row4, text="读取数量:").pack(side=tk.LEFT)
        self.sp_count = ttk.Entry(cfg_row4, width=10)
        self.sp_count.insert(0, "1")
        self.sp_count.pack(side=tk.LEFT, padx=4)
        ttk.Label(cfg_row4, text="从站ID:").pack(side=tk.LEFT, padx=(8, 0))
        self.sp_slave = ttk.Entry(cfg_row4, width=10)
        self.sp_slave.insert(0, "1")
        self.sp_slave.pack(side=tk.LEFT, padx=4)

        # 添加按钮
        ttk.Button(gb_cfg, text="+ 添加到列表", command=self._on_add_config).pack(fill=tk.X, padx=4, pady=4)

        # 已添加配置列表
        gb_list = ttk.LabelFrame(left_frame, text="已添加的读取配置")
        gb_list.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
        self.lst_configs = tk.Listbox(gb_list, height=3)
        self.lst_configs.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)
        ttk.Button(gb_list, text="删除选中", command=self._on_del_config).pack(side=tk.LEFT, padx=4, pady=(0, 4))
        ttk.Button(gb_list, text="清除全部", command=self._on_clear_configs).pack(side=tk.RIGHT, padx=4, pady=(0, 4))

        # 读取参数
        gb_param = ttk.LabelFrame(left_frame, text="读取参数")
        gb_param.pack(fill=tk.X, pady=(0, 8))
        p_row1 = ttk.Frame(gb_param)
        p_row1.pack(fill=tk.X, padx=4, pady=4)
        ttk.Label(p_row1, text="超时(秒):").pack(side=tk.LEFT)
        self.sp_timeout = ttk.Entry(p_row1, width=8)
        self.sp_timeout.insert(0, "3")
        self.sp_timeout.pack(side=tk.LEFT, padx=4)
        ttk.Label(p_row1, text="并发数:").pack(side=tk.LEFT, padx=(8, 0))
        self.sp_workers = ttk.Entry(p_row1, width=8)
        self.sp_workers.insert(0, "10")
        self.sp_workers.pack(side=tk.LEFT, padx=4)

        # 操作按钮
        hb = ttk.Frame(left_frame)
        hb.pack(fill=tk.X, pady=4)
        self.btn_start = ttk.Button(hb, text="▶ 开始扫描", command=self._on_start)
        self.btn_start.pack(side=tk.LEFT, padx=2, fill=tk.X, expand=True)
        self.btn_stop = ttk.Button(hb, text="■ 停止", command=self._on_stop, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=2, fill=tk.X, expand=True)

        self.progress = ttk.Progressbar(left_frame, mode="determinate")
        self.progress.pack(fill=tk.X, pady=4)
        self.lbl_status = ttk.Label(left_frame, text="就绪")
        self.lbl_status.pack(fill=tk.X)

        # ===== 右侧表格 =====
        right_inner = ttk.Frame(right_frame)
        right_inner.pack(fill=tk.BOTH, expand=True)
        # 功能码色条（在表头上方，用 Label place 定位）
        self.color_bar = tk.Frame(right_inner, bg="#37474f", height=6)
        self.color_bar.pack_propagate(False)
        self.table = ttk.Treeview(right_inner, show="headings", selectmode="browse")
        self.table.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.color_bar.pack(side=tk.TOP, fill=tk.X, before=self.table)
        sb_v = ttk.Scrollbar(right_inner, orient=tk.VERTICAL, command=self.table.yview)
        sb_v.pack(side=tk.RIGHT, fill=tk.Y)
        self.table.configure(yscrollcommand=sb_v.set)
        sb_h = ttk.Scrollbar(right_frame, orient=tk.HORIZONTAL, command=self.table.xview)
        sb_h.pack(side=tk.BOTTOM, fill=tk.X)
        self.table.configure(xscrollcommand=sb_h.set)

        # 日志区
        gb_log = ttk.LabelFrame(right_frame, text="日志 / 报文")
        gb_log.pack(side=tk.BOTTOM, fill=tk.X, pady=(4, 0))
        self.txt_log = tk.Text(gb_log, height=8, wrap=tk.WORD, state=tk.DISABLED, bg="#1e1e1e", fg="#d4d4d4",
                               font=("Consolas", 9))
        self.txt_log.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(4, 0), pady=4)
        sb_log = ttk.Scrollbar(gb_log, orient=tk.VERTICAL, command=self.txt_log.yview)
        sb_log.pack(side=tk.RIGHT, fill=tk.Y)
        self.txt_log.configure(yscrollcommand=sb_log.set)

        ttk.Button(right_frame, text="导出 CSV…", command=self._on_export).pack(side=tk.BOTTOM, anchor=tk.E, pady=4)

    # ---- 配置管理 ----
    def _update_dev_count(self):
        self.txt_devices.edit_modified(False)
        n = len(self._parse_devices())
        self.lbl_dev_count.config(text=f"设备数: {n}")

    def _parse_devices(self):
        text = self.txt_devices.get("1.0", tk.END)
        items = []
        for token in text.replace(",", "\n").splitlines():
            token = token.strip()
            if not token:
                continue
            if ":" in token:
                ip, _, port = token.rpartition(":")
                try:
                    port = int(port)
                except ValueError:
                    continue
                items.append((ip.strip(), port))
            else:
                items.append((token, 502))
        return items

    def _on_import(self):
        path = filedialog.askopenfilename(title="导入设备列表", filetypes=[("文本文件", "*.txt *.csv"), ("所有文件", "*.*")])
        if path:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    self.txt_devices.delete("1.0", tk.END)
                    self.txt_devices.insert("1.0", f.read())
            except Exception as e:
                messagebox.showwarning("导入失败", str(e))

    def _on_add_config(self):
        codes = [i + 1 for i, var in enumerate(self.var_codes) if var.get()]
        if not codes:
            messagebox.showinfo("提示", "请至少勾选一个功能码")
            return
        try:
            raw_start = int(self.sp_start.get())
        except ValueError:
            messagebox.showwarning("错误", "起始地址必须是数字")
            return
        if self.cb_addr_mode.current() == 1:
            start = raw_start - 1
            if start < 0:
                messagebox.showwarning("地址错误", "手册地址不能小于 1")
                return
        else:
            start = raw_start
        try:
            count = int(self.sp_count.get())
            if count < 1 or count > 125:
                raise ValueError
        except ValueError:
            messagebox.showwarning("错误", "读取数量必须是 1-125 的数字")
            return
        try:
            slave_id = int(self.sp_slave.get())
            if slave_id < 0 or slave_id > 255:
                raise ValueError
        except ValueError:
            messagebox.showwarning("错误", "从站ID必须是 0-255 的数字")
            return
        mode_label = "协议" if self.cb_addr_mode.current() == 0 else "手册"
        for code in codes:
            self.configs.append((code, start, count, slave_id))
            name = CODE_NAMES[code]
            self.lst_configs.insert(tk.END, f"{name} | 起始 {raw_start}({mode_label}) | 从站{slave_id} | {count} 个")
        # 清空表单
        for var in self.var_codes:
            var.set(False)
        self.sp_start.delete(0, tk.END)
        self.sp_start.insert(0, "0")
        self.sp_count.delete(0, tk.END)
        self.sp_count.insert(0, "1")
        self.cb_addr_mode.current(0)
        self.sp_slave.delete(0, tk.END)
        self.sp_slave.insert(0, "1")

    def _on_del_config(self):
        sel = self.lst_configs.curselection()
        if not sel:
            return
        row = sel[0]
        self.lst_configs.delete(row)
        self.configs.pop(row)

    def _on_clear_configs(self):
        self.lst_configs.delete(0, tk.END)
        self.configs.clear()

    # ---- 扫描 ----
    def _on_start(self):
        devices = self._parse_devices()
        if not devices:
            messagebox.showinfo("提示", "请先输入设备列表")
            return
        if not self.configs:
            messagebox.showinfo("提示", "请先添加读取配置")
            return
        if not PYMODBUS_OK:
            messagebox.showwarning("依赖缺失", "pymodbus 未安装")
            return
        try:
            timeout = int(self.sp_timeout.get())
            workers = int(self.sp_workers.get())
        except ValueError:
            messagebox.showwarning("错误", "超时和并发数必须是数字")
            return

        self.col_offsets = {}
        offset = 1  # 设备列
        for ci, (code, start, count, slave_id) in enumerate(self.configs):
            self.col_offsets[ci] = offset
            offset += count
        self.status_col = offset

        # 表头
        headers = ["设备"]
        for ci, (code, start, count, slave_id) in enumerate(self.configs):
            for j in range(count):
                headers.append(f"{CODE_NAMES[code].split()[0]}-{start + j}")
        headers.append("状态")
        self.table["columns"] = headers
        for h in headers:
            self.table.heading(h, text=h, anchor=tk.CENTER)
            self.table.column(h, width=65, minwidth=50, anchor=tk.CENTER)
        self.table.column("设备", width=140, minwidth=100)
        self.table.column("状态", width=70, minwidth=50)

        # 功能码色条：用 Label place 定位
        for w in self.color_bar.winfo_children():
            w.destroy()
        col_x = 0
        # 设备列：深灰
        tk.Label(self.color_bar, bg="#37474f", width=140, height=1).place(x=0, y=0)
        col_x = 140
        # 各功能码区域
        for ci, (code, start, count, slave_id) in enumerate(self.configs):
            color = CODE_BG.get(code, "#37474f")
            w = 65 * count
            tk.Label(self.color_bar, bg=color, width=0, height=1).place(x=col_x, y=0, width=w)
            col_x += w
        # 状态列：深灰
        tk.Label(self.color_bar, bg="#37474f", width=0, height=1).place(x=col_x, y=0, width=70)

        # 配置 tag 颜色
        for code, bg, fg in [(1, CODE_BG[1], CODE_FG[1]), (2, CODE_BG[2], CODE_FG[2]),
                             (3, CODE_BG[3], CODE_FG[3]), (4, CODE_BG[4], CODE_FG[4])]:
            self.table.tag_configure(str(code), background=bg, foreground=fg)
        for st, color in STATUS_FG.items():
            self.table.tag_configure(st, foreground=color)

        self.table.delete(*self.table.get_children())

        # 预创建每个设备的行，填入设备列
        for di, (ip, port) in enumerate(devices):
            row_vals = [""] * len(headers)
            row_vals[0] = f"{ip}:{port}"
            self.table.insert("", tk.END, iid=str(di), values=row_vals)

        self.btn_start.config(state=tk.DISABLED)
        self.btn_stop.config(state=tk.NORMAL)
        total_tasks = len(devices) * len(self.configs)
        self.progress["maximum"] = total_tasks
        self.progress["value"] = 0
        self.lbl_status.config(text=f"扫描中… 0/{total_tasks}")
        # 清空日志
        self.txt_log.config(state=tk.NORMAL)
        self.txt_log.delete("1.0", tk.END)
        self.txt_log.config(state=tk.DISABLED)

        self._result_queue = Queue()
        self.worker = ScanWorker(devices, self.configs, timeout, workers, self._result_queue)
        self.worker.start()
        self.root.after(100, self._poll_results)

    def _on_stop(self):
        if self.worker:
            self.worker.stop()
            self.lbl_status.config(text="正在停止…")

    def _poll_results(self):
        q = getattr(self, "_result_queue", None)
        if q is None:
            return
        try:
            while True:
                item = q.get_nowait()
                if item[0] == "log":
                    self._append_log(item[1])
                elif item[0] == "result":
                    _, di, ci, status, elapsed, values, error = item
                    self._fill_result(di, ci, status, elapsed, values, error)
                elif item[0] == "progress":
                    _, done, total = item
                    self.progress["value"] = done
                    self.lbl_status.config(text=f"扫描中… {done}/{total}")
                elif item[0] == "finished":
                    self.btn_start.config(state=tk.NORMAL)
                    self.btn_stop.config(state=tk.DISABLED)
                    self.lbl_status.config(text="完成")
                    return
        except Empty:
            pass
        except Exception:
            pass
        self.root.after(100, self._poll_results)

    def _append_log(self, msg):
        self.txt_log.config(state=tk.NORMAL)
        self.txt_log.insert(tk.END, msg + "\n")
        self.txt_log.see(tk.END)
        self.txt_log.config(state=tk.DISABLED)

    def _fill_result(self, di, ci, status, elapsed, values, error):
        try:
            code = self.configs[ci][0]
            col_start = self.col_offsets[ci]
            count = self.configs[ci][2]
            cols = self.table["columns"]
            children = self.table.get_children()
            if di >= len(children):
                return
            item_id = children[di]
            # 构建完整 values 列表，保留设备列
            old_vals = self.table.item(item_id, "values") or []
            row_vals = list(old_vals) if old_vals else [""] * len(cols)
            while len(row_vals) < len(cols):
                row_vals.append("")
            for j in range(count):
                row_vals[col_start + j] = values[j] if j < len(values) else ""
            status_text = status
            if error:
                status_text = f"{status}\n{error}"
            row_vals[self.status_col] = status_text
            self.table.item(item_id, values=row_vals)
            self.table.item(item_id, tags=(str(code), status))
        except Exception:
            pass

    # ---- 导出 ----
    def _on_export(self):
        path = filedialog.asksaveasfilename(title="导出 CSV", defaultextension=".csv", filetypes=[("CSV", "*.csv")])
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                header1 = ["设备"]
                header2 = ["设备"]
                for ci, (code, start, count, slave_id) in enumerate(self.configs):
                    label = CODE_NAMES[code]
                    for j in range(count):
                        header1.append(label if j == 0 else "")
                        header2.append(str(start + j))
                header1.append("状态")
                header2.append("状态")
                w.writerow(header1)
                w.writerow(header2)
                for item_id in self.table.get_children():
                    row = [self.table.set(item_id, col) for col in self.table["columns"]]
                    w.writerow(row)
            messagebox.showinfo("完成", f"已导出到:\n{path}")
        except Exception as e:
            messagebox.showwarning("导出失败", str(e))


def main():
    root = tk.Tk()
    app = MainWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()
