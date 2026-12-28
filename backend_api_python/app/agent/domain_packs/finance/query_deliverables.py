# -*- coding: utf-8 -*-
"""问句 → 期望交付物（deliverables）抽取器（finance 域 · 纯函数 · 零 LLM）。

【出处】v2 预选退役后任务规格（`_qd_task_spec`，2026-12-28 已随外部规划删除）
⇒ `delivery_verdicts` 的输入源
（plan LLM 的 deliverables）阵亡，「Idle 但交付未覆盖 ⇒ 回炉」质量护栏整体
下线（AGENT_FLOW_v2 §2.4 自陈代价）。本模块换输入源：**用户问句本身**确定性
抽取期望交付物——`delivery_verdicts` 纯函数原样用、现有回炉 hint 机制原样用，
护栏以零 LLM 成本恢复（2026-12-24 用户批准方案）。

【为什么住 finance 拔插点】抽取句式是域语义（"N 只股票"/"近 N 日资金面"）——
按约束 #2（反领域耦合）住拔插点；qd_agent 惰性 import，主框架零域词。

【句式库（起步两条线，后续按实测增补）】
  ① 计数型："N 只股票/标的/个股/代码" ⇒ deliverable "N 只股票"
     —— 判定：答案 distinct 6 位代码数 ≥ N（util.delivery_coverage 计数口径）；
     2026-12-28 增补：N 支持中文数字（"这三只股票"/"两只"）；
  ② 时序锚点型："近 N 日/今日 M 面"（M ∈ 走势/量价/资金面/基本面/技术面）
     ⇒ deliverable 整短语（自带 N 日锚点）——判定：中文二元组命中 + 命中处
     ±40 字符有数字。
  ③ 多标的清单型（2026-12-28 增补，C 项）：「对比/比较/分别/各自/两者/哪个/
     哪只/择优/PK」等**比较或多标的意图词** + 问句里出现 ≥2 个不同 6 位代码
     ⇒ deliverable "N 只股票"（N=distinct 代码数）。判定仍走①的计数口径
     （答案须逐个给代码），不新增脆弱判据。
     ※ 无意图词的多代码问句不抽取（"分析600519"顺带提到指数代码 000001
     不是"要交付两只"），防止把单标的分析误判成清单交付。

【刻意不收的句式】（实测再议，避免误拦泛问句）
  · 单代码问句（"分析 600519"）：答案引代码即覆盖，交付核对收益≈0 且判定器
    对纯数字 deliverable 恒判 missing（keyword 二元组只吃中文）——会误触发
    回炉，剔除；
  · 对比对句式（"对比 A 和 B"，**中文名**且无代码）：二元组命中口水化、且
    问句里没有可判定的标的标识（名字→代码需要 resolver，本模块零依赖），
    剔除；有代码的对比走③；
  · 泛问句（"看看大盘"）：无显式交付物 ⇒ 返回 [] —— 不核对（护栏只对
    点名任务生效，防泛问题误拦）。

  ④ 预测型问句（2026-12-28 P0-5 阶段 1）：「怎么看/明天/后市/该不该…」⇒ 交付必须
     含**前瞻判断**（方向/走势），否则走现有「Idle 但交付未覆盖 ⇒ 回炉」。
     这是"没有预测"的唯一硬门——预测件**齐备性**由 `cards/prediction` 在交付前
     核对（两边分工：这里管"有没有"，卡管"全不全"）。
     ※ 判据仍走 `delivery_verdicts` 的关键词型（二元组 + 邻近数字）：交付物必须
       自带数字锚才参与检查，故时窗词按问句原词取（"明天"→「明天走势(1日)」），
       并附 T+1/1 周锚。已知局限同 B 判据（词面不逐字复现会判 missing）——
       代价只是一次有界续跑，不阻断交付。

  ⑤ 清单型（2026-12-28 P0-3）：「N 个/条/点 + 理由/要点/逻辑/风险/维度/条件/
     方向/信号/看点/依据」⇒ deliverable "N 条要点"（**条** = 条目计数口径，
     见 util.delivery_coverage 的 items 型：数编号/序数条目，不数标的代码）。
     为什么必须归一成"条"：沿用"只/个"会被判成"要 N 只股票"⇒ 恒 missing
     ⇒ 每次纯文字清单都误触发回炉。

  ⑥ 对比型（中文名）⇒ `soft_notes()` **软提醒**（不是 deliverable）：只提醒不拦。
     中文名没有代码锚，确定性核对需先做实体解析（违背零 LLM），故不进回炉判定，
     只作为【交付提醒】块拼进任务文本。
"""
from __future__ import annotations

import re
from typing import List

__all__ = ["extract_deliverables", "soft_notes"]

# 计数型：N 只（答案须给 ≥N 个 distinct 代码）；N 允许中文数字（1~99）
_CN_DIGITS = {"零": 0, "一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
_COUNT_Q_RE = re.compile(
    r"(\d{1,2}|[零一两二三四五六七八九十]{1,3})\s*只\s*(?:股票|标的|个股|代码|票)")
# 时序锚点型：近 N 日 / 今日 + 维度词（deliverable 自带数字锚点参与判定）
_TOPIC_Q_RE = re.compile(
    r"(?:近|前)?\s*\d+\s*日\s*[的一]?\s*[一-鿿]{0,8}"
    r"(?:走势|量价|资金面|基本面|技术面|分时|筹码)"
    r"|(?:今日|今天|当天)[的一]?\s*[一-鿿]{0,8}"
    r"(?:走势|量价|资金面|基本面|技术面|分时|筹码)")
# ③ 多标的清单型：仅当问句带**比较/多标的意图词**且出现 ≥2 个 distinct 6 位代码
# 时才成立（无意图词的顺带提代码不算清单交付，防单标的分析误拦）。
_MULTI_INTENT_RE = re.compile(r"对比|比较|分别|各自|两者|俩|哪个|哪只|哪支|择优|pk|vs", re.I)
_CODE_Q_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")
# ④ 预测型问句意图词（"怎么看/明天/后市/该不该"…）⇒ 交付须含前瞻判断
_PRED_INTENT_RE = re.compile(
    r"怎么看|如何看|怎样看|怎么走|会怎么走|明天|明日|后市|下周|本周|"
    r"该不该|能不能买|能不能上|还能不能|会涨|会跌|会不会|能否突破|"
    r"预测|展望|目标价|操作建议|建议买|建议卖")
# 问句时窗词 → (交付物用词, 数字锚)。时窗词用**问句原词**，答案通常原词复述。
_HORIZON_WORDS = (("明天", "1日"), ("明日", "1日"), ("后市", "1周"),
                  ("下周", "1周"), ("本周", "1周"))
# ⑤ 清单型（2026-12-28 P0-3）：「N 个/条/点 + 理由/要点/逻辑/风险/维度/条件/方向/
#    信号/看点/依据」⇒ 交付须有 N 个条目。统一归一成"N 条要点"：**条** 是
#    util.delivery_coverage 的条目计数口径（数编号/序数条目，不数标的代码）——
#    若沿用"只/个"会被当成"要 N 只股票"恒判 missing（误触发回炉）。
_LIST_Q_RE = re.compile(
    r"(\d{1,2}|[零一两二三四五六七八九十]{1,3})\s*(?:个|条|点)\s*"
    r"(?:理由|要点|逻辑|维度|风险|风险点|条件|方向|信号|看点|依据|原因)")

# ⑥ 对比型（中文名，2026-12-28 P0-3「只提醒不拦」）：中文名没有代码 ⇒ 计数型
#    无法核对（要先用 resolver 映射，违背"零 LLM 确定性"），故不进 deliverables，
#    只产一条**软提醒**（qd_service 拼进任务文本的【交付提醒】块）：提醒模型两侧
#    分别覆盖，不做 uncovered 判定、不触发回炉。
_COMPARE_INTENT_RE = re.compile(r"对比|比较|哪个|哪只|谁更|孰优|pk|vs", re.I)
_COMPARE_SEP_RE = re.compile(r"和|与|跟|、|vs|VS")
_OPERAND_TAIL_RE = re.compile(r"([\u4e00-\u9fa5A-Za-z]{2,4})\s*$")
_OPERAND_HEAD_RE = re.compile(r"^([\u4e00-\u9fa5A-Za-z]{2,4})")
# 比较对象位置的常见非标的词（否则"对比今天和明天"会产出噪音提醒）
_COMPARE_STOP = {"今天", "明天", "今日", "明日", "大盘", "指数", "市场", "后市", "上周",
                 "本周", "下周", "短线", "中线", "长线", "技术面", "基本面", "资金面",
                 "风险", "收益", "机会", "走势", "估值", "量能"}
# 右操作数的边界词（"五粮液哪个好" ⇒ 五粮液）
_OPERAND_BOUNDARY = ("哪个", "哪只", "哪支", "谁", "更", "怎么", "如何", "好", "的", "哪")


def _cn_int(text: str) -> int:
    """中文数字（1~99）→ int；无法解析返回 0（调用方按 1 处理）。"""
    t = str(text or "").strip()
    if not t:
        return 0
    if t.isdigit():
        return int(t)
    if "十" in t:
        head, _, tail = t.partition("十")
        tens = _CN_DIGITS.get(head, 1) if head else 1
        ones = _CN_DIGITS.get(tail, 0) if tail else 0
        return tens * 10 + ones
    return _CN_DIGITS.get(t, 0)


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
        n = max(1, _cn_int(m.group(1)) or 1)
        item = f"{n} 只股票"
        if item not in out:
            out.append(item)
    for m in _TOPIC_Q_RE.finditer(q):
        frag = m.group(0).strip()
        if frag and frag not in out:
            out.append(frag)
    # ③ 多标的清单型：意图词 + ≥2 distinct 代码 ⇒ "N 只股票"（复用①的计数判定）
    if _MULTI_INTENT_RE.search(q):
        codes = list(dict.fromkeys(_CODE_Q_RE.findall(q)))
        if len(codes) >= 2:
            item = f"{len(codes)} 只股票"
            if item not in out:
                out.append(item)
    # ④ 预测型问句 ⇒ 前瞻判断件（时窗用问句原词；无时窗词用「方向判断(T+1)」）
    if _PRED_INTENT_RE.search(q):
        item = ""
        for word, span in _HORIZON_WORDS:
            if word in q:
                item = f"{word}走势({span})"
                break
        if not item:
            item = "方向判断(T+1)"
        if item not in out:
            out.append(item)
    # ⑤ 清单型（P0-3）：「给三条理由 / 列 2 个风险点」⇒ "N 条要点"（条目计数口径）
    for m in _LIST_Q_RE.finditer(q):
        n = max(1, _cn_int(m.group(1)) or 1)
        item = f"{n} 条要点"
        if item not in out:
            out.append(item)
    return out


def _operand_tail(frag: str) -> str:
    """分隔符**左侧**的操作数：取尾部 2~4 个中文字，并剥掉意图词前缀。"""
    m = _OPERAND_TAIL_RE.search(str(frag or "").strip())
    if not m:
        return ""
    w = m.group(1)
    for iw in ("对比", "比较", "分析", "看看"):
        if w.startswith(iw) and len(w) > len(iw) + 1:
            w = w[len(iw):]
    return w


def _operand_head(frag: str) -> str:
    """分隔符**右侧**的操作数：取头部 2~4 个中文字，截到边界词（哪个/更/的…）之前。"""
    m = _OPERAND_HEAD_RE.match(str(frag or "").lstrip())
    if not m:
        return ""
    w = m.group(1)
    for bw in _OPERAND_BOUNDARY:
        i = w.find(bw)
        if i >= 2:
            w = w[:i]
    return w


def soft_notes(query: str) -> List[str]:
    """⑥ 对比型（中文名）的**软提醒**：只提醒不拦（P0-3，2026-12-28）。

    与 `extract_deliverables` 的分工：
      · deliverables = 可被 `delivery_verdicts` **确定性核对**的期望（数字/代码锚）；
      · soft_notes  = 语义上该覆盖、但**无法零成本核对**的意图 ⇒ 拼进任务文本的
        【交付提醒】块提醒模型，不参与 uncovered 判定、不触发回炉。

    只在"问句有比较意图 + 两侧都是中文名（无 6 位代码）"时成立：
      · 两侧都是代码（"对比 600519 和 000001"）⇒ 计数型已强制，再提醒是噪音；
      · 泛词（"对比今天和明天"）⇒ 命中 `_COMPARE_STOP` 直接跳过。
    取词用"分隔符左尾/右头 + 边界词截断"，不用整段宽匹配——宽匹配会把
    "对比今天" 当成标的。
    """
    q = str(query or "")
    if not q or not _COMPARE_INTENT_RE.search(q) or _CODE_Q_RE.search(q):
        return []
    for sep in _COMPARE_SEP_RE.finditer(q):
        a = _operand_tail(q[:sep.start()])
        b = _operand_head(q[sep.end():])
        if not a or not b or a == b:
            continue
        if any(x in a or x in b for x in _COMPARE_STOP):
            continue
        return [f"对比型问句（{a} / {b}）：交付需两者分别覆盖，"
                f"并给出差异点与适用条件。"]
    return []
