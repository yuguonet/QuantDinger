# -*- coding: utf-8 -*-
"""qd_sdk 交付闸（pre_deliver 卡片 + 定向修复→复验）—— post-grounding 位置。

【为什么不用 SDK output_guardrail 承载 pre_deliver】
SDK output_guardrail 只在 Runner.run 返回前跑；而既有交付契约要求 pre_deliver 发生在
「数字溯源门（grounding 重写）/证据审查之后」。顺序无法由 guardrail 表达 ⇒ 桥接为
post-processing（本函数），语义与 legacy qd_agent.run() 的 pre_deliver 段逐条对齐：
  validate → 命中可修复 block 时定向修 1 轮 → 复验（revalidate=True，不重复记账）→
  通过用修复稿；否则贴横幅/原文不改（fail-open）。
【易错点】修复/复验函数一律复用 qd_deliver_repair / GroundingService，不重写文案。
"""
from __future__ import annotations


def apply_pre_deliver_gate(host, message, status):
    """对最终交付文本跑 pre_deliver 卡片：返回可能被修复/贴横幅/追加注入后的 message。"""
    from ..chain.run_status import RunStatus
    from ..qd_deliver_repair import repair_blocked_text, repair_enabled

    msg = str(message or "")
    try:
        dblock, dinj = host._card_dispatch("pre_deliver", message=msg, status=status)
    except Exception:  # noqa: BLE001 —— 卡片旁路 fail-open
        return msg

    if (dblock and isinstance(dblock, dict)
            and (dblock.get("metadata") or {}).get("repair")
            and status == RunStatus.IDLE.value
            and repair_enabled()):
        rbtxt = str(dblock.get("output") or dblock.get("message") or "")
        try:
            fixed = repair_blocked_text(msg, rbtxt)
        except Exception:  # noqa: BLE001 —— 修复是增强
            fixed = None
        rwhy = ("no_repair" if not fixed else
                host._grounding.guard_deliver_segment(fixed, base_len=0, max_total=0))
        if fixed and not rwhy:
            db2, dj2 = host._card_dispatch("pre_deliver", message=fixed,
                                           status=status, revalidate=True)
            if not db2:
                msg = fixed
                dblock = None
                dinj = dj2
                host._emit("deliver_repair", ok=True)
            else:
                host._emit("deliver_repair", ok=False, reason="still_hit")
        else:
            host._emit("deliver_repair", ok=False, reason=str(rwhy)[:60])

    if (dblock and isinstance(dblock, dict)
            and (dblock.get("metadata") or {}).get("repair")
            and status == RunStatus.IDLE.value
            and not repair_enabled()):
        host._emit("deliver_repair", ok=False, reason="disabled")

    if dblock:
        if isinstance(dblock, dict):
            btxt = str(dblock.get("message") or dblock.get("output") or "")
        else:
            btxt = str(dblock or "")
        if btxt.strip():
            msg = btxt + "\n\n" + msg

    if dinj:
        why = host._grounding.guard_deliver_segment(
            dinj, base_len=len(msg), max_total=0)
        if why:
            host._emit("card_inject_rejected", kind="inject_context",
                       reason=why, chars=len(str(dinj)))
        else:
            msg = msg + "\n\n" + dinj
    return msg
