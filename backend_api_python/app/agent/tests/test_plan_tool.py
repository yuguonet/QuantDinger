# -*- coding: utf-8 -*-
"""update_plan 行为守卫：整表替换、高层计划描述、单 in_progress 与失败不改旧状态。"""
from types import SimpleNamespace

import pytest

from app.agent.kernel.caps.plan_tool import UpdatePlanTool
from app.agent.kernel.tool import ToolException


def test_update_plan_replaces_whole_plan_and_can_clear():
    agent = SimpleNamespace(
        current_plan=[{"step": "旧步骤", "status": "pending"}],
        plan_explanation="旧说明",
    )
    tool = UpdatePlanTool({})
    replacement = [
        {"step": "核验事实", "status": "completed"},
        {"step": "汇总交付", "status": "in_progress"},
    ]

    result = tool.execute(
        {"plan": replacement, "explanation": "事实已核验"},
        context={"agent": agent},
    )

    assert result.output == "Plan updated"
    assert result.metadata == {"plan": replacement, "explanation": "事实已核验"}
    assert agent.current_plan == replacement
    assert agent.plan_explanation == "事实已核验"

    tool.execute({"plan": []}, context={"agent": agent})
    assert agent.current_plan == []
    assert agent.plan_explanation is None


def test_update_plan_rejects_multiple_in_progress_without_overwriting():
    original = [{"step": "原步骤", "status": "pending"}]
    agent = SimpleNamespace(current_plan=original, plan_explanation="保留")
    tool = UpdatePlanTool({})

    with pytest.raises(ToolException, match="at most one in_progress"):
        tool.execute({"plan": [
            {"step": "甲", "status": "in_progress"},
            {"step": "乙", "status": "in_progress"},
        ]}, context={"agent": agent})

    assert agent.current_plan is original
    assert agent.plan_explanation == "保留"


def test_update_plan_description_matches_execution_contract():
    description = UpdatePlanTool({}).description
    assert "replaces the whole plan" in description
    assert "milestones, not individual tool calls" in description
    assert "At most one step can be in_progress" in description


def test_update_plan_appends_step_budget_hint_from_context():
    """P1-b：`context["step_budget"]` 有值才回注；未注入时输出逐字不变（向后兼容）。"""
    tool = UpdatePlanTool({})
    plan = [
        {"step": "取数", "status": "completed"},
        {"step": "汇总", "status": "in_progress"},
    ]

    # 未给 step_budget ⇒ 旧行为
    assert tool.execute({"plan": plan}, context={"agent": SimpleNamespace()}).output == "Plan updated"

    # 有预算 ⇒ 附"已用/剩余 + 未完成项数"
    out = tool.execute({"plan": plan},
                       context={"step_budget": {"used": 3, "cap": 10}}).output
    assert out.startswith("Plan updated\n")
    assert "已用 3/10" in out and "剩余 7" in out and "未完成 1 项" in out

    # 预算耗尽 ⇒ 追加收尾指令（不再继续探索）
    out = tool.execute({"plan": plan},
                       context={"step_budget": {"used": 10, "cap": 10}}).output
    assert "剩余 0" in out and "收尾交付" in out

    # 非法口径（缺键/非整数/cap<=0）⇒ 不注入，不抛错
    for bad in ({"used": 1}, {"used": "x", "cap": 5}, {"used": 1, "cap": 0}):
        assert tool.execute({"plan": plan}, context={"step_budget": bad}).output == "Plan updated"
