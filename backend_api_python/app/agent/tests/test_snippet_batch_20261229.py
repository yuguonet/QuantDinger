# -*- coding: utf-8 -*-
"""片段式 code_call 批处理护栏回归（2026-12-29「代码即结果」落地）。

钉住：探路片段（`dir(tools)`）首次即短路；单工具片段计数，第 2 次短路纠正；
多工具合并片段、含 for 的批处理、大体量单工具片段放行；非 code_call 与
语法错误 fail-open 不阻断主链。判据全用确定性代码特征，无领域判断。
"""
from __future__ import annotations

from app.agent.breakers.snippet_batch import check
from app.agent.run_context import RunContext


def _act(code: str) -> dict:
    return {"tool": "code_call", "params": {"code": code}}


def test_probe_snippet_blocked_on_first_occurrence():
    ctx = RunContext()
    act = _act("import json\nprint(json.dumps(dir(tools), ensure_ascii=False))")
    r = check(act, ctx)
    assert r is not None and r["success"] is False
    assert r["metadata"]["snippet_batch"] is True
    assert r["metadata"]["fragment_kind"] == "probe"
    assert "代码即结果" in r["output"]


def test_single_tool_fragment_passes_once_then_blocks_on_second():
    ctx = RunContext()
    frag = ("import json\n\n"
            "# 1) 市场宽度\n"
            "breadth = tools.market_breadth(index_codes='', with_pool=True, with_context=True)\n"
            'print("=== market_breadth ===")\n'
            'print(json.dumps(breadth, ensure_ascii=False)[:3000])')
    # 第 1 次片段：放行但计数
    assert check(_act(frag), ctx) is None
    assert ctx.snippet_frag_streak == 1
    # 第 2 次片段：短路纠正
    r = check(_act(frag), ctx)
    assert r is not None and r["success"] is False
    assert r["metadata"]["snippet_batch"] is True
    assert r["metadata"]["fragment_kind"] == "single_tool"
    assert "合并进**一个** code_call" in r["output"]


def test_consolidated_multi_tool_snippet_passes():
    ctx = RunContext()
    code = ("import json\nout = {}\n"
            "try:\n"
            "    out['mb'] = tools.market_breadth(with_context=True)\n"
            "except Exception as e:\n"
            "    out['mb_err'] = str(e)\n"
            "try:\n"
            "    out['topk'] = tools.select_tail_topk(as_of='2026-12-29', top_k=15)\n"
            "except Exception as e:\n"
            "    out['topk_err'] = str(e)\n"
            "print(json.dumps(out, ensure_ascii=False)[:8000])")
    assert check(_act(code), ctx) is None
    assert ctx.snippet_frag_streak == 0


def test_call_tool_single_fragment_counted():
    ctx = RunContext()
    code = "r = call_tool('market_breadth', index_codes='')\nprint(r)"
    assert check(_act(code), ctx) is None
    assert ctx.snippet_frag_streak == 1
    assert check(_act(code), ctx) is not None


def test_single_tool_with_for_loop_not_counted():
    ctx = RunContext()
    code = ("codes = ['688033', '002912', '600325']\n"
            "for c in codes:\n"
            "    r = tools.stock_profile(codes=c, detail=False)\n"
            "    print(c, r)")
    assert check(_act(code), ctx) is None
    assert ctx.snippet_frag_streak == 0


def test_large_single_tool_snippet_not_counted():
    ctx = RunContext()
    # 恰好 1 个工具调用，但体量 > 阈值（700B）——不是"小片段"，放行。
    code = ("import json\n" + "# 注释行填充体量，确保超过片段阈值\n" * 60 +
            "r = tools.market_breadth(index_codes='', with_pool=True)\n"
            "print(json.dumps(r, ensure_ascii=False))")
    assert len(code.encode("utf-8")) > 700
    assert check(_act(code), ctx) is None
    assert ctx.snippet_frag_streak == 0


def test_non_code_call_passes_untouched():
    ctx = RunContext()
    r = check({"tool": "read_artifact", "params": {"path": "a.json"}}, ctx)
    assert r is None
    assert ctx.snippet_frag_streak == 0


def test_unparseable_code_fail_open():
    ctx = RunContext()
    r = check(_act("this is not valid python (("), ctx)
    assert r is None
    assert ctx.snippet_frag_streak == 0
