# -*- coding: utf-8 -*-
"""api.py —— agent 对外稳定 facade（P3-1，2026-12-14）。

背景：外部代码（app/routes/stock_screener_api.py、app/market_cn/post_pipeline.py、
app/__init__.py）曾**直调 agent 内部**（`app.agent.tools.finance.screener_tools` /
`app.agent.chain.evaluator`）——违反约束#1「外部不应直接依赖 agent 内部实现」。
facade 收敛外部入口为稳定面；**旧路径保留 re-export**（不删不改签名），
存量调用零破坏；新代码一律走本 facade。

存量外部依赖清单（facade 覆盖）：
  · screener_tools.search_stocks      —— routes/stock_screener_api.py ×3
  · screener_tools.get_screener_presets —— 同上
  · evaluator.dispatch_eval_once     —— market_cn/post_pipeline.py
  · evaluator.start_eval_worker      —— app/__init__.py 启动点

未来如需扩展 facade 面（complete/search_stocks/…），在此追加 re-export 即可。
"""
from __future__ import annotations

from .chain.evaluator import (
    dispatch_eval_once,
    start_eval_worker,
    auto_evaluate,
)
from .tools.finance.screener_tools import (
    search_stocks,
    get_screener_presets,
)

__all__ = [
    "dispatch_eval_once",
    "start_eval_worker",
    "auto_evaluate",
    "search_stocks",
    "get_screener_presets",
]
