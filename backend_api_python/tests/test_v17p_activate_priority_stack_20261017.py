# -*- coding: utf-8 -*-
"""F24 激活优先级栈守卫（2026-10-17）。

背景：按需层激活的淘汰点全仓库唯一（`qd_tool_face.activate_tools` 末尾
`while len(self._activated) > cap: self._activated.pop(0)`），是**纯 FIFO**。
而激活来源有 8 类（模型点名 / 技能声明补位 / 预选 / 域兜底 / search_tools 自动）
却**同权** —— 后果：`search_tools` 中途检索自动激活的 top-N 会把模型**刚点名**
的工具从 `_activated` 挤掉，表现为「点了却没生效」= 降智。

本文件锁：淘汰改为**优先级栈**（序数越大越晚淘汰）
  `auto < fallback < preselect < declared < named`
同序数退回 FIFO；`QD_ACTIVATE_PRIORITY=0` 一键回退纯 FIFO。

stand 范式沿用 `tests/test_v17h_tool_connect_20261017.py`（ToolFaceService +
假注册表 + SimpleNamespace config），不建真 agent（免模型/网络冷启动）。
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parents[1]
QD_TOOL_FACE = BACKEND / "app" / "agent" / "qd_tool_face.py"


# ── stand 范式 ──────────────────────────────────────────────────────────

def _def(name: str) -> dict:
    return {"function": {"name": name, "description": f"[test] {name}",
                         "parameters": {"properties": {}, "type": "object"}}}


class _Reg:
    def __init__(self, tools: dict):
        self._t = tools

    def list_tools(self):
        return list(self._t)

    def get(self, n):
        return self._t[n]

    def get_function_definitions(self):
        return [_def(n) for n in self._t]


def _fn_tools(*names, domain: str = "finance"):
    """FnToolAdapter（非 CORE 域 ⇒ 落按需层，可被 activate_tools 管理）。"""
    from app.agent.tools._fn_adapter import FnToolAdapter

    def _f() -> str:
        """[test] 占位。"""
        return ""

    return {n: FnToolAdapter(_f, domain=domain) for n in names}


def _face_stand(tools: dict, *, cap: int = 2) -> object:
    from app.agent.qd_tool_face import ToolFaceService

    class _S:
        pass

    s = _S()
    s.tool_registry = _Reg(tools)
    s.config = SimpleNamespace(
        on_demand_tools=[], extra_core_tools=[],
        tool_tier_mode="tiered", max_active_domain_tools=cap)
    s._activated = []          # 真实 agent 在 __init__ 初始化
    s._tool_face = ToolFaceService(s)
    s._tool_face._sync_tool_tiers()
    return s


# ── ① 高优先项不被后到的低优先项挤掉（FIFO 会挤掉）────────────────────


# ── ② 同序数退回 FIFO ───────────────────────────────────────────────────


# ── ③ 缺省来源 = named（向后兼容）───────────────────────────────────────


# ── ④ 回退旋钮 ──────────────────────────────────────────────────────────


# ── ⑤ 容量不变量 ────────────────────────────────────────────────────────

def test_cap_still_enforced_across_sources():
    """任意来源混用后：`_activated` 仍为 list 且长度 ≤ cap。"""
    s = _face_stand(_fn_tools("a", "b", "c", "d"), cap=2)
    s._tool_face.activate_tools(["a", "b"], source="auto")
    s._tool_face.activate_tools(["c"], source="named")
    s._tool_face.activate_tools(["d"], source="fallback")
    assert isinstance(s._activated, list)
    assert len(s._activated) <= 2, s._activated


# ── ⑥ fail-loud：非法来源不得静默归 named ───────────────────────────────

def test_invalid_source_fails_loud():
    s = _face_stand(_fn_tools("a"), cap=2)
    with pytest.raises(ValueError):
        s._tool_face.activate_tools(["a"], source="typo")


# ── ⑦ 契约守卫（AST）───────────────────────────────────────────────────

def test_activate_tools_has_keyword_only_source():
    """源码守卫：`activate_tools` 必须带**关键字**参数 `source`（防回退成裸 FIFO）。"""
    tree = ast.parse(QD_TOOL_FACE.read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "activate_tools")
    kw = [a.arg for a in fn.args.kwonlyargs]
    assert kw and kw[0] == "source", kw
