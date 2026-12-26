# -*- coding: utf-8 -*-
"""finance 域 outcome 扩展字段键（B4 2026-12-26 自 chain/evaluation_store 迁入）。

这些字段是金融域 outcome 语义，原 `_FINANCE_ONLY_KEYS` 常量住在 `chain/` 框架层
（违反反领域耦合）；迁到 pack 后由 `domain_packs/wiring.py` 的
`PACK_BINDINGS["finance"]["outcome_extra_keys"]` 声明，`evaluation_store` 经
`wiring.outcome_extra_keys()` 通用遍历取用（不再写域名/领域字段名）。
"""
from __future__ import annotations

OUTCOME_EXTRA_KEYS = (
    "entry_fill", "exit_fill", "net_return",
    "benchmark_return", "excess_return", "max_drawdown",
)