# -*- coding: utf-8 -*-
"""闸门退役守卫（2026-12-05）：预选恒走 LLM，无词面闸门。

历史（F13 / R2 / D-8）：2026-10-17 曾为省 token 装域特征闸门——词面命中才发
那次 ≈3k 目录的 LLM plan，漏判跳 plan 只走确定性域兜底，漏判数落
`record_gate_miss`。2026-12-05 用户裁定退役，理由：
  · 简洁性优先，宁可每问多付一次轻量 LLM；
  · 词表（_CODE_HINT_RE / _GENERIC_HINTS）是 agent 框架层领域硬编码
    （约束第 3 条），换领域复用即静默失效；
  · 一级域化后 miss 侧"确定性域兜底"恒空手（detect_domains 恒 []），
    词表漏判 = 域内任务直接落回裸必选层，闸门已是"漏判即伤害"而非省钱。

本文件锁新契约（谁要重新引入闸门，请连这里的守卫一起改并说明理由）：
  ① 无领域特征的问句（天气）也必须发那次 LLM plan——质量防线在 lint 的
     零相关裁剪，不在词面；
  ② 闸门机器（has_domain_hint 调用 / gate_miss 标记 / record_gate_miss
     计数器）不得回流。
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(__file__).resolve().parents[1]
QD_PRESELECT = BACKEND / "app" / "agent" / "qd_plan.py"


# ── stand 范式（与 test_v17j / test_v17h 同款）─────────────────────────

class _Reg:
    """假注册表：list_tools/get/get_function_definitions 三件。"""

    def __init__(self, tools: dict):
        self._t = tools

    def list_tools(self):
        return list(self._t)

    def get(self, n):
        return self._t[n]

    def get_function_definitions(self):
        return [{"function": {"name": n, "description": f"[t] {n}",
                              "parameters": {"properties": {}, "type": "object"}}}
                for n in self._t]


class _FakeModel:
    def __init__(self, text: str = ""):
        self.text = text
        self.calls: list = []

    def query(self, messages, **kw):
        self.calls.append(messages)
        return self.text


def _fn_tools(*specs):
    """specs: (name, domain)；domain=None ⇒ mimo 原生 object()。"""
    from app.agent.tools._fn_adapter import FnToolAdapter

    def _f() -> str:
        """[t] 占位。"""
        return ""

    out = {}
    for name, dom in specs:
        out[name] = object() if dom is None else FnToolAdapter(_f, domain=dom)
    return out


def _stand(tools: dict, *, response: str = "", on_demand=()) -> object:
    from app.agent.qd_plan import PlanService
    from app.agent.qd_tool_face import ToolFaceService

    class _S:
        def _text_of(self, resp):
            return str(resp)

    s = _S()
    s.tool_registry = _Reg(tools)
    s.config = SimpleNamespace(
        tool_preselect=True, tool_tier_mode="tiered",
        preselect_max_tools=8, extra_core_tools=[],
        on_demand_tools=list(on_demand), max_active_domain_tools=12)
    s._activated = []
    s._defs_by_name = {}
    s._all_defs = []
    s.skills = None
    s.model = _FakeModel(response)
    s._tool_face = ToolFaceService(s)
    s._plan = PlanService(s)
    s._tool_face._sync_tool_tiers()
    return s


_NO_HINT_Q = "今天天气不错"      # 无域词、无代码、无股票名——闸门时代必漏判的形态


# ── ① 新契约：无领域特征问句也发 LLM plan ───────────────────────────

def test_no_hint_query_still_calls_llm():
    """无领域特征问句（天气）也必须发那次 LLM plan——闸门退役后的既定行为。

    成本代价（每问多一次预选 LLM）已由用户拍板接受；质量防线在 lint。
    """
    from app.agent.plan import plan_stats as PS
    PS.reset()
    s = _stand(_fn_tools(("get_realtime_quote", "finance"),
                         ("fin_tool", "finance")),
               response="SHOULD-BE-CALLED", on_demand=("get_realtime_quote", "fin_tool"))
    rep = s._plan._run_external_plan(_NO_HINT_Q)
    assert len(s.model.calls) == 1, "无闸门：预选 LLM 必须被调用"
    assert rep.get("gate_miss") is None, "闸门已退役，不得再标记 gate_miss"
    PS.reset()


# ── ② 结构不变量：闸门机器不得回流 ──────────────────────────────────

def _func_src(src: str, name: str) -> str:
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.unparse(node)
    raise AssertionError(f"找不到函数 {name}")


def test_gate_machinery_not_resurrected():
    """闸门机器不得回流：qd_plan 无词面调用/漏判分支；计数器已删。"""
    src = QD_PRESELECT.read_text(encoding="utf-8")
    body = _func_src(src, "_run_external_plan")
    assert "has_domain_hint" not in body, "词面闸门已退役，不得回流"
    assert "gate_miss" not in body, "闸门漏判分支已退役，不得回流"
    from app.agent.plan import plan_stats as PS
    assert not hasattr(PS, "record_gate_miss"), "漏判计数器随闸门退役，不得回流"
    assert not hasattr(PS, "gate_miss_rate"), "漏判率口径随闸门退役"
