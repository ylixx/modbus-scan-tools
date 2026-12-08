# -*- coding: utf-8 -*-
"""tests 包：核心逻辑单元测试。

运行方式（仓库根目录）::

    python -m unittest discover -s tests -v

说明：本仓库的 GUI 依赖 tkinter，CI/无头环境里通常没有，所以 GUI 部分用
``test_gui_static.py`` 做 AST 级别的静态检查（属性/方法名拼写、语法）。
"""
