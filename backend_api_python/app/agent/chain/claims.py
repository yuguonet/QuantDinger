# -*- coding: utf-8 -*-
"""Claims — 可验证声明(Claim)提取 + 入库闸门（追责系统 v1.1，2026-10-01）。

设计文档：`docs/追责系统重设计方案_20261001.md`（§10 修正纪要 v1.1）。

【本模块的定位】
  纯函数层：**不碰 DB、不调 LLM**。落库由 `chain/astore` 侧的函数完成，判定由
  `chain/resolver` 完成。这样 smoke 可以零依赖直接测提取质量。

【用户三条修正的落点】
  ① **入库闸门 `intake_gate`（不追责的不入库）**——闸门在**写库之前**，不是"落进去
     再标 claim_count=0"。漏追责可接受（慢调），脏数据不行。判据全是零成本规则，
     判不出来就拦（宁漏不脏）。
  ② **慢调、容忍少量误判**——提取器是规则式（零 LLM 成本），宁可漏抽不可错抽
     （旧教训：错标方向会训练出反向权重）；`confidence` 抽不到一律 **None**，
     绝不填 0.5（那是旧表校准曲线退化成常数的根因）。
  ③ **多域通用留位**——域由 `DOMAIN_POLICY` 配置驱动，**禁止**在调用方写
     `if domain == 'finance'`；v1 只启用 finance，其余域翻开关即可（不加字段）。

【已停用的维度（2026-11-19 用户裁定）】
  magnitude（幅度）**彻底停用**。历史 564 条（占全部 claim 36%）抽样 18 条全为
  噪音——资金净占比、当日涨幅、筹码套牢比例、区间分位、炸板率都被正则当成「预测
  幅度」，回评必错。停用同时覆盖两侧：`extract_claims` 不再产（`_add` 按
  `DISABLED_CLAIM_TYPES` 兜底拦截）；`account_store.query_due_claims` 不再把存量
  pending 的 magnitude 送评估，免得错误 verdict 继续进统计。`resolver` 的 magnitude
  分支保留，用于解读历史 resolution、以及将来若重新启用。
  由此 v1 实际只抽两类：direction / level。

【不变量】
  · `extract_claims` 返回的每条 claim 必须有可解析的 subject —— 抽不出标的的
    direction claim **不产出**（没有 subject 就取不到真实数据 ⇒ 必然 unresolvable）。
  · direction 判定**复用** `trace_collector` 的提取器（含否定检测 / 条件剥离），
    保证与旧 `qd_agent_traces.direction` 同口径，不出现两套相反结果。
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from . import label_spec

GATE_VER = "v1.1"
EXTRACTOR_VER = "v1.1"
DISABLED_CLAIM_TYPES = frozenset({"magnitude"})

# ── 域判定：只分领域，不分类别（P1）─────────────────────────────────
# 粗粒度关键词；命中多域时按命中数计分，finance 与 data 冲突时 finance 优先
# （"查一下茅台现在多少钱"既是 data 又是 finance —— 有没有预测由 gate 判，不由域名判）
_DOMAIN_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "finance": ("股票", "个股", "A股", "大盘", "指数", "板块", "题材", "涨停", "跌停",
                "K线", "均线", "资金流", "估值", "市盈率", "市净率", "龙虎榜",
                "仓位", "持仓", "选股", "回测", "财报", "业绩", "筹码", "换手",
                "支撑", "压力", "目标价", "止损", "建仓", "清仓"),
    "code": ("写代码", "写个", "函数", "脚本", "跑马灯", "报错", "bug", "实现一下",
             "python", "javascript", "vue", "组件", "接口", "重构"),
    "data": ("查一下", "查询", "是多少", "多少钱", "获取数据", "最新价", "现在多少",
             "帮我看看", "显示"),
}

# ── 域策略（v1.1）：与 qd_domain_resolvers 表同源的**内置默认值** ──────
# 库里有配置以库为准（配置驱动）；库不可达时用这份兜底，保证 fail-open 行为一致。
# v1 只启用 finance；code/general/data 以 enabled=False 预留（v2 翻开关）。
DOMAIN_POLICY: Dict[str, Dict[str, Any]] = {
    "finance": {"enabled": True, "horizon_default": "T+3", "judge_enabled": True},
    "code":    {"enabled": False, "horizon_default": "n/a", "judge_enabled": False},
    "general": {"enabled": False, "horizon_default": "n/a", "judge_enabled": True},
    "data":    {"enabled": False, "horizon_default": "n/a", "judge_enabled": False},
}

# ── 可验证声明的候选特征（闸门用：命中任一即"可能有得追"）────────────
_VERIFIABLE_RE = re.compile(
    r"(看多|看涨|看空|看跌|偏多|偏空|上涨|下跌|走强|走弱|震荡|盘整|横盘|"
    r"反弹|回调|回落|突破|跌破|目标价|目标位|支撑|压力|"
    r"[+-]?\d+(?:\.\d+)?\s*%|涨\d|跌\d|"
    r"强于|弱于|优于|跑赢|跑输)", re.I)

# 点位：目标价/目标位/支撑/压力/止损/不跌破/站稳 X(.XX)
# ★ 2026-10-23：加「止损|跌破|跌穿」——选股结论的「止损价」是 level claim 主来源
#   （「走坏了能不能全身而退」必须可被 T+N 追责），旧表漏掉止损词 ⇒ 止损位永远抽不到。
_LEVEL_RE = re.compile(
    r"(目标价|目标位|支撑|支撑位|压力|压力位|止损|止损位|不跌破|跌破|跌穿|站稳|突破|站上)\s*"
    r"(?:在)?\s*(\d+(?:\.\d+)?)")

# ── 概率契约（2026-11-19）：claim 携带与 horizon 对应的概率 ─────────
# 两个来源严格分开（勿合并）：
#   heuristic_confidence — 方向词后的把握括注「(把握58%)」，
#     的结构化把握度（档位上限×evidence×一致度），不是标定概率，不进 Brier；
#   calibrated — 「P(T+1涨)=0.62」，predict_nextday 标定分，唯一进 Brier 的源。
# 抽不到一律 None（同 confidence：绝不填 0.5）。
_PNOTE = (r"(?:[（(]\s*(?:把握|置信度?|概率)\s*[约]?\s*\d{1,3}\s*%\s*[）)])?")
_PNOTE_RE = re.compile(
    r"[（(]\s*(?:把握|置信度?|概率)\s*[约]?\s*(\d{1,3})\s*%\s*[）)]")
_PUP_RE = re.compile(
    r"P\s*[（(]\s*T\s*\+\s*(\d{1,2})\s*涨\s*[）)]\s*[=:：]\s*"
    r"(0?\.\d{1,3}|\d{1,3}\s*%)", re.I)


def _split_cell(cell: str) -> Tuple[str, Optional[float]]:
    """「看空(把握58%)」→ («看空», 0.58)；「看多」→ («看多», None)。"""
    s = (cell or "").strip()
    m = _PNOTE_RE.search(s)
    if not m:
        return s, None
    try:
        pct = int(m.group(1)) / 100.0
    except (TypeError, ValueError):
        return s[:m.start()].strip(), None
    return s[:m.start()].strip(), (pct if 0.0 <= pct <= 1.0 else None)


def _pup_values(text: str) -> List[Tuple[str, float]]:
    """全文抽 P(T+N涨)= 标定概率，[("T+1", 0.62), ...]（只认「涨」目标）。"""
    out: List[Tuple[str, float]] = []
    for m in _PUP_RE.finditer(text or ""):
        raw = (m.group(2) or "").strip()
        try:
            v = (float(raw[:-1]) / 100.0) if raw.endswith("%") else float(raw)
        except (TypeError, ValueError):
            continue
        if 0.0 <= v <= 1.0:
            out.append(("T+%s" % m.group(1), v))
    return out


def strip_prob_annotations(text: str) -> str:
    """剥掉概率标注（「(把握65%)」与「P(T+1涨)=0.62」），供置信度/方向抽取用。

    两类标注里的百分数与小数都是**概率**，不是置信度、也不是预测幅度；不剥离会让
    `guess_confidence` 把概率当置信度、让概率数字混进方向判断的依据文本。
    """
    t = _PUP_RE.sub(" ", text or "")
    return _PNOTE_RE.sub(" ", t)

# ── 多周期方向（2026-10-23）─────────────────────────────────────────
# 【为什么】经验库/label_spec 本来就支持 T+1/T+3/T+5，但 extract_claims 原先
# 只 guess_horizon **一次**、整篇共享同一 horizon ⇒ 结论表里的三档方向
# 只有一档进追责，T+1 与 T+3 被混成一票。现每档各立 claim，resolver 按
# due_date 分日到期。
# 【周期上限】用户裁定：筛选封顶 **T+20 ≈ 1M**；T+10/T+20 同 2W/1M 天数。
_HORIZON_DIR_RE = re.compile(
    r"T\s*\+?\s*(10|20|1|3|5)\s*[）)】\]]?\s*[：:，,、\s]*"
    r"(看多|看涨|偏多|做多|看空|看跌|偏空|中性|震荡|回避|不适用|未知)"
    + _PNOTE, re.I)
# 表头「T+1/T+3/T+5(/T+10/T+20)」+ 单元格同序映射；单元格允许方向词后带把握括注
#（组=「方向词+可选括注」整体，组数与旧版一致，括注用 _split_cell 二次解析）
_CELL_W = r"((?:看多|看涨|偏多|看空|看跌|偏空|中性|震荡|回避|不适用|未知)" + _PNOTE + r")"
_TN_HEADER_RE = re.compile(
    r"T\s*\+?\s*1\s*[/／|]\s*T\s*\+?\s*3\s*[/／|]\s*T\s*\+?\s*5", re.I)
_TN_HEADER5_RE = re.compile(
    r"T\s*\+?\s*1\s*[/／|]\s*T\s*\+?\s*3\s*[/／|]\s*T\s*\+?\s*5\s*[/／|]\s*"
    r"T\s*\+?\s*10\s*[/／|]\s*T\s*\+?\s*20", re.I)
_TN_CELL_RE = re.compile(
    _CELL_W + r"\s*[/／|]\s*" + _CELL_W + r"\s*[/／|]\s*" + _CELL_W
    + r"(?:\s*[/／|]\s*" + _CELL_W + r")?"
    + r"(?:\s*[/／|]\s*" + _CELL_W + r")?",
    re.I)

_DIR_MAP = {
    "看多": "bullish", "看涨": "bullish", "偏多": "bullish", "做多": "bullish",
    "看空": "bearish", "看跌": "bearish", "偏空": "bearish",
    "中性": "neutral", "震荡": "neutral", "回避": "neutral", "不适用": "neutral",
}


def _map_dir(word: str) -> Optional[str]:
    return _DIR_MAP.get(str(word or "").strip())


def extract_horizon_directions(text: str) -> List[Tuple[str, str, Optional[float]]]:
    """从结论抽「周期 → 方向 → 把握度」多档（宁漏不脏：认不出的词跳过）。

    支持两种写法：
      1. `T+1看多(把握65%) / T+3中性 / T+5看空(把握58%)`（封顶 T+20≈1M）
      2. 表格 `T+1/T+3/T+5[/T+10/T+20]` 列 + 单元格同序（单元格可带把握括注）
    Returns:
        [("T+1","bullish",0.65), ("T+3","neutral",None), ...]  顺序保留不去重；
        中性/未知不产方向 claim（未知仅占位）；把握度是 heuristic_confidence
        （非标定概率，不进 Brier），抽不到为 None。
    """
    t = text or ""
    out: List[Tuple[str, str, Optional[float]]] = []
    seen = set()
    for m in _HORIZON_DIR_RE.finditer(t):
        lab = "T+%s" % m.group(1)
        d = _map_dir(m.group(2))
        if not d or d == "neutral":
            continue
        key = (lab, d)
        if key not in seen:
            seen.add(key)
            _, pct = _split_cell(m.group(0))
            out.append((lab, d, pct))
    # 表头 + 同行三档/五档单元格
    if not out and (_TN_HEADER5_RE.search(t) or _TN_HEADER_RE.search(t)):
        labs5 = bool(_TN_HEADER5_RE.search(t))
        for m in _TN_CELL_RE.finditer(t):
            names = ("T+1", "T+3", "T+5", "T+10", "T+20") if labs5 else \
                    ("T+1", "T+3", "T+5")
            for i, lab in enumerate(names):
                if i + 1 > (m.lastindex or 0):
                    break
                d = _map_dir(_split_cell(m.group(i + 1) or "")[0])
                if not d or d == "neutral":
                    continue
                key = (lab, d)
                if key not in seen:
                    seen.add(key)
                    out.append((lab, d, _split_cell(m.group(i + 1) or "")[1]))
            break   # 只认第一行（宁漏不脏）
    return out


# 视界
_HORIZON_RULES: Tuple[Tuple[str, str], ...] = (
    (r"(明日|明天|次日|下一个交易日|T\+?1|短线|短期)", "T+1"),
    # ⚠ `N\s*个?\s*交易日`：中文里 "3 个交易日"（带空格）比 "3个交易日" 更常见，
    #   不放开空格 ⇒ 这种最常见写法**根本抽不到视界**（只能落到口语词/默认）。
    (r"(T\+?3|三天|3天|本周|本周内|3\s*个?\s*交易日)", "T+3"),
    (r"(T\+?5|一周|5天|下周|5\s*个?\s*交易日|周内)", "T+5"),
    (r"(两周|半个月|10\s*个?\s*交易日|2周)", "2W"),
    (r"(一个月|1个月|月内|中期|1M)", "1M"),
)

# ★ 2026-10-14 修 S-1：「显式窗口」判据。
#   判的是**实际匹配到的那段文本**（不是规则串本身）：带具体期限才算显式
#     · `T+3` / `T5` / `3 个交易日` / `10个交易日`
#     · 中文数字期限：`三天` / `一周` / `两周` / `半个月` / `1个月`
#   纯口语词（短线 / 短期 / 中期 / 明天 / 本周 / 下周 / 月内）**不算** ——
#   它们表达的是"大致风格"，不是作者标定的期限。
#   ⚠ 为什么必须判"匹配到的文本"而不是"规则串"：`T\+?1` 与 `短线` 写在**同一条**
#   规则里，按规则串判断会把"短线"也当成显式 ⇒ 修复失效。
_EXPLICIT_HORIZON_RE = re.compile(
    r"T\+?\d|\d+\s*个?\s*交易日|[0-9一二三四五六七八九十两半]+\s*(?:天|周|个月|月)")

# 置信度：抽不到 → None（★ 不填 0.5）
_CONF_HIGH = ("高度确信", "非常确定", "很有把握", "高置信", "confidence: high", "大概率")
_CONF_MID = ("较有把握", "中等置信", "confidence: medium", "偏乐观")
_CONF_LOW = ("不太确定", "不确定", "可能", "或许", "不好说", "难说", "存疑",
             "low confidence", "无法判断")
_CONF_PCT_RE = re.compile(r"(?:概率|把握|胜率)\s*[约]?\s*(\d{1,3})\s*%")

# 指数词 → 代码（kind=index）。★ 只用最广为认知的几个，不上不确定的映射
_INDEX_ALIAS: Dict[str, str] = {
    "上证": "000001.SH", "沪指": "000001.SH", "大盘": "000001.SH",
    "上证指数": "000001.SH", "沪深300": "000300.SH", "创业板": "399006.SZ",
    "深证": "399001.SZ", "深成指": "399001.SZ", "科创50": "000688.SH",
    "北证50": "899050.BJ",
}
_CODE_RE = re.compile(r"(?<![0-9])(\d{6})(?![0-9])")
_SECTOR_RE = re.compile(r"([\u4e00-\u9fa5A-Za-z0-9]{2,8})\s*(?:板块|概念|题材)")

# 视界 → 到期日（交易日数来自 label_spec.HOLDS，具体日期按交易日历计算）
# ★ 2026-10-13（v5 P1-1 收口）：委派 `chain/label_spec.HOLDS`（唯一真源）。
#   此前本文件自持一份（与 evaluator 的另两份并存且 1M 数值不同），
#   改一处忘两处 = 静默漂移；现三者已统一为一张表（1M=21，与 1Y=252 自洽）。
#   `n/a: 0` 表示"无到期日"（不是"持有 0 天"），见 label_spec。
_HORIZON_DAYS: Dict[str, int] = label_spec.HOLDS


# ═══════════════════════════════════════════════════════════════
#  一、域判定
# ═══════════════════════════════════════════════════════════════
def classify_domain(query: str, answer: str = "") -> str:
    """粗粒度域判定：finance / code / data / general。

    ★ 只分领域，不分类别（P1）——大盘与个股的差异在 `subject`，不在这里。
    """
    text = f"{query or ''}\n{answer or ''}"
    if not text.strip():
        return "general"
    scores: Dict[str, int] = {}
    for dom, kws in _DOMAIN_KEYWORDS.items():
        scores[dom] = sum(1 for k in kws if k in text)
    best = max(scores.items(), key=lambda kv: kv[1])
    if best[1] == 0:
        return "general"
    # finance 与 data 同分时 finance 优先（有没有预测由 gate 判，不由域名判）
    if best[0] == "data" and scores.get("finance", 0) >= best[1]:
        return "finance"
    return best[0]


def domain_enabled(domain: str, policy: Optional[Dict[str, Dict[str, Any]]] = None) -> bool:
    """该域是否允许入库（配置驱动；库里关掉的域不被内置默认值翻回来）。"""
    pol = policy or DOMAIN_POLICY
    cfg = pol.get(domain) or {}
    return bool(cfg.get("enabled", False))


# ═══════════════════════════════════════════════════════════════
#  二、入库闸门（修正①：不追责的不入库）
# ═══════════════════════════════════════════════════════════════
def intake_gate(query: str, answer: str, domain: Optional[str] = None,
                policy: Optional[Dict[str, Dict[str, Any]]] = None) -> Tuple[bool, str]:
    """是否需要追责 ⇒ 是否允许落 `qd_agent_decisions`。

    判据全是零成本规则（不调 LLM）：判不出来就**拦**（宁漏不脏）。

    Returns:
        (allow, reason_code)
        reason_code: ok / empty_answer / answer_too_short / domain_disabled
                     / no_verifiable_claim
    """
    if not (answer or "").strip():
        return False, "empty_answer"
    # 24 而不是 40：一行中文结论（"综合判断：偏多震荡，上证有望突破 3200"）就有 20+
    # 字，机械按 40 卡会把短结论整体拦掉。慢调容忍误判 ⇒ 闸门只挡"明显没内容"的
    # （寒暄/ack/报错），真正的取舍交给下面"有没有可验证声明"这道，而不是长度。
    if len(answer.strip()) < 24:
        return False, "answer_too_short"
    dom = domain or classify_domain(query, answer)
    if not domain_enabled(dom, policy):
        return False, "domain_disabled"
    if not _VERIFIABLE_RE.search(answer):
        return False, "no_verifiable_claim"
    return True, "ok"


# ═══════════════════════════════════════════════════════════════
#  三、Claim 提取（规则式、零 LLM）
# ═══════════════════════════════════════════════════════════════
def guess_subject(query: str, answer: str = "") -> Tuple[Optional[str], Optional[str]]:
    """猜标的：(subject, subject_kind)。

    顺序：用户问题里的 6 位代码 → 问题里的指数别名 / 板块 → 回答里的代码 → 指数别名。
    抽不到返回 (None, None) —— 调用方据此**不产出**需要标的的 claim。
    """
    q = query or ""
    a = answer or ""
    for text in (q, a):
        m = _CODE_RE.search(text)
        if m:
            return m.group(1), "stock"
    for text in (q, a):
        for alias, code in _INDEX_ALIAS.items():
            if alias in text:
                return code, "index"
    for text in (q, a):
        m = _SECTOR_RE.search(text)
        if m:
            return f"sector:{m.group(1)}", "sector"
    return None, None


def guess_horizon(text: str, default: str = "T+3") -> str:
    r"""从文本抽视界，抽不到用域默认（默认 T+3）。

    ★ 两遍扫描（2026-10-14 修 S-1）：**显式窗口优先于口语词**。

    原实现是"规则表首个命中即返回"，而 `_HORIZON_RULES` 里 `短线|短期`→T+1
    排在 `T\+?3`→T+3 **之前** ⇒ 「短线看多,T+3 目标价 1900」被判成 **T+1**：
    分析者**明示**的窗口被口语词压掉了。标签窗口与声明窗口错位（T+1 与 T+3
    的方向可以相反）⇒ 直接污染 T+N 判定与下游校准。

    两遍：① 只看命中里带具体期限的（见 `_EXPLICIT_HORIZON_RE`）；
          ② 一个显性都没有 ⇒ 退回口语词的**首个命中**（原行为，不回归）。
    """
    t = text or ""
    hits: List[tuple] = []
    for pattern, horizon in _HORIZON_RULES:
        m = re.search(pattern, t)
        if m:
            hits.append((bool(_EXPLICIT_HORIZON_RE.search(m.group(0))), horizon))
    if not hits:
        return default
    for explicit, horizon in hits:          # ① 显式窗口
        if explicit:
            return horizon
    return hits[0][1]                       # ② 口语词（原行为）


def guess_confidence(text: str) -> Optional[float]:
    """抽置信度；**抽不到返回 None**（★ 绝不填 0.5 —— 旧表校准曲线就死在这）。"""
    t = (text or "").lower()
    m = _CONF_PCT_RE.search(t)
    if m:
        try:
            return max(0.0, min(1.0, int(m.group(1)) / 100.0))
        except (TypeError, ValueError):
            pass
    if any(k in t for k in _CONF_LOW):
        return None                      # 模糊 ⇒ 不填，判定时走 undecidable
    if any(k in t for k in _CONF_HIGH):
        return 0.8
    if any(k in t for k in _CONF_MID):
        return 0.6
    return None


def due_date_of(horizon: str, exec_date: Optional[date] = None) -> Optional[date]:
    """视界 → 到期日。n/a 返回 None。

    ★ 2026-10-12 修正（G0 Bug A）：
      旧实现是**自然日估算**（`base + timedelta(days=int(N*1.5)+2)`），完全不看休市：
        · 10/1（国庆首日）的 T+1 算得 due=10/4 —— 而 10/1~10/7 全部休市；
        · 到期扫描（`due_date <= today`）于是在 10/7 就命中，但此刻 >= 10/1 的
          K 线**尚不存在** ⇒ base_idx=None ⇒ data_missing ⇒ 被写成 unresolvable；
        · 数据 10/9 已可得，但 claim 已在 10/7 永久出队。
      ⇒ 改为**按交易日历数第 N 个交易日**（与设计 §4.1「按交易日计」对齐）。

    语义选择（重要）：本函数继续返回**自然日 date**（不改列类型、不改扫描 SQL），
    只把日期算准 —— 到期日 = exec_date 之后第 N 个交易日。

    交易日历是唯一日期口径。若日历不可用或覆盖不足，则显式报告，
    不以自然日估算替代交易日计算。

    `exec_date` 是**该条判断的生成日**，缺省退到 `date.today()` 只对实时链路成立
    （回答当场入库）。历史回放**必须**显式传记录保存日——否则三天前的 T+1 会被
    按今天重新计时，到期窗口整体错位。`intake.record_decision` 已把缺失基准日
    当作不追责处理，正常不会走到这里的 today 兜底。
    """
    days = _HORIZON_DAYS.get(horizon)
    if not days:
        return None
    base = exec_date or date.today()
    from app.utils.trading_calendar import CalendarUnavailable, nth_trading_day

    due_date = nth_trading_day(base, days)
    if due_date is None:
        raise CalendarUnavailable(
            f"交易日历覆盖不足，无法计算 {horizon}（{days} 个交易日）到期日，基准日={base}"
        )
    return due_date


def _conclusion_text(answer: str, span: int = 600) -> str:
    """结论段：优先「结论/综合判断」之后，否则取开头（与 trace_collector 同口径）。"""
    if not answer:
        return ""
    m = re.search(r"(?:结论|一句话判断|核心判断|综合判断|判断[:：])", answer)
    if m:
        return answer[m.start(): m.start() + span]
    return answer[:span]


def _quote_of(answer: str, pattern: str, span: int = 120) -> str:
    """命中的那句话原文（复盘看推理链用）。"""
    m = re.search(pattern, answer or "")
    if not m:
        return ""
    s = max(0, m.start() - 40)
    return (answer or "")[s: m.end() + span].strip()[:200]


def _extract_direction(answer: str) -> Optional[str]:
    """复用 trace_collector 的方向提取器（含否定检测/条件剥离），避免两套口径。"""
    try:
        from ..trace_collector import TraceCollector as _TC
        d = _TC._extract_direction_from_text(answer)
    except Exception:
        d = ""
    return d or None


def extract_claims(query: str, answer: str, domain: Optional[str] = None,
                   exec_date: Optional[date] = None,
                   policy: Optional[Dict[str, Dict[str, Any]]] = None,
                   max_claims: int = 4) -> List[Dict[str, Any]]:
    """从一条问答里抽可验证声明（规则式）。

    宁可漏抽不可错抽（修正②：慢调容忍误判，但**不容忍错的标签**——错标方向会
    训练出反向权重）。

    v1 实际只抽 finance 域的两类：direction / level（magnitude 已于 2026-11-19
    停用，见模块头）。range 暂不抽：`X~Y` 在中文回答里大量是数值区间罗列而非预测
    区间，误判率高。

    Returns:
        [{"claim_type","subject","subject_kind","horizon","predicted",
          "confidence","evidence","source_quote","due_date","seq"}, ...]
    """
    dom = domain or classify_domain(query, answer)
    if not domain_enabled(dom, policy):
        return []
    pol = (policy or DOMAIN_POLICY).get(dom) or {}
    horizon_default = str(pol.get("horizon_default") or "T+3")

    allow, _reason = intake_gate(query, answer, dom, policy)
    if not allow:
        return []

    subject, subject_kind = guess_subject(query, answer)
    if not subject:
        # 抽不出标的 ⇒ 取不到真实数据 ⇒ 必然 unresolvable，干脆不产 claim
        return []

    concl = _conclusion_text(answer)
    horizon = guess_horizon(f"{query}\n{concl}", horizon_default)
    conf = guess_confidence(strip_prob_annotations(concl))
    out: List[Dict[str, Any]] = []

    # 【根因修复 2026-12-04】旧实现 `due_date_of` 抛 CalendarUnavailable 直接
    # 从 _add 抛到 extract_claims,被 intake 外层 try 吞成 reason="error:CalendarUnavailable"
    # → 整条不入追责,与 intake 模块头"宁可漏掉"自相违背(那是指单条漏,不是整链失联)。
    # 修法:单条 try/except —— 该条 due_date=None 跳过;日历整体不可用时由 intake 顶层 warn。
    from app.utils.trading_calendar import CalendarUnavailable as _CalendarUnavailable

    def _add(claim_type: str, predicted: Dict[str, Any], quote: str,
             hz: Optional[str] = None) -> None:
        if len(out) >= max_claims or claim_type in DISABLED_CLAIM_TYPES:
            return
        h = hz or horizon
        try:
            _due = due_date_of(h, exec_date)
        except _CalendarUnavailable:
            _due = None  # 该条无法定到期日 → 跳过 due_date,claim 仍入库(无 due_date 由
                        # 上层判定 unverifiable / 等待白天数据补齐)
        out.append({
            "claim_type": claim_type,
            "subject": subject,
            "subject_kind": subject_kind,
            "horizon": h,
            "predicted": predicted,
            "confidence": conf,
            "evidence": concl[:300],
            "source_quote": quote,
            "due_date": _due,
            "seq": len(out),
        })

    # ① 方向：优先**多周期**（T+1/T+3/T+5 各立 claim，2026-10-23）；
    #    把握度括注落 predicted.p（heuristic_confidence，非标定概率）
    hz_dirs = extract_horizon_directions(answer)
    if hz_dirs:
        for lab, d, p in hz_dirs:
            if len(out) >= max_claims:
                break
            pred = {"dir": d}
            if p is not None:
                pred["p"] = p
                pred["p_source"] = "heuristic_confidence"
                pred["p_target"] = "up" if d == "bullish" else "down"
                pred["p_horizon"] = lab
            _add("direction", pred, lab, hz=lab)
        # ①-a 标定概率：P(T+N涨)= 全文唯一 且 对应档方向 claim 唯一 才关联
        #     （宁漏不脏；bullish 才填——p_up 是「涨」概率，bearish 语义不等价）；
        #     标定源优先于把握括注（覆盖 p/p_source）。
        pups = _pup_values(answer)
        if len(pups) == 1:
            plab, pval = pups[0]
            t1 = [c for c in out
                  if c["claim_type"] == "direction" and c["horizon"] == plab]
            if len(t1) == 1 and t1[0]["predicted"].get("dir") == "bullish" \
                    and t1[0]["predicted"].get("p_source") != "calibrated":
                t1[0]["predicted"]["p"] = pval
                t1[0]["predicted"]["p_source"] = "calibrated"
                t1[0]["predicted"]["p_target"] = "up"
                t1[0]["predicted"]["p_horizon"] = plab
    elif not (
        any(m.group(2) == "未知" for m in _HORIZON_DIR_RE.finditer(answer))
        or (
            _TN_HEADER_RE.search(answer)
            and any("未知" in m.groups() for m in _TN_CELL_RE.finditer(answer))
        )
    ):
        d = _extract_direction(answer)
        if d and d != "neutral":
            _add("direction", {"dir": d}, _conclusion_text(answer, span=200)[:200])

    # ②-b 排序语（2026-12-02）：无方向词但有明确相对强弱表述时补一条 direction claim。
    #    输出形态已改为「相对强弱排序」（qd_system.txt），agent 可能只写
    #    「跑赢市场中位数 / 进入当日 top decile」而不写看多/看空——不补抽则
    #    排序型结论漏追责。bench 字段供 resolver 审计（判定基准仍是全市场分位）。
    if not any(c["claim_type"] == "direction" for c in out):
        m_up = re.search(r"(跑赢|强于|优于|居前|进入前\s*\d+\s*%|top\s*decile|排名靠前)",
                         concl, re.I)
        m_dn = re.search(r"(跑输|弱于|垫底|掉队|排名靠后)", concl, re.I)
        if m_up and not m_dn:
            _add("direction", {"dir": "bullish", "bench": "top_decile"},
                 _conclusion_text(answer, span=200)[:200])
        elif m_dn and not m_up:
            _add("direction", {"dir": "bearish", "bench": "bottom_decile"},
                 _conclusion_text(answer, span=200)[:200])

    # ③ 点位：目标价/支撑/压力/跌破
    m2 = _LEVEL_RE.search(answer)
    if m2:
        try:
            lvl = float(m2.group(2))
        except (TypeError, ValueError):
            lvl = None
        if lvl is not None:
            kind = m2.group(1)
            _add("level", {"price": lvl, "kind": kind},
                 _quote_of(answer, re.escape(m2.group(0))))

    return out
