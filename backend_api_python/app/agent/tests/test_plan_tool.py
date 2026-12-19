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
