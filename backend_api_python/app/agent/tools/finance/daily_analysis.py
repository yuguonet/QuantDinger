# -*- coding: utf-8 -*-
"""日线族一次性分析（2026-12-11 样板）。

## 为什么合并

technical / bull_bear / pattern / chart / stats / chip 六个分析都取同一条 1D K 线
（120/30/10 根），原来各取一次 = 同一份底层数据被拉 5~6 次。
本工具用 `kline_scope()` **一次取数、六份复用**，一次返回全部分析结果。

## 设计要点

- **无 mode 参数**：六份全给，调用方从结果里自行取用（落盘承载、上下文只读窗口）。
- **不改旧工具**：六个旧工具保持原接口，本工具是"要全量"时的新入口。
- **不引全局缓存**：复用只在本次调用内（`kline_scope`），退出即释放，不改变作用域外行为。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Union

from .._provider import ToolResult
from ...log import logger

from ._analysis_utils import kline_scope, _truncated_codes


def _norm(v):
    """子分析可能返回 ToolResult，嵌在 dict 里前转成可序列化形态。"""
    if isinstance(v, ToolResult):
        return {"error": getattr(v, "error", "unknown"), "success": False}
    return v


def _one(fn, code, *args, **kwargs):
    try:
        return _norm(fn(code, *args, **kwargs))
    except Exception as e:
        logger.warning("[stock_daily_analysis] %s 子分析失败: %s", getattr(fn, "__name__", fn), e)
        return {"error": f"{type(e).__name__}: {e}"}


@_truncated_codes(limit=12)
def stock_daily_analysis(codes: str, days: int = 120) -> Union[dict, ToolResult]:
    """日线族一次性分析：一次取数输出技术面/多空/形态/图形/统计/筹码六份结果。
    dimension: tech,chip

    个股专用（指数日 K 用 get_kline(kind="index")）。无 mode：六份全给，调用方自行取用；
    结果全量落盘、上下文只读窗口，需要明细时回读 full_path。

    Args:
        codes: 股票代码，多股逗号分隔（≤12）
        days: 日线回溯根数，默认 120（各分析按需切片，复用同一份）
    """
    code_list = [c.strip() for c in (codes or "").split(",") if c.strip()][:12]
    if not code_list:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    # 延迟导入：避免扫描期触发 analysis_tools ↔ data_tools 的链式导入（会丢工具注册）
    from .analysis_tools import _analyze_chart_patterns, _analyze_pattern, _get_price_stats
    from .bull_bear_research import _bull_bear_research
    from .chip_distribution import _get_chip_distribution
    from .technical_analysis import _technical_analysis

    try:
        days = int(days or 120)
    except (TypeError, ValueError):
        days = 120
    days = min(max(days, 10), 250)

    data: Dict[str, Any] = {}
    for code in code_list:
        # 一次调用内复用同一份日线：6 个子分析不再各拉一次
        with kline_scope():
            data[code] = {
                "technical": _one(_technical_analysis, code),
                "bull_bear": _one(_bull_bear_research, code),
                "pattern": _one(_analyze_pattern, code),
                "chart": _one(_analyze_chart_patterns, code),
                "stats": _one(_get_price_stats, code, days),
                "chip": _one(_get_chip_distribution, code),
            }
    return {
        "count": len(data),
        "data": data,
        "error": None,
        "meta": {
            "api_name": "daily",
            "params": {"codes": codes, "days": days},
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "note": "6 份分析共享同一份日线（kline_scope 调用内复用）；"
                    "各口径以子结构自带说明为准，tech6 与 bb5 评分不可互比",
        },
    }
