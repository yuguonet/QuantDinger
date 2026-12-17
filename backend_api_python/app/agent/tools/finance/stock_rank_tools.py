# -*- coding: utf-8 -*-
"""
Stock Rank Tools — 当日个股榜单（人气榜/涨跌停池/龙虎榜，单入口 stock_rank）。

数据源：market_cn.dragon_limit（HTTP优先 + AkShare兜底，已有多源容灾）
"""
from __future__ import annotations
from typing import Literal, Union
from .._provider import ToolResult
import json

from ...log import logger
from typing import Any, Dict, List
from ...utils.md_format import _batch_execute, _to_md

# tushare 名: top_list / top_inst
def _dragon_tiger(codes: str = "", date: str = "", days: int = 30,
                     detail: bool = False) -> Union[dict, ToolResult]:
    """龙虎榜：返回上榜股票的买卖金额、上榜原因（涨幅/跌幅/换手异常等）、日期。
    codes 为空时返回全市场龙虎榜；非空时返回该股票的历史龙虎榜记录；
    detail=True 时展开席位明细。

    Args:
        codes: 逗号分隔的股票代码（可选，空=全市场），如 "600519" 或 "600519,000001"
        date: 查询日期 YYYY-MM-DD，默认最近交易日
        days: 回溯天数，默认30
        detail: 是否展开席位/机构明细（仅单股模式生效；全市场模式忽略）

    """
    def _one(stock_code: str) -> dict:
        from datetime import datetime, timedelta
        from app.market_cn.dragon_limit import get_dragon_tiger as _get

        if stock_code and stock_code.strip():
            if not date:
                from ._analysis_utils import default_data_day
                _date = default_data_day()
            else:
                _date = date
            start_date = (datetime.now() - timedelta(days=max(1, min(days, 365)))).strftime("%Y-%m-%d")
            all_data = _get(start_date, _date)
            code = stock_code.strip().replace(".", "").upper()
            data = [r for r in all_data if str(r.get("stock_code", "")).replace(".", "").upper() == code
                    or stock_code.strip() in str(r.get("code", ""))]
            return {"stock_code": stock_code, "days": days, "count": len(data),
                    "records": data, "source": "market_cn.dragon_limit", "as_of": _date}
        else:
            if not date:
                _date = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
            else:
                _date = date
            data = _get(_date, _date)
            return {"date": _date, "days": 1, "count": len(data), "stocks": data,
                    "source": "market_cn.dragon_limit"}

    # codes 为空时走全市场逻辑（不经过批量）；detail 仅单股模式生效
    if not codes or not codes.strip():
        return _one("")

    code_list = [c.strip() for c in codes.split(",") if c.strip()][:20]
    if not code_list:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    base = _batch_execute(_one, code_list)
    if isinstance(base, dict):
        base.setdefault("source", "market_cn.dragon_limit")
    if not detail:
        return base

    # detail=True：逐股追加 seats/institution（委托 _get_dragon_tiger_detail 实现，
    # 不自算第三份；单股等价性 = 原工具单股返回的 seats/institution 子集）
    from .signal_tools import _get_dragon_tiger_detail as _detail
    data = base.get("data") if isinstance(base, dict) else None
    if not isinstance(data, dict):
        return base
    for code in code_list:
        row = data.get(code)
        if not isinstance(row, dict) or "error" in row:
            continue
        records = row.get("records")
        if not isinstance(records, list) or not records:
            row["detail_error"] = "无可核验的上榜日期，已跳过席位明细"
            continue
        record_date = str(records[0].get("date") or records[0].get("TRADE_DATE") or "")[:10]
        if not record_date:
            row["detail_error"] = "上榜记录缺少日期，已跳过席位明细"
            continue
        try:
            d = _detail(code, look_back_days=max(1, min(days, 365)))
            # 形状容错：单股扁平 {seats,...} 或批量信封 {data:{code:{seats,...}}}
            # （⚠️ 勿用 "error" 键猜形态——_batch_execute 恒带 error:None，会误判）
            src = None
            if isinstance(d, dict):
                if "seats" in d or "institution" in d:
                    src = d
                elif isinstance(d.get("data"), dict) and d["data"]:
                    src = d["data"].get(code) or next(iter(d["data"].values()))
            if isinstance(src, dict):
                detail_date = str(src.get("detail_date") or "")[:10]
                if detail_date != record_date:
                    row["detail_error"] = (
                        f"席位明细日期与上榜记录不一致（{detail_date or '未知'} vs "
                        f"{record_date}），已跳过席位明细"
                    )
                    continue
                for k in ("seats", "institution"):
                    if k in src:
                        row[k] = src[k]
                row["detail_date"] = detail_date
            else:
                row["detail_error"] = (d.get("error") if isinstance(d, dict) else None) or "明细获取失败"
        except Exception as e:  # 明细拉取失败不拖垮主结果，但显式标注（不静默）
            row["detail_error"] = str(e)
    return base

def _hot_rank(top_n: int = 0) -> dict:
    """人气榜：返回当日市场关注度最高的股票排名及热度分数。

    Args:
        top_n: 返回前N名；0（默认）=全量（数据源给多少给多少），正数才截断

    """
    from app.market_cn import dragon_limit as _dl
    n = int(top_n or 0)
    data = _dl.get_hot_rank() or []
    if not data:
        # 缓存未热（子进程/手工调用）→ 现拉一次，与 get_zt_pool 同型修法；
        # 失败 fail-open 返回空并标注，不静默当成"今日无人气榜"。
        try:
            _dl.refresh_hot_rank()
            data = _dl.get_hot_rank() or []
        except Exception as e:
            logger.warning("[_hot_rank] 缓存未热且现拉失败: %s", e)
    rows = data[:n] if n > 0 else data
    return {"count": len(rows), "stocks": rows, "total": len(data),
            "source": "market_cn.dragon_limit"}
def _limit_pool(date: str = "", pool_type: Literal["zt", "dt", "broken", "all"] = "zt",
                   min_continuous_days: int = 0) -> dict:
    """涨跌停池：返回当日涨停/跌停/炸板股票列表，含封板时间、连板天数。

    Args:
        date: 交易日期 YYYY-MM-DD，默认今天
        pool_type: zt=涨停池, dt=跌停池, broken=炸板池, all=全部（非法值返回 success=False + error，不静默）
        min_continuous_days: 仅 zt 有效，最少连板天数，0=全部

    """
    # 参数校验前置（先于数据源 import）：非法枚举显式报错，避免"静默只回 {date}、
    # 模型以为拿到了"——历史 bug：planner 写 pool_type="limit_up" 时拿到空却当成功。
    _VALID_POOL_TYPES = ("zt", "dt", "broken", "all")
    pool_type = (pool_type or "zt").strip().lower()
    if pool_type not in _VALID_POOL_TYPES:
        return {
            "success": False,
            "error": f"pool_type 非法值 '{pool_type}'；合法值: "
                     "zt(涨停)/dt(跌停)/broken(炸板)/all(全部)",
            "valid_values": list(_VALID_POOL_TYPES),
        }

    from app.data_sources.cn_stock_ext import limit_pool as _lpool  # 与 market-screener 同一涨跌停源（单一真源；dragon_limit 的 zt 实测 581 行 change=0 是坏源）

    if not date:
        from ._analysis_utils import default_data_day
        date = default_data_day()

    result: Dict[str, Any] = {"date": date, "source": "cn_stock_ext.limit_pool"}
    notes = result.setdefault("notes", [])

    def _pool(kind: str, label: str):
        # 源纪律：limit_pool 失败抛错、[] = 该日确无票。失败置 None(未获取)+notes，绝不静默当 0。
        try:
            return _lpool(kind, trade_date=date)
        except Exception as e:
            notes.append(f"{label}取数失败: {type(e).__name__}: {e}")
            return None

    if pool_type in ("zt", "all"):
        zt = _pool("limit_up_pool", "涨停池")
        if zt is not None and min_continuous_days > 0:
            zt = [r for r in zt if int(r.get("continuous_zt_days", 0) or 0) >= min_continuous_days]
        result["zt"] = {"count": (len(zt) if zt is not None else None), "stocks": zt or []}

    if pool_type in ("dt", "all"):
        dt = _pool("limit_down_pool", "跌停池")
        result["dt"] = {"count": (len(dt) if dt is not None else None), "stocks": dt or []}

    if pool_type in ("broken", "all"):
        broken = _pool("broken_board_pool", "炸板池")
        result["broken"] = {"count": (len(broken) if broken is not None else None), "stocks": broken or []}

    # 炸板率由工具一次算好（2026-12-14）：broken/(zt+broken)*100，供上层/报告直接引用，
    # 不让模型/下游各自重算（各自算口径必漂）。涨停缺失或为 0 时分母不完整 ⇒ None(未知)，
    # 绝不用 max(1,…) 出 100% 假值（对齐 market-screener 口径）。
    _ztn = (result.get("zt") or {}).get("count")
    _dtn = (result.get("dt") or {}).get("count")
    _bn = (result.get("broken") or {}).get("count")
    result["counts"] = {"zt": _ztn, "dt": _dtn, "broken": _bn}
    if _ztn is not None and _bn is not None and _ztn > 0:
        result["broken_rate"] = round(_bn / (_ztn + _bn) * 100, 1)
    else:
        result["broken_rate"] = None
        if _ztn == 0 and (_bn or 0) > 0:
            result.setdefault("notes", []).append(
                "炸板率未计算：涨停池为 0（疑似源未产出，非真实零涨停），分母不完整")

    return result


def stock_rank(view: Literal["hot", "limit", "dragon_tiger"] = "hot",
               date: str = "") -> Union[dict, ToolResult]:
    """当日个股榜单（**全量口径**，只给事实）：
    dimension: lhb
    view=hot 人气榜；limit 涨停/跌停/炸板池（**三池全部返回，各带数量统计 count**）；
    dragon_tiger 当日全市场龙虎榜。不做个股技术面/资金面分析。

    Args:
        view: hot=人气榜 | limit=涨跌停池(zt/dt/broken 全量) | dragon_tiger=龙虎榜(当日全市场)
        date: 交易日 YYYY-MM-DD，默认今天
    """
    if view == "hot":
        return _hot_rank()                                   # 全量
    if view == "limit":
        out = _limit_pool(date=date, pool_type="all", min_continuous_days=0)  # 三池全量
        if isinstance(out, dict):
            out.setdefault("as_of", out.get("date"))
            out.setdefault("note", "涨停/跌停/炸板三池全量口径，各带 count；凌晨/非交易日源可能为空（count=0 即未产出）")
        return out
    if view == "dragon_tiger":
        return _dragon_tiger(codes="", date=date)            # 当日全市场
    return ToolResult(success=False,
                      error=f"view 必须是 hot|limit|dragon_tiger: {view!r}",
                      metadata={"retriable": False})
