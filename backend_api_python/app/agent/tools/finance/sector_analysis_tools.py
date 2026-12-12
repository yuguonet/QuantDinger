# -*- coding: utf-8 -*-
"""
Sector Analysis Tools — 桥接 market_cn.china_market 到 agent 工具系统。

所有板块/概念分析统一走 china_market.py（带缓存+自动刷新）。
不直接 import hot_sectors/sector_history 底层模块。
"""
from __future__ import annotations
from typing import Union
from .._base import ToolResult

from ...log import logger
import re
from typing import Any, Dict, List, Literal
from ...utils.md_format import _batch_execute, _to_md

def _to_float(val, default=0.0) -> float:
    """安全转 float，处理 '-' 等异常值。"""
    if val is None:
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default
def _to_int(val, default=0) -> int:
    """安全转 int，处理 '-' 等异常值。"""
    if val is None:
        return default
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return default

# 东财 UA 必须是**完整**的 Chrome UA。截断版（缺 "(KHTML, like Gecko)…"）
# 会被 push2.eastmoney.com 直接掐断连接（RemoteDisconnected，连状态码都不给）——
# 与 market_cn/hot_sectors.py:23-26 的实测结论一致。本文件此前两处都在用截断版，
# 这正是日志里 `Remote end closed connection without response` 的根因。
_EM_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"),
    "Referer": "https://data.eastmoney.com/",
}
def _fetch_em_hot_sectors(board_type: str, limit: int = 0) -> List[Dict[str, Any]]:
    """从东方财富直接获取热门板块排名（带 BK 代码）。"""
    fs_filter = _BOARD_TYPE_MAP.get(board_type)
    if not fs_filter:
        return []
    try:
        import requests
        url = "https://push2.eastmoney.com/api/qt/clist/get"
        headers = _EM_HEADERS
        params = {
            "pn": 1, "pz": limit if limit > 0 else 500, "po": 1, "np": 1, "fltt": 2, "invt": 2,
            "fid": "f3", "fs": fs_filter,
            "fields": "f2,f3,f8,f12,f14,f100,f104,f105,f115,f128",
        }
        resp = requests.get(url, params=params, headers=headers, timeout=15)
        data = resp.json()
        items = (data.get("data") or {}).get("diff") or []
        results = []
        for item in items:
            if not isinstance(item, dict):
                continue
            results.append({
                "code": str(item.get("f12") or ""),
                "name": str(item.get("f14") or ""),
                "change_pct": _to_float(item.get("f3")),
                "limit_up_count": _to_int(item.get("f100")),
                "turnover": _to_float(item.get("f8")),
                "up_count": _to_int(item.get("f104")),
                "down_count": _to_int(item.get("f105")),
                "leading_stock": str(item.get("f128") or ""),
                "leading_stock_pct": _to_float(item.get("f115")),
            })
        return results
    except Exception as e:
        logger.warning("_fetch_em_hot_sectors(%s) 失败: %s", board_type, e)
        return []
def _merge_em_rows(rows: List[Dict[str, Any]], em_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """用东财结果按**板块名**富化主源行：补 BK 代码与涨停家数。

    新浪主源缺这两项（代码是新浪自有编码、`limit_up_count` 恒为 0），而下游
    `_sector_stocks(board_code)` 需要 BK 代码 ⇒ 东财成功时按名对齐补上；
    东财失败则原样返回——**不再**让主结果变成空数组。
    """
    if not em_rows:
        return rows
    by_name = {str(r.get("name") or "").strip(): r for r in em_rows if isinstance(r, dict)}
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        row = dict(row)
        e = by_name.get(str(row.get("name") or "").strip())
        if e:
            if e.get("code"):
                row["code"] = e["code"]                 # 换成 BK 代码，下游可直接用
            if _to_int(e.get("limit_up_count")):
                row["limit_up_count"] = _to_int(e.get("limit_up_count"))
            if e.get("leading_stock"):
                row["leading_stock"] = e["leading_stock"]
        # 新浪字段名是 lead_stock，对外统一成 leading_stock
        row["leading_stock"] = row.get("leading_stock") or row.get("lead_stock", "")
        out.append(row)
    return out


# tushare 名: dc_hot / ths_hot
def _hot_sectors(industry_limit: int = 0, concept_limit: int = 0) -> Union[dict, ToolResult]:
    """实时热门板块：返回行业+概念板块的涨跌幅排名、涨停家数、领涨股。
    主源新浪（东财兜底/富化：补 BK 板块代码与涨停家数），东财不可用不影响主结果。

    Args:
        industry_limit: 行业板块数量；0（默认）=全量（接口能力内），正数才截断
        concept_limit: 概念板块数量；0（默认）=全量（接口能力内），正数才截断

    """
    _ALL = 500   # 下游 provider 会按自身上限截断；这里只负责「不主动截断」
    try:
        from app.market_cn.china_market import get_hot_sectors as _get

        il = int(industry_limit) if int(industry_limit or 0) > 0 else _ALL
        cl = int(concept_limit) if int(concept_limit or 0) > 0 else _ALL
        result = _get(industry_limit=il, concept_limit=cl)
        data = (result or {}).get("data") or {}

        # ① 主源：新浪优先的行业标准链路
        industry = list(data.get("industry") or [])
        concept = list(data.get("concept") or [])

        # ①' 全量补齐（2026-12-11）：china_market 的 _rt_hot_sectors 是预热缓存，
        #    条数可能固定为 15 ⇒ 请求全量时直接用 hot_sectors 多源拉取，避免"静默只给 15 条"。
        if len(industry) < il or len(concept) < cl:
            try:
                from app.market_cn.hot_sectors import (
                    get_hot_industry_boards, get_hot_concept_boards)
                if len(industry) < il:
                    industry = get_hot_industry_boards(limit=il) or industry
                if len(concept) < cl:
                    concept = get_hot_concept_boards(limit=cl) or concept
            except Exception as e:
                logger.debug("[_hot_sectors] 全量补齐失败(fail-open): %s", e)

        # ② 东财兜底：仅当新浪某板块列表为空时才降级调用东财。
        #    —— 主源健康时完全不碰东财，避免 push2 反爬熔断（RemoteDisconnected）。
        #    —— 新浪有数据时不富化 BK 代码（下游 _sector_stocks 走 board_name 缓存解析）。
        if not industry or not concept:
            em_limit = max(il, cl)
            em = {bt: _fetch_em_hot_sectors(bt, em_limit) for bt in ("industry", "concept")}
            if not industry:
                industry = em.get("industry") or []
            if not concept:
                concept = em.get("concept") or []

        def _slim(rows, limit):
            out = []
            for s in rows[:limit]:
                if not isinstance(s, dict):
                    continue
                out.append({
                    "code": s.get("code", ""),
                    "name": s.get("name", ""),
                    "change_pct": s.get("change_pct", 0),
                    "limit_up_count": _to_int(s.get("limit_up_count")),
                    "leading_stock": s.get("leading_stock") or s.get("lead_stock", ""),
                })
            return out

        return {
            "timestamp": data.get("timestamp", ""),
            "industry": _slim(industry, il),
            "concept": _slim(concept, cl),
            "analysis": data.get("analysis") or {},
            "source": "market_cn.china_market(新浪主源+东财兜底)",
        }
    except Exception as e:
        logger.warning("_hot_sectors failed: %s", e)
        return ToolResult(success=False, error=str(e))


# tushare 名: dc_hot (ranking 部分)
def _sector_ranking(top_n: int = 0) -> Union[dict, ToolResult]:
    """板块涨跌排名：行业板块涨跌幅排名。

    Args:
        top_n: 条数上限；0（默认）=全量，正数才截断
    """
    from .signal_tools import _get_industry_ranking
    return _get_industry_ranking(top_n=top_n)


# tushare 名: dc_member (history 部分)
def _period_metrics(series: Dict[str, List[Dict[str, Any]]],
                    windows: tuple = (3, 5, 10, 20)) -> List[Dict[str, Any]]:
    """从每日曲线算周期累计净额（亿元）与连续净流入/流出天数。

    series = {板块名: [按日行...]}（screen_query.sector_fund_flow 的返回）。
    窗口超过可用天数时按实际条数计算（days 字段给出实际条数，不回落 0）。
    """
    out: List[Dict[str, Any]] = []
    for name, arr in (series or {}).items():
        rows = sorted((arr or []), key=lambda x: str(x.get("trade_date") or ""))
        vals = [float(r.get("main_net") or 0) for r in rows]
        item: Dict[str, Any] = {"name": name, "days": len(vals)}
        for w in windows:
            seg = vals[-w:]
            item[f"net_{w}d_yi"] = round(sum(seg) / 1e8, 2) if seg else None
        streak, sign = 0, 0
        for v in reversed(vals):
            sd = 1 if v > 0 else (-1 if v < 0 else 0)
            if sd == 0:
                break
            if sign == 0:
                sign, streak = sd, 1
            elif sd == sign:
                streak += 1
            else:
                break
        item["streak_days"] = streak
        item["streak_dir"] = ("inflow" if sign > 0 else ("outflow" if sign < 0 else ""))
        out.append(item)
    out.sort(key=lambda x: -(x.get("net_20d_yi") if x.get("net_20d_yi") is not None else -1e18))
    return out


def _sector_history(board_type: Literal["industry", "concept"] = "industry",
                       days: int = 20,
                       limit: int = 0) -> Union[dict, ToolResult]:
    """板块日线资金流（读 qd_fund_flow_sector 表；source=kline_1m 盘后定稿）。

    返回三块：
    · data —— 每日曲线（trade_date × 板块，含 main_net/main_pct/in_net/out_net/turnover）
    · periods —— 每板块 3/5/10/20 日累计净额（亿）+ 连续净流入/流出天数
    · 顶层 as_of / days_available / caliber

    Args:
        board_type: 板块类型，industry=行业 | concept=概念
        days: 回溯交易日数，允许 1~20，默认 20
        limit: periods 保留前 N 个板块（按 20 日累计净额降序）；0=全量
    """
    days = max(1, min(int(days or 20), 20))   # 上限 20 日（体量 ~0.7MB）
    try:
        from app.data_sources.screen_query import sector_fund_flow as _sq
        res = _sq(board_type=board_type, days=days, source="kline_1m")
    except Exception as e:
        logger.warning("_sector_history(screen_query) 失败: %s", e)
        return ToolResult(success=False, error=str(e), metadata={"retriable": True})
    series = res.get("series") or {}
    _FIELDS = ["trade_date", "name", "main_net", "main_pct",
               "in_net", "out_net", "turnover"]
    items: List[List[Any]] = []
    for nm, arr in series.items():
        for r in (arr or []):
            items.append([r.get("trade_date"), nm, r.get("main_net"), r.get("main_pct"),
                          r.get("in_net"), r.get("out_net"), r.get("turnover")])
    items.sort(key=lambda x: (str(x[0] or ""), str(x[1] or "")))
    periods = _period_metrics(series)
    n = int(limit or 0)
    if n > 0:
        periods = periods[:n]
    return {"count": len(items),
            "data": {"fields": _FIELDS,
                     "units": {"main_net": "元", "in_net": "元", "out_net": "元",
                               "turnover": "元", "main_pct": "%"},
                     "items": items},
            "periods": periods,
            "board_type": board_type, "days": days, "limit": n,
            "days_available": res.get("days_available") or [],
            "granularity": "1D（qd_fund_flow_sector，source=kline_1m 盘后定稿）",
            "as_of": res.get("day_used"),
            "source": "qd_fund_flow_sector(kline_1m)",
            "caliber": res.get("caliber"),
            "note": "data=每日曲线；periods=3/5/10/20 日累计净额与连续净流入天数（按 20 日累计降序）"}


def _sector_trend(board_type: Literal["industry", "concept"] = "industry") -> Union[dict, ToolResult]:
    """板块趋势（与 history 同源：qd_fund_flow_sector / kline_1m 日线）。

    从 20 日窗口的周期指标取 5/20 日累计净额第一，附数据跨度。

    Args:
        board_type: 板块类型，industry=行业 | concept=概念
    """
    hist = _sector_history(board_type=board_type, days=20)
    if isinstance(hist, ToolResult):
        return hist
    periods = hist.get("periods") or []

    def _top(field: str):
        cand = [p for p in periods if p.get(field) is not None]
        if not cand:
            return None
        k = max(cand, key=lambda x: x.get(field))
        return {"name": k.get("name"), "net_yi": k.get(field),
                "streak_days": k.get("streak_days"), "streak_dir": k.get("streak_dir")}

    return {"trend": {"board_type": board_type,
                      "days": len(hist.get("days_available") or []),
                      "recent_5d_net_top": _top("net_5d_yi"),
                      "recent_20d_net_top": _top("net_20d_yi"),
                      "as_of": hist.get("as_of")},
            "as_of": hist.get("as_of"),
            "days_available": hist.get("days_available") or [],
            "source": "qd_fund_flow_sector(kline_1m)",
            "granularity": "1D（qd_fund_flow_sector，source=kline_1m 盘后定稿）",
            "note": "趋势摘要基于日线资金流；6 月周期/预测未内置（原 sector_daily_stats 版已退役）"}


# 概念归属取数约定（自 docstring 移出，注入瘦身）：概念归属只发【一次】
# 批量请求后按代码分发（逐票拉取会把本工具的纯本地快查询拖成 N 次外部 HTTP）。
def _stock_sector_info(codes: str) -> Union[dict, ToolResult]:
    """从本地数据库查询股票所属行业和概念（单股/多股同一入口，逗号分隔即可）。
    与 get_kline 同构：多股一次调用拿全全。

    Args:
        codes: 股票代码，多股用逗号分隔（上限 20）

    """
    code_list = [c.strip() for c in codes.split(",") if c.strip()][:20]
    if not code_list:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    # 概念归属富化：一次批量拉取后分发（委托 _get_stock_concept_blocks，不自算第三份）
    concept_map: Dict[str, dict] = {}
    concept_error_all = ""
    try:
        from .signal_tools import _get_stock_concept_blocks as _concept
        cb_all = _concept(",".join(code_list))
        if isinstance(cb_all, ToolResult):
            concept_error_all = str(cb_all.error or "概念归属获取失败")
        elif isinstance(cb_all, dict):
            if "error" in cb_all and not cb_all.get("data"):
                concept_error_all = str(cb_all.get("error") or "概念归属获取失败")
            else:
                concept_map = cb_all.get("data") or {}
    except Exception as ce:
        concept_error_all = str(ce)

    def _one(stock_code: str) -> dict:
        try:
            from app.utils.basicinfo_db import get_stock_basic_db
            from app.data_sources.normalizer import strip_market_prefix

            db = get_stock_basic_db()
            sym = strip_market_prefix(stock_code)
            stock = db.get_stock(sym)

            if not stock:
                return {"stock_code": stock_code, "error": "未找到该股票信息"}

            result = {"stock_code": sym}
            if stock.get("name"):
                result["name"] = stock["name"]
            if stock.get("industry"):
                result["industry"] = stock["industry"]
            concepts_str = stock.get("concepts", "")
            if concepts_str:
                result["concepts"] = [c.strip() for c in concepts_str.split(",") if c.strip()]
            if stock.get("market_cn"):
                result["market_cn"] = stock["market_cn"]
            if stock.get("list_date"):
                result["list_date"] = stock["list_date"]
            # 概念归属富化：取外层批量结果按代码分发（键优先用传入原码，回退 stripped 码）
            # ⚠️ 勿用 "error" 键猜形状：_batch_execute 恒带 error:None，那是信封不是单票失败标记
            if concept_error_all:
                result["concept_error"] = concept_error_all
            else:
                one = concept_map.get(stock_code) or concept_map.get(sym)
                if isinstance(one, dict):
                    if "error" in one:
                        result["concept_error"] = str(one.get("error") or "概念归属获取失败")
                    else:
                        if one.get("boards"):
                            result["boards"] = one["boards"]
                        if one.get("concept_tags"):
                            result["concept_tags"] = one["concept_tags"]
                else:
                    result["concept_error"] = "概念归属获取失败"   # 显式标注，不静默丢
            return result
        except Exception as e:
            logger.warning("_stock_sector_info(%s) failed: %s", stock_code, e)
            return {"stock_code": stock_code, "error": str(e)}

    base = _batch_execute(_one, code_list)
    if isinstance(base, dict):
        base.setdefault("source", "stock_basic_info_db+eastmoney")
    return base
# 东方财富板块类型与 filter 映射
_BOARD_TYPE_MAP = {
    "industry": "m:90+t:2",
    "concept": "m:90+t:3",
}

# 板块名称 → 代码缓存的线程安全存储
_board_name_cache: Dict[str, Dict[str, str]] = {}
def _build_board_name_cache() -> Dict[str, Dict[str, str]]:
    """构建{板块类型: {板块名称: BK代码}}映射缓存。"""
    if _board_name_cache:
        return _board_name_cache

    try:
        import requests
        url = "https://push2.eastmoney.com/api/qt/clist/get"
        headers = _EM_HEADERS
        for board_type, fs_filter in _BOARD_TYPE_MAP.items():
            params = {
                "pn": 1, "pz": 500, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                "fid": "f3", "fs": fs_filter, "fields": "f12,f14",
            }
            try:
                resp = requests.get(url, params=params, headers=headers, timeout=15)
                data = resp.json()
                items = (data.get("data") or {}).get("diff") or []
                mapping = {}
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    code = str(item.get("f12") or "").strip()
                    name = str(item.get("f14") or "").strip()
                    if code and name:
                        mapping[name] = code
                _board_name_cache[board_type] = mapping
                logger.debug("_build_board_name_cache: %s %d 个板块", board_type, len(mapping))
            except Exception as e:
                logger.warning("_build_board_name_cache(%s) 失败: %s", board_type, e)
                _board_name_cache[board_type] = {}
    except Exception as e:
        logger.warning("_build_board_name_cache 初始化失败: %s", e)

    return _board_name_cache
def _resolve_board_code(name_or_code: str) -> str:
    """将板块名称（如 '玻璃行业'）解析为东方财富板块代码（如 'BK0546'）。"""
    if not name_or_code:
        return ""
    # 已经是合法代码格式（BK + 数字）
    if re.match(r'^BK\d+$', name_or_code):
        return name_or_code
    # 遍历行业/概念板块缓存的名称→代码映射
    cache = _build_board_name_cache()
    for mapping in cache.values():
        if name_or_code in mapping:
            return mapping[name_or_code]
    logger.warning("_resolve_board_code: 未找到 '%s' 对应 BK 代码", name_or_code)
    return name_or_code
#批量板块上限（防一次调用把数据源打满；超出截断并回报 truncated_from）
_BATCH_MAX = 8
#板块分隔符：逗号（中英）/顿号/分号（中英）/空白
_BOARD_SPLIT_RE = re.compile(r"[,，、;；\s]+")


def _split_boards(text: Any) -> List[str]:
    """把 boards 入参解析成板块列表（代码或名称混用，去重保序）。"""
    if isinstance(text, (list, tuple)):
        raw = [str(b) for b in text]
    else:
        raw = _BOARD_SPLIT_RE.split(str(text or ""))
    out: List[str] = []
    for b in raw:
        b = str(b).strip()
        if b and b not in out:
            out.append(b)
    return out


def _sector_stocks(board_code: str = "", board_name: str = "", limit: int = 0,
                      boards: str = "") -> dict:
    """获取板块内强势个股列表。

    ⚠️ **多板块优先一次传完**（2026-12-04）：boards 支持逗号/顿号/空格分隔的
    代码或名称混用（如 "BK0475,酿酒,软件开发"，≤8 个），一次调用内部串行取完。
    逐个板块调用会重复打同一数据源（实测「明天买什么股」逐板块 48 次、单步 95s、
    预算烧爆）。单板块返回与旧版一致（**裸列表**）；多板块返回
    {"mode":"batch","count","results":{板块:列表},"failed":[...]}。
    单板块路径数据源异常 → ToolResult(error)（不再静默回空列表）。

    Args:
        board_code: 板块代码（如 BK0475），与 board_name 二选一（单板块路径）
        board_name: 板块名称（如 '玻璃行业'），与 board_code 二选一（单板块路径）
        limit: 每个板块返回数量；0（默认）=全量，正数才截断
        boards: 批量板块清单（代码/名称混用，分隔符见上）；给了它走批量路径
    """
    parsed = _split_boards(boards)
    if not parsed:
        # —— 原单板块路径：逐字保持旧行为（裸列表）——
        try:
            resolved = board_code or _resolve_board_code(board_name)
            from app.market_cn.china_market import get_sector_stocks as _get
            result = _get(board_code=resolved, limit=limit)
            if isinstance(result, dict) and result.get("code") == 1:
                data = result.get("data", [])
                return [dict(s, source="market_cn.china_market") if isinstance(s, dict) else s
                        for s in data]
            logger.warning("_sector_stocks(%s) 返回异常: %s", resolved, result)
            return []
        except Exception as e:
            logger.warning("_sector_stocks(%s) failed: %s", board_code or board_name, e)
            return ToolResult(success=False, error=str(e))
    # —— 批量路径：串行逐板块（失败隔离），一次调用返回全部 ——
    from app.market_cn.china_market import get_sector_stocks as _get
    used = parsed[:_BATCH_MAX]
    results: Dict[str, Any] = {}
    failed: List[str] = []
    for b in used:
        try:
            code = b if b.isalnum() else _resolve_board_code(b)
            result = _get(board_code=code, limit=limit)
            if isinstance(result, dict) and result.get("code") == 1:
                results[b] = result.get("data", [])
            else:
                logger.warning("_sector_stocks(%s) 返回异常: %s", code, result)
                results[b] = []
                failed.append(b)
        except Exception as e:
            logger.warning("_sector_stocks(%s) failed: %s", b, e)
            results[b] = {"error": str(e)}
            failed.append(b)
    out: Dict[str, Any] = {"mode": "batch", "count": len(used), "boards": used,
                           "results": results, "failed": failed,
                           "source": "market_cn.china_market"}
    if len(parsed) > _BATCH_MAX:
        out["truncated_from"] = len(parsed)
    return out


def sector_board(view: Literal["hot", "ranking", "history", "trend"] = "hot",
                 board_type: Literal["industry", "concept"] = "industry",
                 days: int = 20,
                 limit: int = 0) -> Union[dict, ToolResult]:
    """板块看板：hot=实时热门板块（行业+概念，含涨跌幅/涨停家数/领涨股）；ranking=行业涨跌排名；
    history=近 N 日**日线资金流**（qd_fund_flow_sector/kline_1m，已合并趋势摘要）；
    trend=同一日线资金流的趋势聚合（近 5/20 日累计净额第一）。只给板块层面事实，不含成分股。

    Args:
        view: hot=热门 | ranking=涨跌排名 | history=日线资金流（含 trend） | trend=趋势聚合
        board_type: history/trend 用：industry=行业 | concept=概念
        days: history 用：回溯交易日数，允许 1~20，默认 20
        limit: hot 行业/概念各自条数上限、ranking 条数上限、history 每日条数上限；0=全量
    """
    n = int(limit or 0)
    if view == "hot":
        return _hot_sectors(industry_limit=n, concept_limit=n)
    if view == "ranking":
        return _sector_ranking(top_n=n)
    if view == "history":
        res = _sector_history(board_type=board_type, days=days, limit=n)
        # 合并：history 直接带趋势摘要（与 trend 同源同字段，2026-12-12 裁定）
        if isinstance(res, dict):
            tr = _sector_trend(board_type=board_type)
            if isinstance(tr, dict):
                res["trend"] = tr.get("trend") or {}
        return res
    if view == "trend":
        return _sector_trend(board_type=board_type)
    return ToolResult(success=False, error=f"view 必须是 hot|ranking|history|trend: {view!r}",
                      metadata={"retriable": False})


def sector_members(mode: Literal["board_stocks", "stock_boards"] = "board_stocks",
                   boards: str = "",
                   board_code: str = "",
                   board_name: str = "",
                   limit: int = 0,
                   codes: str = "") -> Union[dict, list, ToolResult]:
    """板块↔个股：mode=board_stocks 返回板块成分/强势个股（boards 一次传多个，代码或名称混用，≤8；
    单板块沿用旧形态返回列表）；mode=stock_boards 返回个股所属行业+概念（codes 逗号分隔，≤20）。
    只读事实，不含个股技术面分析。

    Args:
        mode: board_stocks=板块→成分股 | stock_boards=个股→所属板块
        boards: board_stocks 用：批量板块清单（逗号/顿号/空格分隔，代码或名称混用，≤8）
        board_code: board_stocks 单板块用：板块代码（如 BK0475）
        board_name: board_stocks 单板块用：板块名称（如 玻璃行业）
        limit: board_stocks 每个板块返回数量；0（默认）=全量
        codes: stock_boards 用：股票代码，逗号分隔（≤20）
    """
    if mode == "board_stocks":
        return _sector_stocks(board_code=board_code, board_name=board_name,
                              limit=limit, boards=boards)
    if mode == "stock_boards":
        if not (codes or "").strip():
            return ToolResult(success=False, error="codes 不能为空（mode=stock_boards）",
                              metadata={"retriable": False})
        return _stock_sector_info(codes)
    return ToolResult(success=False, error=f"mode 必须是 board_stocks|stock_boards: {mode!r}",
                      metadata={"retriable": False})
