# -*- coding: utf-8 -*-
"""工具预选子系统 —— 决定"这一轮模型看到哪些按需工具"。

## 为什么它**不在** `tools/` 目录下

`tools/` 是**工具自发现目录**：`ToolProvider` 会扫它（含子目录）把"公开 +
有 docstring"的函数注册成模型可调工具。而本包里的东西**恰恰不是工具**——
它们是决定工具面的**管线**：词典、倒排索引、目录生成、plan 解析、确定性 lint、
共现权重、观测计数器。

此前它们住在 `tools/` 下，靠模块级 `_NOT_TOOLS` 名单"声明自己不该被注册"。
那是把结构问题当成配置问题治：名单要手工同步，忘了就**静默**多一份必注入
schema（token 回升），且模型真可能去调它——`plan_stats.reset` 就漏在
名单外，等于把"清空观测计数器"开放给了模型（2026-10-13 P9 实测）。

⇒ 移出扫描目录后，名单机制对这三者整体作废：**它们根本不会被扫到**。

## 包内分工

    tool_plan.py  管线主体：域词典 / 倒排索引 / 目录 / 提示词 / 解析 / lint
    plan_cooc.py  共现权重（周级离线攒"任务→实际调用工具"，只改目录呈现顺序）
    plan_stats.py 观测计数器（空工具面占比，用数据决定要不要救，不猜）

## 调用面

调用方写成 `from .plan import lint_selection` 即可，不再依赖内部文件划分。
"""
from __future__ import annotations

from .tool_plan import (
    DATA_DOMAINS, DATA_DOMAIN_TOOLS, MIN_FACE,
    PLAN_PROMPT, PLAN_SYSTEM,
    LintReport, apply_lint, build_catalog, build_catalog_grouped,
    build_plan_messages, build_tool_index,
    check_domain_dict, detect_domains, fallback_domain_tools,
    get_tool_index, index_candidates,
    lint_selection, names_in_text, parse_plan, parse_tool_names,
    single_target_anchor,
    #  目录预过滤（shrink_catalog 写好两年无人调，接线时补公开导出）
    shrink_catalog, _plan_catalog_limit, single_target_default_tools,
    #  可选域清单（唯一事实源 = 域卡片注册表；日志/提示词共用同一口径）
    _plan_domain_names,
    #  F14（E3）：O-14 分级触发改判 schema 总字符数
    schema_chars_of, _preselect_tier_chars, tier_catalog_enabled,
    #  skill 进预选（技能目录 / skill 字段解析 / 两个 env 旋钮）
    build_skill_catalog, parse_skill_field,
    _preselect_skill_on, _preselect_skill_tools_max, _SKILL_LINE,
    #  阶段3 Top-K 渐进披露（§5/§14.1/§14.2/§14.4/§15.2）
    build_skill_catalog_topk, _preselect_skill_topk,
    plan_catalog_chars, _PLAN_FIXED_CHARS,
    # 预选补充域中文标签（自 qd_plan 迁入：域词汇表属预选知识）
    PRESELECT_DOMAIN_CN, preselect_additions,
)
from .plan_cooc import (
    build_weights, build_and_save_weights, get_weights, heldout_recall, load_pairs,
    load_pairs_from_db, load_weights, rank_candidates,
    record_pairs_path, save_weights, weights_path,
    # F23：held-out 双口径评估（口径单一真源）
    eval_heldout,
)
from .plan_stats import (
    empty_rate, pairs_path, record_empty_face,
    record_selected, record_task_calls, report, reset,
    # F23：观测快照落盘 + 跨重启聚合（O-7）
    stats_path, snapshot, load_snapshots, aggregate_snapshots,
)
from .tool_groups import (
    GROUP_DESC, expand_overrides, group_members,
)

__all__ = [
    # 管线主体
    "DATA_DOMAINS", "DATA_DOMAIN_TOOLS", "MIN_FACE",
    "PLAN_PROMPT", "PLAN_SYSTEM",
    "LintReport", "apply_lint", "build_catalog", "build_catalog_grouped",
    "build_plan_messages", "build_tool_index",
    "check_domain_dict", "detect_domains", "fallback_domain_tools",
    "get_tool_index", "index_candidates",
    "lint_selection", "names_in_text", "parse_plan", "parse_tool_names",
    "single_target_anchor",
    # 目录预过滤（接线）
    "shrink_catalog", "_plan_catalog_limit", "single_target_default_tools",
    # 可选域清单（唯一事实源 = 域卡片注册表）
    "_plan_domain_names",
    # O-14 分级触发（F14/E3：改判 schema 总字符数）
    "schema_chars_of", "_preselect_tier_chars", "tier_catalog_enabled",
    # skill 进预选
    "build_skill_catalog", "parse_skill_field",
    "_preselect_skill_on", "_preselect_skill_tools_max", "_SKILL_LINE",
    # Top-K 渐进披露（阶段3）
    "build_skill_catalog_topk", "_preselect_skill_topk",
    "plan_catalog_chars", "_PLAN_FIXED_CHARS",
    # 预选补充域中文标签（迁入）
    "PRESELECT_DOMAIN_CN", "preselect_additions",
    # 组注册表（T7 group 单位唯一事实源）
    "GROUP_DESC", "expand_overrides", "group_members",
    # 共现权重
    "build_weights", "build_and_save_weights", "get_weights", "heldout_recall", "load_pairs",
    "load_pairs_from_db", "load_weights", "rank_candidates",
    "record_pairs_path", "save_weights", "weights_path",
    # F23：held-out 双口径评估（口径单一真源）
    "eval_heldout",
    # 观测计数器
    "empty_rate", "pairs_path", "record_empty_face",
    "record_selected",
    "record_task_calls", "report", "reset",
    # F23：观测快照落盘 + 跨重启聚合（O-7）
    "stats_path", "snapshot", "load_snapshots", "aggregate_snapshots",
]


# 装配（唯一装配点）
# 域→候选表从工具注册表派生（一级域化）：tool_domain_map 来自
# provider.get_domain()（域名 = tools/<子目录> 目录名），域从目录派生不靠词表。
# fail-open：装配失败只告警，表为空 ⇒ 预选整体退化为 search_tools 老路，
# 绝不因预选装配阻断包导入/丢工具。
def _assemble_domain_tables() -> None:
    try:
        from . import tool_plan as _tp
        from . import tool_groups as _tg
        from ..tools._provider import ToolProvider as _TP
        provider = _TP.get_or_build()
        tool_domain_map = {n: provider.get_domain(n) for n in provider.get_functions()}
        # BaseTool 域工具不在 provider 的函数扫描面（类经 extra_tool_classes DI 装配）：
        # 按类 `.domain` 补进域表，否则 code 域在组展开/域兜底/组描述三条通道里缺席，
        # 只能继续靠 `coding` 私有组特判（2026-12-18 删除特判的前提）。
        try:
            from ..tools._discovery import discover_all_tool_classes
            # 主框架不写域名：扫全部 BaseTool，按类自带的 `.domain` 补进域表；
            # common 是常驻公共层，不属于任何业务域，故排除。
            for _name, _cls in discover_all_tool_classes().items():
                _dom = str(getattr(_cls, "domain", "") or "")
                if _dom and _dom != "common":
                    tool_domain_map.setdefault(_name, _dom)
        except Exception:  # noqa: BLE001 —— 域补充失败不阻断主装配（fail-open）
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "[preselect] 域工具类补充失败（fail-open，仅函数工具进域表）", exc_info=True)
        _tp.init_domain_tables(tool_domain_map)
        #  约束清理：域中文标签唯一事实源 = tools/<域>/__init__ docstring
        # （约束第 5 条：拔插 + 扫描+docstring）；同一批装配，避免消费方读到空标签。
        _tp.init_domain_labels()
        _tg.init_group_desc()
    except Exception:  # noqa: BLE001 —— fail-open 是合同，不是疏漏
        import logging as _logging
        _logging.getLogger(__name__).exception(
            "[preselect] 域候选表装配失败（fail-open：空表，预选退化为 search_tools 老路）")


_assemble_domain_tables()
