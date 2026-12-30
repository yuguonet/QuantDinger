# -*- coding: utf-8 -*-
"""prediction：预测契约卡 —— 口径读数（资产面）+ 交付前「预测件齐备性」确定性核对。

【P0-5 阶段 1（2026-12-28）】项目使命是「历史分析 → 未来预测 → 指导决策」，但主链
此前只交付历史盘点：预测基础设施（prediction_contract / claims 契约格式 /
resolve_due_claims / domain_calib）都在，却没有任何一道门管「没有预测/预测不全」。
本卡把 prediction 从**只读资产**升为**消费方**（正是它 anti_pattern 里自陈的
「资产卡没有行为，容易变成摆设」）：

  · 触发口径（用户 2026-12-28 裁定）：**只在答案已经给出多空判断时**核对其余件，
    不逼模型对纯取数问句硬造预测（那会把它逼成编概率——概率豁免盲区
    `_PROB_CTX_RE` 三道门都拦不住）；
  · 「完全没预测」由预测型问句的交付核对（`query_deliverables` 第三类 +
    现有未覆盖回炉）负责，本卡只管「给了预测但缺件」；
  · 命中缺件 ⇒ block + `repair: True`：宿主先做 1 轮定向修复再复验
    （仿 num_linter 范式，零新基建）；修不好才贴横幅，fail-open 不改原文。

【五件套与判据（全确定性、零 LLM）】
  1. 方向观点：多空词（看多/看涨/偏多/做多/看空/看跌/偏空）——同时是**触发条件**；
  2. 概率：**条件件**。观测语料里有合法概率源（预测工具输出的 `prob` /
     `probability_meaning` 等）⇒ 必须给契约格式数字（`(把握65%)` / `P(T+1涨)=0.62`，
     正则复用 `chain.claims`，与追责登记同一套口径）；语料里没有 ⇒ **不逼数字**，
     定性/情景推演即可（缺件拦的是结构，不是数字）；
  3. 时间窗：T+N / 明日 / 次日 / 后市 / 下周 / 短线 …；
  4. 证伪条件：失效 / 证伪 / 跌破 / 站上 / 一旦 / 前提 / 止损（失效价或失效事件）；
  5. 动作建议：买入 / 加仓 / 减仓 / 观望 / 仓位 / 止损 …

【为什么概率要用语料判】概率必须**从工具观测里来**才天然可溯源；契约块也写了
「工具返回过 T+1 上涨概率时才写 P(T+1涨)=…，没给就不写」。语料标记取预测工具
返回的字段名（`probability_meaning` / `"prob":`），不认任何技能名。

【P0-5 阶段 2（2026-12-28）：概率对账】数字溯源门对概率上下文有豁免
（`utils/grounding._PROB_CTX_RE`），编造的 `P(T+1涨)=0.62` 三道门都拦不住。本卡补
**专项对账**：`calibrated` 概率（`P(T+N涨)=x`）必须能在本轮工具观测语料里找到同值
（按 0.5pp 容差覆盖两位小数/百分号形态），找不到 ⇒ 与缺件同走定向修复，提示改为
情景推演或删数字。`(把握%)` 是模型自报的 heuristic confidence（契约明示不是标定
概率、不进 Brier），不参与数值对账（否则会把契约允许的定性把握度误杀）。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

from ..runtime import Effect

__all__ = ["snapshot", "_forecast_elements", "_untraced_calibrated_probs",
           "_on_pre_deliver", "register"]

# 触发词：只认**明确多空**判断（中性/震荡是状态描述，不构成预测，不触发核对）
_DIR_RE = re.compile(r"看多|看涨|偏多|做多|看空|看跌|偏空")
_HORIZON_RE = re.compile(
    r"T\s*\+\s*(?:1|3|5|10|20)|明日|明天|次日|后市|下周|本周|日内|短线|中线|"
    r"近\s*\d+\s*日|目标价|目标位")
_INVALIDATE_RE = re.compile(r"失效|证伪|跌破|站上|一旦|前提|止损|触发条件")
_ACTION_RE = re.compile(
    r"买入|加仓|减仓|卖出|持有|观望|等待|布局|止盈|止损|仓位|轻仓|重仓|空仓|"
    r"不追|逢低|分批|规避|撤退")
# 低置信降级（P0-5 阶段 2.5）：置信度 < 50% 的预测须写成 if-then 情景推演
_CONDITIONAL_RE = re.compile(r"若|如果|假如|一旦|假设|情景|跌破|站上|则")

# 语料里的合法概率源标记（预测工具/技能输出的字段名，不是技能名）
_CORPUS_PROB_RE = re.compile(
    r"probability_meaning|\"prob\"\s*:|\bprob\s*=|\bP\s*\(\s*T\s*\+\s*\d\s*涨\s*\)\s*=")

_ELEMENT_LABELS = (
    ("direction", "方向观点（看多/看空）"),
    ("probability", "概率（契约格式：(把握65%) 或 P(T+1涨)=0.62）"),
    ("horizon", "时间窗（T+1/T+3/T+5 或 明日/后市）"),
    ("invalidate", "证伪条件（失效价/失效事件）"),
    ("action", "动作建议（买/卖/观望/仓位）"),
)


def snapshot() -> Dict[str, Any]:
    """prediction_contract 口径读数（资产面，保留给 calibration/evaluator 审计）。"""
    try:
        from ...chain.prediction_contract import (CALIBRATED, CONTRACT_VERSION,
                                                  DIRECTION_TARGETS, PROBABILITY_SOURCES,
                                                  SNAPSHOT_VERSION)
        return {"ok": True, "contract_version": CONTRACT_VERSION,
                "snapshot_version": SNAPSHOT_VERSION,
                "probability_sources": sorted(PROBABILITY_SOURCES),
                "direction_targets": sorted(DIRECTION_TARGETS),
                "calibrated_source": CALIBRATED}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _corpus_from_ctx(ctx: dict) -> str:
    """本轮概率语料 = 工具观测语料 + 预取注入的概率块（判合法概率源/概率对账用）。

    取不到 ⇒ 空串（保守不逼数字）。
    2026-12-28 E2E 审核：预取注入的标定概率块（如 `[标定概率参考] P(T+1涨)=0.490`，
    由 C3P `p_base_of` 工具派生）不是工具消息、不在 observation_corpus 里；不并入
    会让合法引用被概率对账判「不可溯源」。只并入**含概率源标记**的注入块。
    """
    agent = (ctx or {}).get("agent")
    if agent is None:
        return ""
    corpus = ""
    try:
        fn = getattr(agent, "observation_corpus", None)
        if callable(fn):
            corpus = str(fn() or "")
    except Exception:
        corpus = ""
    if not corpus:
        try:
            corpus = str(agent._grounding._observation_corpus() or "")
        except Exception:
            corpus = ""
    try:
        rep = getattr(agent, "last_prefetch_report", None) or {}
        extra = []
        for b in (rep.get("blocks") or []):
            if not isinstance(b, dict):
                continue
            probe = str(b.get("_probe") or "")
            if probe and _CORPUS_PROB_RE.search(probe):
                extra.append(probe)
        if extra:
            corpus = (corpus + "\n" + "\n".join(extra)).strip()
    except Exception:
        pass
    return corpus


def _forecast_elements(text: str, corpus: str = "") -> Dict[str, Any]:
    """确定性抽取五件套的「有没有」（返回 {present: {件: bool}, triggered: bool}）。

    概率件是否**要求**由 `corpus` 决定（见模块头）；`present["probability"]` 只表示
    答案里是否已出现契约格式概率，是否计缺件由调用方按 `prob_required` 判。
    """
    t = str(text or "")
    from ...chain.claims import probability_mentions
    present = {
        "direction": bool(_DIR_RE.search(t)),
        "probability": bool(probability_mentions(t)),
        "horizon": bool(_HORIZON_RE.search(t)),
        "invalidate": bool(_INVALIDATE_RE.search(t)),
        "action": bool(_ACTION_RE.search(t)),
    }
    return {
        "present": present,
        "triggered": present["direction"] or present["probability"],
        "prob_required": bool(_CORPUS_PROB_RE.search(str(corpus or ""))),
    }


_PROB_TOL = 0.005     # 概率对账容差（0.5pp：覆盖两位小数四舍五入）
_PROB_NUM_RE = re.compile(r"(?<![\d.])((?:\d+\.\d+)|(?:\.\d+)|(?:\d+))(%?)")


def _prob_in_corpus(value: float, corpus: str) -> bool:
    """语料里是否出现同值的概率字面量（小数形态或显式百分号形态）。

    2026-12-28 E2E 审核修正：旧实现把语料里**任意整数 /100** 也当百分数比较，
    导致 `samples: 49` 让编造的 `P(T+1涨)=0.49` 蒙混过关（实测第二轮 E2E）。
    现只认：① 带小数点的数值（`0.49`/`0.4900`/`.49`）；② 显式 `%` 百分数（`49%`）。
    裸整数（计数/样本量）不参与概率对账。
    """
    for m in _PROB_NUM_RE.finditer(str(corpus or "")):
        raw, pct = m.group(1), m.group(2)
        try:
            c = float(raw)
        except ValueError:
            continue
        if pct == "%":
            if abs(c / 100.0 - value) <= _PROB_TOL:
                return True
        elif "." in raw:
            if abs(c - value) <= _PROB_TOL:
                return True
    return False


def _untraced_calibrated_probs(text: str, corpus: str) -> List[Dict[str, Any]]:
    """`calibrated` 概率（P(T+N涨)=x）中无法在本轮工具语料溯源的那些。

    只看 `kind == "calibrated"`（标定概率，唯一进 Brier 的源）：它声称来自工具观测，
    编造就是编数据。`heuristic_confidence`（`(把握65%)`）是模型自报的把握度，
    契约明示不是标定概率，不参与数值对账。

    匹配容差 0.5pp 且接受显式百分号形态（语料 `"prob":0.6234` ↔ 结论 `0.62` /
    `62%` 均可）；语料空 ⇒ 任何标定概率都不可溯源（应改写为情景推演）。
    """
    try:
        from ...chain.claims import probability_mentions
    except Exception:
        return []
    mentions = [m for m in probability_mentions(str(text or ""))
                if str(m.get("kind") or "") in ("calibrated", "tail_event")]
    if not mentions:
        return []
    out: List[Dict[str, Any]] = []
    for m in mentions:
        try:
            v = float(m.get("value"))
        except (TypeError, ValueError):
            continue
        if not _prob_in_corpus(v, corpus):
            out.append(m)
    return out


def _on_pre_deliver(ctx: dict) -> List[Effect]:
    text = str((ctx or {}).get("message") or "")
    if not text.strip():
        return []
    _revalidate = bool((ctx or {}).get("revalidate"))
    corpus = _corpus_from_ctx(ctx)
    el = _forecast_elements(text, corpus)
    if not el["triggered"]:
        return []                     # 没给预测 ⇒ 本卡不管（1.3 的回炉负责"没有预测"）
    missing = []
    for key, label in _ELEMENT_LABELS:
        if key == "probability" and not el["prob_required"]:
            continue                  # 条件件：语料无合法概率源 ⇒ 不逼数字
        if not el["present"].get(key):
            missing.append(label)
    # P0-5 阶段 2：标定概率数字必须可在本轮工具观测语料溯源（堵 _PROB_CTX_RE 豁免盲区）
    _untraced = _untraced_calibrated_probs(text, corpus)
    if _untraced:
        _vals = "、".join(
            ("P(T+%s涨)=%s" % (m.get("horizon") or "?", m.get("value"))
             if str(m.get("kind") or "") == "calibrated"
             else "P(次日涨幅>7%或涨停)=%s" % m.get("value"))
            for m in _untraced[:3])
        missing.append(
            "概率数字可溯源（%s 未在本轮工具输出中出现——禁止自拟标定概率；"
            "请改为「若…则…」情景推演或删除该数字）" % _vals)
    # P0-5 阶段 2.5：低置信（<50%）预测须降级为 if-then 情景推演（而非点预测）
    try:
        from ...chain.claims import probability_mentions
        _low = [m for m in probability_mentions(text)
                if str(m.get("kind") or "") == "heuristic_confidence"
                and float(m.get("value") or 1.0) < 0.5]
    except Exception:
        _low = []
    if _low and not _CONDITIONAL_RE.search(text):
        missing.append("低置信预测降级为 if-then 情景推演（「若…则…」而非点预测）")
    effs: List[Effect] = []
    if not _revalidate:
        effs.append(Effect("metric", {
            "metric": "prediction_structure_miss_rate",
            "value": 1.0 if missing else 0.0,
            "window": "run", "card_id": "prediction", "card_version": 2}))
        if _untraced:
            effs.append(Effect("metric", {
                "metric": "prediction_prob_untraced_rate",
                "value": 1.0, "window": "run",
                "card_id": "prediction", "card_version": 2}))
    if not missing:
        return effs
    effs.append(Effect("block", {
        "message": "【交付前校验·预测件不完整】\n"
                   + "\n".join(f"- 缺：{m}" for m in missing)
                   + "\n要求：按已给的判断补齐上述结构（失效条件/动作建议必须写具体；"
                     "数字只引用工具已返回的源，没有就写情景推演，禁止自拟）。"
                     "原文保留供核对。",
        "repair": True,
    }, terminal=True))
    return effs


def register(rt, card) -> None:
    rt.register(card, "pre_deliver", _on_pre_deliver, priority=45)