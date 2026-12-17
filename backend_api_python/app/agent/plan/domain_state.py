# -*- coding: utf-8 -*-
"""domain_state.py — 数据域表 · 装配 · 域识别（叶子，2026-11-29 P7 拆分）。

【职责】预选管线的"域"知识与运行态单一源：
  · 域三表（DATA_DOMAINS/DATA_DOMAIN_TOOLS/_PREFERRED）——装配入口
    `init_domain_tables`（域名由 tools 子目录派生，2026-12-04 一级域化）；
  · 域识别 `detect_domains`（L0 词面 ∪ plan 声明/派生，方案 §3.2）；
  · 标的锚点识别（`single_target_anchor`，单标的路径的文本判据）。

【为什么独立】变更驱动与管线规则不同（词表随语言、表随拔插、规则随策略）；
且 plan_io/catalog 都需要表——放这里才能零懒 import、零环（tool_index →
domain_state 是纯叶子）。

⚠ 表是**原地更新**的容器（消费方导入期绑定对象），重装语义见
  `init_domain_tables` docstring。
"""
from __future__ import annotations
from ..paths import AGENT_ROOT, backend_root

import re
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

# ★  一级域化：domain_lexicon / domain_builder / PRESELECT_META 全部
#   退役——域名从 tools 子目录派生（provider._domains），不靠词表、不靠工具声明。

__all__ = [
    "DATA_DOMAINS", "DATA_DOMAIN_TOOLS", "DOMAIN_LABELS", "MIN_FACE", "MISSELECT_RATIO",
    "init_domain_tables", "init_domain_labels", "check_domain_dict", "detect_domains",
    "single_target_anchor", "data_domain_tools", "_stock_codes_in",
]


#  一、数据域表（域 → 候选工具，一级域化后只有 finance/knowledge/sysctl）
# ★  解耦方案 （详见同目录《工具面预选解耦方案_20261128.md》）：
#   本表原是「域, 关键词, 工具名」静态大表——工具名集中登记 ⇒ 改名/拔插要
#   人肉同步多处且**静默腐烂**（事故史见方案 §一）。 曾拆成「关键词表 +
#   注册表派生候选」两半（域→触发关键词迁 domain_lexicon）。
# ★  一级域化（终态）：词面路由整体退役——detect_domains 恒返回 []，
#   域判定的唯一事实源是预选 LLM 一次输出（看问句 + 全域目录判 finance vs
#   common）；候选表纯由注册表派生，工具名从此只住工具自己的文件。
#   "补位补出不存在的名字"结构上不可能发生。
#   装配点唯一：`plan/__init__._assemble_domain_tables`（包导入时执行）。
# ⚠️ 候选排序契约：域内按名字升序（首选 = 注册表首个）。原声明序位机制
#    随 PRESELECT_META 一并退役（一级域化）。
# ⚠️ check_domain_dict（smoke test_23 每跑）仍在：派生后它是**结构自检**
#    （应恒为空），非注册表名字混入即 FAIL。
# ⚠️ 静态表时代的旧名→新名对照史见 AGENT_DESIGN_v3.md 附录 AP.8。

DATA_DOMAINS: List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = []
DATA_DOMAIN_TOOLS: Dict[str, Tuple[str, ...]] = {}
_PREFERRED: Dict[str, str] = {}

#域名 → 中文标签（**从 tools/<域>/__init__ docstring 派生**，原地更新）。
#  约束来源（app/agent/约束.md 第 5 条）：tools 拔插、域知识只能来自扫描+docstring，
#  代码里不得维护域名/中文标签硬编码表——PRESELECT_DOMAIN_CN / GROUP_DESC 的
#  历史病根就是一级域化后整表失配（新域 KeyError / 旧细粒度域全 miss）。
DOMAIN_LABELS: Dict[str, str] = {}

#提取模块 docstring 首行（多行 docstring 只取第一行）
_DOMAIN_DOC_RE = re.compile(r'"""\s*(.+?)(?:"""|\n)')


def init_domain_labels(tools_root: Optional[str] = None,
                       domains: Optional[Iterable[str]] = None) -> None:
    """从 `tools/<域>/__init__.py` 的模块 docstring 派生域中文标签（原地更新）。

    【格式约定】docstring 首行写 `<domain> — <中文用途>。`（" — "可换 "-"，
    若干域沿用 "域工具包（…）" 旧写法也可解析）——提取"域名字符之后、第一个
    括号/句号之前"的中文片段；提不出中文 ⇒ 回退域名本身（fail-open）。

    Args:
        tools_root: 工具目录根（缺省 `app/agent/tools`；测试可指向临时目录）
        domains: 要派生的域名（缺省 DATA_DOMAIN_TOOLS 的键）

    ⚠ 原地更新（容器对象身份不变）：消费方（tool_plan.PRESELECT_DOMAIN_CN
    别名、tool_groups.init_group_desc）在导入期绑定本字典。
    """
    root = Path(tools_root) if tools_root else (AGENT_ROOT / "tools")
    names = list(domains if domains is not None else DATA_DOMAIN_TOOLS)
    out: Dict[str, str] = {}
    for dom in names:
        label = ""
        try:
            text = (root / dom / "__init__.py").read_text(encoding="utf-8")
            m = _DOMAIN_DOC_RE.search(text)
            if m:
                first = re.sub(rf"^{re.escape(dom)}[\s—\-–:：]*", "", m.group(1).strip())
                first = re.split(r"[（(。;；\n]", first)[0].strip()
                label = first[:60]
        except Exception:                     # 目录/文件缺失 ⇒ 回退域名
            label = ""
        out[dom] = label or dom
    DOMAIN_LABELS.clear()
    DOMAIN_LABELS.update(out)


def init_domain_tables(tool_domain_map: Mapping[str, str]) -> None:
    """装配/重装域三表（正常装配点在 plan/__init__；拔插演练测试可直呼）。

    Args:
        tool_domain_map: 工具名 → 域名（来自 provider._domains，目录名即域）

    ★ 2026-12-04 一级域化：派生逻辑直接从 tool_domain_map（provider._domains，
       目录扫描派生）分组——不依赖任何词表或工具侧声明；工具全集以注册表
       真实在册工具为准。

    ⚠ 原地更新（容器对象身份不变）：消费方多在导入期绑定 `DATA_DOMAIN_TOOLS`
       等对象，重建对象会让他们永远读到空表。
    """
    buckets: Dict[str, List[str]] = {}
    for name, domain in (tool_domain_map or {}).items():
        if not domain or domain == "common":
            continue                       # common 走必注入通道，不进按需候选表
        buckets.setdefault(domain, []).append(name)
    tools_map: Dict[str, Tuple[str, ...]] = {
        dom: tuple(sorted(names))
        for dom, names in buckets.items()
    }
    preferred: Dict[str, str] = {
        dom: tools_map[dom][0] for dom in tools_map if tools_map[dom]
    }
    rows = [(dom, (), tools_map.get(dom, ())) for dom in sorted(tools_map)]

    DATA_DOMAINS[:] = rows
    DATA_DOMAIN_TOOLS.clear()
    DATA_DOMAIN_TOOLS.update(tools_map)
    _PREFERRED.clear()
    _PREFERRED.update(preferred)

# 裁剪后的最小工具面（低于此数不再裁——空工具面比冗余更致命）
MIN_FACE = 3

# 「几乎全被判零相关」的比例阈值：达到则说明这次预选整体误判，全部作废
# （旧系统 R4 只判 `剩余 >= MIN_FACE` 才裁，遇到"8 个全无关"会一刀不切地全留，
#   正是天气任务 +136% 的成因——此处补上这条）
MISSELECT_RATIO = 0.7


def check_domain_dict(available_names: Iterable[str]) -> List[str]:
    """词典自检：返回「词典引用了但注册表里不存在」的工具名（应恒为空）。

    旧系统教训：词典与注册表两处漂移 ⇒ 归组摘名后词典失效**无人报警**。
    由 smoke test_23 每次跑，非空即 FAIL。
    """
    avail = set(available_names or ())
    return sorted({t for tools in DATA_DOMAIN_TOOLS.values() for t in tools
                   if t not in avail})


def data_domain_tools(domain: str) -> Tuple[str, ...]:
    """按域取候选工具集：卡片段（显式钉死）优先、注册表派生表兜底。

    【域拔插化步骤 3（2026-12-09，实施适配——见《域拔插化_实施记录_20261209.md》）】
    设计 §4.3 的前提（`DATA_DOMAIN_TOOLS` 词典硬编码在本文件）已过期：该表自
    2026-11-28 解耦 + 2026-12-04 一级域化后**纯由工具注册表派生**（工具名只住
    `tools/<域>/` 自身文件，"补位补出不存在的名字"结构上不可能）。故本函数按
    「卡片段优先、注册表派生兜底」接线：卡片 `domain_tools` 是可选的**显式钉死
    子集**覆盖段（finance 卡有意留空——把工具名抄进卡片会复活已根治的硬连接，
    违背约束第 5 条）；未注册/无卡片/段空域返回注册表派生集（与现网行为等价），
    **禁直接 KeyError 炸 tool_plan 全链**。

    Args:
        domain: 一级域（tools 子目录名，如 finance/knowledge/sysctl）。

    Returns:
        工具名元组（域内按名字升序）；未知域返回 ()。
    """
    try:
        from ..domain_profiles import load_profile
        card = load_profile(domain).domain_tools or {}
    except KeyError:
        card = {}
    if card:
        out: List[str] = []
        for names in card.values():
            out.extend(names or ())
        return tuple(dict.fromkeys(out))
    return DATA_DOMAIN_TOOLS.get(domain, ())


def detect_domains(text, plan=None, *, include_derived: bool = True) -> List[str]:
    """识别数据域需求。★ 2026-12-04 一级域化后**直接返回 []**——域从 tools 子目录
    派生，不再靠词面路由；语义召回归预选 LLM（看问句 + 全域目录判 finance vs common）。

    Args:
        text: 用户问句（保留形参向后兼容；当前不参与判定）
        plan: 外置 plan dict（保留形参向后兼容；已不消费，因为不消费词面域）

    plan 缺省、include_derived 均无影响——恒返回 []。
    调用方（fast_route/fallback/lint/cooc）拿到 [] ⇒ 走"无词面锚点"路径，
    与"无命中"语义等价；这是设计而非退化：词面 → 子域路由已退役，
    域判定的唯一事实源是预选 LLM 一次输出。
    """
    return []

def _stock_codes_in(text: str) -> List[str]:
    """文本里的 6 位标的代码（去重，按出现顺序）。"""
    out: List[str] = []
    for m in re.finditer(r"(?<!\d)\d{6}(?!\d)", str(text or "")):
        if m.group(0) not in out:
            out.append(m.group(0))
    return out


def single_target_anchor(text: str) -> Tuple[str, List[str], List[str]]:
    """判定"单一标的"锚点：返回 (类型, 全部锚点, 全部代码)。

    类型 ∈ {"code", ""}；`""` 表示非单标的（0 个或多个）。
    1 个 6 位代码 ⇒ "code"；2 个以上一律不当高置信。

    ★ 2026-12-05 锚点名路退役（用户裁定 A）：原第二判据（按公司中文名
    命中，靠本地库名单 + 50 地域前缀表剥简称）已删——名单机是框架层的
    本项目 DB 耦合（约束第 3 条），拆闸门后剩余价值只是目录收窄几个字符，
    fail-open 损失极小。注册表见文件尾部退役登记。纯 6 位代码判据保留，
    零依赖零硬编码。
    """
    codes = _stock_codes_in(text)
    if len(codes) > 1:
        return "", codes, []
    if len(codes) == 1:
        return "code", codes, []
    return "", [], []



#  四、域特征闸门 —— 已整体退役（简洁性优先）
# 原件（_CODE_HINT_RE / _GENERIC_HINTS / _DEFAULT_HINTS / has_domain_hint）是
# 预选的**成本闸**：词面命中才发那次 ≈3k 目录的预选 LLM。退役理由：
#   约束第 3 条：词表是 agent 框架层里的领域硬编码（A股词/本项目路径），
#     换领域复用即静默失效；
#   一级域化后 miss 侧的"确定性域兑底"恒空手（detect_domains 恒 []），
#     词表漏判 = 域内任务直接落回裸必选层——闸门已是"漏判即伤害"而非省钱；
#   质量防线本就单一事实源：预选 LLM 看全域目录判域 + lint 零相关裁剪。
# 代价（用户明示接受）：轻任务每问多付一次预选 LLM（≈3k 目录 + 一轮往返）。
# 【同日第二刀】标的名名单机亦退役（同上裁定 A）：
#   原件（_stock_name_sets / _hit_stock_names_all / _NAME_MODIFIER_PREFIXES /
#   _NAME_CACHE / _hit_stock_name）：本地库全名单 + 50 地域前缀剥口语简称，
#   服务锚点 name 路与旧闸门第三路。退役理由：
#   约束第 3 条双重违反——50 个中国地名硬编码 + preselect 叶子直接
#     import app.utils.basicinfo_db（框架层耦合本项目股票库，破"纯叶子"定位）；
#   拆闸门后剩余价值只有"分析茅台"这类无代码问句的目录收窄（有 cap
#     兜底），换取框架里 90 行域机器；
#   实测覆盖面窄：5592 全名仅 223 别名，主要救活的只有"贵州茅台→茅台"型
#     带前缀公司（五粮液等全名本身不需要派生）。
# 代价（用户明示接受，fail-open）：按中文名提问不收窄目录——预选轮多几行
#   目录字符；工具选择正确性由预选 LLM + lint 兜底，不依赖锚点。
