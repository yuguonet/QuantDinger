# -*- coding: utf-8 -*-
"""miss_attrib —— 检索/激活"未命中"的文本归因（W-03，2026-12-26）。

【问题】`search_resources` 未命中、`activate_tools` 点不到工具时，此前只返回一段
文案给模型，**没有留下"为什么没打中"的结构化记录**。事后复盘只能靠翻日志/重放，
无法回答"是关键词烂、还是域/工具根本不存在、还是被 QD_TOOL_CONNECT 禁用了"。

【做法】把每次未命中写成一条**文本归因事件**，双通道（fail-open）：
  ① 有 agent 且有 trace ⇒ `agent.trace.emit("resource_miss", ...)` 落进
     `traces/qd_agent_runs.jsonl`——与运行时审计同一条流，且能被 `search_traces`
     工具按关键词回查（W-15 与本项天然联动）。
  ② 无 agent/trace（脚本直调、trace 关闭）⇒ 追加到 `tmp/miss_attrib.jsonl`
     （`QD_MISS_LOG_FILE` 可覆盖），至少留下一份可 grep 的文本。

【边界】只写事件、绝不改结果（调用方照常返回自己的文案）；任何写入异常都吞掉
（属观测旁路，绝不能因记录失败打断检索）。reason 定长截断，防正文膨胀进 trace。
"""
from __future__ import annotations

from typing import Any, Optional

_REASON_CLIP = 240
_QUERY_CLIP = 120


def record_miss(agent: Any, surface: str, query: str = "", reason: str = "",
                **extra: Any) -> None:
    """记录一次"未命中/未激活"的归因（trace 优先，文件兜底；全程 fail-open）。

    Args:
        agent: 触发方（QDAgent 实例）；可空——空则走文件兜底通道。
        surface: 未命中发生的入口名（如 "search_resources" / "activate_tools"）。
        query: 原始检索词/请求名（定长截断）。
        reason: 人类可读的"为什么没打中"（定长截断）。
        extra: 附带的结构化字段（如 unknown/disabled 列表、kind）。
    """
    fields = {"surface": str(surface or ""),
              "query": str(query or "")[:_QUERY_CLIP],
              "reason": str(reason or "")[:_REASON_CLIP]}
    for k, v in extra.items():
        if k not in fields:
            fields[k] = v
    # ① trace 通道
    trace = getattr(agent, "trace", None) if agent is not None else None
    if trace is not None:
        try:
            trace.emit("resource_miss", **fields)
            return
        except Exception:                       # noqa: BLE001 —— 降级到文件通道
            pass
    # ② 文件兜底通道
    try:
        import time
        from ..paths import anchored_path
        from .jsonl_io import append_jsonl
        path = anchored_path("QD_MISS_LOG_FILE", "tmp/miss_attrib.jsonl")
        append_jsonl(path, [{"ts": round(time.time(), 3), **fields}])
    except Exception:                           # noqa: BLE001 —— 观测旁路不可打断
        pass