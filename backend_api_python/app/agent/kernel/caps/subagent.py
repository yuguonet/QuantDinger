"""Subagent presets exposed by the native Mimocode actor tool.

【内核零角色提示词（K2-c）】预设只声明 `prompt_key` 与工具集；`system_template`
的**文本由上游注入**（`register_subagent_prompt`），内核不再读取任何 .txt 角色
提示词。未注入时回退一句中性引导，保证通用可运行、不绑定具体角色行为。

上游（QD）在引导期调用 `app/agent/prompt_assets.py::register_kernel_prompts()`，
把 `app/agent/prompts/mimocode_{explore,general}.txt` 注入进来（内容与原内核资产
一致，故行为不变；但文本归属已从内核转到 QD 资产层）。
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

# 上游注入的 system_template（键 = 预设的 prompt_key）。导入期为空，由引导期填充。
_INJECTED_PROMPTS: dict[str, str] = {}

_NEUTRAL_SUBAGENT_PROMPT = (
    "You are a focused subagent. Complete the assigned task with the available "
    "tools, then report your findings concisely."
)


def register_subagent_prompt(key: str, template: str) -> None:
    """上游注入某子 agent 类型的 system_template（键见预设的 ``prompt_key``）。"""
    _INJECTED_PROMPTS[key] = template


# ``description`` is the capability blurb the actor tool advertises; the tool list
# is rendered from ``tools`` there rather than repeated here, so the two cannot
# drift. Both presets carry ``task`` because the ledger is shared by reference
# with the parent (see tools/mimocode/state.py) and a child without the tool could
# not read or update the plan it is part of.
# ★ 预设里的 bash/write/edit/grep/glob 是**上层注入的域工具**（内核目录没有），
#   解析靠 ActorTool 把父 config.extra_tool_classes 原样透传给子 config；
#   直接构造子 agent（无父）时这些名字会 fail-loud 报 Unknown tool type。
MIMOCODE_SUBAGENT_PRESETS: dict[str, dict[str, Any]] = {
    "explore": {
        "description": "investigate a focused question read-only and return a direct answer.",
        "prompt_key": "explore",
        "instance_template": "{{task}}",
        "tools": [
            {"tool": "bash"},
            {"tool": "read"},
            {"tool": "grep"},
            {"tool": "glob"},
            {"tool": "task"},
        ],
        "step_limit": 500,
    },
    "general": {
        "description": "complete a bounded implementation or investigation and return a report.",
        "prompt_key": "general",
        "instance_template": "{{task}}",
        "tools": [
            {"tool": "bash"},
            {"tool": "read"},
            {"tool": "write"},
            {"tool": "edit"},
            {"tool": "task"},
        ],
        "step_limit": 500,
    },
}


def available_mimocode_subagent_types() -> list[str]:
    return list(MIMOCODE_SUBAGENT_PRESETS)


def mimocode_subagent_kwargs(subagent_type: str) -> dict[str, Any]:
    """Return a fresh config dict for a Mimocode child agent."""
    if subagent_type not in MIMOCODE_SUBAGENT_PRESETS:
        raise KeyError(
            f"Unknown Mimocode subagent type: {subagent_type!r}. Available: {available_mimocode_subagent_types()}"
        )
    kwargs = deepcopy(MIMOCODE_SUBAGENT_PRESETS[subagent_type])
    kwargs.pop("description", None)
    key = kwargs.pop("prompt_key")
    kwargs["system_template"] = _INJECTED_PROMPTS.get(key, _NEUTRAL_SUBAGENT_PROMPT)
    return kwargs


__all__ = [
    "MIMOCODE_SUBAGENT_PRESETS",
    "available_mimocode_subagent_types",
    "mimocode_subagent_kwargs",
    "register_subagent_prompt",
]