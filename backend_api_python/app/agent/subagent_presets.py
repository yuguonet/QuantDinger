"""内置 actor 的子代理预设与通用角色资产（唯一 owner）。

explore/general 是内置能力的通用行为契约，不含任何 QD/金融规则，故资产随本模块
存放在 `kernel/caps/prompts/`。上层不再注入角色文本；缺文件时以中性引导 fail-open。
工具清单由 presets 声明，调用方可通过 actor.operation.tools 选择父代理可用工具。
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

_PROMPT_DIR = Path(__file__).resolve().parent / "prompts"
_NEUTRAL_SUBAGENT_PROMPT = (
    "You are a focused subagent. Complete the assigned task with the available "
    "tools, then report your findings concisely."
)


def _load_role_prompt(key: str) -> str:
    path = _PROMPT_DIR / f"{key}.txt"
    if not path.is_file():
        return _NEUTRAL_SUBAGENT_PROMPT
    return path.read_text(encoding="utf-8").strip()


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
        # 只读契约（P1-6，2026-12-19）：explore **不给 bash**——read/grep/glob
        # 足够调查代码与文件；bash 是自由文本执行面（QD 拦截器只拦少量命令，
        # `python -c open()`/cp/mv/curl -o 都能写盘/外联），保留它等于让
        # "只读子代理"只靠提示词约束。
        "tools": [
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
    kwargs["system_template"] = _load_role_prompt(key)
    return kwargs


__all__ = [
    "MIMOCODE_SUBAGENT_PRESETS",
    "available_mimocode_subagent_types",
    "mimocode_subagent_kwargs",
]