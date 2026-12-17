# -*- coding: utf-8 -*-
"""memory_loop：从最近 trace 事故提取 ≤3 条「近期教训」，pre_plan 注入。

只读 `traces/qd_agent_runs.jsonl` 的**事件元数据**（tool/error/status），不读用户正文。
已转 active：pre_plan 真正注入（env QD_CARD_MEMORY_LOOP=0 可回退）。
"""
from __future__ import annotations
from ...paths import AGENT_ROOT, backend_root

import re
from collections import Counter
from pathlib import Path
from typing import Dict, List
import json

from ...log import logger
from ..runtime import Effect

_TRACE = AGENT_ROOT / "traces" / "qd_agent_runs.jsonl"


_NUM_RE = re.compile(r"\d+")


def _norm_sig(text: str) -> str:
    """签名文本数字归一（'missing required 1'/'2' 同签名——failure_mining 同口径）。"""
    return _NUM_RE.sub("#", str(text or ""))


def _incident_of(e: dict) -> str:
    """事件 → 失败签名（类型+条目，去用户正文；error 数字归一）。"""
    ev = str(e.get("event") or "")
    if ev == "tool_banned":
        return f"熔断：{str(e.get('tool') or '?')}｜{_norm_sig(str(e.get('error') or ''))[:60]}"
    if ev == "future_dates_fabricated":
        return "编造未来日期"
    if ev == "step_error":
        return f"步骤错误：{_norm_sig(str(e.get('error') or ''))[:60]}"
    if ev == "run_exception":
        return f"run 异常：{_norm_sig(str(e.get('exc') or ''))[:60]}"
    if ev == "plan_replan":
        return f"计划回炉：{_norm_sig(str(e.get('status') or '?'))}"
    return ""


def _incidents(limit_lines: int = 3000) -> Dict[str, int]:
    """按 run 分段的事故计数（run_id 分段；素材2 修复：教训=同类跨 run 反复，
    非全局高频——跨 ≥2 个近 run 出现的签名才入选）。"""
    runs: Dict[str, Counter] = {}
    if not _TRACE.is_file():
        return {}
    try:
        lines = _TRACE.read_text(encoding="utf-8", errors="replace").splitlines()[-limit_lines:]
    except Exception:
        return {}
    for line in lines:
        try:
            e = json.loads(line)
        except Exception:
            continue
        run_id = str(e.get("run_id") or "").strip()
        if not run_id:
            continue
        if run_id not in runs:
            runs[run_id] = Counter()
        sig = _incident_of(e)
        if sig:
            runs[run_id][sig] += 1
    # 近 3 个 run 窗口：签名跨 run 频度（≥2 个 run 反复才入选——同类反复，
    # 非全局高频）
    recent = list(runs.values())[-3:]
    score: Dict[str, int] = {}
    for run_counter in recent:
        for sig in run_counter:
            score[sig] = score.get(sig, 0) + 1
    return {sig: run_count for sig, run_count in score.items() if run_count >= 2}


def recent_lessons() -> List[str]:
    s = _incidents()
    out = []
    for text, score in sorted(s.items(), key=lambda kv: -kv[1])[:2]:
        out.append(f"- {text}（跨 run 重复 {int(score)} 次）")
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