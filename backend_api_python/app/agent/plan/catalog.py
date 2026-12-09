# -*- coding: utf-8 -*-
"""catalog.py — 工具/技能目录呈现 · 缩目录 · 分级（2026-11-29 P7 拆分）。

【职责】"模型能看到什么"的全部呈现逻辑：工具目录（build_catalog[_grouped]）、
能力层折叠、按问题缩目录（shrink_catalog）、O-14 分级与字符预算、技能目录
（build_skill_catalog[_topk] + §14.4 单一字符预算）。变更驱动：呈现策略
（token 预算/折叠口径/Top-K 治理）随治理决策变，与 lint 规则无关。

⚠ 依赖 domain_state（表/域识别/锚点）与 plan_io（_PLAN_FIXED_CHARS
  固定模板骨架），单向无环。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..log import logger
from .domain_state import (
    DATA_DOMAIN_TOOLS, detect_domains,
)
from .plan_io import _PLAN_FIXED_CHARS

__all__ = [
    "build_catalog", "build_catalog_grouped", "capability_domain",
    "CAP_SECTION_NOTE", "shrink_catalog", "_plan_catalog_limit",
    "schema_chars_of", "_preselect_tier_chars", "tier_catalog_enabled",
    "build_skill_catalog", "build_skill_catalog_topk", "plan_catalog_chars",
]


#  三、极简目录（给 LLM 看的候选清单）
_CATALOG_LINE = "{name} | {desc} | 参数: {params}"


def build_catalog(
    defs_by_name: Dict[str, dict],
    only_names: Optional[Iterable[str]] = None,
    max_desc: int = 100,
) -> tuple:
    """把工具定义压成「一行一个」的极简目录。

    Args:
        defs_by_name: {工具名: OpenAI function definition}
        only_names: 只收这些工具（传 None = 全部）。生产只传**按需层**。
        max_desc: 单条描述截断长度（字符）。

    Returns:
        (catalog_text, names_in_catalog)
    """
    names = list(only_names) if only_names is not None else list(defs_by_name)
    lines: List[str] = []
    kept: List[str] = []
    for name in names:
        d = defs_by_name.get(name)
        if not d:
            continue
        fn = d.get("function") or {}
        desc = _one_line(str(fn.get("description") or ""), max_desc)
        params = list(((fn.get("parameters") or {}).get("properties") or {}).keys())
        lines.append(_CATALOG_LINE.format(
            name=name,
            desc=desc or "（无说明）",
            params=",".join(params[:8]) if params else "-",
        ))
        kept.append(name)
    return "\n".join(lines), kept


def _one_line(text: str, limit: int) -> str:
    """描述压成单行：取**首段首行**（docstring 首行 = 写给预选看的短契约）。

    【F8（2026-10-17）】原实现把整段折叠成一行后按 `limit` 硬切（技能目录用 60），
    会把作者写下的首句契约从**中间砍断** ⇒ 预选看到的是半句话。改为**按段落边界
    截断**：取首段（首个空行之前）的首行，行内空白折叠；仅当首行仍超 `limit` 时
    才截断兜底 —— `limit` 降为安全上限，不再是主截断口径。零新组件：就地改本函数，
    `build_catalog` / `build_skill_catalog` 两个调用点不动（同源同口径）。
    """
    s = (text or "").strip()
    if not s:
        return ""
    paragraph = re.split(r"\n\s*\n", s, maxsplit=1)[0]
    first = (paragraph.splitlines()[0].strip() if paragraph else "")
    first = re.sub(r"\s+", " ", first)
    if not first:
        return ""
    return first[:limit]

#  三之二、能力层（第三级：域内工具无覆盖时才用）
# 分级口径：
#   一级 必选 = tools/ 顶层（common 域）+ mimo 原生 + 元工具，每轮全量下发；
#   二级 域内 = tools/<子目录>（finance / knowledge…），按任务筛选后激活；
#   三级 能力层 = capabilities/admission.json 准入函数，**域内工具优先**——
#                只有域内确实没有同功能工具时才轮到能力层。
# 让位判据复用能力层唯一实现（near_dup_tool_names），不在这里另写一套。

CAP_SECTION_NOTE = (
    "## 能力层（低优先级）\n"
    "仅当上面的域内工具**确实无法覆盖**某条交付信息时才从这里选；"
    "域内已有同功能工具时**不要重复选**。"
)


def _capability_symbol(name: str):
    """取能力层符号（**唯一导入点**），不可用时返回 None。

    ★ 2026-10-13 P9：此前 `capability_domain` 与 `_near_dup` 各写了一份
    **逐字相同的双层 try/except**（复制残留，第二层永远不会走到不同结果）。
    收敛成一个入口：导入只有一处，退化语义由调用方各自声明。
    """
    try:
        from ..capabilities import loader as _loader
    except Exception as exc:                      # 能力层不可导入 ⇒ 本就是空的
        logger.debug("[preselect] 能力层不可用(fail-open): %s: %s",
                     type(exc).__name__, exc)
        return None
    return getattr(_loader, name, None)


def capability_domain() -> str:
    """能力层的来源域名（唯一事实源：`capabilities/loader.CAPABILITY_DOMAIN`）。

    硬编码兜底只为 capabilities 包不可导入时仍能跑（此时能力层本就是空的）。
    """
    dom = _capability_symbol("CAPABILITY_DOMAIN")
    return dom if isinstance(dom, str) and dom else "capability"



def _capability_folded_text(caps: Sequence[str], reps: int = 6) -> str:
    """能力层**组面折叠**（2026-10-17，对齐 OpenAI namespace 目录形态）。

    动机（O2 残留）：能力层 40 行全列 ≈2k 字符，工具数涨到 300 时爆的就是它；
    但 2026-10-11 试过缩成"另有 N 个"裸指针行 ⇒ 功能性断裂被 P14 回退
    （`PLAN_SYSTEM` 要求"目录里找不到工具就删交付要素"，指针行不列名字
    ⇒ 模型既无法按名调用、又会删掉只能由能力层支撑的交付要素）。

    ★ 组面形态是两端之间的第三解：组名+计数+描述+**代表名仍列**（模型可点）
    + **可行动检索指针**（list_tools/search_tools 真实存在，按需取全量）。
      P14 不变量由此保住：名字可见 + 兜底可达。
    ★ 代表取排序前 N（确定性，守卫测试可钉）；真正发现路径是指针+search_tools。
    ★ env `QD_PRESELECT_CAP_FOLD=0` 整体回退全列（回退路径有守卫测试）。
    """
    shown = ", ".join(sorted(caps)[:reps])
    return (f"capability（{len(caps)} 个）外部能力包——仅当上面的域内工具确实无法"
            f"覆盖某条交付信息时才从这里选；例：{shown}；完整名单用 "
            f"search_resources(query, kind='capability') 检索后点名。")


def build_catalog_grouped(
    defs_by_name: Dict[str, dict],
    domain_names: Sequence[str],
    capability_names: Sequence[str] = (),
    max_desc: int = 100,
) -> tuple:
    """两段目录：**域内在前（优先），能力层在后（兜底）**。

    能力层为空（admission.json 缺失 ⇒ 0 准入）时**不生成第二段**——
    既不浪费 token，也不给模型凭空多一段可幻觉的空间。
    """
    dom_txt, dom_kept = build_catalog(defs_by_name, only_names=domain_names,
                                      max_desc=max_desc)
    # 与全列路径同口径：只收 defs 里真实存在的能力层名（上游可能给过期名单）
    caps = [n for n in (capability_names or ()) if n in defs_by_name]
    if not caps:
        return _with_incomplete_note(dom_txt, dom_kept, defs_by_name)
    fold = (os.getenv("QD_PRESELECT_CAP_FOLD") or "1").strip() not in ("0", "false", "False")
    if fold:
        # 组面折叠：只缩**呈现**，合法点名集（cap_kept）保持全量 ⇒ lint R0/R1、
        # parse_plan、catalog_size 口径全不变（守卫测试钉这两条）。
        return _with_incomplete_note(
            dom_txt + "\n\n" + CAP_SECTION_NOTE + "\n" + _capability_folded_text(caps),
            dom_kept + list(caps), defs_by_name)
    cap_txt, cap_kept = build_catalog(defs_by_name, only_names=caps, max_desc=max_desc)
    if not cap_kept:
        return _with_incomplete_note(dom_txt, dom_kept, defs_by_name)
    return _with_incomplete_note(
        dom_txt + "\n\n" + CAP_SECTION_NOTE + "\n" + cap_txt,
        dom_kept + cap_kept, defs_by_name)


def _with_incomplete_note(text: str, shown_names, defs_by_name) -> tuple:
    """目录尾注「共 N 个工具，展示 M 个（不完整）」——模型可见的诚实计数（§15.2 #1b）。

    目录是**按需层**呈现，模型看不到 core 常驻工具全量；尾注防模型误以为目录即全部、
    从而编造未列出的工具名（§15.3 易错点）。shown < total 才加，避免全列时噪音。
    """
    total = len(defs_by_name or {})
    shown = len(set(shown_names or ()))
    if total and shown < total:
        text = (text + "\n\n"
                + f"（工具目录不完整：注册表共 {total} 个工具，本目录展示 {shown} 个；"
                f"未列出的用 search_tools 检索）")
    return text, list(shown_names or ())

def shrink_catalog(query: str, names: Sequence[str],
                   defs_by_name: Dict[str, dict],
                   limit: int = 0,
                   per_domain_keep: int = 0,
                   domain_of=None,
                   defaults: Sequence[str] = ()) -> List[str]:
    """按查询把候选目录**预过滤**到 limit 个（保持原顺序；limit<=0 时原样返回）。

    【2026-10-16 实测动机】预选那一次 LLM 调用实测 37~50s，输入本体 = 86 个工具的目录
    （≈6–7k tokens）。该网关对大输入极敏感 ⇒ 缩输入是最直接的提速手段。
    本函数是**纯字符串打分**（零 LLM / 零网络），命中三条线索：
      ① 工具名（含下划线拆词）出现在查询里   —— 最强
      ② 工具描述里的词出现在查询里           —— 中（描述截前 120 字，避免长尾噪声）
      ③ detect_domains 命中的域 → 该域候选加分
    并**保底**保留每个域前 `per_domain_keep` 个，防"没命中但确实需要"。

    【2026-10-17 接线修复】本函数自 2026-10-16 写好后**在 app/ 全仓零调用**——
    预选每次仍把 87 个工具全量目录塞进 prompt（实测 7197 字符）。三个失效点：
      ① `domain_of` 没人传对：`qd_tool_face._tool_domain` 返回粗粒度来源域
         （finance），与 detect_domains 的细粒度域（quote/kline…）对不上
         ⇒ `hit` 恒 False ⇒ keep 空 ⇒ 原样返回（不缩）。现 `domain_of=None`
         时内部用 `DATA_DOMAIN_TOOLS` 反转的细粒度映射（唯一事实源，不另维护）。
      ② 无域词查询（最常见问法「分析600519」——"分析"不在任何域关键词里）
         旧逻辑 `if not doms: return list(names)` 原样返回 ⇒ 不缩。
         新增 `defaults` 形参：调用方给单标的默认代表集（见
         `single_target_default_tools`），无域词时走它。
      ③ 目录缩了 ≠ 不可达：调用方必须把 `parse_plan`/`lint_selection` 的
         合法点名集保持**全量按需层**（qd_plan._run_external_plan
         已分离 `names`（目录呈现）与 `valid`（合法点名）两个集合）——
         缩的只是 LLM 能看到什么，不是它能激活什么。

    成本账（300 工具场景）：目录 ≤ limit（默认 24）行 ⇒ 预选输入恒定 ≈2k 字符，
    与工具总数脱钩；未命中工具仍可由 search_tools/list_tools 发现（fail-open）。
    """
    if limit <= 0 or not names:
        return list(names)
    q = str(query or "").lower()
    if not q:
        return list(names)
    # 域优先（二次修正）
    # 纯关键词打分对无关键词查询（如 "分析002343"）无区分度，故改按域分组：
    # 改为先按 detect_domains 命中的域分组：命中域**全收**（语义主力），
    # 未命中域只保代表作。
    doms = set(detect_domains(q))
    if not doms:
        # 无域词：单标的默认代表集（"分析600519" 的唯一收窄信号）。
        # 连默认集都没有（非单标的、无锚点）⇒ 不缩，行为与改造前一致（fail-open：
        # 宁可全量也不要空目录——目录空 = 模型没有任何候选可选）。
        default_set = [n for n in (defaults or ()) if n in set(names)]
        if default_set:
            # defaults 是调用方按域优先级排好的优选序（quote/kline/trend…），
            # **不按 names 字典序重排**——域序即语义序，重排等于把 quote 和
            # dragon 混同。只做 limit 截断。
            return list(default_set)[:max(0, limit)]
        return list(names)
    dom_map = domain_of if callable(domain_of) else _tool_domain_map()
    keep: List[str] = []
    generic: List[str] = []
    for n in names:
        try:
            nd = str(dom_map(n) or "") if callable(dom_map) else ""
        except Exception:
            nd = ""
        hit = bool(nd) and any(d and (d in nd or nd in d) for d in doms)
        if hit:
            keep.append(n)
        else:
            generic.append(n)
    if per_domain_keep > 0 and len(keep) < limit:
        keep.extend(generic[:max(0, limit - len(keep))])
    if not keep:
        return list(names)
    return _cap_keep(keep, names, limit)


def _cap_keep(keep: Sequence[str], names: Sequence[str], limit: int) -> List[str]:
    """按 limit 截断并保持 `names` 原顺序（裁剪不改呈现次序，模型按目录序取用）。"""
    keep = list(keep)[:max(0, limit)]
    order = {n: i for i, n in enumerate(names)}
    keep.sort(key=lambda n: order.get(n, 1 << 30))
    return keep


# 工具名 → 细粒度数据域 的反转映射（DATA_DOMAIN_TOOLS 唯一事实源派生，勿单独维护）。
# shrink_catalog 的 domain_of 默认值——此前没人传对（粗粒度 finance
# 对不上细粒度 quote），导致缩目录恒不生效。
_TOOL_DOMAIN_MAP: Dict[str, str] = {}


def _tool_domain_map():
    """返回 工具名→细粒度域 的查找函数（懒建 + 进程级缓存）。"""
    global _TOOL_DOMAIN_MAP
    if not _TOOL_DOMAIN_MAP:
        for dom, tools in DATA_DOMAIN_TOOLS.items():
            for t in tools:
                _TOOL_DOMAIN_MAP.setdefault(t, dom)
    return lambda n: _TOOL_DOMAIN_MAP.get(n, "")

def _plan_catalog_limit() -> int:
    """目录上限（`QD_PRESELECT_CATALOG_MAX`，默认 24；0/负 = 关闭预过滤）。"""
    import os as _os
    raw = (_os.getenv("QD_PRESELECT_CATALOG_MAX") or "24").strip()
    try:
        return int(raw)
    except ValueError:
        return 24


def schema_chars_of(defs_by_name) -> int:
    """工具面 schema 的**总字符数**（成本真变量，E3）。

    为什么不用工具**个数**：真实成本随描述厚度漂移——实测工具 92→101 仅 +10%，
    而 schema 49,507→75,299 字符 +52%；「工具没涨、描述涨胖」是按个数触发
    （O-14 原文「工具面破 120 个」）的盲区。
    口径：与探针 `tmp/_schema_stats.py` 一致，即 `json.dumps(defs, ensure_ascii=False)`
    的长度（同一份 dict 稳定可复现）。

    【§14.4 口径边界（2026-10-19）】本函数是**工具 schema 专用**度量，回答
    "工具面本身多胖"；预选那一轮输入的**总字符预算**（工具目录 + 技能候选段 +
    固定模板，不含选中后才加载的正文）由 `plan_catalog_chars` 度量。
    两者分工明确、不得混称：`QD_PRESELECT_TIER_CHARS` 仍是唯一阈值 env，
    不新增平行的技能字符阈值。
    """
    try:
        return len(json.dumps(defs_by_name, ensure_ascii=False))
    except Exception:
        return 0


def _preselect_tier_chars() -> int:
    """O-14 分级目录的触发阈值（**schema 总字符数**）。

    env `QD_PRESELECT_TIER_CHARS`，默认 60000（源报告 `:41-45` 建议值）。
    0/负 = 恒触发分级（等价改造前「无条件收窄」的行为，回退开关）。

    【§14.4】本阈值只管**工具面分级触发**；技能候选的规模由 Top-K 计数
    （`QD_PRESELECT_SKILL_TOPK`）治理、总输入由 `plan_catalog_chars`
    观测——三者各司其职，不存在第二个字符阈值。
    """
    raw = (os.getenv("QD_PRESELECT_TIER_CHARS") or "60000").strip()
    try:
        return int(raw)
    except ValueError:
        return 60000


def tier_catalog_enabled(defs_by_name) -> bool:
    """按 schema 字符数决定是否启用分级目录（O-14 触发条件，E3）。

    高于阈值 ⇒ 启用（只展开命中域，省预选那一轮的目录 token）；
    低于阈值 ⇒ 不分级（面本就便宜，全量目录给足命中率）。

    【§14.4】触发判据保持 F14 冻结口径（工具 schema 字符数）；技能段是否
    膨胀不在本函数判据内——技能侧由 Top-K 从结构上封顶（段长与技能总数
    脱钩），无需第二个字符触发器。
    """
    thr = _preselect_tier_chars()
    if thr <= 0:
        return True
    return schema_chars_of(defs_by_name) > thr

#  五之二、技能目录（skill 进预选层，排在工具之前）
# 【为什么要有这一段】技能选择与工具选择原本是**两条互不知情的平行链**：
#   技能 = prefetch 里 `_rank_skills` 关键词 top-1（qd_service.py）
#   工具 = 预选器 LLM 点名（本模块，输入刻意剥掉 prefetch 注入块）
# 结果不是"并行"而是**技能被工具面过滤**：预选在不知道本轮用哪套方法论的情况下
# 选完工具即成既定工具面 ⇒ 技能正文要求的工具根本不在面里，步骤被静默跳过
# （run8 实证：auto-agent 步骤 1 要 `agent_get_kline`，预选没给 ⇒ 该步消失）。
# 更硬的证据：7 个技能里有 3 个都声明适用"分析某只股票"（auto-agent /
# auto-finance-analysis-stock / auto-stock-analyze），关键词 top-1 在真歧义上
# 是硬伤——这正是语义判断（LLM）比 2-gram 打分强的地方。
# 【为什么不改模板】`PLAN_PROMPT` 是  逐字对拍契约；条件段按 T6 先例
# （coding_hint）**完全在 Python 侧组装**：关掉时零痕迹，打开时拼进 catalog
# 入参、位于工具目录**之前**（方法论先行）。契约字段（`"skill"`）由本段自带
# 说明，不落模板 ⇒ 关停路径与改造前**逐位一致**。
_SKILL_LINE = "{name} | {desc} | 声明工具: {tools}"

# 执行型技能（frontmatter tools 含 run_skill，Agent 消费面=技能自身 run()）在目录行
# 显式标注，让规划器据此「直接走 skill」而非手工展开其内部步骤（否则同一活跑两遍=双流水线）。
_EXEC_SKILL_MARK = "（执行型→只写一次 run_skill 收口，勿展开内部步骤）"


def _fmt_declared_tools(tools: List[str]) -> str:
    """声明工具串（空=未声明）。含 run_skill ⇒ 追加执行型收口标记，只加标记不过滤。"""
    if not tools:
        return "（未声明）"
    s = ",".join(tools)
    if "run_skill" in set(tools):
        s += _EXEC_SKILL_MARK
    return s

#技能段段头（全量与 Top-K 两条路径共用同一契约文案——分叉必然漂移）。
_SKILL_CATALOG_HEAD = (
    "【技能候选·选 skill（方法论优先于工具，防不相干技能带偏）】"
    "每行：技能名 | 适用场景 | 不适用 | 声明工具\n"
    "先判「适用场景」是否**正是本任务这一类**：命中且「不适用」不冲突 ⇒ 走模式 S 选它；"
    "若能力有缺口但存在近似可借鉴的参考技能（大方向对、方法可借用补缺口）⇒ 走模式 F（借参考之形、本轮锻造/扩写新技能）；"
    "若技能标了「不适用」正对本任务、或只是沾边、或无任何相关 ⇒ 判无匹配、走模式 G 自己规划。\n"
    "选了某技能后，它「声明工具」里你没点到的会自动补进工具面（按声明顺序，受工具面容量约束），无需重复点名。\n"
    "输出「## 规划元信息」里的 `引用技能：`：命中填技能名，无匹配填「无」（逐字来自本段，禁止编造）。\n"
)

#§14.1 可见性兜底指针：截断后告知尚有多少可用技能 + 发现路径 + 禁编造。
#【为什么不列名】列了未展示的名 ⇒ 模型照抄幻觉名与真名无从分辨（ 事故
#同型：指针行只说"另有 N 个"不列名，正是当年能力层的修法）；只给计数与路径。
_SKILL_POINTER = (
    "另有 {n} 个可用技能未在本段展示（与本任务相关度未过门槛或探索轮换未至）。"
    "可用 search_resources(query, kind='skill') 查找、list_resources(kind='skill') 浏览全部；"
    "read_skill() 读取其正文；"
    "技能名必须逐字来自本段，不得编造未展示名称。"
)


def _preselect_skill_on() -> bool:
    """技能目录是否进预选（`QD_PRESELECT_SKILL`，默认开；"0"/"false" 关）。

    关掉 ⇒ 无技能段、无 skill 字段、无补位、无 hint ⇒ 与 2026-10-17 前逐位
    一致（`_rank_skills` 仍是技能选择的唯一路径）。守卫见 tests/test_v17j_*。
    """
    return (os.getenv("QD_PRESELECT_SKILL") or "1").strip().lower() \
        not in ("0", "false", "no", "off")


def _preselect_skill_topk() -> int:
    """技能目录 Top-K（`QD_PRESELECT_SKILL_TOPK`，默认 4；0/负 = 旧全量路径）。

    §15.2：4 = 3 常规排序位 + 1 合格新技能探索位。0/负 时
    `build_skill_catalog_topk` 内部委托旧 `build_skill_catalog`（逐位一致）。
    """
    from .candidate_index import skill_topk
    return skill_topk()


def _preselect_skill_tools_max() -> int:
    """技能声明工具的补位**下限基数**（`QD_PRESELECT_SKILL_TOOLS_MAX`，默认 4）。

    【F6（2026-10-17）：由"上限"改判为"下限基数"】`_merge_skill_declared` 的
    room = `max(本值, 该技能声明数)` —— 技能声明工具是「方法论合同」（部分技能
    12~15 个），**不再按固定值截断**，本值只保证其声明量
    不足时的最小 room。整体仍受 `QD_MAX_ACTIVE_TOOLS` 硬闸约束（F6 已从 12 抬至 20，
    正是为容纳"点名 ≤8 + 技能声明 ≤15"）；真正的淘汰优先级由批 3 的 F24 优先级栈接管。
    """
    try:
        return max(0, int((os.getenv("QD_PRESELECT_SKILL_TOOLS_MAX") or "4").strip()))
    except ValueError:
        return 4


def build_skill_catalog(skills) -> Tuple[str, Dict[str, List[str]]]:
    """技能目录文本 + {技能显示名: [声明工具名]}（确定性，零 LLM）。

    【单一事实源】成员与声明工具全部来自 `skills.list_skills()`（frontmatter
    `tools:` 早已解析进 `SkillInfo.tools`，2026-10-17 起由 list_skills 暴露）
    ——不另维护名单，与 `tool_groups.data 组 ← DATA_DOMAIN_TOOLS 派生`同型。

    【fail-open】skills 为 None / 取不到 / 无技能 ⇒ ("", {}) ⇒ 整段不出现，
    预选输入与改造前**一字不差**（不是"空目录"，是"没有这一段"）。

    Returns:
        (目录文本, 技能→声明工具映射)。映射供 `parse_plan(valid_skills=)`
        与 `qd_plan._merge_skill_declared` 消费，二者共用同一份字典，
        不存在"目录里写了 A、补位按 B"的漂移。
    """
    if skills is None:
        return "", {}
    try:
        infos = skills.list_skills() or []
    except Exception as e:      # 技能系统不可用 ≠ 预选不可用（fail-open）
        logger.debug("[preselect] 技能目录获取失败(fail-open): %s: %s",
                     type(e).__name__, e)
        return "", {}
    lines: List[str] = []
    tmap: Dict[str, List[str]] = {}
    for info in infos:
        if not isinstance(info, dict):
            continue
        name = str(info.get("name") or "").strip()
        if not name:
            continue
        desc = _one_line(str(info.get("description") or ""), 60) or "（无说明）"
        _bd = _one_line(str(info.get("boundary") or ""), 40)
        if _bd:
            desc = desc + "｜不适用:" + _bd
        tools = [str(t).strip() for t in (info.get("tools") or []) if str(t).strip()]
        tmap[name] = tools
        lines.append(_SKILL_LINE.format(
            name=name, desc=desc, tools=_fmt_declared_tools(tools)))
    if not lines:
        return "", {}
    # 尾随空行：模板里 {skills} 与"候选工具目录"标题**同行**，段后必须换行
    # 才能让标题起新行（空串时整行与改造前逐字一致）。
    return _SKILL_CATALOG_HEAD + "\n".join(lines) + "\n\n", tmap


def _render_skill_section(shown, total: int, hidden_cands=None) -> Tuple[str, Dict[str, List[str]]]:
    """展示集 → (段文本, 声明工具映射)。`shown` 为 Candidate 序列（含 name/desc/tools）。

    与 `build_skill_catalog` 同行格式（`_SKILL_LINE`）同口径；差异只在**展示集
    来源**（Top-K 截断 + 探索位）。截断后 hidden 只报**计数 + 发现路径**（`_SKILL_POINTER`），
    不列隐藏技能名（§14.1：防照抄/防低相关混入/防目录膨胀；块2全名单归 plan 提示词侧）。
    """
    lines: List[str] = []
    tmap: Dict[str, List[str]] = {}
    for c in shown:
        tools = [str(t).strip() for t in (c.declared_tools or []) if str(t).strip()]
        tmap[c.name] = tools
        desc = _one_line(c.description, 60) or "（无说明）"
        _bd = _one_line(getattr(c, "boundary", "") or "", 40)
        if _bd:
            desc = desc + "｜不适用:" + _bd
        lines.append(_SKILL_LINE.format(
            name=c.name, desc=desc, tools=_fmt_declared_tools(tools)))
    hidden = max(0, int(total) - len(shown))
    # §14.1：截断后只报**计数 + 发现路径**（_SKILL_POINTER 含「另有 N…不得编造」），
    #   **不在工具面技能目录里列隐藏技能名**：列全会 ①被模型照抄/幻觉 ②把低相关(未过门槛)技能混入
    #   ③目录随隐藏数线性膨胀、抵消 Top-K 省 token 目的（违 §15 cap）。
    #   「块2 全名单供判 S/F/G」属 **plan 提示词侧** 独立段（且 parse 的 valid_skills 用全注册名单），
    #   不依赖此处列名，故此处恢复计数指针。
    if hidden > 0:
        lines.append(_SKILL_POINTER.format(n=hidden))
    if not lines:
        return "", {}
    return _SKILL_CATALOG_HEAD + "\n".join(lines) + "\n\n", tmap


def build_skill_catalog_topk(skills, query: str, *, topk: Optional[int] = None,
                             now: Optional[float] = None,
                             exposure: Optional[dict] = None
                             ) -> Tuple[str, Dict[str, List[str]], dict]:
    """Top-K 渐进披露技能目录（2026-10-19 阶段 3 §5/§14.1/§14.2/§14.4/§15.2；
    阶段 5 增反馈软重排 §14.3/§15.4）。

    【单一入口】`QD_PRESELECT_SKILL_TOPK ≤ 0` ⇒ 内部委托旧 `build_skill_catalog`
    全量路径并返回 `mode="full"`（回退逐位一致由构造保证）；>0 ⇒ Top-K 路径。

    Top-K 路径：
      ① 候选构建（candidate_index，只带轻量字段，不常驻正文）+ 硬约束过滤
         （非 active 剔除；registry 不可用 fail-open 保留全集）；
      ② `rank_skills_scored` 词面分池：≥ `QD_SKILL_MIN_SCORE` 才 eligible，
         无达标 ⇒ 空池（无匹配不强配，§15.2 允许 planner 输出 null）；
      ②b `apply_feedback_rerank`（阶段 5）：final = base ×
         `skill_events.weight_of(skill_id, version)` 轻量重排——新反馈链是
         候选排序唯一反馈来源（§14.3），只调序不过滤，冷启动/失败恒 1.0
         逐位一致；`QD_SKILL_FEEDBACK_RANK=0` 回退纯词面（影子留痕）；
      ③ 常规位 = 分数序前 `K-1`（K≥2）；探索位 = `select_explore` 从落选
         eligible 里挑 TTL 内新发布且未近期曝光者（有界轮换，§14.2）；
      ④ 渲染同旧行格式 + 可见性兜底指针（§14.1：另有 N 个可用技能，经
         `search_resources(query, kind='skill')`/`list_resources(kind='skill')` 发现、
         `read_skill()` 读取；不得编造未展示名称）。

    Args:
        exposure: 曝光状态注入（测试用；None = 进程级全局，加锁）。
        now: 当前时间戳（测试注入；None = time.time()）。

    Returns:
        (段文本, 技能→声明工具映射, 元数据)。元数据供 report 影子对照：
        {mode, topk, total, size, shown, regular, hidden, chars,
         explore:{picked, candidates, exhausted, ttl_days,
                  recent_published_known},
         funnel:{eligible, exposed, eligible_but_not_exposed},
         feedback:{enabled, would_reorder, weights}}。
        `candidates` 为 eligible 全集快照（阶段 4 事件链消费）：每条含
        skill_id/version/base_score/fb_weight/fb_samples/final_score/
        exposed/reasons。
    """
    from .candidate_index import (build_skill_candidates, filter_available,
                                  rank_skills_scored, select_explore,
                                  explore_ttl_days, skill_topk,
                                  apply_feedback_rerank)
    from ..chain import skill_registry as _sr

    k = skill_topk() if topk is None else max(0, int(topk))
    now_ts = time.time() if now is None else float(now)
    if k <= 0:
        sec, tmap = build_skill_catalog(skills)
        return sec, tmap, {"mode": "full", "topk": 0, "size": len(tmap)}

    meta: Dict[str, Any] = {
        "mode": "topk", "topk": k, "total": 0, "size": 0, "shown": [],
        "regular": [], "hidden": 0, "chars": 0,
        "explore": {"picked": "", "candidates": 0, "exhausted": False,
                    "ttl_days": explore_ttl_days(),
                    "recent_published_known": False},
        "funnel": {"eligible": 0, "exposed": 0,
                   "eligible_but_not_exposed": 0},
    }
    if skills is None:
        return "", {}, meta
    try:
        cands = build_skill_candidates(skills)
    except Exception as e:      # 技能系统不可用 ≠ 预选不可用（fail-open）
        logger.debug("[preselect] Top-K 技能候选构建失败(fail-open): %s: %s",
                     type(e).__name__, e)
        return "", {}, meta
    skill_cands = [c for c in filter_available(cands) if c.kind == "skill"]
    meta["total"] = len(skill_cands)
    if not skill_cands:
        return "", {}, meta

    eligible = rank_skills_scored(query, skill_cands)
    meta["funnel"]["eligible"] = len(eligible)
    # ★ 阶段5：技能效果反馈软重排（§14.3：新链是技能候选
    #   排序唯一反馈来源）。final = base × skill_events.weight_of(skill_id,
    #   version)；只调序不过滤（eligible 集合/注入门槛/探索位资格不变）；
    #   冷启动/低于门槛/DB 不可用 ⇒ 权重 1.0 ⇒ 与纯词面逐位一致；
    #   QD_SKILL_FEEDBACK_RANK=0 ⇒ 回退纯词面（meta 仍记影子 would_reorder）。
    eligible, fb_meta = apply_feedback_rerank(eligible)
    meta["feedback"] = fb_meta
    explore_slots = 1 if k >= 2 else 0
    regular = eligible[:max(0, k - explore_slots)]
    meta["regular"] = [c.name for c in regular]

    shown = list(regular)
    rest = eligible[len(regular):]
    if explore_slots and rest:
        ttl = explore_ttl_days()
        try:
            recent = _sr.recent_published_skill_ids(ttl)
        except Exception as e:      # 双保险：查询本身已 fail-soft，这里防接口变更
            logger.debug("[preselect] 探索位发布资格查询异常(fail-closed): %s", e)
            recent = None
        pick, exp_meta = select_explore(
            rest, recent_published=recent, now=now_ts, ttl_days=ttl,
            exposure=exposure)
        meta["explore"].update(exp_meta)
        if pick is not None:
            shown.append(pick)

    _shown_names = {c.name for c in shown}
    _hidden_cands = [c for c in skill_cands if c.name not in _shown_names]
    section, tmap = _render_skill_section(shown, meta["total"], _hidden_cands)
    meta["shown"] = [c.name for c in shown]
    meta["size"] = len(tmap)
    meta["hidden"] = max(0, meta["total"] - len(shown))
    meta["chars"] = len(section)
    meta["funnel"]["exposed"] = len(shown)
    meta["funnel"]["eligible_but_not_exposed"] = max(0, len(eligible) - len(shown))
    # 候选快照（阶段 4 事件链消费：eligible 全集 + 分数 + 是否曝光 + 理由；
    # 阶段 5 补反馈重排痕迹：基础分/反馈权重/样本数/最终分——排序可按
    # ranker/policy 版本复现，§14.3）。版本经 registry 单一真源
    # （None = 不可用，留空不猜）。
    _shown_ids = {c.id for c in shown}

    def _fb(c) -> dict:
        return (c.rank_metadata or {}).get("feedback") or {}

    meta["candidates"] = [{
        "skill_id": c.id, "name": c.name,
        "version": c.skill_version or "",
        "base_score": round(float(c.base_score), 4),
        "fb_weight": _fb(c).get("weight"),
        "fb_samples": _fb(c).get("samples"),
        "final_score": _fb(c).get("final"),
        "exposed": c.id in _shown_ids,
        "reasons": list((c.rank_metadata or {}).get("reasons") or []),
    } for c in eligible]
    return section, tmap, meta


def plan_catalog_chars(tool_catalog: str, skill_section: str) -> int:
    """§14.4 单一预选目录字符预算：工具目录 + 技能候选段 + 固定模板骨架。

    【口径】= len(工具目录) + len(技能段) + `_PLAN_FIXED_CHARS`
    （PLAN_SYSTEM + PLAN_PROMPT 空槽 format 长度）。**不包含**
    选中后才加载的技能正文/资源，也不含 query/already/history 等会话变量
    （它们不是目录侧成本，Top-K/预算治理管不到也不该管）。
    与 `schema_chars_of`（工具 schema 专用口径，F14 冻结）分工：后者回答
    "工具面本身多胖"，本函数回答"预选那一轮输入总共多大"；`QD_PRESELECT_TIER_CHARS`
    仍是唯一阈值 env，不新增平行的技能字符阈值。
    """
    return (len(tool_catalog or "") + len(skill_section or "")
            + _PLAN_FIXED_CHARS)

