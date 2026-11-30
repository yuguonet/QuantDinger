# -*- coding: utf-8 -*-
"""preselect/domain_builder.py — 域→候选表派生器（纯函数，解耦方案 P1）。

【职责】从「工具名 → PreselectMeta」映射派生预选三表：
  · rows      — (域, 关键词, 候选工具) 三元组行（DATA_DOMAINS 兼容视图）
  · tools_map — 域 → 候选工具元组（首元素=域首选）
  · preferred — 域 → 首选工具

【为什么纯函数】本模块只做数据变形，不 import provider、不碰 model/DB；
输入由唯一装配点（`preselect/__init__._assemble_domain_tables`）注入。
builder 只吃「名字+meta 快照」，反向 import provider 即破纯函数红线
（方案 §3.5，弱点评 1）。

【派生即免疫】候选名来自 meta（注册期只收已注册工具的声明）⇒
"补位补出不存在的名字"结构上不可能发生（方案 §3.4）。

排序契约（⚠ 对拍逐字不变的根基）：域内候选按 (序位, 名字) 升序——
序位=工具在 `PreselectMeta.domains` 里声明的域内序位，同域唯一；
重复序位时按名字兜底排序（说明登记手滑，smoke 有结构校验报警）。

作者: QuantDinger / 解耦方案 P1 / 2026-11-28
"""
from __future__ import annotations

from typing import Dict, List, Mapping, Sequence, Tuple

__all__ = ["build_domain_tables"]
# （`derive_rows` 不导出：仅 build_domain_tables 内部用——2026-11-29 复查
#   清理"零消费方白写导出面"，同 shrink_catalog 式批评的病。）


def build_domain_tables(
    meta_by_name: Mapping[str, object],
    domain_keywords: Sequence[Tuple[str, Tuple[str, ...]]],
) -> Tuple[List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]],
           Dict[str, Tuple[str, ...]], Dict[str, str]]:
    """派生 (rows, tools_map, preferred)。meta_by_name 为空 ⇒ 三表全空。"""
    # 域 → [(序位, 工具名)]
    buckets: Dict[str, List[Tuple[int, str]]] = {}
    for name, meta in (meta_by_name or {}).items():
        for dom, rank in getattr(meta, "domains", ()) or ():
            buckets.setdefault(dom, []).append((rank, name))

    tools_map: Dict[str, Tuple[str, ...]] = {
        dom: tuple(n for _r, n in sorted(pairs))
        for dom, pairs in buckets.items()
    }
    preferred: Dict[str, str] = {
        dom: names[0] for dom, names in tools_map.items() if names
    }
    rows = derive_rows(domain_keywords, tools_map)
    return rows, tools_map, preferred


def derive_rows(
    domain_keywords: Sequence[Tuple[str, Tuple[str, ...]]],
    tools_map: Mapping[str, Tuple[str, ...]],
) -> List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]]:
    """组合 (域, 关键词, 候选) 视图：域顺序跟词典走，词典外的域（有 meta 无
    词表）追加在后——宁可出现无词域（不命中、不伤害），不丢候选登记。"""
    rows: List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = [
        (dom, kws, tools_map.get(dom, ()))
        for dom, kws in (domain_keywords or ())
    ]
    seen = {dom for dom, _kws in (domain_keywords or ())}
    for dom in sorted(tools_map):
        if dom not in seen:
            rows.append((dom, (), tools_map[dom]))
    return rows
