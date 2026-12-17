# -*- coding: utf-8 -*-
"""分时族一次性分析（2026-12-12）。

把「分时结构」与「多周期方向」合并为一个入口，一次返回两份结果：
- structure：VWAP（含逐分钟曲线）/ 开盘区间 / 分时均线（含逐分钟曲线）
- multiframe：日线+15m+5m 方向与大盘相对强弱

两者共用同一份当日 1m 数据（multiframe 另需日线定势）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Union

from .._provider import ToolResult
from ...log import logger
from ._analysis_utils import _truncated_codes


@_truncated_codes(limit=12)
def stock_intraday_analysis(codes: str, date: str = "", or_minutes: int = 15,
                            ma_windows: str = "5,20,60") -> Union[dict, ToolResult]:
    """个股分时族一次性分析：分时结构（VWAP/区间/均线）+ 多周期方向，两份同给。

    个股专用（指数分时用 get_index_quote(scope="minute") 或市场工具）；
    结果全量落盘、上下文只读窗口；不做买卖建议。

    Args:
        codes: 股票代码，多股逗号分隔（≤12）
        date: 交易日 YYYY-MM-DD，默认今天
        or_minutes: 开盘区间长度（分钟），5/10/15/30，默认 15
        ma_windows: 分时均线窗口，逗号分隔，默认 "5,20,60"
    """
    # 延迟导入：避免扫描期触发 intraday_tools ↔ multiframe_tools 的链式导入
    from .intraday_tools import _get_intraday_structure
    from .multiframe_tools import _get_multiframe_direction

    try:
        s = _get_intraday_structure(codes, date, or_minutes, ma_windows)
    except Exception as e:
        logger.warning("[stock_intraday_analysis] structure 失败: %s", e)
        s = {"error": f"{type(e).__name__}: {e}"}
    try:
        m = _get_multiframe_direction(codes, date)
    except Exception as e:
        logger.warning("[stock_intraday_analysis] multiframe 失败: %s", e)
        m = {"error": f"{type(e).__name__}: {e}"}

    data: Dict[str, Any] = {}
    for src, key in ((s, "structure"), (m, "multiframe")):
        if isinstance(src, ToolResult) or not isinstance(src, dict):
            continue
        for code, rec in (src.get("data") or {}).items():
            data.setdefault(code, {})[key] = rec

    if not data:
        return ToolResult(success=False, error="分时族两份结果均不可用",
                          metadata={"retriable": True})
    return {
        "count": len(data),
        "data": data,
        "error": None,
        "meta": {
            "api_name": "stk_mins",
            "params": {"codes": codes, "date": date or "",
                       "or_minutes": or_minutes, "ma_windows": str(ma_windows)},
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "note": "structure 与 multiframe 共享当日 1m 数据；两份口径各自独立，不可混算",
        },
    }