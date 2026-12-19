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
   `QDAgent._run_external_plan` 发起。

作者: QuantDinger / 2026-10-01（首版 LLM 路由器）→ 同日重构为 plan + lint
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..utils.text_match import names_in_text
# ★  一级域化：domain_lexicon 已废（从 tool_plan 入口 import
#  即破；这里不再 import，域从 provider._domains 派生）。

logger = logging.getLogger(__name__)

#  拆分：兼容导出面
# 本模块现聚焦「门禁/快路由/兜底/lint」四大运行规则（变更驱动=预选策略）；
# 表与域识别、倒排索引、plan 解析、目录呈现按变更轴拆出（见各模块头注）。
# **外部调用面零变化**：历史名字全部 re-export 在此，`from .tool_plan
# import X` 与 `T.X` 访问照旧（基线逐键对拍即以此为契约）。
from .domain_state import (  # noqa: F401
    DATA_DOMAINS, DATA_DOMAIN_TOOLS, DOMAIN_LABELS, MIN_FACE, MISSELECT_RATIO,
    _PREFERRED, data_domain_tools,
    check_domain_dict, detect_domains,
    init_domain_labels, init_domain_tables,
    single_target_anchor, _stock_codes_in,
)
from .tool_index import (  # noqa: F401
    _INDEX_CACHE, _tokens, build_tool_index, get_tool_index, index_candidates,
)
from .plan_io import (  # noqa: F401
    PLAN_PROMPT, PLAN_SYSTEM, _PLAN_FIXED_CHARS,
    _JSON_OBJECT_RE, _strip_fence,
    build_plan_messages, parse_plan, parse_tool_names, parse_skill_field,
)
from .catalog import (  # noqa: F401
    CAP_SECTION_NOTE, _capability_folded_text, _capability_symbol,
    _plan_catalog_limit, _preselect_skill_on, _preselect_skill_tools_max,
    _preselect_skill_topk, _preselect_tier_chars, _render_skill_section,
    _SKILL_LINE, _SKILL_POINTER, build_catalog, build_catalog_grouped,
    build_skill_catalog, build_skill_catalog_topk, capability_domain,
    plan_catalog_chars, schema_chars_of, shrink_catalog,
    tier_catalog_enabled,
)

__all__ = [
    "DATA_DOMAINS", "DATA_DOMAIN_TOOLS", "MIN_FACE", "data_domain_tools",
    "detect_domains", "names_in_text", "build_tool_index", "index_candidates",
    "build_catalog", "build_catalog_grouped",
    "build_plan_messages", "parse_tool_names", "parse_plan",
    "LintReport", "lint_selection", "apply_lint",
    "capability_domain", "CAP_SECTION_NOTE", "fallback_domain_tools",
    # T5 确定性快路由
    "single_target_anchor",
    "shrink_catalog", "_plan_catalog_limit",
    # F14（E3）：O-14 分级触发改判 schema 总字符数
    "schema_chars_of", "_preselect_tier_chars", "tier_catalog_enabled",
    "single_target_default_tools", "_SINGLE_STOCK_DOMAINS",
]

# ★ 本模块是「工具预选的管线」，不是工具面本身
# 上面这些公开函数是给 QDAgent / smoke 直接 import 调用的，模型不需要也不应该
# 调它们。此前它住在 `tools/`（自发现目录）下，因"公开+有 docstring"被全部注册
# 进 common 域（必注入层）⇒ 每轮白下发 13 份 schema，且模型可能真去调
# `apply_lint` / `lint_selection` 这类内部函数。
# ★★ 本模块已迁出 `tools/` 扫描目录（现 `app/agent/plan/`），
#    不再需要 `_NOT_TOOLS` 名单——压根不会被扫到。名单方案的病根是"新增公开
#    函数必须手工同步登记"，这条约定必被遗忘且忘了是静默的；移出目录才是根治。

def _plan_domains(plan: Optional[dict]) -> List[str]:
    """plan **声明**的语义域（`## 规划元信息 领域=X`；parse_plan 已按域注册表校验）。

    一级域化后 `detect_domains` 恒返回 []（词面路由退役）⇒ 域语义的唯一事实源
    就是预选 LLM 这一次的声明。R1 补位 / R4 相关性证据 / 域兜底统一从这里取域，
    不再各自调 `detect_domains`（那是死链，审计 §3 P1-1）。
    """
    if not isinstance(plan, dict):
        return []
    out: List[str] = []
    for d in (plan.get("domains") or []):
        d = str(d or "").strip()
        if d and d in DATA_DOMAIN_TOOLS and d not in out:
            out.append(d)
    return out


def _core_order(dom: str, cands: Sequence[str]) -> List[str]:
    """域内核心子集排序：域声明的 `core_order` 钩子优先，未声明保持注册表序。

    A3（2026-12-19 域硬编码收敛）：原 `if dom != "finance": return cands` 特判与
    十维代表表已迁 `domain_packs/finance/core_order.py`；框架只问组合根
    （`wiring.resolve(dom, "core_order")`），不认域名。钩子异常 ⇒ 保持原序（fail-open）。
    """
    cands = list(cands)
    try:
        from ..domain_packs import wiring
        fn = wiring.resolve(dom, "core_order")
    except Exception:
        fn = None
    if fn is None:
        return cands
    try:
        return list(fn(cands)) or cands
    except Exception as exc:
        logger.debug("[preselect] core_order 钩子失败(保持原序): %s: %s",
                     type(exc).__name__, exc)
        return cands


def fallback_domain_tools(available_names: Iterable[str],
                          limit: int = 4, *, plan: Optional[dict] = None,
                          ) -> Tuple[List[str], List[str]]:
    """域兜底：预选**空手而归**时，按 plan 声明的语义域补一个「核心子集」。

    【为什么需要·旧系统 P0 教训】`agents/task_agent.py` 里写得明明白白：域选择
    失效属退化，绝不能降成"只有通用工具"的裸沙箱——那是 2026-09-19 故障的直接
    机制。本系统预选一旦空手（模型未点名 / lint 整体作废），工具面就只剩必选层，
    模型只能靠 `search_tools` 自救一轮。

    【域从哪来·2026-12-17 接线修复（审计 §3 P1-1）】
    此前本函数自己调 `detect_domains(text, plan)` 判域，而一级域化后它恒返回 []
    ⇒ 兜底永远补不出工具，"空手不落裸沙箱"是死链（约束 C3.3 明令禁止）。
    现域**只**从 plan 声明读（`_plan_domains`）：预选 LLM 说"这是 finance 任务
    但一个工具都没点名"时，补 finance 的核心子集；预选调用本身失败（无 plan）
    ⇒ 空手，由上层 `record_empty_face` 计数观测（不猜域，宁可让模型走 search_tools）。

    【为什么不整域注入】旧系统是 CodeAgent（注入函数名 + Returns 契约文本）；
    本系统 tool-calling 下整域（finance 60+）≈ 15k tokens/轮，抄不起。故只补
    **核心子集**（每域默认 4 个，排序见 `_core_order`）：关键链路不断，代价可控。
    多域时 `limit` 是**每域**配额（2026-12-19）：否则第一个域吃满后，第二个域
    会 0 工具——单轮涉及两域的任务必断。

    【克制】零 LLM 调用；plan 没声明域就一个不补（"天气"不会被硬塞股票工具）。

    Returns:
        (工具名列表, 命中的域列表)
    """
    avail = set(available_names or ())
    if not avail or limit <= 0:
        return [], []
    out: List[str] = []
    hit: List[str] = []
    for dom in _plan_domains(plan):
        cands = [t for t in data_domain_tools(dom) if t in avail]
        if not cands:              # 域内无可用工具（缺依赖/域表空）⇒ 不算命中
            continue
        hit.append(dom)
        _n = 0
        for t in _core_order(dom, cands):
            if t in out:
                continue
            out.append(t)
            _n += 1
            if _n >= limit:        # 每域各补 limit 个：多域不互相挤占
                break
    return out, hit

#  二·补 确定性拦截名单退役登记（清理）
# 旧「确定性快路由」（_FAST_ROUTE_DOMAINS / fast_route_tools）已删除：一级域化后
# `detect_domains` 恒返回 [] ⇒ 它恒返回"无域命中"（功能休眠），留着只是死分支。
# 指数治理表与 guard 亦已整体退役——docstring 已说清口径（_technical_analysis
# 入参只收股票代码；get_index_quote 写明指数入口），预选 LLM 看全域目录自判。
# 仍保留的 `single_target_anchor` 是通用锚点识别（供目录保底等使用），非快路由。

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
# 出处 = 单股分析技能任务书的取数维度（行情/K线/技术面/资金流/
# 估值/筹码/量能/龙虎/情报/资本面）；不含 market/sector/screen/strategy/
# knowledge——那些是多标的或非取数语境（"分析大盘"不会走单标的路径）。
# 可用 QD_PRESELECT_SINGLE_DOMAINS 覆盖（逗号分隔）。
# ★ 2026-12-19（A4 域硬编码收敛）：原 `("finance",)` 字面量改为读组合根声明
#   `PACK_BINDINGS[*]["single_target"]`——"面向单标的"是域属性，不是框架知识。
def _single_target_domains() -> Tuple[str, ...]:
    """声明 `single_target=True` 的域名清单（组合根；缺席为空表）。"""
    try:
        from ..domain_packs import wiring
        return tuple(d for d, spec in wiring.PACK_BINDINGS.items()
                     if isinstance(spec, dict) and spec.get("single_target"))
    except Exception:
        return ()


_SINGLE_STOCK_DOMAINS: Tuple[str, ...] = _single_target_domains()


def _single_stock_dim_tools() -> Dict[str, str]:
    """单标的十维代表表（域声明经组合根取；空表 = 无自述时按注册表序原样跳过）。

    A5（2026-12-19）：表已迁 `domain_packs/finance/core_order.py`，框架不再持有
    A 股工具名；单标的域按 `_SINGLE_STOCK_DOMAINS` 逐个问绑定，首个声明者胜。
    """
    for dom in _SINGLE_STOCK_DOMAINS:
        try:
            from ..domain_packs import wiring
            table = wiring.resolve(dom, "dim_tools")
        except Exception:
            table = None
        if table:
            return dict(table)
    return {}


def single_target_default_tools(text: str, available_names: Iterable[str]) -> List[str]:
    """单标的 + 无域词问法（「分析600519」）的默认代表集：十维显式表。

    纯确定性（复用 `single_target_anchor` 锚点判定），零 LLM。
    非单标的（0/多个锚点）返回 [] ⇒ 调用方走原路径（不缩或域全收）。
    不在册维度（量能等无专属工具）跳过——显式表比字典序首工具有语义。

    【为什么需要】「分析600519」是单股分析技能最标准的问法，但三个确定性
    信号（域词典/倒排/快路由）全失效 ⇒ 目录全量。本函数补上第四条信号：
    有唯一标的锚点就是"分析某一只"，其取数维度 = 单股任务书那十域的代表。
    """
    kind, _anchors, _names = single_target_anchor(text)
    if not kind:
        return []
    avail = set(available_names or ())
    out: List[str] = []
    dim_tools = _single_stock_dim_tools()
    # P2-10 装配层（2026-12-15 工具维度自述接线）：维度信息由工具 docstring 自述
    # （`dimension:` 标记，见 _schema_gen.tool_dimensions）——按维度确定性聚合（同义词组
    # 由自述归同维度），主表退为回退；docstring 覆盖十维的精确组装规则仍由主表保
    # （工具无自述=表驱动，装配层 fallback 逐字等价）。
    _dims: Dict[str, List[str]] = {}
    try:
        from ..tools._schema_gen import tool_dimensions
        import inspect
        from .. import tools as _tools_pkg
        _reg = getattr(_tools_pkg, "_TOOL_REGISTRY", None) or {}
        # 迭代顺序必须确定：set 迭代随 PYTHONHASHSEED 漂移 ⇒ 同维度代表工具
        # （_tools[0]）逐进程不同，「分析600519」的预选目录会变（P2-1，2026-12-20）。
        for _tname in sorted(avail):
            try:
                _fn = _reg.get(_tname) or getattr(_tools_pkg, _tname, None)
            except Exception:
                _fn = None
            try:
                _ds = tool_dimensions(inspect.getdoc(_fn) if _fn else "")
            except Exception:
                    _ds = []
            for _d in _ds:
                _dims.setdefault(_d, []).append(_tname)
    except Exception:
        pass
    if _dims:
        for _d, _tools in _dims.items():
            _t = _tools[0] if _tools else ""
            if _t and _t in avail and _t not in out:
                out.append(_t)
        # 工具自述不全（装配未全量）⇒ 表补齐 out 尚未覆盖的维度。
        # `_dims` 只表示已发现维度，不代表 out 已覆盖；更不能复用上一循环的 `_t`。
        _covered = {_dim for _dim, _tools in _dims.items()
                    if any(_name in out for _name in _tools)}
        for _dim, _tool in dim_tools.items():
            if _dim not in _covered and _tool in avail and _tool not in out:
                out.append(_tool)
    else:
        for _dim, _tool in dim_tools.items():
            if _tool in avail and _tool not in out:
                out.append(_tool)
    # 覆盖 Env（回滚面）：QD_PRESELECT_SINGLE_DOMAINS 非空时退回旧每域首选口径
    override = (os.getenv("QD_PRESELECT_SINGLE_DOMAINS") or "").strip()
    if override:
        doms = tuple(d.strip() for d in override.split(",") if d.strip())
        extra = []
        for dom in doms:
            pick = _PREFERRED.get(dom)
            if pick and pick in avail and pick not in extra:
                extra.append(pick)
        out = out + [t for t in extra if t not in out]
    return out

#  五之三、预选补充域中文标签（自 qd_plan.py 迁入）
# 【为什么迁这里】域词汇表是**预选管线知识**（DATA_DOMAINS 同家的中文面），
# 不属于 qd_plan 的 mixin 编排职责；qd_plan 因此守住 ≤600 行单职责
# 预算（tests/test_v6_qd_agent_split）。纯函数 + 常量，零行为变化。

#预选补充域 → 模型面中文标签。**派生别名**（约束清理）：内容来自
#`tools/<域>/__init__` docstring（domain_state.init_domain_labels 原地填充），
#本模块不再维护任何域名/标签字面表——旧版 14 条细粒度域硬编码表在一级域化后
#已整表失配（全 miss、显示英文域名），属死代码（约束第 5/13 条）。
#⚠ 对象身份与 DOMAIN_LABELS 相同：不要 `= dict(...)` 复制（会切断原地更新）。
PRESELECT_DOMAIN_CN = DOMAIN_LABELS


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


#  七、Lint —— 确定性校正（不调 LLM，稳定性的真正来源）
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
        query: 用户问题（**当前不参与判定**：域语义已归 plan 声明域，词面路由
            一级域化后退役；形参保留保持调用面稳定，勿据它做域判断）。
        selected: LLM 点名的工具。
        available_names: 注册表全部工具名（校验词典/索引候选真实性）。
        index: 工具倒排索引（None = 跳过低置信兜底与裁剪）。
        plan_text: plan 的 goal + deliverables 拼接文本 —— **首选判据来源**。
        protected_names: 永不裁剪名单。
        parsed: LLM 是否真的输出了结构化 plan。False ⇒ 无可靠语义基准，
            走**保守**路径（见下）。
        capability_names: 能力层工具名（三级）。域内已有同功能工具 ⇒ 让位裁掉。
        domain_names: 域内工具名全集（二级），作为让位的比对基准。
        plan: 解析后的 plan 字典——**语义域的唯一来源**（`_plan_domains`：
            R1 补位与 R4 相关性证据都吃它的声明域）。None/未声明域 ⇒ 不补位、
            R4 只认正文/索引证据（行为与一级域化前不传 plan 时一致）。

    【判据来源为什么是 plan 正文而不是用户问题·2026-10-01】
    与旧系统 `lint_plan(task, ...)` 同源：以**模型自述的目标**校验**模型自选的
    工具**，判的是"它有没有自相矛盾"，而不是"我猜这个任务该用什么"。
    天气任务的模型会写 goal="查询北京今日天气" 却塞 8 个股票工具——这个矛盾
    用 plan 一判即中；若拿用户问题去比对，只能靠"天气不像金融"这种弱猜测。

    【保守原则】`parsed=False`（模型只回了裸数组）时**不裁**——没有语义基准就
    没有证据说某个工具无关，"判不了"≠"判了是无关"（误杀比漏杀烦人）。

    三步（加法先于减法，与旧系统 apply_report 同序）：
      R1 覆盖补位（高置信·加法）：域需求无工具落在工具面 → 补首选工具。
      R4 零相关裁剪（减法）：非声明域/正文/索引命中、非保护名单 → 裁。
      R4b 整体作废：零相关占比 ≥ MISSELECT_RATIO 且**无补位** → 全部作废。
          ★ "有补位"说明 plan 声明域确认了任务确有工具需求，此时不得作废——
            否则会把 R1 刚补上的正确工具一起丢掉（实测：资金流任务被误清空）。
    """
    rep = LintReport()
    avail = set(available_names or ())
    face = set(selected or ())

    # R0：能力层让位（**域内工具优先**）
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

    # R1：数据域覆盖（plan 声明域，高置信·加法）
    # 【域源·2026-12-17 接线修复】一级域化后 `detect_domains` 恒 []（词面路由退役）
    # ⇒ 唯一事实源 = 预选 LLM 的 plan 声明域（`_plan_domains`）。无 plan
    # （预选失败/未解析）⇒ 不补位：宁可不补，也不猜域。
    for dom in _plan_domains(plan):
        cands = [t for t in data_domain_tools(dom) if t in avail]
        if not cands:
            # 域表/卡片陈旧（域内工具全不在注册表）——报出来，别静默
            rep.warnings.append("数据域 %s 在注册表无可用工具（域表/卡片陈旧？）" % dom)
            continue
        if set(cands) & face:
            continue                                  # 已有该域工具覆盖 → OK
        # 首选 = 域内核心序首个（十维代表优先，见 `_core_order`），
        # 不用 `_PREFERRED`（字典序派生，finance 首个是回测工具，语义错位）。
        pick = _core_order(dom, cands)[0]
        rep.additions.append(pick)
        rep.coverage.append({"domain": dom, "tool": pick, "auto_added": True})
    if rep.additions:
        rep.warnings.append("R1 覆盖补位 %d 个（宁多不可断）：%s" % (
            len(rep.additions), rep.additions))

    # R4：零相关裁剪（减法）
    if index and face and parsed and plan_text.strip():
        rel: Set[str] = set(protected_names or ())
        # plan 声明域的候选工具全集（本任务相关的域 ⇒ 其工具一律视为相关）。
        # ⚠ 只认**证据**：plan 明文声明的域（预选 LLM 自己的域判断）——旧
        # `detect_domains` 的"派生域"（用模型自选工具反推域）是循环论证，已随
        # 一级域化退役（见 domain_state 头注）。
        for dom in _plan_domains(plan):
            rel |= set(data_domain_tools(dom))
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
                    " → 全部作废，回退 search_resources 老路" % (len(pruned), len(face)))
            elif remain >= MIN_FACE:
                rep.pruned = pruned
                rep.warnings.append(
                    "R4 零相关裁剪 %d 个（保留面 %d）" % (len(pruned), remain))
            else:
                # ★  G2：中间分支（remain < MIN_FACE，但 ratio 未达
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
        # P0-2（2026-12-13）：parsed 现为 bool(goal)（goal = R4 语义基准；body 恒非空故不纳 plan_text）。
        # 走到此 elif 即 R4 未执行（parsed=False，或 index/plan_text 空）→ 保守不裁，原样放行。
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
