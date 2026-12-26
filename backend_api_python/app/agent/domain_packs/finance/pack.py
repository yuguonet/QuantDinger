# -*- coding: utf-8 -*-
"""finance 域 Pack 声明（方案 §1 domain_packs 落地，2026-12-15）。

pack = profile 的 glue 面：adapter（取数）/ context_blocks（注入块，迁后填）/
prompts（域提示词，迁后填）/ backtest_bridge（迁后填）/ extractors（迁后填）。
词表面（抽取/解析词表）在 domain_profiles/finance（已拔插）——pack 引用 profile，
两者不合并（下一轮大重构）。

本 pack 已落：adapter（取数）+ context_blocks（五注入块）+ prompts（两 md）+
backtest_bridge（954 行桥）+ extractors（词表+代码抽取）+ observe_projection（观测
投影）+ query_deliverables（交付物抽取）+ outcome_keys（outcome 扩展字段声明）。
M8（2026-12-26）：零消费者的 vocab / core_order 与 capability_scan.json 已清理。
"""
from __future__ import annotations

PACK = {
    "name": "finance",
    "adapter": "adapter",          # FinanceAdapter（取数，T+N 验证链）
    "context_blocks": "context_blocks",  # 五注入块（pup/facts/rules/discipline/prob）
    "prompts": "prompts",          # 域提示词两两 md（框架 prompts/ 已无金融内容）
    "backtest_bridge": "backtest_bridge",  # agent × 双回测链域桥（954 行）
    "extractors": "extractors",      # 词表+代码抽取（trace_collector 走组合根绑定）
    "outcome_keys": "outcome_keys",  # outcome 扩展字段键（evaluation_store 走组合根）
}
