# -*- coding: utf-8 -*-
"""
Modbus TCP 批量读取工具 v4 —— GUI 入口
=====================================

只负责界面与交互，业务逻辑在 ``modbus_scan`` 包里：

    compat.py  pymodbus 版本适配      models.py  数据模型/校验
    worker.py  扫描线程               export.py  CSV 导出

本文件对应的修复（完整说明见仓库根目录 FIXLOG.md）：

* [FIX-04] 扫描期间禁止修改设备/配置（原来可以中途改，导致列错位甚至 IndexError）
* [FIX-05] 表格列用**唯一列 ID** + 可重复的显示标题，重复配置不再冲突
* [FIX-09] 日志区限制最大行数，避免长时间扫描把 Tk Text 撑卡
* [FIX-11] 导入设备列表时按 utf-8 -> gbk 回退（中文 Windows 的常见编码）
* [FIX-14] 关闭窗口时若正在扫描，先确认并停止线程
* [FIX-15] ``zoomed`` 只在 Windows 有效，其它平台回退到固定尺寸
* [FIX-17] 新增"保存/加载工程"（JSON），设备列表、配置、参数可复用
* [FIX-22] 功能码色条改用 Canvas 绘制，并与表格横向滚动联动；
           行配色拆成"背景=功能码 / 前景=状态"，不再互相覆盖
* [FIX-24] 输入框命名 ``sp_*``(Spinbox 语义) -> ``ent_*``(Entry)
* [FIX-25] 新增日志文件 ``.temp/modbus-scan.log``（滚动 3 份）
* [FIX-26] 合规与安全：默认并发降到 5；设备数超过 50 台时二次确认
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import queue
import sys
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from modbus_scan import __version__, compat
from modbus_scan.export import export_csv
from modbus_scan.models import (
    MAX_RETRIES,
    MAX_TIMEOUT,
    MAX_WORKERS,
    MIN_TIMEOUT,
    MIN_WORKERS,
    CODE_NAMES,
    VALUE_FORMATS,
    VALUE_FORMAT_LABELS,
    ScanConfig,
    build_scan_configs,
    parse_devices,
)
from modbus_scan.worker import ResultCollector, ScanWorker

logger = logging.getLogger("modbus_scan.gui")

# --------------------------------------------------------------------------
# 界面常量
# --------------------------------------------------------------------------
CODE_BG = {1: "#e3f2fd", 2: "#e0f7fa", 3: "#e8f5e9", 4: "#f3e5f5"}
CODE_FG = {1: "#1565c0", 2: "#00838f", 3: "#2e7d32", 4: "#6a1b9a"}
#: 状态 -> 文字颜色。[FIX-22] 与功能码配色不再冲突：功能码只管背景，状态只管前景。
STATUS_FG = {"ok": "#2e7d32", "fail": "#c62828", "timeout": "#ef6c00",
             "error": "#c62828", "cancelled": "#757575", "pending": "#9e9e9e"}

BAR_BG = "#37474f"
BAR_HEIGHT = 10
MAX_LOG_LINES = 2000          # [FIX-09]
DEFAULT_TIMEOUT = "3"
DEFAULT_WORKERS = "5"         # [FIX-26] 默认并发从 10 降到 5
DEFAULT_RETRIES = "1"         # [FIX-08]
PROJECT_FILETYPES = [("工程文件", "*.json"), ("所有文件", "*.*")]
BIG_DEVICE_THRESHOLD = 50     # [FIX-26]
BIG_TASK_THRESHOLD = 200      # 设备数 x 配置数，防止少量设备大量配置时无提示
if getattr(sys, "frozen", False):  # PyInstaller onefile: __file__ 指向临时解压目录
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VALUE_FORMAT_LABEL_LIST = [VALUE_FORMAT_LABELS[f] for f in VALUE_FORMATS]


# --------------------------------------------------------------------------
# 日志：文件 + 界面  [FIX-25]
# --------------------------------------------------------------------------
def setup_logging(log_dir: str = os.path.join(BASE_DIR, ".temp")) -> str:
    """配置 ``modbus_scan`` 日志器：滚动文件，返回日志路径。

    约定：worker 只往队列发 ``("log", msg)``；写文件由界面的 ``_append_log``
    统一完成（同一行日志只落盘一次）。
    """
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, "modbus-scan.log")
    root = logging.getLogger("modbus_scan")
    root.setLevel(logging.INFO)
    if not any(isinstance(h, logging.handlers.RotatingFileHandler) for h in root.handlers):
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        root.addHandler(handler)
    return path


def _looks_like_text(value: str) -> bool:
    """粗略判断解码结果是不是文本，避免把二进制当 latin-1 乱码导入。"""
    if not value or "\x00" in value:
        return False
    sample = value[:5000]
    allowed = sum(ch.isprintable() or ch in "\r\n\t" for ch in sample)
    return allowed / len(sample) >= 0.95


# --------------------------------------------------------------------------
# 主窗口
# --------------------------------------------------------------------------
class MainWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title(f"Modbus TCP 批量读取工具 v{__version__}")
        try:  # [FIX-15] zoomed 是 Windows 专有
            root.state("zoomed")
        except tk.TclError:
            root.geometry("1280x820")

        self.worker = None
        self.configs: list[ScanConfig] = []     # 用户添加的配置
        self._scan_configs: list[ScanConfig] = []   # 扫描快照  [FIX-04]
        self._scan_devices = []
        self.collector = ResultCollector()
        self._queue: queue.Queue = queue.Queue()
        self._col_ids: list[str] = []
        self._col_offsets: dict[int, int] = {}
        self._scanning = False
        self._stop_requested = False
        self._repeat_round = 0
        self._repeat_after_id = None
        self._mixed_codes = False

        self._build_ui()
        root.protocol("WM_DELETE_WINDOW", self._on_close)  # [FIX-14]

        if not compat.PYMODBUS_OK:
            messagebox.showwarning(
                "依赖缺失",
                "未检测到 pymodbus，请先安装：\n\n    pip install -r requirements.txt\n\n"
                f"详细信息: {compat.PYMODBUS_IMPORT_ERROR}",
            )
        self._append_log(f"就绪。日志文件: {setup_logging()} | pymodbus: {compat.pymodbus_version()}")

    # ---- 界面构建 ----
    def _build_ui(self):
        left_frame = ttk.Frame(self.root)
        left_frame.pack(side=tk.LEFT, fill=tk.Y, padx=8, pady=8)
        left_frame.configure(width=360)
        left_frame.pack_propagate(False)

        right_frame = ttk.Frame(self.root)
        right_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=8, pady=8)

        # ===== 左侧 =====
        gb_dev = ttk.LabelFrame(left_frame, text="设备列表 (IP:端口，每行一个或逗号分隔)")
        gb_dev.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
        self.txt_devices = tk.Text(gb_dev, height=10, width=42)
        self.txt_devices.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)
        h1 = ttk.Frame(gb_dev)
        h1.pack(fill=tk.X, padx=4, pady=(0, 4))
        self.btn_import = ttk.Button(h1, text="从文件导入…", command=self._on_import)
        self.btn_import.pack(side=tk.LEFT)
        self.lbl_dev_count = ttk.Label(h1, text="设备数: 0")
        self.lbl_dev_count.pack(side=tk.LEFT, padx=8)
        self.txt_devices.bind("<<Modified>>", lambda e: self._update_dev_count())

        # 功能码配置区
        gb_cfg = ttk.LabelFrame(left_frame, text="读取配置 (勾选功能码 → 填地址/数量 → 添加)")
        gb_cfg.pack(fill=tk.X, pady=(0, 8))

        cfg_row1 = ttk.Frame(gb_cfg)
        cfg_row1.pack(fill=tk.X, padx=4, pady=4)
        ttk.Label(cfg_row1, text="功能码:").pack(side=tk.LEFT)
        self.var_codes = []
        for i, name in enumerate(["01 线圈", "02 离散", "03 保持", "04 输入"]):
            var = tk.BooleanVar(value=False)
            self.var_codes.append(var)
            ttk.Checkbutton(cfg_row1, text=name, variable=var).pack(side=tk.LEFT, padx=3)

        cfg_row2 = ttk.Frame(gb_cfg)
        cfg_row2.pack(fill=tk.X, padx=4, pady=(0, 4))
        ttk.Label(cfg_row2, text="快捷:").pack(side=tk.LEFT)
        self.btn_codes_all = ttk.Button(
            cfg_row2, text="全选", width=6, command=lambda: self._on_toggle_codes(True)
        )
        self.btn_codes_all.pack(side=tk.LEFT, padx=3)
        self.btn_codes_none = ttk.Button(
            cfg_row2, text="全不选", width=8, command=lambda: self._on_toggle_codes(False)
        )
        self.btn_codes_none.pack(side=tk.LEFT, padx=3)

        cfg_row3 = ttk.Frame(gb_cfg)
        cfg_row3.pack(fill=tk.X, padx=4, pady=4)
        ttk.Label(cfg_row3, text="起始地址:").pack(side=tk.LEFT)
        self.ent_start = ttk.Entry(cfg_row3, width=10)     # [FIX-24] sp_ -> ent_
        self.ent_start.insert(0, "0")
        self.ent_start.pack(side=tk.LEFT, padx=4)
        ttk.Label(cfg_row3, text="地址模式:").pack(side=tk.LEFT, padx=(8, 0))
        self.cb_addr_mode = ttk.Combobox(cfg_row3, width=20, state="readonly")
        self.cb_addr_mode["values"] = ("协议地址(0-based)", "手册地址(1-based)")
        self.cb_addr_mode.current(0)
        self.cb_addr_mode.pack(side=tk.LEFT, padx=4)

        cfg_row4 = ttk.Frame(gb_cfg)
        cfg_row4.pack(fill=tk.X, padx=4, pady=4)
        ttk.Label(cfg_row4, text="读取数量:").pack(side=tk.LEFT)
        self.ent_count = ttk.Entry(cfg_row4, width=10)
        self.ent_count.insert(0, "1")
        self.ent_count.pack(side=tk.LEFT, padx=4)
        ttk.Label(cfg_row4, text="从站ID:").pack(side=tk.LEFT, padx=(8, 0))
        self.ent_slave = ttk.Entry(cfg_row4, width=10)
        self.ent_slave.insert(0, "1")
        self.ent_slave.pack(side=tk.LEFT, padx=4)

        cfg_row5 = ttk.Frame(gb_cfg)
        cfg_row5.pack(fill=tk.X, padx=4, pady=4)
        ttk.Label(cfg_row5, text="数值显示:").pack(side=tk.LEFT)
        self.cb_value_format = ttk.Combobox(
            cfg_row5, width=18, state="readonly", values=VALUE_FORMAT_LABEL_LIST
        )
        self.cb_value_format.current(0)
        self.cb_value_format.pack(side=tk.LEFT, padx=4)

        self.btn_add_cfg = ttk.Button(gb_cfg, text="+ 添加到列表", command=self._on_add_config)
        self.btn_add_cfg.pack(fill=tk.X, padx=4, pady=4)

        gb_list = ttk.LabelFrame(left_frame, text="已添加的读取配置")
        gb_list.pack(fill=tk.X, pady=(0, 8))
        self.lst_configs = tk.Listbox(gb_list, height=10)
        self.lst_configs.pack(fill=tk.X, padx=4, pady=4)
        list_btns = ttk.Frame(gb_list)
        list_btns.pack(fill=tk.X, padx=4, pady=(0, 4))
        self.btn_edit_cfg = ttk.Button(list_btns, text="编辑", width=6, command=self._on_edit_config)
        self.btn_edit_cfg.pack(side=tk.LEFT, padx=2)
        self.btn_move_up = ttk.Button(
            list_btns, text="↑", width=3, command=lambda: self._on_move_config(-1)
        )
        self.btn_move_up.pack(side=tk.LEFT, padx=2)
        self.btn_move_down = ttk.Button(
            list_btns, text="↓", width=3, command=lambda: self._on_move_config(1)
        )
        self.btn_move_down.pack(side=tk.LEFT, padx=2)
        self.btn_del_cfg = ttk.Button(list_btns, text="删除", width=6, command=self._on_del_config)
        self.btn_del_cfg.pack(side=tk.LEFT, padx=2)
        self.btn_clear_cfg = ttk.Button(
            list_btns, text="清除全部", command=self._on_clear_configs
        )
        self.btn_clear_cfg.pack(side=tk.RIGHT, padx=2)

        gb_param = ttk.LabelFrame(left_frame, text="读取参数")
        gb_param.pack(fill=tk.X, pady=(0, 8))
        p_row1 = ttk.Frame(gb_param)
        p_row1.pack(fill=tk.X, padx=4, pady=4)
        ttk.Label(p_row1, text="超时(秒):").pack(side=tk.LEFT)
        self.ent_timeout = ttk.Entry(p_row1, width=8)
        self.ent_timeout.insert(0, DEFAULT_TIMEOUT)
        self.ent_timeout.pack(side=tk.LEFT, padx=4)
        ttk.Label(p_row1, text="并发数:").pack(side=tk.LEFT, padx=(8, 0))
        self.ent_workers = ttk.Entry(p_row1, width=8)
        self.ent_workers.insert(0, DEFAULT_WORKERS)
        self.ent_workers.pack(side=tk.LEFT, padx=4)
        ttk.Label(p_row1, text="重试:").pack(side=tk.LEFT, padx=(8, 0))
        self.ent_retries = ttk.Entry(p_row1, width=6)      # [FIX-08]
        self.ent_retries.insert(0, DEFAULT_RETRIES)
        self.ent_retries.pack(side=tk.LEFT, padx=4)

        p_row2 = ttk.Frame(gb_param)
        p_row2.pack(fill=tk.X, padx=4, pady=(0, 4))
        self.var_repeat = tk.BooleanVar(value=False)
        self.chk_repeat = ttk.Checkbutton(
            p_row2, text="自动重扫", variable=self.var_repeat
        )
        self.chk_repeat.pack(side=tk.LEFT)
        ttk.Label(p_row2, text="间隔(秒):").pack(side=tk.LEFT, padx=(8, 0))
        self.ent_repeat_interval = ttk.Entry(p_row2, width=6)
        self.ent_repeat_interval.insert(0, "5")
        self.ent_repeat_interval.pack(side=tk.LEFT, padx=4)
        ttk.Label(p_row2, text="轮数(0=无限):").pack(side=tk.LEFT, padx=(8, 0))
        self.ent_repeat_rounds = ttk.Entry(p_row2, width=6)
        self.ent_repeat_rounds.insert(0, "0")
        self.ent_repeat_rounds.pack(side=tk.LEFT, padx=4)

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

        # 工程保存/加载  [FIX-17]
        pj = ttk.Frame(left_frame)
        pj.pack(fill=tk.X, pady=(4, 0))
        self.btn_save_project = ttk.Button(pj, text="保存工程…", command=self._on_save_project)
        self.btn_save_project.pack(side=tk.LEFT, padx=2, fill=tk.X, expand=True)
        self.btn_load_project = ttk.Button(pj, text="加载工程…", command=self._on_load_project)
        self.btn_load_project.pack(side=tk.LEFT, padx=2, fill=tk.X, expand=True)

        # ===== 右侧表格 =====
        right_inner = ttk.Frame(right_frame)
        right_inner.pack(fill=tk.BOTH, expand=True)

        # 功能码色条：Canvas 绘制，与表格横向滚动联动  [FIX-22]
        self.color_bar = tk.Canvas(right_inner, height=BAR_HEIGHT, bg=BAR_BG,
                                   highlightthickness=0)
        self.color_bar.pack(side=tk.TOP, fill=tk.X)

        self.table = ttk.Treeview(right_inner, show="headings", selectmode="browse")
        self.table.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb_v = ttk.Scrollbar(right_inner, orient=tk.VERTICAL, command=self.table.yview)
        sb_v.pack(side=tk.RIGHT, fill=tk.Y)
        self.table.configure(yscrollcommand=sb_v.set)
        self.sb_h = ttk.Scrollbar(right_frame, orient=tk.HORIZONTAL, command=self.table.xview)
        self.sb_h.pack(side=tk.BOTTOM, fill=tk.X)
        self.table.configure(xscrollcommand=self._on_xview)   # [FIX-22] 联动色条
        self.table.bind("<ButtonRelease-1>", lambda e: self.root.after(80, self._rebuild_color_bar))

        # 日志区
        gb_log = ttk.LabelFrame(right_frame, text="日志 / 报文")
        gb_log.pack(side=tk.BOTTOM, fill=tk.X, pady=(4, 0))
        self.txt_log = tk.Text(gb_log, height=8, wrap=tk.WORD, state=tk.DISABLED, bg="#1e1e1e",
                               fg="#d4d4d4", font=("Consolas", 9))
        self.txt_log.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(4, 0), pady=4)
        sb_log = ttk.Scrollbar(gb_log, orient=tk.VERTICAL, command=self.txt_log.yview)
        sb_log.pack(side=tk.RIGHT, fill=tk.Y)
        self.txt_log.configure(yscrollcommand=sb_log.set)

        bottom = ttk.Frame(right_frame)
        bottom.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Button(bottom, text="导出 CSV…", command=self._on_export).pack(side=tk.RIGHT, anchor=tk.E, pady=4)
        self.lbl_legend = ttk.Label(bottom, text="")
        self.lbl_legend.pack(side=tk.LEFT, anchor=tk.W)

        self._edit_widgets = [
            self.txt_devices, self.btn_import, self.btn_add_cfg,
            self.btn_codes_all, self.btn_codes_none,
            self.btn_edit_cfg, self.btn_move_up, self.btn_move_down,
            self.btn_del_cfg, self.btn_clear_cfg, self.lst_configs,
            self.ent_start, self.ent_count, self.ent_slave,
            self.cb_addr_mode, self.cb_value_format,
            self.chk_repeat, self.ent_repeat_interval, self.ent_repeat_rounds,
            self.btn_save_project, self.btn_load_project,
        ]

    # ---- 设备列表 ----
    def _update_dev_count(self):
        self.txt_devices.edit_modified(False)
        devices, _ = parse_devices(self.txt_devices.get("1.0", tk.END))
        self.lbl_dev_count.config(text=f"设备数: {len(devices)}")

    def _parse_devices(self):
        """解析并把解析告警一次性提示给用户。 [FIX-10]"""
        devices, warnings = parse_devices(self.txt_devices.get("1.0", tk.END))
        if warnings:
            shown = warnings[:10]
            if len(warnings) > 10:
                shown.append(f"…共 {len(warnings)} 条问题")
            self._append_log("[提示] 设备列表解析告警:\n  " + "\n  ".join(shown))
        return devices

    def _on_import(self):
        if self._scanning:
            messagebox.showinfo("提示", "扫描进行中，请先停止或等待完成再导入")
            return
        path = filedialog.askopenfilename(
            title="导入设备列表",
            filetypes=[("文本文件", "*.txt *.csv"), ("所有文件", "*.*")],
        )
        if not path:
            return
        # [FIX-11] 中文 Windows 下的清单常常是 GBK；同时校验解码结果，
        # 不再用 latin-1 无脑兜底把二进制/UTF-16 读成乱码。
        text = None
        last_error = None
        for encoding in ("utf-8-sig", "utf-16", "gbk", "gb18030"):
            try:
                with open(path, "r", encoding=encoding) as handle:
                    candidate = handle.read()
            except Exception as exc:
                last_error = exc
                continue
            if _looks_like_text(candidate):
                text = candidate
                break
            last_error = f"{encoding} 解码结果不像文本"
        if text is None:
            messagebox.showwarning("导入失败", f"无法识别文本编码或文件内容异常: {last_error}")
            return
        self.txt_devices.delete("1.0", tk.END)
        self.txt_devices.insert("1.0", text)
        self._update_dev_count()
        self._append_log(f"[导入] 从 {os.path.basename(path)} 导入设备列表")

    # ---- 读取配置 ----
    def _on_add_config(self):
        codes = [i + 1 for i, var in enumerate(self.var_codes) if var.get()]
        try:
            raw_start = int(self.ent_start.get().strip())
            count = int(self.ent_count.get().strip())
            slave_id = int(self.ent_slave.get().strip())
        except ValueError:
            messagebox.showwarning("错误", "起始地址 / 读取数量 / 从站ID 都必须是整数")
            return
        # 校验与构造统一交给 models，GUI 只负责提示  [FIX-10][FIX-21]
        try:
            new_configs, warnings = build_scan_configs(
                codes, raw_start, count, slave_id, self.cb_addr_mode.current(),
                VALUE_FORMATS[self.cb_value_format.current()],
            )
        except ValueError as exc:
            messagebox.showwarning("错误", str(exc))
            return
        for cfg in new_configs:
            self.configs.append(cfg)
            self.lst_configs.insert(tk.END, cfg.list_label)
        for msg in warnings:
            self._append_log(f"[提示] {msg}")
        for var in self.var_codes:
            var.set(False)
        self.ent_start.delete(0, tk.END)
        self.ent_start.insert(0, "0")
        self.ent_count.delete(0, tk.END)
        self.ent_count.insert(0, "1")
        self.ent_slave.delete(0, tk.END)
        self.ent_slave.insert(0, "1")
        self.cb_addr_mode.current(0)
        self.cb_value_format.current(0)

    def _on_toggle_codes(self, selected: bool):
        for var in self.var_codes:
            var.set(selected)

    def _on_edit_config(self):
        """把选中的配置回填到输入区并移除，编辑后再“添加到列表”。"""
        sel = self.lst_configs.curselection()
        if not sel:
            return
        idx = sel[0]
        cfg = self.configs.pop(idx)
        self.lst_configs.delete(idx)
        for i, var in enumerate(self.var_codes):
            var.set(i + 1 == cfg.code)
        self.ent_start.delete(0, tk.END)
        self.ent_start.insert(0, str(cfg.display_start))
        self.ent_count.delete(0, tk.END)
        self.ent_count.insert(0, str(cfg.count))
        self.ent_slave.delete(0, tk.END)
        self.ent_slave.insert(0, str(cfg.slave_id))
        self.cb_addr_mode.current(cfg.addr_mode)
        if cfg.value_format in VALUE_FORMATS:
            self.cb_value_format.current(VALUE_FORMATS.index(cfg.value_format))
        self._append_log("[编辑] 已把选中配置回填到输入区，修改后请重新添加")

    def _on_move_config(self, delta: int):
        sel = self.lst_configs.curselection()
        if not sel:
            return
        idx = sel[0]
        target = idx + delta
        if not (0 <= target < len(self.configs)):
            return
        self.configs[idx], self.configs[target] = self.configs[target], self.configs[idx]
        self.lst_configs.delete(0, tk.END)
        for cfg in self.configs:
            self.lst_configs.insert(tk.END, cfg.list_label)
        self.lst_configs.selection_set(target)

    def _on_del_config(self):
        sel = self.lst_configs.curselection()
        if not sel:
            return
        self.lst_configs.delete(sel[0])
        self.configs.pop(sel[0])

    def _on_clear_configs(self):
        self.lst_configs.delete(0, tk.END)
        self.configs.clear()

    # ---- 工程保存/加载  [FIX-17] ----
    def _on_save_project(self):
        if self._scanning:
            messagebox.showinfo("提示", "扫描进行中，请先停止或等待完成再保存工程")
            return
        path = filedialog.asksaveasfilename(
            title="保存工程", defaultextension=".json",
            filetypes=PROJECT_FILETYPES,
        )
        if not path:
            return
        data = {
            "tool": "modbus-scan-tools",
            "version": 1,
            "devices_text": self.txt_devices.get("1.0", tk.END).strip(),
            "configs": [
                {
                    "code": cfg.code,
                    "raw_start": cfg.display_start,
                    "count": cfg.count,
                    "slave_id": cfg.slave_id,
                    "addr_mode": cfg.addr_mode,
                    "value_format": cfg.value_format,
                }
                for cfg in self.configs
            ],
            "timeout": self.ent_timeout.get().strip(),
            "workers": self.ent_workers.get().strip(),
            "retries": self.ent_retries.get().strip(),
        }
        try:
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
            self._append_log(f"[工程] 已保存到 {path}")
        except Exception as exc:
            messagebox.showwarning("保存失败", str(exc))

    def _on_load_project(self):
        if self._scanning:
            messagebox.showinfo("提示", "扫描进行中，请先停止或等待完成再加载工程")
            return
        path = filedialog.askopenfilename(title="加载工程", filetypes=PROJECT_FILETYPES)
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception as exc:
            messagebox.showwarning("加载失败", f"无法解析工程文件: {exc}")
            return
        self.txt_devices.delete("1.0", tk.END)
        self.txt_devices.insert("1.0", data.get("devices_text", ""))
        self._on_clear_configs()
        for item in data.get("configs", []):
            try:
                configs, _ = build_scan_configs(
                    [int(item["code"])],
                    int(item["raw_start"]),
                    int(item["count"]),
                    int(item.get("slave_id", 1)),
                    int(item.get("addr_mode", 0)),
                    item.get("value_format", "dec"),
                )
            except (ValueError, KeyError, TypeError) as exc:
                self._append_log(f"[工程] 跳过一条非法配置 {item}: {exc}")
                continue
            for cfg in configs:
                self.configs.append(cfg)
                self.lst_configs.insert(tk.END, cfg.list_label)
        for widget, key, default in (
            (self.ent_timeout, "timeout", DEFAULT_TIMEOUT),
            (self.ent_workers, "workers", DEFAULT_WORKERS),
            (self.ent_retries, "retries", DEFAULT_RETRIES),
        ):
            widget.delete(0, tk.END)
            widget.insert(0, str(data.get(key, default)))
        self.cb_value_format.current(0)
        self._update_dev_count()
        self._append_log(f"[工程] 已加载 {os.path.basename(path)}")

    # ---- 扫描 ----
    def _on_start(self, auto: bool = False):
        if self._scanning:
            return
        self._stop_requested = False
        if auto:
            self._repeat_round += 1
        else:
            self._repeat_round = 0
        devices = self._parse_devices()
        if not devices:
            messagebox.showinfo("提示", "请先输入设备列表")
            return
        if not self.configs:
            messagebox.showinfo("提示", "请先添加读取配置")
            return
        if not compat.PYMODBUS_OK:
            messagebox.showwarning("依赖缺失", "pymodbus 未安装，请执行 pip install -r requirements.txt")
            return
        try:
            timeout = float(self.ent_timeout.get().strip())
            if not (MIN_TIMEOUT <= timeout <= MAX_TIMEOUT):
                raise ValueError
        except ValueError:
            messagebox.showwarning("错误", f"超时必须是 {MIN_TIMEOUT}-{MAX_TIMEOUT} 之间的数字")
            return
        try:
            workers = int(self.ent_workers.get().strip())
            if not (MIN_WORKERS <= workers <= MAX_WORKERS):
                raise ValueError
        except ValueError:
            messagebox.showwarning("错误", f"并发数必须是 {MIN_WORKERS}-{MAX_WORKERS} 的整数")
            return
        try:
            retries = int(self.ent_retries.get().strip())
            if not (0 <= retries <= MAX_RETRIES):
                raise ValueError
        except ValueError:
            messagebox.showwarning("错误", f"重试次数必须是 0-{MAX_RETRIES} 的整数")
            return

        repeat_interval = 5.0
        repeat_rounds = 0
        if self.var_repeat.get():
            try:
                repeat_interval = float(self.ent_repeat_interval.get().strip())
                if repeat_interval < 0.5:
                    raise ValueError
                repeat_rounds = int(self.ent_repeat_rounds.get().strip())
                if repeat_rounds < 0:
                    raise ValueError
            except ValueError:
                messagebox.showwarning("错误", "自动重扫间隔至少 0.5 秒，轮数必须是非负整数")
                return
            if repeat_rounds > 0 and self._repeat_round >= repeat_rounds:
                self._append_log("[自动重扫] 已完成指定轮数，不再继续")
                return

        # [FIX-26] 大批量目标二次确认，避免误把整段网段粘进来就开扫
        total_tasks = len(devices) * len(self.configs)
        if not auto and (len(devices) > BIG_DEVICE_THRESHOLD or total_tasks > BIG_TASK_THRESHOLD):
            if not messagebox.askyesno(
                "确认",
                f"当前目标 {len(devices)} 台设备 x {len(self.configs)} 配置 = {total_tasks} 项读取，"
                "确认发起批量读取？\n请确保你已获得这些设备的访问授权。",
            ):
                return

        # [FIX-04] 快照：worker 只认这份拷贝，扫描期间改配置不会影响结果
        self._scan_devices = list(devices)
        self._scan_configs = list(self.configs)

        self._build_table()

        self._collector_reset()
        self.btn_start.config(state=tk.DISABLED)
        self.btn_stop.config(state=tk.NORMAL)
        self._set_scanning(True)
        self.progress["maximum"] = total_tasks
        self.progress["value"] = 0
        self.lbl_status.config(
            text=f"扫描中… 0/{total_tasks}" + (f"（第 {self._repeat_round} 轮）" if auto else "")
        )
        self._append_log(
            f"[{'自动重扫' if auto else '开始'}] "
            f"{len(self._scan_devices)} 设备 x {len(self._scan_configs)} 配置，"
            f"并发={workers} 超时={timeout}s 重试={retries}"
        )

        self._queue = queue.Queue()
        self.worker = ScanWorker(
            self._scan_devices,
            self._scan_configs,
            timeout,
            workers,
            self._queue,
            retries=retries,
        )
        self.worker.start()
        self.root.after(100, self._poll_results)

    def _on_stop(self):
        self._stop_requested = True
        self._cancel_repeat()
        if self.worker:
            self.worker.stop()
            self.lbl_status.config(text="正在停止…")
            self._append_log("[停止] 已请求停止，等待进行中的读取返回…")

    def _cancel_repeat(self):
        if self._repeat_after_id is not None:
            try:
                self.root.after_cancel(self._repeat_after_id)
            except tk.TclError:
                pass
            self._repeat_after_id = None

    def _schedule_repeat(self):
        """扫描完成后按用户设置安排下一轮，手动停止则不继续。"""
        if not self.var_repeat.get() or self._stop_requested:
            return
        try:
            interval = max(0.5, float(self.ent_repeat_interval.get().strip()))
            rounds = int(self.ent_repeat_rounds.get().strip())
        except ValueError:
            self._append_log("[自动重扫] 参数非法，已停止自动重扫")
            return
        if rounds > 0 and self._repeat_round >= rounds:
            self._append_log(f"[自动重扫] 已完成 {self._repeat_round} 轮，停止")
            return
        self._cancel_repeat()
        self._repeat_after_id = self.root.after(
            int(interval * 1000), lambda: self._on_start(auto=True)
        )
        self._append_log(f"[自动重扫] {interval:g}s 后开始第 {self._repeat_round + 1} 轮")

    def _on_close(self):  # [FIX-14]
        self._cancel_repeat()
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno("确认退出", "扫描仍在进行中，确定要退出吗？"):
                return
            self.worker.stop()
        self.root.destroy()

    def _set_scanning(self, scanning: bool):  # [FIX-04]
        self._scanning = scanning
        state = tk.DISABLED if scanning else tk.NORMAL
        for widget in self._edit_widgets:
            try:
                widget.config(state=state)
            except tk.TclError:
                pass
        if scanning:
            self.txt_devices.config(state=tk.DISABLED)

    def _collector_reset(self):
        self.collector = ResultCollector()

    # ---- 表格 ----
    def _build_table(self):
        """建立表头与列。 [FIX-05] 用唯一列 ID，标题允许重复。"""
        value_labels = []
        self._col_offsets = {}
        offset = 0
        for ci, cfg in enumerate(self._scan_configs):
            self._col_offsets[ci] = offset
            value_labels.extend(cfg.column_labels)
            offset += cfg.count

        self._col_ids = ["dev"] + [f"c{i}" for i in range(len(value_labels))]
        self._col_ids += ["status", "elapsed", "error"]
        labels = ["设备"] + value_labels + ["状态", "耗时(ms)", "错误"]

        self.table["columns"] = self._col_ids
        for cid, label in zip(self._col_ids, labels):
            self.table.heading(cid, text=label, anchor=tk.CENTER)
            self.table.column(cid, width=65, minwidth=40, anchor=tk.CENTER)
        self.table.column("dev", width=150, minwidth=90, anchor=tk.W)
        self.table.column("status", width=110, minwidth=60)
        self.table.column("elapsed", width=70, minwidth=50)
        self.table.column("error", width=240, minwidth=80, anchor=tk.W)

        # [FIX-22] 功能码只配背景、状态只配前景，两者不再争同一个选项
        for code, bg in CODE_BG.items():
            self.table.tag_configure(f"code{code}", background=bg)
        for status, color in STATUS_FG.items():
            self.table.tag_configure(f"st_{status}", foreground=color)

        self.table.delete(*self.table.get_children())
        for di, device in enumerate(self._scan_devices):
            row_vals = [""] * len(self._col_ids)
            row_vals[0] = device.label
            self.table.insert("", tk.END, iid=str(di), values=row_vals)

        # 一行设备含多种功能码时，行背景色无法表达所有列，改由色条标识
        self._mixed_codes = len({cfg.code for cfg in self._scan_configs}) > 1
        self._rebuild_color_bar()
        self._update_legend()

    def _update_legend(self):
        codes = sorted({cfg.code for cfg in self._scan_configs})
        text = "  ".join(f"■ {CODE_NAMES[c]}" for c in codes) if codes else ""
        if len(codes) > 1:
            text += "  |  色条按列标识功能码"
        self.lbl_legend.config(text=text)

    def _rebuild_color_bar(self):  # [FIX-22]
        """按各列当前实际宽度重画色条，并与表格横向滚动联动。"""
        canvas = self.color_bar
        canvas.delete("all")
        if not self._col_ids:
            return
        widths = []
        for cid in self._col_ids:
            try:
                widths.append(int(self.table.column(cid, "width")))
            except tk.TclError:
                widths.append(65)
        x = 0
        # 设备列 / 状态列用底色
        for idx, (cid, width) in enumerate(zip(self._col_ids, widths)):
            if cid == "dev" or cid in ("status", "elapsed", "error"):
                color = BAR_BG
            else:
                cfg = self._config_of_value_col(idx - 1)
                color = CODE_BG.get(cfg.code, BAR_BG) if cfg else BAR_BG
            canvas.create_rectangle(x, 0, x + width, BAR_HEIGHT, fill=color, outline="")
            x += width
        total = max(x, 1)
        canvas.configure(scrollregion=(0, 0, total, BAR_HEIGHT))
        self._bar_total = total

    def _config_of_value_col(self, value_index: int):
        for ci, cfg in enumerate(self._scan_configs):
            start = self._col_offsets.get(ci, -1)
            if start <= value_index < start + cfg.count:
                return cfg
        return None

    def _on_xview(self, *args):  # [FIX-22] 横向滚动时同步色条
        self.sb_h.set(*args)
        if args:
            try:
                self.color_bar.xview_moveto(float(args[0]))
            except (ValueError, tk.TclError):
                pass

    # ---- 结果轮询 ----
    def _poll_results(self):
        try:
            while True:
                item = self._queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._append_log(item[1])
                elif kind == "result":
                    _, di, ci, result = item
                    self.collector.store(di, ci, result)     # [FIX-06]
                    self._fill_result(di, ci, result)
                elif kind == "progress":
                    _, done, total = item
                    self.progress["value"] = done
                    self.lbl_status.config(text=f"扫描中… {done}/{total}")
                elif kind == "finished":
                    self._set_scanning(False)
                    self.btn_start.config(state=tk.NORMAL)
                    self.btn_stop.config(state=tk.DISABLED)
                    self.lbl_status.config(
                        text="完成" + (f"（第 {self._repeat_round} 轮）" if self._repeat_round else "")
                    )
                    self._append_log("[完成] 扫描结束")
                    self._schedule_repeat()
                    return
        except queue.Empty:
            pass
        except Exception:
            logger.exception("结果轮询异常")   # [FIX-20] 不再静默吞掉
        self.root.after(100, self._poll_results)

    def _append_log(self, msg: str):
        """界面日志 + 日志文件。[FIX-09] 限制最大行数，[FIX-25] 同步落盘。"""
        text = self.txt_log
        text.config(state=tk.NORMAL)
        text.insert(tk.END, msg + "\n")
        try:
            line_count = int(text.index("end-1c").split(".")[0])
            if line_count > MAX_LOG_LINES:
                text.delete("1.0", f"{line_count - MAX_LOG_LINES}.0")
        except tk.TclError:
            pass
        text.see(tk.END)
        text.config(state=tk.DISABLED)
        logger.info(msg)

    def _fill_result(self, di: int, ci: int, result):
        try:
            iid = str(di)
            if self.table.exists(iid) is False:
                return
            values = list(self.table.item(iid, "values") or [])
            while len(values) < len(self._col_ids):
                values.append("")
            start = self._col_offsets[ci]
            count = self._scan_configs[ci].count
            for j in range(count):
                values[1 + start + j] = result.values[j] if j < len(result.values) else ""
            self.table.item(iid, values=values)
            # 行配色：背景=功能码，前景=状态  [FIX-22]
            code = self._scan_configs[ci].code
            if self._mixed_codes:
                tags = (f"st_{result.status}",)
            else:
                tags = (f"st_{result.status}", f"code{code}")
            self.table.item(iid, tags=tags)
            self._refresh_meta_columns(di)
        except Exception:
            logger.exception("刷新表格失败 di=%s ci=%s", di, ci)  # [FIX-20]

    def _refresh_meta_columns(self, di: int):
        """状态/耗时/错误三列按设备汇总，不再被最后一条覆盖。 [FIX-06]"""
        n_cfg = len(self._scan_configs)
        iid = str(di)
        if self.table.exists(iid) is False:
            return
        values = list(self.table.item(iid, "values") or [])
        while len(values) < len(self._col_ids):
            values.append("")
        values[self._col_ids.index("status")] = self.collector.device_status(di, n_cfg)
        values[self._col_ids.index("elapsed")] = (
            f"{self.collector.device_elapsed(di, n_cfg) * 1000:.0f}"
        )
        values[self._col_ids.index("error")] = self.collector.device_errors(di, n_cfg)
        self.table.item(iid, values=values)

    # ---- 导出 ----
    def _on_export(self):
        if not self._scan_configs or not self._scan_devices:
            messagebox.showinfo("提示", "还没有可导出的扫描结果")
            return
        if self._scanning and not messagebox.askyesno(
            "提示", "扫描尚未结束，当前导出的是已收到的部分结果。仍然继续？"
        ):
            return
        path = filedialog.asksaveasfilename(
            title="导出 CSV", defaultextension=".csv", filetypes=[("CSV", "*.csv")]
        )
        if not path:
            return
        try:
            n_cfg = len(self._scan_configs)
            export_csv(
                path,
                self._scan_devices,
                self._scan_configs,
                self.collector.results,
                status_of=lambda di: self.collector.device_status(di, n_cfg),
                errors_of=lambda di: self.collector.device_errors(di, n_cfg),
                elapsed_of=lambda di: self.collector.device_elapsed(di, n_cfg),
            )
            self._append_log(f"[导出] CSV 已保存到 {path}")
            messagebox.showinfo("完成", f"已导出到:\n{path}")
        except Exception as exc:
            logger.exception("导出失败")
            messagebox.showwarning("导出失败", str(exc))


def main():
    setup_logging()
    logger.info("启动 v%s | pymodbus=%s | ok=%s",
                __version__, compat.pymodbus_version(), compat.PYMODBUS_OK)
    root = tk.Tk()
    MainWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()
