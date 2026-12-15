# -*- coding: utf-8 -*-
"""组合根 wiring —— pack 消费装配的**显式函数表**（P2-12③，2026-12-15）。

拔插对拍的常量基线：pack 消费的装配逻辑集中在**一张显式函数表**——不做 DI 容器
（路线图硬约束：不建通用 DI/指标平台）。换域 = 复制 pack 目录 + 改 BINDINGS 一处
（表项名→新 pack），装配代码零改动。

表形态（PACK_BINDINGS[pack_name][kind] = {"impl": module.func, "owner": ...}）：
  · impl —— 装配实现（本 pack 模块路径 + 钩子函数）；
  · owner —— 责任声明（"装配层"只留编排，领域判据住 pack）。
"""
from __future__ import annotations

PACK_BINDINGS: dict = {
    "finance": {
        "p_up":         {"impl": "app.agent.domain_packs.finance.context_blocks:_pup_inject_block",
                         "owner": "pack（取数+同条件命中率）"},
        "market_rules":  {"impl": "app.agent.domain_packs.finance.context_blocks:_market_rules_block",
                         "owner": "pack（制度宪法层 md）"},
        "today_facts":  {"impl": "app.agent.domain_packs.finance.context_blocks:_market_today_facts_block",
                         "owner": "pack（今日事实层）"},
        "discipline":   {"impl": "app.agent.domain_packs.finance.context_blocks:_finance_discipline_block",
                         "owner": "pack（域纪律 md）"},
        "scan_targets": {"impl": "app.agent.domain_packs.finance.capability_scan",
                         "owner": "pack（能力扫描清单）"},
        "extractors":   {"impl": "app.agent.domain_packs.finance.extractors",
                        "owner": "pack（词表+代码抽取）"},
        "adapter":      {"impl": "app.agent.chain.adapter",
                        "owner": "核心（领域适配器协议）+ pack（finance 默认回退）"},
        "vocab":        {"impl": "app.agent.domain_packs.finance.vocab",
                         "owner": "pack（词汇声明：lhb 让位判定）"},
    },
}


def resolve(kind: str, pack: str = "finance") -> str:
    """装配查找：pack + kind → impl 路径（显式表，换 pack 零改动装配代码）。

    找不到 → raise KeyError（装配错了显式 FAIL，不静默——拔插对拍的判据）。
    """
    try:
        return PACK_BINDINGS[pack][kind]["impl"]
    except KeyError:
        raise KeyError(f"无装配绑定：pack={pack} kind={kind}——拔插对拍表缺项")
