# -*- coding: utf-8 -*-
"""memory_loop：从最近 trace 事故提取 ≤3 条「近期教训」，pre_plan 注入。

只读 `traces/qd_agent_runs.jsonl` 的**事件元数据**（tool/error/status），不读用户正文。
已转 active：pre_plan 真正注入（env QD_CARD_MEMORY_LOOP=0 可回退）。
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import List
import json

from ...log import logger
from ..runtime import Effect

_TRACE = Path(__file__).resolve().parents[2] / "traces" / "qd_agent_runs.jsonl"


def _incidents(limit_lines: int = 3000) -> Counter:
    c: Counter = Counter()
    if not _TRACE.is_file():
        return c
    try:
        lines = _TRACE.read_text(encoding="utf-8", errors="replace").splitlines()[-limit_lines:]
    except Exception:
        return c
    for line in lines:
        try:
            e = json.loads(line)
        except Exception:
            continue
        ev = str(e.get("event") or "")
        if ev == "tool_banned":
            tool = str(e.get("tool") or "?")
            err = str(e.get("error") or "")[:80]
            c[f"{tool} 被熔断：{err}"] += 1
        elif ev == "future_dates_fabricated":
            c["编造未来日期（需先按交易日历核对）"] += 1
        elif ev == "step_error":
            c[f"步骤异常：{str(e.get('error') or '')[:60]}"] += 1
        elif ev == "run_exception":
            c[f"run 异常：{str(e.get('exc') or '')[:60]}"] += 1
        elif ev == "plan_replan":
            c[f"计划回炉（status={e.get('status')}）"] += 1
    return c


def recent_lessons() -> List[str]:
    c = _incidents()
    out = []
    for text, n in c.most_common(3):
        out.append(f"- {text}（近 {n} 次）")
    return out


def _on_pre_plan(ctx: dict) -> List[Effect]:
    lessons = recent_lessons()
    if not lessons:
        return []
    text = ("【近期教训（跨 run 统计，仅作预防，不替代本轮取证）】\n"
            + "\n".join(lessons))
    return [Effect("advise", text),
            Effect("metric", {"metric": "memory_loop_lessons", "value": len(lessons),
                              "window": "recent", "card_id": "memory_loop",
                              "card_version": 1})]


def register(rt, card) -> None:
    rt.register(card, "pre_plan", _on_pre_plan, priority=30)