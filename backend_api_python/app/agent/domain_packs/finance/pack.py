# -*- coding: utf-8 -*-
"""finance 域 Pack 声明（方案 §1 domain_packs 落地，2026-12-15）。

pack = profile 的 glue 面：adapter（取数）/ context_blocks（注入块，迁后填）/
prompts（域提示词，迁后填）/ backtest_bridge（迁后填）/ extractors（迁后填）。
词表面（抽取/解析词表）在 domain_profiles/finance（已拔插）——pack 引用 profile，
两者不合并（下一轮大重构）。

本 pack 已落全六件：adapter（取数）+ context_blocks（五注入块）+ prompts（两 md）+ backtest_bridge（954 行桥）+ extractors（词表+代码抽取）+ vocab（让位判定词表声明）。
"""
from __future__ import annotations

PACK = {
    "name": "finance",
    "adapter": "adapter",          # FinanceAdapter（取数，T+N 验证链）
    "context_blocks": "context_blocks",  # 五注入块（pup/facts/rules/discipline/prob）
    "prompts": "prompts",          # 域提示词两两 md（框架 prompts/ 已无金融内容）
    "backtest_bridge": "backtest_bridge",  # agent × 双回测链域桥（954 行）
    "extractors": "extractors",      # 词表+代码抽取（trace_collector 走组合根绑定）
    "vocab": "vocab",                # 词汇声明（让位判定词表，P2-3）
    "core_order": "core_order",      # 核心子集排序 + 单标的十维代表表（A3/A5 迁入）
}
