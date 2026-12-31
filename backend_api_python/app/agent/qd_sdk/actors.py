# -*- coding: utf-8 -*-
"""SDK 子代理工具（替代 legacy actor BaseTool）：用 SDK `Agent.as_tool` 生成
`actor_explore` / `actor_general` 两个 FunctionTool。

【为什么】legacy `actor` 会拉起 mimo 子代理（混用两套循环）；SDK 原生
`Agent.as_tool()` 提供等价能力 ⇒ 按「SDK 提供相同功能就退役」把自建 actor 退役。
【复用】角色提示与工具清单取自 `kernel/caps/subagent.py` 的预设（同一份资产），不重写。
【易错点】子代理的 model 要在每次 run 时跟宿主当前线程 model 对齐（见 host.run）。
"""
from __future__ import annotations


def _make_actor_input_model():
    from pydantic import BaseModel, Field

    class _ActorInput(BaseModel):
        prompt: str = Field(..., description="自包含任务描述（子代理看不到父对话）")
        description: str = Field("", description="3-5 词的任务摘要（可省略）")

    return _ActorInput


def _input_builder(payload):
    params = payload.get("params") if isinstance(payload, dict) else None
    if isinstance(params, dict):
        return str(params.get("prompt") or "")
    return str(params or "")


def build_actor_tools(host, base_tools):
    """返回 [actor_explore, actor_general] FunctionTool 列表；不可用/异常返回 []（fail-open）。"""
    try:
        from agents import Agent
        from ..subagent_presets import (MIMOCODE_SUBAGENT_PRESETS,
                                            mimocode_subagent_kwargs)
    except Exception:  # noqa: BLE001
        return []
    by_name = {}
    for t in base_tools or []:
        try:
            by_name[t.name] = t
        except Exception:  # noqa: BLE001
            pass
    input_model = _make_actor_input_model()
    out, subs = [], {}
    for kind, preset in MIMOCODE_SUBAGENT_PRESETS.items():
        try:
            names = [spec.get("tool") for spec in (preset.get("tools") or [])
                     if isinstance(spec, dict)]
            sub_tools = [by_name[n] for n in names if n in by_name]
            try:
                role_prompt = mimocode_subagent_kwargs(kind).get("system_template") or ""
            except Exception:  # noqa: BLE001
                role_prompt = ""
            sub = Agent(
                name=f"qd_{kind}",
                instructions=role_prompt or f"You are a focused {kind} subagent.",
                tools=sub_tools,
                model=host._thread_model(),
            )
            subs[kind] = sub
            desc = (
                f"{preset.get('description', '')}（子代理类型={kind}；可用工具: "
                f"{', '.join(str(x) for x in names)}）。prompt 必须自包含——子代理看不到"
                "父对话/历史；调用阻塞直到子代理完成，返回其最终答复。"
            )
            tool = sub.as_tool(
                tool_name=f"actor_{kind}",
                tool_description=desc,
                parameters=input_model,
                input_builder=_input_builder,
                max_turns=int(host._max_turns()),
            )
            out.append(tool)
        except Exception:  # noqa: BLE001 —— 单个预设失败不拖垮整层
            continue
    try:
        host._subagents = subs
        host._actor_tools = {t.name: t for t in out}
    except Exception:  # noqa: BLE001
        pass
    return out
