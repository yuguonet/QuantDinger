# -*- coding: utf-8 -*-
"""Claims — 可验证声明(Claim)提取 + 入库闸门（追责系统 v1.1，2026-10-01）。

【域拔插化步骤 1（2026-12-09）】领域词表外置到 `domain_profiles/finance.py`
卡片，本文件只留：通用流程、契约区（见下方分区注释）、语言层通用词。
词汇消费方一律经 `_rules_for(domain)` 取卡片 `patterns`/`time` 段；
claim 级域归属走 `attribute_domains`（词面计分 + 继承规则，设计 §4.1）。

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
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import label_spec
from ..domain_profiles import ProfileCoverageError, epoch as _registry_epoch, load_profile, registered_domains
from ..domain_profiles import _policy as _dom_policy
from ..log import logger

GATE_VER = "v1.1"
EXTRACTOR_VER = "v1.1"
DISABLED_CLAIM_TYPES = frozenset({"magnitude"})

# 域判定路由词（设计坑 2：跨域路由词留框架作路由基础设施，不进单卡）。
# 各域的**域内容词**住卡片 `domain_keywords`（finance 行已迁 domain_profiles/finance.py）；
# 本表只留无卡片域的路由行（code/data 以 enabled=False 预留，翻开关时补卡片即可）。
# 词面计分唯一事实源 = 各卡 domain_keywords ∪ 本表（classify_domain/_hit_scores）。
# 判定规则（逐字保留旧口径）：命中多域时按命中数计分取最大；同分时卡片域在前
#（旧 dict 序 finance→code→data）；finance 与 data 同分时 finance 优先。
_ROUTING_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "code": ("写代码", "写个", "函数", "脚本", "跑马灯", "报错", "bug", "实现一下",
             "python", "javascript", "vue", "组件", "接口", "重构"),
    "data": ("查一下", "查询", "是多少", "多少钱", "获取数据", "最新价", "现在多少",
             "帮我看看", "显示"),
}

# 域策略：本体已迁 `domain_profiles/_policy.py`（运维开关留框架，不进卡片，坑 1）。
# ★ dict 本体整份保留：account_store/intake 的兜底路径 import 完整 DOMAIN_POLICY，
#   此处保留同名再导出（对外接口稳定；拆的是消费归属，不是拆散 dict）。
DOMAIN_POLICY = _dom_policy.DOMAIN_POLICY

# ── 卡片词表装配（按域编译缓存；启用域缺卡片 = coverage_gap 显性） ──────
_RULES_CACHE: Dict[str, Dict[str, Any]] = {}


def _rules_for(domain: str) -> Dict[str, Any]:
    """取域卡片的规则通道编译产物（进程级缓存，只供段不做拼接）。

    Args:
        domain: 域名（调用方已做 enabled 前置判）。

    Returns:
        {"verifiable"/"level"/"conclusion"/"rank_up"/"rank_dn": 编译正则或 None，
         "horizon_rules": ((re, 档位), ...), "explicit_horizon": re 或 None}

    Raises:
        ProfileCoverageError: enabled 域没有卡片（coverage_gap，显性不回退）。
    """
    _sync_cache_epoch()            # 注册表变过就清缓存（见 _sync_cache_epoch 定义）
    cached = _RULES_CACHE.get(domain)
    if cached is not None:
        return cached
    prof = load_profile(domain)
    pat = prof.patterns

    def _c(key: str):
        s = pat.get(key) or ""
        return re.compile(s) if s else None

    tm = prof.time
    rules: Dict[str, Any] = {
        "verifiable": _c("verifiable"),
        "level": _c("level"),
        "conclusion": _c("conclusion"),
        "rank_up": _c("rank_up"),
        "rank_dn": _c("rank_dn"),
        "horizon_rules": tuple((re.compile(p), h) for p, h in (tm.horizon_rules if tm else ())),
        "explicit_horizon": re.compile(tm.explicit_horizon)
        if (tm and tm.explicit_horizon) else None,
    }
    _RULES_CACHE[domain] = rules
    return rules


def _hit_scores(text: str) -> Dict[str, int]:
    """词面计分（路由唯一事实源）：各卡 domain_keywords + 框架路由词（坑 2）。

    计分口径逐字保留旧 `_DOMAIN_KEYWORDS` 实现：每域命中**去重词数**；
    域顺序 = 卡片序（文件名升序）→ 路由词典序，兼容旧 tie-break。
    """
    t = text or ""
    scores: Dict[str, int] = {}
    for dom in registered_domains():
        try:
            kws = load_profile(dom).domain_keywords
        except ProfileCoverageError:
            continue
        if kws:
            scores[dom] = sum(1 for k in kws if k in t)
    for dom, kws in _ROUTING_KEYWORDS.items():
        scores[dom] = sum(1 for k in kws if k in t)
    return scores


def hit_domains(text: str) -> List[str]:
    """词面命中域集合（分数降序，同分按登记序）；只含命中数 > 0 的域。"""
    scores = _hit_scores(text)
    return [d for d, s in sorted(scores.items(), key=lambda kv: -kv[1]) if s > 0]

# 概率契约：claim 携带与 horizon 对应的概率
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

# 多周期方向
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


# 视界口语词规则（_HORIZON_RULES）与显式窗口判据（_EXPLICIT_HORIZON_RE）已迁
# 卡片 `TimeProfile.horizon_rules` / `explicit_horizon`（域拔插化步骤 1）：
# 它们是自然周期词→档位的**领域词表**（与 LLM 通道 term_map 同类，同词不同档，
# 两套并存不可合并），由 guess_horizon 经 _rules_for 取用。

# 置信度：抽不到 → None（★ 不填 0.5）。
# 【域拔插化边界】置信度词是**语言层通用词**（换域复用），有意留在框架层，
# 不进卡片——避免每个域重复搬一份（约束：避免重复造轮子）。
_CONF_HIGH = ("高度确信", "非常确定", "很有把握", "高置信", "confidence: high", "大概率")
_CONF_MID = ("较有把握", "中等置信", "confidence: medium", "偏乐观")
_CONF_LOW = ("不太确定", "不确定", "可能", "或许", "不好说", "难说", "存疑",
             "low confidence", "无法判断")
_CONF_PCT_RE = re.compile(r"(?:概率|把握|胜率)\s*[约]?\s*(\d{1,3})\s*%")

# 指数别名/板块正则/代码正则（原 _INDEX_ALIAS/_SECTOR_RE/_CODE_RE）已迁卡片
# `SubjectProfile`（index_alias/sector_pattern/code_pattern），由 guess_subject 取用。

# 视界 → 到期日（交易日数来自 label_spec.HOLDS，具体日期按交易日历计算）
# ★ 委派 `chain/label_spec.HOLDS`（唯一真源）。
#   此前本文件自持一份（与 evaluator 的另两份并存且 1M 数值不同），
#   改一处忘两处 = 静默漂移；现三者已统一为一张表（1M=21，与 1Y=252 自洽）。
#   `n/a: 0` 表示"无到期日"（不是"持有 0 天"），见 label_spec。
_HORIZON_DAYS: Dict[str, int] = label_spec.HOLDS


#  一、域判定
def classify_domain(query: str, answer: str = "") -> str:
    """粗粒度域判定（整篇视图）：finance / code / data / general。

    ★ 只分领域，不分类别（P1）——大盘与个股的差异在 `subject`，不在这里。
    ★ 域拔插化：词面计分事实源 = 各卡 `domain_keywords` ∪ `_ROUTING_KEYWORDS`
      （坑 2）；本函数是**整篇视图**（决策头/qd_service 路由提示用），抽取链路的
      权威归属是 `attribute_domains` 的 per-claim 判定（不留双路由事实源）。
    """
    text = f"{query or ''}\n{answer or ''}"
    if not text.strip():
        return "general"
    scores = _hit_scores(text)
    best = max(scores.items(), key=lambda kv: kv[1]) if scores else ("general", 0)
    if best[1] == 0:
        return "general"
    # finance 与 data 同分时 finance 优先（有没有预测由 gate 判，不由域名判）
    if best[0] == "data" and scores.get("finance", 0) >= best[1]:
        return "finance"
    return best[0]


def domain_enabled(domain: str, policy: Optional[Dict[str, Dict[str, Any]]] = None) -> bool:
    """该域是否允许入库（配置驱动；库里关掉的域不被内置默认值翻回来）。

    ★ 语义逐字保留旧实现（`policy or DOMAIN_POLICY`）：传入 policy 以传入为准，
    未传 = 内置兜底（不隐式读库）；库优先路径由 intake 传入 `load_domain_policy()`
    快照（bridge 侧实时读库见 `_policy.enabled_domains`）。
    """
    return _dom_policy.is_domain_enabled(domain, policy or DOMAIN_POLICY)


def _claim_attribution_words(domain: str) -> Tuple[str, ...]:
    """claim 归属词表 = 各卡 domain_keywords + subject/direction/level 段标识符（§4.1）。

    缺陷 2（2026-12-10）：补 `level` 段词——否则把点位词**只放 level 段**（不进 keywords）
    的新域，其 level claim（quote 含该点位词）会归属失败 → 落 general → 被闸门拦掉。
    ★ `patterns.verifiable` **故意不收**：它是跨域通用词面（看多/看空/上涨/±%…），收进来会造成
      跨域同分/过度归属（判别力反向）；归属只需要「域可辨识」词。verifiable 的用途是"是否可验证"
      的闸门，不是"属哪个域"。
    """
    prof = load_profile(domain)
    words: List[str] = list(prof.domain_keywords)
    for bull, bear in (prof.direction or {}).values():
        words.extend(bull or ())
        words.extend(bear or ())
    for names in (prof.level or {}).values():
        words.extend(names or ())
    if prof.subject is not None:
        words.extend(alias for alias, _code in prof.subject.index_alias)
    # 去重保序
    return tuple(dict.fromkeys(w for w in words if w))


_ATTR_WORDS_CACHE: Dict[str, Tuple[str, ...]] = {}

# 缓存失效跟随注册表 epoch（缺陷 1 修复）：register()/restore() 改卡片后 epoch+1，
# 本模块首次再取缓存时清空——消除「注册表(新)↔编译产物(旧)」分裂。
# ★ 失效在消费侧判定、不在注册表里反向清：注册表是叶子，不依赖 claims（约束 #1/#2）。
_CACHE_EPOCH: int = -1


def _sync_cache_epoch() -> None:
    """注册表 epoch 变了就清本模块的编译/归属缓存（装配/注册变更后失效）。"""
    global _CACHE_EPOCH
    e = _registry_epoch()
    if e != _CACHE_EPOCH:
        _RULES_CACHE.clear()
        _ATTR_WORDS_CACHE.clear()
        _CACHE_EPOCH = e


def attribute_domains(query: str, answer: str, claims: List[Dict[str, Any]],
                      policy: Optional[Dict[str, Dict[str, Any]]] = None,
                      domain: Optional[str] = None) -> List[Dict[str, Any]]:
    """claim 级域归属 + enabled 过滤（设计 §4.1 继承规则，抽取两通道共用）。

    归属判据：每条 claim **独立**词面计分（用其命中域的词表，不跨域合并——防冲突）；
    唯一最高分者归属该域。
    继承规则（功能不变的关键）：归属不了时——路由命中域 ∩ enabled **恰好一个**
    ⇒ 继承该域（单 finance 现网下与「整篇单 dom」逐条等价）；命中多个 enabled 域且
    判不出 ⇒ general（宁漏，走 disabled 拦截）。
    归属后 `domain_enabled` 为假的 claim 静默丢弃（宁漏不脏），并在每条上写
    `"domain"` 归属结果（可回看）。

    Args:
        domain: 调用方已有的路由域（显式传入时计入继承基准——它是本次调用的
            路由决策；词面命中为空时靠它保证单域逐条等价）。
    """
    if not claims:
        return []
    _sync_cache_epoch()            # 归属词缓存跟随注册表 epoch 失效
    hits = hit_domains(f"{query or ''}\n{answer or ''}")
    if domain and domain not in hits:
        hits = [domain] + hits
    enabled_hits = [d for d in hits if domain_enabled(d, policy)]
    kept: List[Dict[str, Any]] = []
    for c in claims:
        text = " ".join(str(c.get(k) or "") for k in ("source_quote", "evidence", "subject"))
        scored: Dict[str, int] = {}
        for d in hits:
            ws = _ATTR_WORDS_CACHE.get(d)
            if ws is None:
                try:
                    ws = _claim_attribution_words(d)
                except ProfileCoverageError:
                    ws = ()
                _ATTR_WORDS_CACHE[d] = ws
            scored[d] = sum(1 for w in ws if w in text)
        best = [d for d, s in scored.items()
                if s > 0 and s == max(scored.values())] if scored else []
        if len(best) == 1:
            dom = best[0]
        elif len(enabled_hits) == 1:
            dom = enabled_hits[0]           # 继承规则
        else:
            dom = "general"
        c["domain"] = dom
        if domain_enabled(dom, policy):
            kept.append(c)
    return kept


def attribute_one(text: str, candidates: Sequence[str]) -> str:
    """把**单条** claim 文本归属到候选域之一（词面计分，唯一最高者）；判不出返回空串。

    供 LLM 通道在**校验前**确定每条 claim 的域（缺陷 3：先归属、后按域校验），
    与规则通道「stamp 抽取域」哲学一致。只做词面归属（用 `_claim_attribution_words`），
    不做 enabled/继承——那层由调用方处理。候选中仅一个域时直接返回它（无需计分）。
    """
    cands = [d for d in (candidates or ()) if d]
    if not cands:
        return ""
    if len(cands) == 1:
        return cands[0]
    _sync_cache_epoch()
    best, best_s, tie = "", 0, False
    for d in cands:
        ws = _ATTR_WORDS_CACHE.get(d)
        if ws is None:
            try:
                ws = _claim_attribution_words(d)
            except ProfileCoverageError:
                ws = ()
            _ATTR_WORDS_CACHE[d] = ws
        s = sum(1 for w in ws if w and w in text)
        if s > best_s:
            best, best_s, tie = d, s, False
        elif s == best_s and s > 0:
            tie = True
    return "" if tie else best


#  二、入库闸门（修正①：不追责的不入库）
def intake_gate(query: str, answer: str, domain: Optional[str] = None,
                policy: Optional[Dict[str, Dict[str, Any]]] = None) -> Tuple[bool, str]:
    """是否需要追责 ⇒ 是否允许落 `qd_agent_decisions`。

    判据全是零成本规则（不调 LLM）：判不出来就**拦**（宁漏不脏）。

    【双判定语义（缺陷 4 明确化）】本闸门按**整篇 classify_domain 的单一域**判，且**保守取拦**：
    一篇读起来像 disabled 域（data/general，如「查一下…多少钱」纯查询）的文本，即使沾到金融词，
    也按该 disabled 域拦下——**这是设计（宁漏不脏），不随抽取层的多域 `used` 放宽**。抽取层
    （LLM 通道 used=hit∩enabled）是另一层、只对已过闸门的问答生效；两者不追求逐条一致
    （闸门宁漏不脏 / 提取宁缺勿错）。域上下文明确时传 domain 显式判（rule 通道即如此）。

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
    # 可验证候选词从卡片 patterns["verifiable"] 取（闸门词表外置）。
    # 段缺席 ⇒ 判不出「有没有得追」⇒ 保守拦（闸门哲学：宁漏不脏）。
    rules = _rules_for(dom)
    verifiable = rules.get("verifiable")
    if verifiable is None or not verifiable.search(answer):
        return False, "no_verifiable_claim"
    return True, "ok"


#  三、Claim 提取（规则式、零 LLM）
def guess_subject(query: str, answer: str = "", domain: Optional[str] = None,
                  policy: Optional[Dict[str, Dict[str, Any]]] = None
                  ) -> Tuple[Optional[str], Optional[str]]:
    """猜标的：(subject, subject_kind)。词表全从域卡片 `SubjectProfile` 取（§4.1）。

    顺序：用户问题里的 6 位代码 → 问题里的指数别名 / 板块 → 回答里的代码 → 指数别名。
    抽不到返回 (None, None) —— 调用方据此**不产出**需要标的的 claim。
    subject 段缺席（None）⇒ (None, None)：标的类 claim 静默不产（能力降级）。
    """
    prof = load_profile(domain or classify_domain(query, answer))
    sub = prof.subject
    if sub is None:
        return None, None
    code_re = re.compile(sub.code_pattern)
    sector_re = re.compile(sub.sector_pattern) if sub.sector_pattern else None
    q = query or ""
    a = answer or ""
    for text in (q, a):
        m = code_re.search(text)
        if m:
            return m.group(1), sub.kind
    for text in (q, a):
        for alias, code in sub.index_alias:
            if alias in text:
                return code, "index"
    for text in (q, a):
        if sector_re is not None:
            m = sector_re.search(text)
            if m:
                return f"sector:{m.group(1)}", "sector"
    return None, None


def guess_horizon(text: str, default: str = "T+3", domain: Optional[str] = None,
                  policy: Optional[Dict[str, Dict[str, Any]]] = None) -> str:
    r"""从文本抽视界，抽不到用域默认（默认 T+3）。

    ★ 两遍扫描（2026-10-14 修 S-1）：**显式窗口优先于口语词**。

    原实现是"规则表首个命中即返回"，而规则表里 `短线|短期`→T+1
    排在 `T\+?3`→T+3 **之前** ⇒ 「短线看多,T+3 目标价 1900」被判成 **T+1**：
    分析者**明示**的窗口被口语词压掉了。标签窗口与声明窗口错位（T+1 与 T+3
    的方向可以相反）⇒ 直接污染 T+N 判定与下游校准。

    两遍：① 只看命中里带具体期限的（见卡片 `TimeProfile.explicit_horizon`）；
          ② 一个显性都没有 ⇒ 退回口语词的**首个命中**（原行为，不回归）。

    【域拔插化】词表从卡片 `TimeProfile.horizon_rules/explicit_horizon` 取。
    domain 缺省（独立调用形态）时按卡片注册序探测各卡词表，首个有命中的卡
    生效；域上下文明确时应显式传 domain（单域现网下两形态逐字等价）。
    ★ 缺陷 6：多域且未传 domain 时按注册序**顺序敏感**——已加 warning 提示调用方显式传。
    """
    t = text or ""
    if domain:
        try:
            rule_sets = [_rules_for(domain)]
        except ProfileCoverageError:
            rule_sets = []
    else:
        # 2026-12-18 code 域落卡后：只把**定义了 horizon 规则**的域当候选——
        # 纯工具域（code：无 subject/time/rules，不产 claim）不参与顺序探测，
        # 也不触发"多域"告警（否则每次未传 domain 都刷一条假歧义）。
        rule_sets = []
        _doms = []
        for d in registered_domains():
            try:
                rs = _rules_for(d)
            except ProfileCoverageError:
                continue
            if rs.get("horizon_rules"):
                rule_sets.append(rs)
                _doms.append(d)
        if len(rule_sets) > 1:
            logger.warning("[claims] guess_horizon 未传 domain 且存在多域 %s ⇒ 按注册序探测"
                           "（顺序敏感，调用方应显式传 domain）", _doms)
    for rules in rule_sets:
        hits: List[tuple] = []
        explicit_re = rules.get("explicit_horizon")
        for pattern, horizon in rules.get("horizon_rules") or ():
            m = pattern.search(t)
            if m:
                hits.append((bool(explicit_re.search(m.group(0)))
                             if explicit_re is not None else False, horizon))
        if not hits:
            continue
        for explicit, horizon in hits:          # ① 显式窗口
            if explicit:
                return horizon
        return hits[0][1]                       # ② 口语词（原行为）
    return default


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


def _conclusion_text(answer: str, rules: Optional[Dict[str, Any]] = None,
                     span: int = 600) -> str:
    """结论段：优先「结论/综合判断」之后，否则取开头（与 trace_collector 同口径）。

    标记正则从卡片 `patterns["conclusion"]` 取（设计 §4.1 第 4 点）；
    词表缺席时直接取开头（能力降级）。
    """
    if not answer:
        return ""
    cre = (rules or {}).get("conclusion")
    if cre is not None:
        m = cre.search(answer)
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

    v1 实际只抽两类：direction / level（magnitude 已于 2026-11-19
    停用，见模块头）。range 暂不抽：`X~Y` 在中文回答里大量是数值区间罗列而非预测
    区间，误判率高。

    【域拔插化】词表全从卡片取（subject/time/patterns/policy 段）；段缺席 =
    对应能力降级（静默不产，不报错）。规则通道抽取域 `dom` 已知 ⇒ 每条 claim **直接
    stamp 该域**（不再事后 attribute_domains 重算；后置归属只留 LLM 通道）。

    【执行预算（缺陷 5 明确化）】`QD_MULTIDOMAIN_EXEC_BUDGET` 仅约束 **LLM 通道**
    （claim_extract_llm 按域调 LLM，超预算降级）；本规则通道是**零 LLM、确定性**抽取，
    每域不增加成本 ⇒ 不设预算（域数不放大开销）。

    Returns:
        [{"claim_type","subject","subject_kind","horizon","predicted",
          "confidence","evidence","source_quote","due_date","seq","domain"}, ...]
    """
    dom = domain or classify_domain(query, answer)
    if not domain_enabled(dom, policy):
        return []
    prof = load_profile(dom)      # enabled 但无卡片 ⇒ ProfileCoverageError 显性
    rules = _rules_for(dom)
    pol = (policy or {}).get(dom) or {}
    horizon_default = str(pol.get("horizon_default")
                          or (prof.policy or {}).get("horizon_default") or "T+3")

    allow, _reason = intake_gate(query, answer, dom, policy)
    if not allow:
        return []

    subject, subject_kind = guess_subject(query, answer, dom, policy)
    if not subject:
        # 抽不出标的 ⇒ 取不到真实数据 ⇒ 必然 unresolvable，干脆不产 claim
        return []

    concl = _conclusion_text(answer, rules)
    horizon = guess_horizon(f"{query}\n{concl}", horizon_default, domain=dom)
    conf = guess_confidence(strip_prob_annotations(concl))
    out: List[Dict[str, Any]] = []

    # （根因修复）旧实现 `due_date_of` 抛 CalendarUnavailable 直接
    # 从 _add 抛到 extract_claims,被 intake 外层 try 吞成 reason="error:CalendarUnavailable"
    # → 整条不入追责,与 intake 模块头"宁可漏掉"自相违背(那是指单条漏,不是整链失联)。
    # 修法:单条 try/except —— 该条 due_date=None 跳过;日历整体不可用时由 intake 顶层 warn。
    from app.utils.trading_calendar import CalendarUnavailable as _CalendarUnavailable

    def _add(claim_type: str, predicted: Dict[str, Any], quote: str,
             hz: Optional[str] = None) -> None:
        if len(out) >= max_claims or claim_type in DISABLED_CLAIM_TYPES:
            return
        h = hz or horizon
        if prof.time is None:
            _due = None   # 段缺席：time=None ⇒ 不解析到期（能力降级）
        else:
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

    # ① 方向：优先**多周期**（T+1/T+3/T+5 各立 claim）；
    #    把握度括注落 predicted.p（heuristic_confidence，非标定概率）
    # 【段缺席】direction 段为空 ⇒ 方向类 claim 不抽取（能力降级，不报错）
    if prof.direction:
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
                _add("direction", {"dir": d}, _conclusion_text(answer, rules, span=200)[:200])

        # ②-b 排序语：无方向词但有明确相对强弱表述时补一条 direction claim。
        #    输出形态已改为「相对强弱排序」（qd_system.txt），agent 可能只写
        #    「跑赢市场中位数 / 进入当日 top decile」而不写看多/看空——不补抽则
        #    排序型结论漏追责。bench 字段供 resolver 审计（判定基准仍是全市场分位）。
        if not any(c["claim_type"] == "direction" for c in out):
            rank_up = rules.get("rank_up")
            rank_dn = rules.get("rank_dn")
            m_up = rank_up.search(concl) if rank_up is not None else None
            m_dn = rank_dn.search(concl) if rank_dn is not None else None
            if m_up and not m_dn:
                _add("direction", {"dir": "bullish", "bench": "top_decile"},
                     _conclusion_text(answer, rules, span=200)[:200])
            elif m_dn and not m_up:
                _add("direction", {"dir": "bearish", "bench": "bottom_decile"},
                     _conclusion_text(answer, rules, span=200)[:200])

    # ③ 点位：目标价/支撑/压力/跌破
    # 【段缺席】level 段为空 或 patterns["level"] 未挂载 ⇒ 点位类 claim 不抽取
    level_re = rules.get("level")
    if prof.level and level_re is not None:
        m2 = level_re.search(answer)
        if m2:
            try:
                lvl = float(m2.group(2))
            except (TypeError, ValueError):
                lvl = None
            if lvl is not None:
                kind = m2.group(1)
                _add("level", {"price": lvl, "kind": kind},
                     _quote_of(answer, re.escape(m2.group(0))))

    # ★ 规则通道：抽取域 `dom` 已知（= 本次调用路由域，且 616 行已过 enabled 前置判），
    #   每条 claim **直接 stamp 该域**，不再事后按词表重算归属（不调 attribute_domains）。
    #   根治旧「归属词表侥幸覆盖」：结论里若混入 data 路由词（查一下/多少钱）或 code 词
    #   （函数/脚本），旧重算会把一条 legit finance claim 误判到 disabled 的 data/code 域
    #   而丢弃；规则通道本就知道自己在给哪个域抽，无需再猜。
    #   后置归属只留给「抽取时域无关」的 LLM 通道（claim_extract_llm 仍走 attribute_domains）。
    for c in out:
        c["domain"] = dom
    return out
