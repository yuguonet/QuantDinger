# -*- coding: utf-8 -*-
"""域工具表装配 —— "这一轮模型能看到哪些域工具/组"的运行表。

## 为什么它**不在** `tools/` 目录下

`tools/` 是**工具自发现目录**：`ToolProvider` 会扫它（含子目录）把"公开 +
有 docstring"的函数注册成模型可调工具。而本包里的东西**恰恰不是工具**——
它们是决定工具面的**表**：域→工具、域→中文标签、组→成员、技能目录。

此前它们住在 `tools/` 下，靠模块级 `_NOT_TOOLS` 名单"声明自己不该被注册"。
那是把结构问题当成配置问题治：名单要手工同步，忘了就**静默**多一份必注入
schema（token 回升），且模型真可能去调它。移出扫描目录后名单机制整体作废。

## 包内分工

    domain_state.py  域表（DATA_DOMAIN_TOOLS / DOMAIN_LABELS）+ 装配
    tool_groups.py   组注册表（组成员从域表派生；expand_overrides）
    catalog.py       技能目录呈现（build_skill_catalog）

## 调用面

调用方写成 `from .plan import group_members` 即可，不再依赖内部文件划分。
"""
from __future__ import annotations

from .domain_state import (
    DATA_DOMAIN_TOOLS, DOMAIN_LABELS, data_domain_tools,
    init_domain_labels, init_domain_tables,
)
from .tool_groups import (
    GROUP_DESC, expand_overrides, group_members, init_group_desc,
)
from .catalog import _preselect_skill_tools_max, build_skill_catalog

__all__ = [
    # 域表
    "DATA_DOMAIN_TOOLS", "DOMAIN_LABELS", "data_domain_tools",
    "init_domain_tables", "init_domain_labels",
    # 组注册表（T7 group 单位唯一事实源）
    "GROUP_DESC", "expand_overrides", "group_members", "init_group_desc",
    # 技能目录（声明工具补位与目录同源）
    "build_skill_catalog", "_preselect_skill_tools_max",
]


# 装配（唯一装配点）
# 域→候选表从工具注册表派生（一级域化）：tool_domain_map 来自
# provider.get_domain()（域名 = tools/<子目录> 目录名），域从目录派生不靠词表。
# fail-open：装配失败只告警，表为空 ⇒ 组展开为空，绝不因装配阻断包导入/丢工具。
def _assemble_domain_tables() -> None:
    try:
        from . import tool_groups as _tg
        from ..tools._provider import ToolProvider as _TP
        provider = _TP.get_or_build()
        tool_domain_map = {n: provider.get_domain(n) for n in provider.get_functions()}
        # BaseTool 域工具不在 provider 的函数扫描面（类经 extra_tool_classes DI 装配）：
        # 按类 `.domain` 补进域表，否则 code 域在组展开/组描述两条通道里缺席，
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
                "[domain-tables] 域工具类补充失败（fail-open，仅函数工具进域表）", exc_info=True)
        init_domain_tables(tool_domain_map)
        # 约束清理：域中文标签唯一事实源 = tools/<域>/__init__ docstring
        # （约束第 5 条：拔插 + 扫描+docstring）；同一批装配，避免消费方读到空标签。
        init_domain_labels()
        _tg.init_group_desc()
    except Exception:  # noqa: BLE001 —— fail-open 是合同，不是疏漏
        import logging as _logging
        _logging.getLogger(__name__).exception(
            "[domain-tables] 域候选表装配失败（fail-open：空表，组展开退化为无域）")


_assemble_domain_tables()