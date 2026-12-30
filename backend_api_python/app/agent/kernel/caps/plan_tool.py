"""Codex ``update_plan``: maintain a checklist for the current agent turn.

★ 步数预算回注（P1-b，2026-12-19）：`execute` 读 `context["step_budget"]`
  （`{"used": int, "cap": int}`），有则在结果尾部附「已用/剩余 + 清单未完成项数」。
  **口径由上层注入**（QD 在 `qd_agent.get_tool_context` 里按 run_step_cap 给数字），
  本模块不做任何预算推导——内核保持领域无关，未注入时行为与旧版逐字一致。
  出处：smolagents 把 `remaining_steps` 写进规划模板（`agents.py:707`），
  让"收敛"是可计算的约束而非感觉；本内核的 plan 是执行期清单工具，
  同一信息只有放在**结果**里才被看到。
"""

from __future__ import annotations

from typing import Any

from ..tool import BaseTool, ToolException, ToolOutput

_STATUSES = ("pending", "in_progress", "completed")
_STATUS_SET = set(_STATUSES)


def _step_budget_hint(context: dict[str, Any] | None, plan: list[dict[str, str]]) -> str:
    """步数预算回注文案；`context` 未带合法 `step_budget` 时返回 ""（零输出）。"""
    budget = (context or {}).get("step_budget") or {}
    used, cap = budget.get("used"), budget.get("cap")
    if not isinstance(used, int) or not isinstance(cap, int) or cap <= 0:
        return ""
    remaining = max(0, cap - used)
    pending = sum(1 for item in plan if item.get("status") != "completed")
    hint = f"步数预算：已用 {used}/{cap}，剩余 {remaining}；清单未完成 {pending} 项。"
    if remaining <= 0:
        hint += "剩余预算为 0：立即停止探索，用已有结果收尾交付。"
    return hint


class UpdatePlanTool(BaseTool):
    """Maintain one replacement-based, high-level checklist for the current run."""

    @property
    def name(self) -> str:
        return "update_plan"

    @property
    def description(self) -> str:
        return (
            "Replaces the current high-level plan with a complete, ordered checklist.\n"
            "Break the work into meaningful, logically ordered, verifiable milestones "
            "(not individual tool calls); skip this tool for simple or single-step tasks.\n"
            "When changing the plan mid-task, provide an explanation of what changed and why.\n"
            "Mark each step pending / in_progress / completed; keep at most one step "
            "in_progress and mark steps completed as soon as they are done.\n"
            "Submit an empty plan to clear it; after updating, do not repeat the full "
            "plan in your reply."
        )

    def get_function_parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "explanation": {"type": "string", "description": "Optional explanation for this plan update."},
                "plan": {
                    "type": "array",
                    "description": "Complete replacement checklist, ordered by execution sequence",
                    "items": {
                        "type": "object",
                        "properties": {
                            "step": {"type": "string", "description": "Task step text."},
                            "status": {"type": "string", "enum": list(_STATUSES), "description": "Step status."},
                        },
                        "required": ["step", "status"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["plan"],
            "additionalProperties": False,
        }

    def execute(self, params: Any, context: dict[str, Any] | None = None) -> ToolOutput:
        if not isinstance(params, dict):
            raise ToolException(f"update_plan params must be a dictionary, got {type(params).__name__}")
        unsupported = set(params) - {"explanation", "plan"}
        if unsupported:
            raise ToolException(f"update_plan has unsupported field(s): {', '.join(sorted(unsupported))}")
        plan = params.get("plan")
        if not isinstance(plan, list):
            raise ToolException("update_plan requires 'plan' to be a list")
        normalized: list[dict[str, str]] = []
        for index, item in enumerate(plan):
            if not isinstance(item, dict) or set(item) != {"step", "status"}:
                raise ToolException(f"update_plan plan item {index} must contain only 'step' and 'status'")
            step, status = item["step"], item["status"]
            if not isinstance(step, str) or not step:
                raise ToolException(f"update_plan plan item {index} has an invalid step")
            if not isinstance(status, str) or status not in _STATUS_SET:
                raise ToolException(f"update_plan plan item {index} has an invalid status: {status!r}")
            normalized.append({"step": step, "status": status})
        if sum(item["status"] == "in_progress" for item in normalized) > 1:
            raise ToolException("update_plan allows at most one in_progress item")
        explanation = params.get("explanation")
        if explanation is not None and not isinstance(explanation, str):
            raise ToolException("update_plan 'explanation' must be a string")

        agent = (context or {}).get("agent")
        if agent is not None:
            agent.current_plan = normalized
            agent.plan_explanation = explanation
        metadata = {"plan": normalized}
        if explanation is not None:
            metadata["explanation"] = explanation
        output = "Plan updated"
        hint = _step_budget_hint(context, normalized)
        if hint:
            output += "\n" + hint
        return ToolOutput(output=output, metadata=metadata)
