# -*- coding: utf-8 -*-
"""工具预选（Tool Preselection）——外置 plan 式工具面声明 + 确定性 lint 校正。

## 它解决什么

工具分层把 88 个工具切成「必注入 25 + 按需 63」，token 从 21.2k/轮降到 8.7k/轮，
但代价转嫁到了**轮次**：模型要用 `search_tools` → `list_tools` → `activate_tools`
三轮才能摸到一个金融工具。实测一条选股任务 21 次工具调用里 **13 次（62%）是发现轮**，
真正取数只有 6 次。

## 方向（2026-10-01 重构：对齐旧系统外置 plan，非"LLM 路由器"）

【首版错在哪】首版让 LLM 直接回答"你会用哪些工具？输出 JSON 数组"——这是**在真空里
猜**，没有任务锚定，只能靠"宁可多选 1-2 个"的宽松指令兜底。实测结果：
选对省 25%，**选错费 136%**（天气任务被硬塞 8 个股票工具，30k→70.9k），
三次同任务实测 +21%/−25%/+31%，**方差大于效应**。

【旧系统怎么做】见 `app/agent_smolagents/prompts/plan_system.txt` + `utils/plan_linter.py`：
1. **工具选择是"任务书的副产品"**：planner 一次输出 `{task, tools, step_budget, phases}`，
   工具字段 = 「完成这份任务书的**最小工具面**」。先写清目标与交付要素，工具被锚定。
2. **双向标准**：「选主链路必须经过的工具，不凑数」+「关键链路不能断（宁多不可断）」。
   判据是**交付承诺的信息必须有对应取数工具**——可反向校验。
3. **确定性 Linter 兜底（稳定性的真正来源）**：LLM 选完还有一层不调 LLM 的校正——
   词典识别数据域 → 缺覆盖则补首选工具（R1，加法）；零相关条目裁掉（R4，减法）。
   **LLM 不稳定没关系，确定性层纠正它。**

故本模块重构为「LLM 出 plan → 确定性 lint 校正 → 落工具面」两阶段。

## 设计红线

1. **纯 fail-open**：预选失败/超时/选空 → 返回空，模型仍可走 search_tools 老路，
   绝不能因为预选出错就丢工具。
2. **只做加法**：不清理已激活项（多轮会话里上一轮的工具还可能用得上）。
3. **名字必须校验**：模型会幻觉出不存在的工具名，一律对照注册表过滤掉。
4. **确定性优先**：能被词典/索引查出来的不劳 LLM（提智原则 1）；LLM 只做
   确定性查不了的语义匹配。
5. **置信度分层**：词典命中 = 高置信（可补可裁）；仅倒排索引相关 = 低置信
   （**只告警不动工具面**——用弱相关性去吹工具面，token 成本立刻上升）。
6. **误杀比漏杀烦人**（旧系统裁决原则，沿用）：只要有任何相关信号就不裁。
7. **本模块只放纯函数**，不碰 model、不碰 DB；LLM 调用由
   `QDAgent._maybe_preselect_tools` 发起。

作者: QuantDinger / 2026-10-01（首版 LLM 路由器）→ 同日重构为 plan + lint
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..utils.text_match import names_in_text
from .domain_lexicon import DOMAIN_KEYWORDS

logger = logging.getLogger(__name__)

# ── P7 拆分（2026-11-29）：兼容导出面 ───────────────────────────────────
# 本模块现聚焦「门禁/快路由/兜底/lint」四大运行规则（变更驱动=预选策略）；
# 表与域识别、倒排索引、plan 解析、目录呈现按变更轴拆出（见各模块头注）。
# **外部调用面零变化**：历史名字全部 re-export 在此，`from .tool_preselect
# import X` 与 `T.X` 访问照旧（v9 基线逐键对拍即以此为契约）。
from .domain_state import (  # noqa: F401
    DATA_DOMAINS, DATA_DOMAIN_TOOLS, MIN_FACE, MISSELECT_RATIO,
    _INDEX_ONLY, _INDEX_ONLY_TOOLS, _INDEX_ROUTE, _PREFERRED, _STOCK_ONLY,
    _DEFAULT_HINTS, check_domain_dict, detect_domains, has_domain_hint, init_domain_tables,
    single_target_anchor, _stock_codes_in,
)
from .tool_index import (  # noqa: F401
    _INDEX_CACHE, _tokens, build_tool_index, get_tool_index, index_candidates,
)
from .plan_io import (  # noqa: F401
    PRESELECT_PROMPT, PRESELECT_SYSTEM, _PRESELECT_FIXED_CHARS,
    _JSON_OBJECT_RE, _strip_fence,
    build_preselect_messages, parse_plan, parse_selection, parse_skill_field,
)
from .catalog import (  # noqa: F401
    CAP_SECTION_NOTE, _cap_keep, _capability_folded_text, _capability_symbol,
    _preselect_catalog_limit, _preselect_skill_on, _preselect_skill_tools_max,
    _preselect_skill_topk, _preselect_tier_chars, _render_skill_section,
    _SKILL_LINE, _SKILL_POINTER, _tool_domain_map, build_catalog, build_catalog_grouped,
    build_skill_catalog, build_skill_catalog_topk, capability_domain,
    preselect_catalog_chars, schema_chars_of, shrink_catalog,
    tier_catalog_enabled,
)

__all__ = [
    "DATA_DOMAINS", "DATA_DOMAIN_TOOLS", "MIN_FACE",
    "detect_domains", "names_in_text", "build_tool_index", "index_candidates",
    "build_catalog", "build_catalog_grouped", "has_domain_hint",
    "build_preselect_messages", "parse_selection", "parse_plan",
    "LintReport", "lint_selection", "apply_lint",
    "capability_domain", "CAP_SECTION_NOTE", "fallback_domain_tools",
    # T5 确定性快路由
    "fast_route_tools", "single_target_anchor", "_FAST_ROUTE_DOMAINS",
    "shrink_catalog", "_preselect_catalog_limit",
    # F14（E3）：O-14 分级触发改判 schema 总字符数
    "schema_chars_of", "_preselect_tier_chars", "tier_catalog_enabled",
    "single_target_default_tools", "_SINGLE_STOCK_DOMAINS",
    "_INDEX_ONLY", "_INDEX_ONLY_TOOLS", "_STOCK_ONLY", "INDEX_CODES",
    "guard_index_technical_analysis",
]

# ★ 本模块是「工具预选的管线」，不是工具面本身（2026-10-01）
# 上面这些公开函数是给 QDAgent / smoke 直接 import 调用的，模型不需要也不应该
# 调它们。此前它住在 `tools/`（自发现目录）下，因"公开+有 docstring"被全部注册
# 进 common 域（必注入层）⇒ 每轮白下发 13 份 schema，且模型可能真去调
# `apply_lint` / `lint_selection` 这类内部函数。
#
# ★★ 2026-10-13 P9：本模块已迁出 `tools/` 扫描目录（现 `app/agent/preselect/`），
#    不再需要 `_NOT_TOOLS` 名单——压根不会被扫到。名单方案的病根是"新增公开
#    函数必须手工同步登记"，这条约定必被遗忘且忘了是静默的；移出目录才是根治。

def fallback_domain_tools(text: str, available_names: Iterable[str],
                          limit: int = 4, *, plan: Optional[dict] = None,
                          ) -> Tuple[List[str], List[str]]:
    """词典兜底：预选**空手而归**时，按命中的数据域补一个「核心子集」。

    【为什么需要·旧系统 P0 教训】`agents/task_agent.py` 里写得明明白白：域选择
    失效属退化，绝不能降成"只有通用工具"的裸沙箱——那是 2026-09-19 故障的直接
    机制；并为此配了三层兜底网（从 planner 原文回收工具名 → 域兜底 fallback_domain
    → 空域不许静默）。本系统预选一旦空手（闸门拦截 / 模型未点名 / lint 整体作废），
    工具面就只剩必选层，模型只能靠 `search_tools` 自救一轮。

    【为什么不整域注入】旧系统是 CodeAgent，注入的是函数名 + Returns 契约文本；
    本系统是 tool-calling，整域（finance 61 个）≈ 15k tokens/轮，抄不起。故只补
    词典登记的**核心子集**（默认 4 个）：关键链路不断，代价可控。

    【成本与克制】纯字符串匹配，零 LLM 调用；与 lint 同源（`DATA_DOMAIN_TOOLS`），
    命中不了就一个不补——宁可不补，不硬塞（"天气"不会命中任何域）。

    Returns:
        (工具名列表, 命中的域列表)
    """
    avail = set(available_names or ())
    if not avail:
        return [], []
    doms = detect_domains(text, plan)   # P5：有 plan 时吃语义域（声明/派生）
    if not doms:
        return [], []
    out: List[str] = []
    for dom in doms:
        for t in DATA_DOMAIN_TOOLS.get(dom, ()):
            if t in avail and t not in out:
                out.append(t)
            if len(out) >= limit:
                break
        if len(out) >= limit:
            break
    return out[:limit], doms

# ═══════════════════════════════════════════════════════════════════════════
#  二·补 确定性快路由（2026-10-16 T5）
# ═══════════════════════════════════════════════════════════════════════════
# 动机：闸门只判"要不要花这次 LLM"，但**每次都给**仍要花 1 次模型调用 + ≈3k
#   目录 token。凡"单标的 + 单域意图"这种词典能定的场景，没必要劳 LLM ——
#   正是 `qd_preselect` docstring 那条"确定性校正优先：能被词典/索引查出来的
#   不劳 LLM"的直接落地。
#
# 【为什么只放行这些域】它们是"看某一只"的**明确**意图；而 sector/fundflow/
#   screen/market/capital/knowledge 等常出现在**多标的或全市场**语境
#   （"今天主力资金流入哪些板块"），一旦按单标的收紧反而会漏工具 ⇒ 交给 LLM。
#
# 【为什么把 resolve_stock 前置】域首选工具（如 get_realtime_quote）要求代码入参，
#   而用户给的是名称（"贵州茅台"）⇒ 先解析再取数，与人工走法一致。
_FAST_ROUTE_DOMAINS: Tuple[str, ...] = (
    "quote", "kline", "trend", "chip", "volume", "valuation", "dragon", "capital",
)
_FAST_ROUTE_MAX: int = 4
# 单标的（个股）路径不该捎带"指数/ETF 专用"工具：它们只在市场级问法里有用
# （实测 "600519 现价" 原先会带上 get_index_quote，白挂一份 schema）。
# ★ P2（2026-11-28）：旧 _FAST_ROUTE_INDEX_ONLY 名单已死——改为工具侧
#   `PreselectMeta.index_only` 标记派生（模块头 `_INDEX_ONLY`），新指数工具
#   在自己文件里标 index_only=True 即可，不再在此登记。（历史条目 index_fflow
#   本就未注册、不在任何域候选里，死条目无需迁葬。）

# ── 防误用（2026-11-28）：指数代码不得走个股技术分析 ──────────────────────
# 实测事故：用户问「分析未来几天大盘走势」时 LLM 把 000001 当股票代码喂给
# `technical_analysis`，取到平安银行个股（收盘 12.23），而真正需要的是上证指数
# （约 3606）；399006 也取到 2026-10-14 的陈旧个股数据。
# `technical_analysis` 的入参注释明确只接受 6 位股票代码（如 600519），其底层
# 走个股日线/筹码/基本面源；指数代码必须改走 get_index_quote / get_index_kline /
# run_skill(market-prediction)。此处在**路由层**对显式指数代码做兜底防护：
# ① 从注册表白名单缓存 index code（与 market_cn.index.INDEX_CODES 同源）；
# ② 对指数代码剔除个股工具，并把指数专用工具插到候选最前（快路由/Lint 共用）。
# ★ P2（2026-11-28）：名单位置全部改为 PreselectMeta 标记派生——
#   stock_only 决定剔除；index_route 序位决定插入顺序（front=前置/否则尾插），
#   本函数不再出现任何工具名（解耦方案 §3.6）。
INDEX_CODES: frozenset = frozenset({
    "000001", "399001", "399006", "000300", "000905", "000852",
    "000016", "000688", "899050", "399303", "399005",
})


def guard_index_technical_analysis(
    tools: Sequence[str],
    text: str,
    available_names: Optional[Iterable[str]] = None,
) -> List[str]:
    """对显式指数代码剔除个股专用工具，并前置/尾插指数语境工具。

    【契约】纯确定性、无 LLM/无网络；输入合法工具序列，返回新列表（不改入参）。
    只作用于**文本里出现指数代码**的场景（INDEX_CODES）；个股代码（600519）
    和其它工具完全放行。指数代码若同时被识别为股票（如 000001 平安银行），
    仍按指数语义处理——用户显式写 6 位指数代码时，宁可少给个股技术面，也不能
    再拿平安银行冒充上证指数。
    """
    out = [t for t in (tools or ())]
    if not any(code in str(text or "") for code in INDEX_CODES):
        return out
    avail = set(available_names or ())
    kept = [t for t in out if t not in _STOCK_ONLY]
    for t in _INDEX_ONLY_TOOLS:              # 已按 index_route 序位排好
        if t in avail and t not in kept:
            front = _INDEX_ROUTE.get(t, (-1, False))[1]
            kept.insert(0 if front else len(kept), t)
    # 若指数语境工具都不在注册表（测试合成场景），至少把误用工具拿掉
    return kept or [t for t in out if t not in _STOCK_ONLY]


def fast_route_tools(text: str, available_names: Iterable[str]) -> Tuple[List[str], str]:
    """确定性快路由：命中则返回 (工具名列表, 理由)，未命中返回 ([], 理由)。

    判据见模块注释；**纯字符串/词典计算，零 LLM、零网络**。
    """
    kind, anchors, names = single_target_anchor(text)
    if not kind:
        return [], "非单一标的" if anchors else "无标的锚点"
    doms = detect_domains(text)
    if len(doms) != 1:
        return [], ("无域命中" if not doms else "多域命中(%d)" % len(doms))
    dom = doms[0]
    if dom not in _FAST_ROUTE_DOMAINS:
        return [], "域未纳入快路由(%s)" % dom
    avail = set(available_names or ())
    if not avail:
        return [], "无可用候选"
    out: List[str] = []
    # 名称锚点：必须先解析代码，否则取数工具拿不到入参
    if "name" in kind and "resolve_stock" in avail:
        out.append("resolve_stock")
    for t in DATA_DOMAIN_TOOLS.get(dom, ()):
        if t not in avail or t in out:
            continue
        if t in _INDEX_ONLY:               # P2：index_only 标记派生（原名单已删）
            continue                     # 指数专用：单标的路径不捎带
        out.append(t)
        if len(out) >= _FAST_ROUTE_MAX:
            break
    if not out:
        return [], "域首选不在按需层(%s)" % dom
    return out[:_FAST_ROUTE_MAX], "ok:%s/%s" % (dom, kind)

def _near_dup(a: str, b: str) -> bool:
    """近重名判定（让位用）——复用能力层实现，失败退化为同名判定。"""
    fn = _capability_symbol("near_dup_tool_names")
    if fn is None:
        return a == b
    try:
        return bool(fn(a, b))
    except Exception as exc:
        logger.debug("[preselect] near_dup 失败(退化为同名判定): %s: %s",
                     type(exc).__name__, exc)
        return a == b

# 单标的（个股）分析的代表域：域词典里**面向个股**的细粒度域。
# 出处 = auto-agent SKILL.md 单股分析任务书的取数维度（行情/K线/技术面/资金流/
# 估值/筹码/量能/龙虎/情报/资本面）；不含 market/sector/screen/strategy/
# knowledge——那些是多标的或非取数语境（"分析大盘"不会走单标的路径）。
# 可用 QD_PRESELECT_SINGLE_DOMAINS 覆盖（逗号分隔）。
_SINGLE_STOCK_DOMAINS: Tuple[str, ...] = (
    "quote", "kline", "trend", "fundflow", "valuation",
    "chip", "volume", "dragon", "intel", "capital",
)


def single_target_default_tools(text: str, available_names: Iterable[str]) -> List[str]:
    """单标的 + 无域词问法（「分析600519」）的默认代表集：每域首选工具。

    纯确定性（复用 `single_target_anchor` 锚点判定 + DATA_DOMAINS），零 LLM。
    非单标的（0/多个锚点）返回 [] ⇒ 调用方走原路径（不缩或域全收）。

    【为什么需要】「分析600519」是 auto-agent 最标准的问法，但：
      · detect_domains 无「分析」这个词 ⇒ 域词典不命中；
      · 倒排索引 min_hits=3，短查询 token 太少 ⇒ 恒空；
      · 快路由要求恰好单域 ⇒ 不过。
    三个确定性信号全失效 ⇒ 预选目录 87 个全量。本函数补上第四条信号：
    有唯一标的锚点就是"分析某一只"，其取数维度 = 单股任务书那十域的首选。
    """
    kind, _anchors, _names = single_target_anchor(text)
    if not kind:
        return []
    avail = set(available_names or ())
    override = (os.getenv("QD_PRESELECT_SINGLE_DOMAINS") or "").strip()
    doms = tuple(d.strip() for d in override.split(",") if d.strip()) if override \
        else _SINGLE_STOCK_DOMAINS
    out: List[str] = []
    for dom in doms:
        pick = _PREFERRED.get(dom)
        if pick and pick in avail and pick not in out:
            out.append(pick)
    return out

# ═══════════════════════════════════════════════════════════════════════════
#  五之三、预选补充域中文标签（2026-10-19 自 qd_preselect.py 迁入）
# ═══════════════════════════════════════════════════════════════════════════
# 【为什么迁这里】域词汇表是**预选管线知识**（DATA_DOMAINS 同家的中文面），
# 不属于 qd_preselect 的 mixin 编排职责；qd_preselect 因此守住 ≤600 行单职责
# 预算（tests/test_v6_qd_agent_split）。纯函数 + 常量，零行为变化。

#: 预选补充域 → 模型面中文标签（2026-10-17 审计 T3）：lint 覆盖补位加进来的
#: 工具，工具地图里必须带原因，否则模型不知道"为什么多出一个没点过的工具"，
#: 实测导致预选 deliverables 要的估值口径被白白放着（报告留"未获取 PE/PB"）。
PRESELECT_DOMAIN_CN = {
    "kline": "K线/走势", "trend": "技术面/趋势", "fundflow": "资金流",
    "sector": "板块/行业", "screen": "选股/筛选", "valuation": "估值/基本面",
    "chip": "筹码", "volume": "量能", "market": "大盘/市场",
    "dragon": "龙虎榜", "strategy": "策略/回测", "intel": "情报/新闻",
    "capital": "两融/资本面", "knowledge": "知识库",
}


def preselect_additions(report: dict) -> dict:
    """从预选报告里取出「lint 覆盖补位」加进来的工具 → {工具名: 域中文标签}。

    只认 `lint.coverage` 中 `auto_added=True` 的条目（R1 高置信补位）；
    模型自己点名的不算——那些没有"为什么多出来"的解释负担。
    """
    out: dict = {}
    lint = (report or {}).get("lint") or {}
    for item in lint.get("coverage") or []:
        if not isinstance(item, dict) or not item.get("auto_added"):
            continue
        tool = item.get("tool")
        dom = item.get("domain") or ""
        if tool:
            out[tool] = PRESELECT_DOMAIN_CN.get(dom, dom or "相关维度")
    return out


# ═══════════════════════════════════════════════════════════════════════════
#  七、Lint —— 确定性校正（不调 LLM，稳定性的真正来源）
# ═══════════════════════════════════════════════════════════════════════════
class LintReport:
    """校正结果（纯数据）。`coverage` 记录"哪个域缺覆盖"，`additions`/`pruned`
    记录"该往哪加/该裁什么"，`misselected` = 整体误判作废标记。"""

    __slots__ = ("coverage", "additions", "pruned", "misselected",
                 "index_candidates", "capability_yield", "warnings")

    def __init__(self) -> None:
        self.coverage: List[dict] = []      # {domain, tool, auto_added}
        self.additions: List[str] = []      # 高置信补位（宁多不可断）
        self.pruned: List[str] = []         # 零相关裁剪
        self.misselected: bool = False      # 整体误判 → 全部作废
        self.index_candidates: List[str] = []   # 低置信候选（仅告警）
        # 能力层让位：{capability, yielded_to} —— 域内已有同功能工具（域内优先）
        self.capability_yield: List[dict] = []
        self.warnings: List[str] = []

    @property
    def dirty(self) -> bool:
        return bool(self.coverage or self.pruned or self.warnings
                    or self.misselected or self.index_candidates
                    or self.capability_yield)

    def to_trace(self) -> dict:
        return {
            "coverage": self.coverage, "additions": self.additions,
            "pruned": self.pruned, "misselected": self.misselected,
            "index_candidates": self.index_candidates,
            "capability_yield": self.capability_yield,
            "warnings": self.warnings,
        }


def _relevant_names(text: str, index: Dict[str, Set[str]], available_names) -> Set[str]:
    """与文本相关的工具名集合：正文逐字命中 ∪ 倒排索引 token 命中。"""
    rel: Set[str] = set(names_in_text(text, available_names)) if available_names else set()
    for tk in set(_tokens(text or "")):
        rel |= set(index.get(tk, ()) or ())
    return rel


def lint_selection(
    query: str,
    selected: Sequence[str],
    *,
    available_names: Sequence[str],
    index: Optional[Dict[str, Set[str]]] = None,
    plan_text: str = "",
    protected_names: Sequence[str] = (),
    parsed: bool = True,
    capability_names: Sequence[str] = (),
    domain_names: Sequence[str] = (),
    plan: Optional[dict] = None,
) -> LintReport:
    """对预选结果做确定性校正（纯函数，不改入参）。

    Args:
        query: 用户问题（plan 不可用时的退化来源）。
        selected: LLM 点名的工具。
        available_names: 注册表全部工具名（校验词典/索引候选真实性）。
        index: 工具倒排索引（None = 跳过低置信兜底与裁剪）。
        plan_text: plan 的 goal + deliverables 拼接文本 —— **首选判据来源**。
        protected_names: 永不裁剪名单。
        parsed: LLM 是否真的输出了结构化 plan。False ⇒ 无可靠语义基准，
            走**保守**路径（见下）。
        capability_names: 能力层工具名（三级）。域内已有同功能工具 ⇒ 让位裁掉。
        domain_names: 域内工具名全集（二级），作为让位的比对基准。
        plan: 解析后的 plan 字典（P5，2026-11-28）——只用于 R1 加法路径的
            语义域融合（声明域/派生域，见 detect_domains）；None=纯词面，
            行为与旧版逐字一致。

    【判据来源为什么是 plan 正文而不是用户问题·2026-10-01】
    与旧系统 `lint_plan(task, ...)` 同源：以**模型自述的目标**校验**模型自选的
    工具**，判的是"它有没有自相矛盾"，而不是"我猜这个任务该用什么"。
    天气任务的模型会写 goal="查询北京今日天气" 却塞 8 个股票工具——这个矛盾
    用 plan 一判即中；若拿用户问题去比对，只能靠"天气不像金融"这种弱猜测。

    【保守原则】`parsed=False`（模型只回了裸数组）时**不裁**——没有语义基准就
    没有证据说某个工具无关，"判不了"≠"判了是无关"（误杀比漏杀烦人）。

    三步（加法先于减法，与旧系统 apply_report 同序）：
      R1 覆盖补位（高置信·加法）：域需求无工具落在工具面 → 补首选工具。
      R4 零相关裁剪（减法）：非词典命中、非索引命中、非保护名单 → 裁。
      R4b 整体作废：零相关占比 ≥ MISSELECT_RATIO 且**无补位** → 全部作废。
          ★ "有补位"说明词典确认了任务确有工具需求，此时不得作废——
            否则会把 R1 刚补上的正确工具一起丢掉（实测：资金流任务被误清空）。
    """
    rep = LintReport()
    avail = set(available_names or ())
    face = set(selected or ())
    src = " ".join(x for x in (plan_text, query) if x).strip()

    # ── R0：能力层让位（**域内工具优先**，2026-10-01 用户裁定）──
    # 能力层是三级兜底：只要域内（二级）存在同功能工具，模型却选了能力层，就让位。
    # 判据复用能力层自己的 near_dup_tool_names（功能等价，不只看名字），与
    # capabilities/func_overlap.py 的"工具层 > 能力层"同一口径——区别是那里在
    # **注册期**去重（能力根本不注册），这里在**预选期**去重（已注册但本轮不该选）。
    caps = [t for t in (selected or []) if t in set(capability_names or ())]
    if caps:
        dom_all = [n for n in (domain_names or []) if n in avail and n not in caps]
        for c in caps:
            shadow = next((d for d in dom_all if _near_dup(c, d)), None)
            if shadow:
                rep.capability_yield.append({"capability": c, "yielded_to": shadow})
        if rep.capability_yield:
            rep.warnings.append(
                "R0 能力层让位 %d 个（域内已有同功能工具，域内优先）：%s"
                % (len(rep.capability_yield),
                   [f"{x['capability']}→{x['yielded_to']}" for x in rep.capability_yield]))

    # ── R1：数据域覆盖（词典，高置信·加法）──
    # P5：加法路径吃全量语义域（L0 词面 ∪ plan 声明/派生域）——补位宁多不可断。
    for dom in detect_domains(src, plan):
        cands = DATA_DOMAIN_TOOLS.get(dom) or ()
        if set(cands) & face:
            continue                                  # 已有工具覆盖 → OK
        pick = _PREFERRED.get(dom)
        if not pick:
            continue
        item = {"domain": dom, "tool": pick, "auto_added": False}
        if pick not in avail:
            # 词典条目陈旧（工具改名/下架）——报出来，别静默
            item["reason"] = "tool_not_registered"
            rep.warnings.append(
                "数据域 %s 首选工具 %s 不在注册表（词典条目陈旧，请修 DATA_DOMAINS）"
                % (dom, pick))
        else:
            rep.additions.append(pick)
            item["auto_added"] = True
        rep.coverage.append(item)
    if rep.additions:
        rep.warnings.append("R1 覆盖补位 %d 个（宁多不可断）：%s" % (
            len(rep.additions), rep.additions))

    # ── R4：零相关裁剪（减法）──
    if index and face and parsed and plan_text.strip():
        rel: Set[str] = set(protected_names or ())
        # 词典命中域的候选工具全集（本任务相关的域 ⇒ 其工具一律视为相关）。
        # ⚠ P5：R4 只认**证据**（词面/索引/声明域），不吃派生域——用模型自选
        # 工具反推的域给模型自选的工具作证是循环论证（见 detect_domains 头注）。
        for dom in detect_domains(src, plan, include_derived=False):
            rel |= set(DATA_DOMAIN_TOOLS.get(dom) or ())
        rel |= _relevant_names(plan_text, index, avail)
        pruned = [t for t in (selected or []) if t not in rel]
        if pruned:
            remain = (len(face) - len(pruned)) + len(rep.additions)
            if (len(pruned) / max(len(face), 1) >= MISSELECT_RATIO
                    and remain < MIN_FACE and not rep.additions):
                # ★ R4b：几乎全零相关且词典也没确认任何需求 → 整体误判，作废
                rep.misselected = True
                rep.pruned = list(selected or [])
                rep.warnings.append(
                    "R4b 预选整体误判：%d/%d 个工具与 plan 零相关（正文/词典/索引均未命中）"
                    " → 全部作废，回退 search_tools 老路" % (len(pruned), len(face)))
            elif remain >= MIN_FACE:
                rep.pruned = pruned
                rep.warnings.append(
                    "R4 零相关裁剪 %d 个（保留面 %d）" % (len(pruned), remain))
            else:
                # ★ 2026-10-14 G2：中间分支（remain < MIN_FACE，但 ratio 未达
                #   R4b 门槛、或 R1 已补位）原先**什么都不做** —— 不裁、不记、不告警。
                #   后果：trace 里 `pruned: []` 会被读成"本轮没发现零相关工具"，
                #   而事实是"发现了但决策被丢弃" ⇒ 观测与行为脱钩，预选质量统计失真。
                #   行为维持**不裁**（保守原则：裁了会低于 MIN_FACE），只把决策落痕。
                rep.warnings.append(
                    "R4 保留 %d 个零相关不裁（remain=%d < MIN_FACE=%d，未达 R4b 作废门槛）：%s"
                    % (len(pruned), remain, MIN_FACE, pruned[:5]))

        # 低置信兜底：仅索引相关 → 只告警，不动工具面
        for n in index_candidates(plan_text, index, avail):
            if n not in face and n not in rel:
                rep.index_candidates.append(n)
        if rep.index_candidates:
            rep.warnings.append(
                "索引兜底候选未在工具面内（低置信，仅告警不动）：%s"
                % rep.index_candidates[:5])
    elif face:
        rep.warnings.append(
            "无可靠语义基准（plan 未解析出 goal）→ 保守不裁，原样放行 %d 个" % len(face))

    return rep


def apply_lint(selected: List[str], report: LintReport,
               capability_names: Sequence[str] = ()) -> List[str]:
    """按报告就地落实：先加法后减法，整体作废时返回空。

    加法先于减法：被补位的工具源于域命中，本就不会进裁剪名单。

    Args:
        capability_names: 能力层工具名。用于**排序**：域内工具在前、能力层在后
            （域内优先不只是"该不该选"，也体现在工具面的呈现顺序上——模型按
            目录顺序取用，把能力层放最后等于把它当兜底）。
    """
    if report.misselected:
        return []
    out = list(selected or [])
    for t in (report.additions or []):
        if t not in out:
            out.append(t)
    drop = set(report.pruned or ())
    drop |= {x.get("capability") for x in (report.capability_yield or [])}
    kept = [t for t in out if t not in drop]
    # 兜底：减法不得把工具面清空（空面比冗余更致命）
    kept = kept or out
    cap_set = set(capability_names or ())
    if cap_set:
        kept = [t for t in kept if t not in cap_set] + [t for t in kept if t in cap_set]
    return kept
