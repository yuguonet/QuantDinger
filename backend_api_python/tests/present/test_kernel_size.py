# -*- coding: utf-8 -*-
"""test_kernel_size.py — 展示层内核结构门禁（可断言，禁静默）。

2026-12-04 用户裁定：**全部文件长度约束废除**。本文件原有一整套行数门禁
（内核/程序层/退役对象的上限、下限、登记漂移 ±30 校验），一并移除；
废除前的最后口径（git 历史可查）：kernel cap 900 / floor 600、
program cap 1350、retire cap 1596。

保留的只有两条**非长度**结构断言：
  ① 内核三模块必须存在（删了也别静默 —— 结构性断言而非 import 断言）；
  ② 内核不得含任何策略内容（用户裁定：策略只在 auto/strategies/）。
"""
import io
import os
import re

# tests/present/test_kernel_size.py → tests/present → tests → backend_api_python
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PRESENT_DIR = os.path.join(_ROOT, "app", "market_cn", "auto", "core", "present")

MODULES = ["contract.py", "runner.py", "realtime.py"]


def test_kernel_modules_exist():
    """内核三模块必须存在（删了也别静默 —— 结构性断言而非 import 断言）。"""
    for name in MODULES:
        assert os.path.exists(os.path.join(PRESENT_DIR, name)), \
            "展示层内核模块缺失: %s" % name


def test_no_strategy_content_in_kernel():
    """内核不得含任何策略内容（用户裁定：策略只在 auto/strategies/）。"""
    banned_lit = ("STRATEGY_KEY", "register_strategy",
                  "from app.market_cn.auto.strategies",
                  "import app.market_cn.auto.strategies")
    banned_re = re.compile(r"class\s+\w*Strategy\b")
    for name in MODULES:
        with io.open(os.path.join(PRESENT_DIR, name), encoding="utf-8") as f:
            src = f.read()
        for b in banned_lit:
            assert b not in src, "内核 %s 出现策略内容: %s" % (name, b)
        assert banned_re.search(src) is None, "内核 %s 定义了策略类" % name
