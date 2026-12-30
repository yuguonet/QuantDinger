# -*- coding: utf-8 -*-
"""code_call helper 调用方式护栏回归（2026-12-29「代码即结果」收紧·第二轮）。

钉住：`tools.call_tool(...)` 这一错误 API（含调用与引用两种形态）在执行前被
短路纠正；模块级 `call_tool(...)`、`tools.<名>(...)`、非 code_call、语法错误
一律放行；env 关闭后不阻断。判据全用确定性 AST 特征，无领域判断，fail-open。
"""
from __future__ import annotations

import os

from app.agent.breakers.helper_guard import check
from app.agent.run_context import RunContext


def _act(code: str) -> dict:
    return {"tool": "code_call", "params": {"code": code}}


def test_tools_call_tool_blocked():
    ctx = RunContext()
    code = ("out = []\n"
            "for code in ['688033', '002912']:\n"
            "    out.append(tools.call_tool('stock_profile', codes=code))\n"
            "print(out)")
    r = check(_act(code), ctx)
    assert r is not None and r["success"] is False
    assert r["metadata"]["helper_guard"] is True
    assert "tools.call_tool" in r["output"]


def test_tools_call_tool_reference_blocked():
    ctx = RunContext()
    # 仅引用不调用，同样属错误 API，应拦截
    r = check(_act("f = tools.call_tool"), ctx)
    assert r is not None and r["success"] is False


def test_module_level_call_tool_passes():
    ctx = RunContext()
    code = ("r = call_tool('market_breadth', index_codes='')\n"
            "print(r)")
    assert check(_act(code), ctx) is None


def test_tools_dot_name_passes():
    ctx = RunContext()
    code = ("out = []\n"
            "for c in ['688033', '002912']:\n"
            "    out.append(tools.stock_profile(codes=c, detail=False))\n"
            "print(out)")
    assert check(_act(code), ctx) is None


def test_non_code_call_passes_untouched():
    ctx = RunContext()
    r = check({"tool": "read_artifact", "params": {"path": "a.json"}}, ctx)
    assert r is None


def test_unparseable_code_fail_open():
    ctx = RunContext()
    r = check(_act("this is not valid python (("), ctx)
    assert r is None


def test_env_off_disables_guard():
    ctx = RunContext()
    code = "r = tools.call_tool('market_breadth')\nprint(r)"
    prev = os.environ.get("QD_CODE_CALL_HELPER_GUARD")
    os.environ["QD_CODE_CALL_HELPER_GUARD"] = "0"
    try:
        assert check(_act(code), ctx) is None
    finally:
        if prev is None:
            os.environ.pop("QD_CODE_CALL_HELPER_GUARD", None)
        else:
            os.environ["QD_CODE_CALL_HELPER_GUARD"] = prev
