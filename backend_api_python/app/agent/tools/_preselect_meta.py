# -*- coding: utf-8 -*-
"""tools/_preselect_meta.py — 预选元数据类型（解耦方案 P1，2026-11-28）。

工具模块在**自己的文件里**声明 `PRESELECT_META: Dict[str, PreselectMeta]`，
注册期由 `ToolProvider._register_module_functions` 顺带收集（见 _provider）。
域→候选表由 `preselect/domain_builder` 从注册表派生——**工具名只住工具自己的
文件**，中央词典不再记名字（方案全文见 `app/agent/工具面预选解耦方案_20261128.md`）。

⚠ 本模块是叶子：只放数据类型，禁止 import 任何内部模块（会被 tools 全量导入）。

易错点：
  · `domains` 的序位是**域内候选顺序**（0=该域首选，lint R1 补位取它），
    不是重要性全局排序；同一工具在不同域序位可以不同
    （如 technical_analysis 在 trend 是 0、在 kline 是 2）。
  · 序位在同一域内必须唯一（构建期按 (序位, 名字) 排序，重复序位会按名字
    兜底排序——但那说明登记时手滑，smoke 有结构校验）。
【P2 字段定案（2026-11-28）】初稿的 `fast_route` / `single_target` 两个字段
**不下放工具级**——实证它们是域级路由策略（`_FAST_ROUTE_DOMAINS` /
`_SINGLE_STOCK_DOMAINS`，域是稳定知识），工具级只会变成另一份要同步的名单。
新增三个指数治理标记（对应原 `_FAST_ROUTE_INDEX_ONLY` / `_INDEX_ONLY_TOOLS`
/ guard 写死的 `"technical_analysis"`）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple

__all__ = ["PreselectMeta"]


@dataclass(frozen=True)
class PreselectMeta:
    """单个工具的预选声明（纯数据，随工具定义同文件登记）。

    Attributes:
        domains: ((域, 域内候选序位), ...)。0=该域首选；序位=域内候选顺序。
            可为空（非取数工具如 run_skill 只参与指数路由）。
        index_only: 纯指数/ETF 专用行情工具 ⇒ 单标的快路径剔除（防 "600519 现价"
            白挂指数 schema）。旧 _FAST_ROUTE_INDEX_ONLY。
        index_route: 指数语境路由序（-1=不参与；0..N=插入退现顺序）。旧
            _INDEX_ONLY_TOOLS 的元组位置。
        index_route_front: 路由插入方式：True=候选最前，False=候选末尾。
        stock_only: 个股专用 ⇒ 指数代码出现时剔除（防 000001→平安银行事故）。
            旧 guard 里写死的 `"technical_analysis"`。
    """

    domains: Tuple[Tuple[str, int], ...] = ()
    index_only: bool = False
    index_route: int = -1
    index_route_front: bool = False
    stock_only: bool = False
