# -*- coding: utf-8 -*-
"""回炉外部方法参考卡（on_replan）——**薄壳**，检索/缓存/措辞全在 `retrieve/web_ref.py`。

【挂在 on_replan 而不是 pre_plan 的原因】
主链时序：`plan_prerun`(reset→route) → prefetch → `run()` → `_run_inner`(每轮 agent→回炉)。
回炉时 `_plan_prerun=False`（qd_agent.py:1296），下一轮会在 agent 之前重跑 reset/route；
on_replan 的 `inject_context` 拼进 `_replan_hint`（qd_agent.py:1335），正是下一轮的输入
⇒ 不需要新 hook，也不额外加一次规划调用。

【同源】本卡是本模块唯一调用方，检索实现/缓存/措辞全在 `retrieve.web_ref`。
开关只有一个：`QD_WEB_REF=off|shadow|active`（卡片 switch 读同一 env）。

【口径】参考 ≠ 证据：只进 `_replan_hint`，不进 `observation_corpus` ⇒ 不参与数字溯源。

【失败】fail-open：检索异常/无结果 ⇒ 只回 metric，不注入，绝不阻断回炉。
"""
from __future__ import annotations

from typing import Dict, List

from ...log import logger
from ...retrieve import web_ref as _wref
from ..runtime import Effect


def _query(ctx: Dict) -> str:
    """搜什么：**任务目标（goal）** + 失败原因关键词（聚焦"方法与排查"，不搜行情数据）。

    【为什么基座不取用户字面（2026-12-23 用户裁定）】
    续问（"继续"/"好的"/"嗯"）本身没有检索语义，拿它搜必然空转；而"哪些词算续问"
    用词表/正则穷举不尽。goal 是规划器从「用户问题 + 上下文」提炼出的**核心**，
    天然可检索且零枚举。上一轮没有规划（如首轮即回炉）才退回用户原问；两者都没有
    ⇒ 不检索——没有核心时不该硬搜再怪检索，检索只对"query 是否表达核心"负责。
    """
    agent = ctx.get("agent")
    if agent is None:
        return ""
    rep = getattr(agent, "last_plan_report", None) or {}
    base = str((rep.get("goal") if isinstance(rep, dict) else "") or "").strip()
    if not base:
        base = str(getattr(agent, "last_user_query", "") or "").strip()
    if not base:
        return ""
    bits: List[str] = []
    status = str(ctx.get("status") or "")
    if status and status.lower() not in ("idle", "ok", "success"):
        bits.append("失败排查")
    if ctx.get("uncovered"):
        bits.append("交付要求")
    _fr = str(getattr(agent, "_qd_force_replan", "") or "")[:120]
    if _fr:
        bits.append(_fr)
    return _wref.build_query(base, bits)


def _on_replan(ctx: Dict) -> List[Effect]:
    """回炉时检索一次方法参考；任何异常都 fail-open（回炉照常进行）。"""
    try:
        if not _wref.enabled():
            return []
        q = _query(ctx)
        if not q:
            return []
        m = _wref.fetch_reference(q)
        if not m.get("ok"):
            return [Effect("metric", {"metric": "web_ref_hit", "value": 0.0,
                                      "query": q[:80]})]
        return [
            Effect("inject_context", str(m.get("text") or "")),
            Effect("metric", {"metric": "web_ref_searched", "value": 1.0,
                              "query": q[:80]}),
            Effect("metric", {"metric": "web_ref_hit",
                              "value": float(m.get("hits") or 0)}),
        ]
    except Exception as e:  # noqa: BLE001 —— 提智旁支，绝不阻断回炉
        logger.warning("[card] web_ref 检索失败(fail-open): %s", e)
        return []


def register(rt, card) -> None:
    # 2026-12-31：web_ref 卡挂 on_replan hook，SDK 路径 Runner 不派发 on_replan
    #   ⇒ 注册零派发（死注册）。retrieve/web_ref 模块保留备用，本卡暂不注册。
    pass