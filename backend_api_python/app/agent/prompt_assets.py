# -*- coding: utf-8 -*-
"""QD 侧提示词资产注入 —— 把 `app/agent/prompts/` 的角色文本注册进内核子 agent 预设。

【为什么需要】内核已做到**零角色提示词**（`kernel/subagent.py` 只留 `prompt_key`
与中性兜底）。具体子 agent 的角色文本属"上游资产"，由本模块在引导期注入，而不是
硬编码进内核。这样提示词可替换/可覆盖，内核保持通用。

【调用】引导期（`import app.agent.mimo_boot` 的顶层副作用）调用一次 `register_kernel_prompts()`。
幂等、失败 fail-open（缺文件就跳过，内核用中性兜底）。
"""
from __future__ import annotations

from pathlib import Path

_DIR = Path(__file__).resolve().parent / "prompts"

# 预设 prompt_key → 资产文件名
_ASSETS = {
    "explore": "mimocode_explore.txt",
    "general": "mimocode_general.txt",
}


def register_kernel_prompts() -> None:
    """将角色提示词资产注入内核 subagent 预设（键=prompt_key）。"""
    from .kernel.caps.subagent import register_subagent_prompt

    for key, filename in _ASSETS.items():
        path = _DIR / filename
        if not path.exists():
            continue
        register_subagent_prompt(key, path.read_text(encoding="utf-8").rstrip())


__all__ = ["register_kernel_prompts"]