# -*- coding: utf-8 -*-
"""工具组注册表 —— T7 group 单位的唯一事实源（2026-10-17）。

【为什么要有它】`tmp/t7_improvement_gaps_20261017.md` G3/G8：T7 的
`QD_TOOL_CONNECT` 声明表支持四类单位（tool/group/skill/capability），但
group 单位此前**没有注册表**——`tool_connect("finance")` 恒 resident，
组级开关是空话。且 O2 锤实的病根正是两套域口径：`_tool_domain` 返回粗粒度
（finance），`DATA_DOMAIN_TOOLS` 用细粒度（quote/kline…）⇒ 对不上。

【单一事实源纪律】本表的 data 组成员**从 `tool_plan.DATA_DOMAIN_TOOLS`
派生**（不另维护名单——那正是 shrink_catalog 白写一年的漂移形态）；
组描述（检索面）与 `qd_tool_face._DEFERRED_DOMAIN_HINTS` 语义同向
（地图侧按 domain 查描述，组表侧按组名查；两侧文案若漂移由守卫测试发现）。

【成员来源（两类，2026-12-18 去 coding 特判后）】
  · data 域：来自 `DATA_DOMAIN_TOOLS`（域 = `tools/<域>/` 目录名）。**code 域也在
    其中**：它的 BaseTool 成员（bash/write/edit/glob/grep）由装配层按类 `.domain`
    补进域表（`plan/__init__._assemble_domain_tables`），不再单独维护名字表；
  · capability（动态）：注册表里 domain==capability_domain() 的工具。

【展开规则】`expand_overrides`：组级条目展开到成员；**单项条目优先于组**；
组间冲突（一个工具属两个组）**disabled 最严格胜出**（安全侧：任一组关停即关停）。
"""
from __future__ import annotations

from typing import Dict, List, Optional

from .tool_plan import DATA_DOMAIN_TOOLS, capability_domain

# 组描述（检索面）：模型主要靠它决定"要不要这一组" ⇒ 写用途，不罗列工具名
# （口径对齐 OpenAI namespace 的 description）。
# ★  约束清理（app/agent/约束.md 第 5/13 条）：data 域描述**不再字面维护**
#   ——唯一事实源 = `tools/<域>/__init__` docstring（DOMAIN_LABELS），由
#   `init_group_desc()` 在域表装配时派生并原地写入本字典。这里只保留**框架组**
#   （编码/能力/原生——框架概念，非领域知识）。
#   细粒度域已并入一级域：新域
#   finance/knowledge 无描述 ⇒ 组展开 KeyError（test_v17i 红的根因）。
GROUP_DESC: Dict[str, str] = {
    "capability": "外部能力包（域内无覆盖时的兜底）",
}


def init_group_desc(members: Optional[Dict[str, List[str]]] = None) -> None:
    """data 域组描述从 DOMAIN_LABELS 派生（原地更新，容器身份不变）。

    与 `init_domain_tables`/`init_domain_labels` 同批装配（plan/__init__）。
    已存在的键保留（框架组手工条目不被覆盖）；新域自动获得描述，缺失回退域名。
    """
    from .domain_state import DOMAIN_LABELS

    for dom in (members or DATA_DOMAIN_TOOLS):
        GROUP_DESC.setdefault(dom, DOMAIN_LABELS.get(dom, f"{dom} 域工具"))

# 状态严格度（组间冲突裁决）：disabled 最严格胜出
_STATE_RANK = {"resident": 0, "deferred": 1, "capability": 1, "disabled": 2}


def _domain_of(registry, name: str) -> str:
    try:
        return getattr(registry.get(name), "domain", "") or ""
    except Exception:
        return ""


def group_members(registry) -> Dict[str, List[str]]:
    """组 → 成员名（只收**已注册**的工具；data 域 + capability 动态）。

    未注册的域不进组表——不能禁用不存在的东西（`check_domain_dict`
    另守词典-注册表漂移，这里只做存在性过滤）。
    """
    registered = set(registry.list_tools())
    out: Dict[str, List[str]] = {}
    for dom, tools in DATA_DOMAIN_TOOLS.items():
        members = [t for t in tools if t in registered]
        if members:
            out[dom] = members
    cap_dom = capability_domain()
    caps = [n for n in registry.list_tools() if _domain_of(registry, n) == cap_dom]
    if caps:
        out["capability"] = caps
    return out


def expand_overrides(overrides: Dict[str, str],
                     members: Dict[str, List[str]]) -> Dict[str, str]:
    """把组级条目展开到成员名（单项优先；组间冲突 disabled 最严格胜出）。"""
    out: Dict[str, str] = {}
    for group, names in members.items():
        state = overrides.get(group)
        if not state:
            continue
        for n in names:
            if _STATE_RANK.get(state, 0) > _STATE_RANK.get(out.get(n, "resident"), 0):
                out[n] = state
    for name, state in overrides.items():
        if name not in members:          # 不是组名 ⇒ 单项条目，无条件优先
            out[name] = state
    return out
