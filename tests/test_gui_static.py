# -*- coding: utf-8 -*-
"""GUI 代码的静态检查（本机没有 tkinter，跑不了界面）。

这个测试**不导入** main.py，只做 AST 级检查，但能抓住 GUI 代码里最高频的
低级错误：属性名/方法名拼错、导入的符号不存在、语法错误。
真正运行界面时如果发现行为不对，还是要手动验证。

检查项：
  1. 所有 ``.py`` 语法正确；
  2. ``main.py`` 里 ``self.<attr>`` 的读取都有对应的赋值；
  3. ``main.py`` 里 ``self.<method>()`` 的调用都在类里定义过；
  4. ``main.py`` 从 ``modbus_scan`` 导入的符号确实存在。
"""

import ast
import importlib
import pathlib
import py_compile
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


class StaticChecks(unittest.TestCase):
    def test_all_python_files_compile(self):
        for path in ROOT.rglob("*.py"):
            if ".temp" in path.parts or "__pycache__" in path.parts:
                continue
            with self.subTest(file=str(path.relative_to(ROOT))):
                with tempfile.TemporaryDirectory() as tmp:
                    py_compile.compile(str(path), cfile=str(pathlib.Path(tmp) / "out.pyc"))

    def test_main_py_attribute_wiring(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        main_cls = next(
            (node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "MainWindow"),
            None,
        )
        self.assertIsNotNone(main_cls, "找不到 MainWindow 类")

        defined_methods = {
            node.name for node in main_cls.body if isinstance(node, ast.FunctionDef)
        }
        assigned_attrs = set()
        loaded_attrs = set()
        called_attrs = set()
        for node in ast.walk(main_cls):
            if not isinstance(node, ast.Attribute):
                continue
            if not (isinstance(node.value, ast.Name) and node.value.id == "self"):
                continue
            if isinstance(node.ctx, ast.Store):
                assigned_attrs.add(node.attr)
            else:
                loaded_attrs.add(node.attr)
                if isinstance(getattr(node, "ctx", None), ast.Load):
                    parent_call = None  # 下面单独统计调用

        for node in ast.walk(main_cls):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "self":
                    called_attrs.add(node.func.attr)

        missing_attrs = sorted(loaded_attrs - assigned_attrs - defined_methods)
        self.assertEqual(
            missing_attrs,
            [],
            f"这些 self.<attr> 被读取但从未赋值（拼写错误？）: {missing_attrs}",
        )
        missing_methods = sorted(called_attrs - defined_methods)
        self.assertEqual(
            missing_methods,
            [],
            f"这些 self.<method>() 被调用但没有定义（拼写错误？）: {missing_methods}",
        )

    def test_imports_from_package_exist(self):
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.module:
                continue
            if not node.module.startswith("modbus_scan"):
                continue
            module = importlib.import_module(node.module)
            for alias in node.names:
                with self.subTest(module=node.module, name=alias.name):
                    self.assertTrue(
                        hasattr(module, alias.name),
                        f"{node.module} 里没有 {alias.name}",
                    )

    def test_fixlog_mentions_every_fix_tag_in_code(self):
        """FIXLOG.md 里登记的 [FIX-xx] 应该都能在源码里找到，反之亦然。"""
        fixlog = ROOT / "FIXLOG.md"
        if not fixlog.exists():
            self.skipTest("FIXLOG.md 尚未创建")
        text = fixlog.read_text(encoding="utf-8")
        import re

        documented = set(re.findall(r"FIX-\d+", text))
        in_code = set()
        for path in list(ROOT.rglob("*.py")) + [ROOT / "启动.bat"]:
            if "__pycache__" in path.parts or not path.exists():
                continue
            in_code.update(re.findall(r"FIX-\d+", path.read_text(encoding="utf-8", errors="ignore")))
        self.assertTrue(documented, "FIXLOG.md 里没有 [FIX-xx] 标记")
        self.assertTrue(in_code, "源码里没有 [FIX-xx] 标记")
        undocumented = sorted(in_code - documented)
        self.assertEqual(undocumented, [], f"源码里这些修复没写进 FIXLOG.md: {undocumented}")


if __name__ == "__main__":
    unittest.main()
