# -*- coding: utf-8 -*-
"""问句 → 期望交付物（deliverables）抽取器（finance 域 · 纯函数 · 零 LLM）。

【出处】v2 预选退役后 `_qd_task_spec` 恒空 ⇒ `delivery_verdicts` 的输入源
（plan LLM 的 deliverables）阵亡，「Idle 但交付未覆盖 ⇒ 回炉」质量护栏整体
下线（AGENT_FLOW_v2 §2.4 自陈代价）。本模块换输入源：**用户问句本身**确定性
抽取期望交付物——`delivery_verdicts` 纯函数原样用、现有回炉 hint 机制原样用，
护栏以零 LLM 成本恢复（2026-12-24 用户批准方案）。

【为什么住 finance 拔插点】抽取句式是域语义（"N 只股票"/"近 N 日资金面"）——
按约束 #2（反领域耦合）住拔插点；qd_agent 惰性 import，主框架零域词。

【句式库（起步两条线，后续按实测增补）】
  ① 计数型："N 只股票/标的/个股/代码" ⇒ deliverable "N 只股票"
     —— 判定：答案 distinct 6 位代码数 ≥ N（util.delivery_coverage 计数口径）；
  ② 时序锚点型："近 N 日/今日 M 面"（M ∈ 走势/量价/资金面/基本面/技术面）
     ⇒ deliverable 整短语（自带 N 日锚点）——判定：中文二元组命中 + 命中处
     ±40 字符有数字。

【刻意不收的句式】（实测再议，避免误拦泛问句）
  · 单代码问句（"分析 600519"）：答案引代码即覆盖，交付核对收益≈0 且判定器
    对纯数字 deliverable 恒判 missing（keyword 二元组只吃中文）——会误触发
    回炉，剔除；
  · 对比对句式（"对比 A 和 B"）：二元组命中口水化，口径脆，交付核对由
    grounding 门+证据自审覆盖，剔除；
  · 泛问句（"看看大盘"）：无显式交付物 ⇒ 返回 [] —— 不核对（护栏只对
    点名任务生效，防泛问题误拦）。
"""
from __future__ import annotations

import re
from typing import List

__all__ = ["extract_deliverables"]

# 计数型：N 只（答案须给 ≥N 个 distinct 代码）
_COUNT_Q_RE = re.compile(r"(\d+)\s*只\s*(?:股票|标的|个股|代码|票)")
# 时序锚点型：近 N 日 / 今日 + 维度词（deliverable 自带数字锚点参与判定）
_TOPIC_Q_RE = re.compile(
    r"(?:近|前)?\s*\d+\s*日\s*[的一]?\s*[一-鿿]{0,8}"
    r"(?:走势|量价|资金面|基本面|技术面|分时|筹码)"
    r"|(?:今日|今天|当天)[的一]?\s*[一-鿿]{0,8}"
    r"(?:走势|量价|资金面|基本面|技术面|分时|筹码)")


def extract_deliverables(query: str) -> List[str]:
    """问句 → 期望交付物（确定性纯函数；无显式交付物返回 []）。

    Args:
        query: 用户原始问句（qd_agent 从 `[用户问题]` 标记段提取）。

    Returns:
        deliverables（带锚点可被 util.delivery_verdicts 参与判定的短语）。
    """
    q = str(query or "")
    if not q:
        return []
    out: List[str] = []
    for m in _COUNT_Q_RE.finditer(q):
        n = max(1, int(m.group(1)))
        out.append(f"{n} 只股票")
    for m in _TOPIC_Q_RE.finditer(q):
        frag = m.group(0).strip()
        if frag and frag not in out:
            out.append(frag)
    return out
