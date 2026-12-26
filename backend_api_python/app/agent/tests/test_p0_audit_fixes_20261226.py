# -*- coding: utf-8 -*-
"""P0 审计修复回归（2026-12-26）。

覆盖：
  · H1  路由域 pending 转移（plan_prerun 写 pending；run() 不再清空刚路由的域）
  · H2  `_run_external_plan` 空桩删除 + delivery_check 改读 `_run_domains()`
  · H3  verify 的 `ok:False` 校验结论不被 `_is_error_payload` 当工具报错吞掉
  · H4  `verify(kind="draft")` 的数字溯源真正执行（tuple 解包）
  · H9  `check_grounding` 比例门按归一值（亿/万/千）比对
  · H10 `_recent_tool_tail` 跳过尾部 user 注入、遇压缩边界停止
  · H11 轮界压缩在 pre_plan 派发之前调用
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.agent.kernel.agent import _recent_tool_tail
from app.agent.kernel.context import RETAINED_TOOL_PREFIX
from app.agent.tools._fn_adapter import FnToolAdapter, _is_error_payload
from app.agent.tools.verify_tools import _verify_draft, verify
from app.agent.utils.grounding import check_grounding, _grounded_count

AGENT = Path(__file__).resolve().parents[1]
QD_AGENT_SRC = AGENT / "qd_agent.py"


@pytest.fixture()
def isolated_obs(tmp_path, monkeypatch):
    import app.agent.tools._observe as OBS
    monkeypatch.setattr(OBS, "OBS_DIR", str(tmp_path / "tool_output"))
    monkeypatch.setattr(OBS, "LEDGER_DIR", str(tmp_path / "tool_io"))
    return tmp_path


# ── H1 ────────────────────────────────────────────────────────────────────────

def test_h1_plan_prerun_stages_pending_run_domains(monkeypatch):
    import app.agent.domain_router as dr
    from app.agent.qd_plan import PlanService

    class _Face:
        def reset_run_activation(self):
            pass

    class _Host:
        def __init__(self):
            self._tool_face = _Face()
            self.last_user_query = ""
            self.last_plan_report = None
            self._qd_run_phase_value = "idle"
            self.messages = []
            self._disabled_names = []

    monkeypatch.setenv("QD_DOMAIN_ROUTE_CHAT", "1")
    monkeypatch.setattr(dr, "route_domains",
                        lambda q, hint="", history="": {"domains": ["finance"],
                                                         "primary": "finance",
                                                         "source": "llm",
                                                         "degraded": False})
    host = _Host()
    PlanService(host).plan_prerun("分析一下贵州茅台")
    # 直读断言（既有测试口径）保持；pending 供 run() 一次性转移。
    assert host._qd_run_domains == ["finance"]
    assert host._qd_pending_run_domains == ["finance"]


# ── H2 ────────────────────────────────────────────────────────────────────────

def test_h2_no_external_plan_stub_and_delivery_check_uses_run_domains():
    from app.agent.qd_agent import QDAgent

    assert not hasattr(QDAgent, "_run_external_plan"), "空桩应已删除"
    src = QD_AGENT_SRC.read_text(encoding="utf-8")
    assert "self._run_external_plan(" not in src

    class _CodeDomain:
        _qd_task_spec = None

        def _run_domains(self):
            return ["code"]

    class _LegacyHost:
        _qd_task_spec = None

    assert QDAgent._delivery_check_enabled(_CodeDomain()) is False
    assert QDAgent._delivery_check_enabled(_LegacyHost()) is True


# ── H3 ────────────────────────────────────────────────────────────────────────

def test_h3_error_payload_does_not_swallow_verify_verdict(isolated_obs):
    assert _is_error_payload({"ok": False, "kind": "json", "target": "{bad",
                              "reason": "JSON 非法"}) is False
    assert _is_error_payload({"ok": False}) is True
    assert _is_error_payload({"ok": False, "error": "boom"}) is True
    assert _is_error_payload({"success": False}) is True

    res = verify(kind="json", target="{bad")
    assert res["ok"] is False and "JSON 非法" in res["reason"]

    out = FnToolAdapter(verify, domain="common").execute(
        {"kind": "json", "target": "{bad"})
    assert out.success is True, "校验结论应作为正常结果透传，不是工具报错"
    assert "JSON 非法" in out.output
    assert "unknown error" not in out.output


# ── H4 ────────────────────────────────────────────────────────────────────────

def test_h4_verify_draft_grounding_runs():
    class _Grounding:
        def _observation_corpus(self):
            return ""

    class _Agent:
        _grounding = _Grounding()

    r = _verify_draft("数值 12345.67 23456.78 34567.89 45678.90", "grounding",
                      {"agent": _Agent()})
    assert r["ok"] is False
    assert any(d.get("code") == "GROUNDING" for d in r["diagnostics"])


# ── H9 ────────────────────────────────────────────────────────────────────────

def test_h9_check_grounding_unit_scale_and_fabrication():
    corpus = '{"a":250000000,"b":310000000,"c":420000000,"d":530000000}'
    ok, _ = check_grounding("净额 2.5亿，同比 3.1亿，环比 4.2亿，绝对 5.3亿。",
                            corpus)
    assert ok, "亿单位归一后真数据应可溯源"

    ok2, _ = check_grounding(
        "净额 2.5亿，其它 9.1亿、9.2亿、9.3亿、9.4亿、9.5亿。", corpus)
    assert not ok2, "真不存在的数值仍须拦下"
    assert _grounded_count([("2.5", 250000000.0)], corpus) == 1


# ── H10 ───────────────────────────────────────────────────────────────────────

def test_h10_recent_tool_tail_skips_user_injection_and_stops_at_boundary():
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "问题"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "get_kline", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "close=1481.78"},
        {"role": "user", "content": "【契约提示】注意口径"},   # tool_hint 紧跟工具
    ]
    tail = _recent_tool_tail(msgs, keep=6)
    assert len(tail) == 1
    assert tail[0]["content"].startswith(RETAINED_TOOL_PREFIX)
    assert "1481.78" in tail[0]["content"]

    boundary_msgs = [
        {"role": "tool", "tool_call_id": "c0", "content": "old=1"},
        {"role": "user", "content": "[compact boundary]\ntrigger: model"},
        {"role": "user", "content": "new user"},
    ]
    assert _recent_tool_tail(boundary_msgs, keep=6) == [], \
        "压缩边界之前的历史不应被复活"


# ── H11 ───────────────────────────────────────────────────────────────────────

def test_h11_turn_compact_runs_before_pre_plan_dispatch():
    tree = ast.parse(QD_AGENT_SRC.read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_run_inner")
    body = ast.unparse(fn)
    assert "_maybe_turn_compact" in body
    assert body.index("_maybe_turn_compact") < body.index("pre_plan"), \
        "轮界压缩必须先于 pre_plan 注入（否则刚注入的 advise/工作记忆被摘要掉）"