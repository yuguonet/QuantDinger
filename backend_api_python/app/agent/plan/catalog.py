# -*- coding: utf-8 -*-
"""catalog.py — 技能目录呈现（技能名 + 适用场景 + 声明工具）。

【职责】把 `skills.list_skills()` 压成一行一个技能的目录段，并返回
{技能名: [声明工具]} 映射。零 LLM、纯确定性。

【消费者】
  · `qd_plan.supplement_skill_declared`：按实际注入正文的技能补其声明的工具，
    与目录**同源**（同一份 tmap），不存在"目录写 A、补位按 B"的漂移。
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Tuple

from ..log import logger
from ..tools._provider import _SKILL_DISPATCH_TOOL

__all__ = [
    "_preselect_skill_tools_max", "build_skill_catalog",
]


def _one_line(text: str, limit: int) -> str:
    """描述压成单行：取**首段首行**（docstring 首行 = 写给模型看的短契约）。

    【F8（2026-10-17）】原实现把整段折叠成一行后按 `limit` 硬切（技能目录用 60），
    会把作者写下的首句契约从**中间砍断**。改为**按段落边界截断**：取首段（首个空行
    之前）的首行，行内空白折叠；仅当首行仍超 `limit` 时才截断兜底 —— `limit`
    降为安全上限，不再是主截断口径。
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


#  技能目录行格式（`_SKILL_LINE` 单一口径：目录只此一处渲染）
_SKILL_LINE = "{name} | {desc} | 声明工具: {tools}"

# 执行型技能（frontmatter tools 含 run_skill，Agent 消费面=技能自身 run()）在目录行
# 显式标注，让模型据此「直接走 skill」而非手工展开其内部步骤（否则同一活跑两遍=双流水线）。
_EXEC_SKILL_MARK = "（执行型→只写一次 run_skill 收口，勿展开内部步骤）"


def _fmt_declared_tools(tools: List[str]) -> str:
    """声明工具串（空=未声明）。含 run_skill ⇒ 追加执行型收口标记，只加标记不过滤。"""
    if not tools:
        return "（未声明）"
    s = ",".join(tools)
    if _SKILL_DISPATCH_TOOL in set(tools):
        s += _EXEC_SKILL_MARK
    return s


# 技能段段头（目录契约文案）
_SKILL_CATALOG_HEAD = (
    "【技能候选·选 skill（方法论优先于工具，防不相干技能带偏）】"
    "每行：技能名 | 适用场景 | 不适用 | 声明工具\n"
    "先判「适用场景」是否**正是本任务这一类**：命中且「不适用」不冲突 ⇒ 走模式 S 选它；"
    "若能力有缺口但存在近似可借鉴的参考技能（大方向对、方法可借用补缺口）⇒ 走模式 F（借参考之形、本轮锻造/扩写新技能）；"
    "若技能标了「不适用」正对本任务、或只是沾边、或无任何相关 ⇒ 判无匹配、走模式 G 自己规划。\n"
    "选了某技能后，它「声明工具」里你没点到的会自动补进工具面（按声明顺序，受工具面容量约束），无需重复点名。\n"
    "输出「## 规划元信息」里的 `引用技能：`：命中填技能名，无匹配填「无」（逐字来自本段，禁止编造）。\n"
)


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

    【fail-open】skills 为 None / 取不到 / 无技能 ⇒ ("", {}) ⇒ 整段不出现
    （不是"空目录"，是"没有这一段"）。

    Returns:
        (目录文本, 技能→声明工具映射)。
    """
    if skills is None:
        return "", {}
    try:
        infos = skills.list_skills() or []
    except Exception as e:      # 技能系统不可用 ≠ 补位不可用（fail-open）
        logger.debug("[skill-catalog] 技能目录获取失败(fail-open): %s: %s",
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
    # 才能让标题起新行。
    return _SKILL_CATALOG_HEAD + "\n".join(lines) + "\n\n", tmap