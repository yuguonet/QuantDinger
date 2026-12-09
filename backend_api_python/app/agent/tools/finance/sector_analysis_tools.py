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
def _fetch_em_hot_sectors(board_type: str, limit: int = 15) -> List[Dict[str, Any]]:
    """从东方财富直接获取热门板块排名（带 BK 代码）。"""
    fs_filter = _BOARD_TYPE_MAP.get(board_type)
    if not fs_filter:
        return []
    try:
        import requests
        url = "https://push2.eastmoney.com/api/qt/clist/get"
        headers = _EM_HEADERS
        params = {
            "pn": 1, "pz": limit, "po": 1, "np": 1, "fltt": 2, "invt": 2,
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
    `get_sector_stocks(board_code)` 需要 BK 代码 ⇒ 东财成功时按名对齐补上；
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


def get_hot_sectors(industry_limit: int = 15, concept_limit: int = 15) -> Union[dict, ToolResult]:
    """实时热门板块：返回行业+概念板块的涨跌幅排名、涨停家数、领涨股。
    主源新浪（东财兜底/富化：补 BK 板块代码与涨停家数），东财不可用不影响主结果。

    Args:
        industry_limit: 行业板块数量，默认15
        concept_limit: 概念板块数量，默认15

    Returns:
        dict: {timestamp, industry:[...], concept:[...], analysis:{}}。
        板块列表在 hs['industry']/hs['concept']（list，勿用 hs['data']）。
    """
    try:
        from app.market_cn.china_market import get_hot_sectors as _get

        result = _get(industry_limit=industry_limit, concept_limit=concept_limit)
        data = (result or {}).get("data") or {}

        # ① 主源：新浪优先的行业标准链路
        industry = list(data.get("industry") or [])
        concept = list(data.get("concept") or [])

        # ② 东财兜底：仅当新浪某板块列表为空时才降级调用东财。
        #    —— 主源健康时完全不碰东财，避免 push2 反爬熔断（RemoteDisconnected）。
        #    —— 新浪有数据时不富化 BK 代码（下游 get_sector_stocks 走 board_name 缓存解析）。
        if not industry or not concept:
            em_limit = max(int(industry_limit or 0), int(concept_limit or 0)) or 15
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
            "industry": _slim(industry, industry_limit),
            "concept": _slim(concept, concept_limit),
            "analysis": data.get("analysis") or {},
        }
    except Exception as e:
        logger.warning("get_hot_sectors failed: %s", e)
        return ToolResult(success=False, error=str(e))
def _get_sector_trend_analysis(board_type: str = "industry") -> Union[dict, ToolResult]:
    """板块趋势：返回近1月涨跌趋势、6个月周期位置、今日预测信号。

    Returns:
        {"code": 1成功/0失败, "msg": str, "data": {趋势指标 dict}}；失败 → {"error": str}。

    Args:
        board_type: 板块类型，"industry"(行业) 或 "concept"(概念)
    """
    try:
        from app.market_cn.china_market import get_sector_trend as _get
        return _get(board_type=board_type)
    except Exception as e:
        logger.warning("_get_sector_trend_analysis failed: %s", e)
        return ToolResult(success=False, error=str(e))
def _get_sector_history_data(board_type: str = "industry", days: int = 30) -> Union[dict, ToolResult]:
    """板块历史排名：返回板块近N天的每日涨跌幅排名变化。

    Returns:
        {"code": 1成功/0失败, "msg": str, "count": N, "data": [每日排名行, ...]}；失败 → {"error": str}。

    Args:
        board_type: 板块类型，"industry"(行业) 或 "concept"(概念)
        days: 获取天数，默认30
    """
    try:
        from app.market_cn.china_market import get_sector_history as _get
        return _get(board_type=board_type, days=days)
    except Exception as e:
        logger.warning("_get_sector_history_data failed: %s", e)
        return ToolResult(success=False, error=str(e))
def get_sector_board(view: Literal["ranking", "history", "trend"] = "ranking",
                     board_type: str = "industry", days: int = 30,
                     top_n: int = 20) -> Union[dict, ToolResult]:
    """板块行情统一入口：板块涨跌排名、历史排名变化、趋势分析。
    ⚠️ 不含热门板块：热门板块一律用独立工具 get_hot_sectors（同名让位，
    双入口会让 planner 纠结选哪个）。

    Args:
        view: 视图，ranking=行业涨跌幅排名 | history=近N日排名变化
              | trend=趋势+周期位置+预测信号
        board_type: 板块类型，"industry"(行业) 或 "concept"(概念)（view=history/trend 用）
        days: 历史天数（view=history 用），默认30
        top_n: 条数上限（view=ranking 用），默认20

    Returns:
        view=ranking → {top:[{name,code,change_pct,lead_stock,limit_up_count,...}], total}。
        view=history → {code(1成功/0失败), msg, count, data:[每日排名行, ...]}。
        view=trend → {code(1成功/0失败), msg, data:{趋势指标 dict}}。失败 → {"error": "..."}。
    """
    v = (view or "ranking").strip().lower()
    if v == "ranking":
        from .signal_tools import _get_industry_ranking
        return _get_industry_ranking(top_n=top_n)
    if v == "history":
        return _get_sector_history_data(board_type=board_type, days=days)
    if v == "trend":
        return _get_sector_trend_analysis(board_type=board_type)
    return ToolResult(success=False,
                      error=f"view 无效: {view!r}，可选 ranking|history|trend（热门板块用 get_hot_sectors）",
                      metadata={"retriable": False})


# 概念归属取数约定（自 docstring 移出，注入瘦身）：概念归属只发【一次】
# 批量请求后按代码分发（逐票拉取会把本工具的纯本地快查询拖成 N 次外部 HTTP）。
def get_stock_sector_info(codes: str) -> Union[dict, ToolResult]:
    """从本地数据库查询股票所属行业和概念（单股/多股同一入口，逗号分隔即可）。
    与 agent_get_kline 同构：多股一次调用拿全。

    Args:
        codes: 股票代码，多股用逗号分隔（上限 20）

    Returns:
        统一三键结构（单股/多股一致，勿按"单股扁平 dict"取数）：
        {"count": N, "data": {代码: 单股dict}, "error": None}；参数非法 → {"error", "retriable"}。
        单股dict: {stock_code, name?, industry?, concepts[]?, market_cn?, list_date?,
        boards?: [{name,code,change_pct,lead_stock}], concept_tags?: [...]}。
        boards/concept_tags 为概念归属富化（行情类板块字段），
        源拉取失败时显式给 concept_error，不静默丢字段。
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
            logger.warning("get_stock_sector_info(%s) failed: %s", stock_code, e)
            return {"stock_code": stock_code, "error": str(e)}

    return _batch_execute(_one, code_list)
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


def get_sector_stocks(board_code: str = "", board_name: str = "", limit: int = 10,
                      boards: str = "") -> dict:
    """获取板块内强势个股列表。

    ⚠️ **多板块优先一次传完**（2026-12-04）：boards 支持逗号/顿号/空格分隔的
    代码或名称混用（如 "BK0475,酿酒,软件开发"，≤8 个），一次调用内部串行取完。
    逐个板块调用会重复打同一数据源（实测「明天买什么股」逐板块 48 次、单步 95s、
    预算烧爆）。单板块返回与旧版一致（**裸列表**）；多板块返回
    {"mode":"batch","count","results":{板块:列表},"failed":[...]}。

    Returns:
        单板块: list — 元素 {code, name, price, change_pct, amount, turnover, is_limit_up}；
        无数据/解析失败 → []（**裸列表**，非 dict）。
        多板块: dict — 见上（单个板块失败只进 failed，不拖垮整批）。

    Args:
        board_code: 板块代码（如 BK0475），与 board_name 二选一（单板块路径）
        board_name: 板块名称（如 '玻璃行业'），与 board_code 二选一（单板块路径）
        limit: 每个板块返回数量，默认10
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
                return result.get("data", [])
            logger.warning("get_sector_stocks(%s) 返回异常: %s", resolved, result)
            return []
        except Exception as e:
            logger.warning("get_sector_stocks(%s) failed: %s", board_code or board_name, e)
            return []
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
                logger.warning("get_sector_stocks(%s) 返回异常: %s", code, result)
                results[b] = []
                failed.append(b)
        except Exception as e:
            logger.warning("get_sector_stocks(%s) failed: %s", b, e)
            results[b] = {"error": str(e)}
            failed.append(b)
    out: Dict[str, Any] = {"mode": "batch", "count": len(used), "boards": used,
                           "results": results, "failed": failed}
    if len(parsed) > _BATCH_MAX:
        out["truncated_from"] = len(parsed)
    return out
