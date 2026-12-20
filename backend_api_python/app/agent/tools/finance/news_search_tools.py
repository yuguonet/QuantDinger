# -*- coding: utf-8 -*-
"""
news_search_tools — Agent 新闻情报工具 (薄壳)

实际逻辑在 services/news_search.py + news_analysis.py
返回: 总分 + 方向 + 摘要(一票否决置顶, 合计≤20条)
"""
from __future__ import annotations
from typing import Union, Literal

import json
import threading
import time

from ...log import logger
from typing import Any, Dict, List
from ...utils.md_format import _batch_execute, _to_md
from .._provider import ToolResult
from ._analysis_utils import _truncated_codes
# 新闻抓取短时缓存：同一 (market, symbol, name) 60s 内复用同一份结果。
# 为什么必须做（2026-12-20 实测）：`stock_daily_analysis` 内部经 `bull_bear_research`
# 也会调 `_get_news`，与显式 `search_intel` 同批调用时并发抓两遍同一标的
# （日志两轮「需要搜索/个股源优先」，白烧 4~5s 与上游配额）。
# 并发合流靠 in-flight 事件：同 key 后到者等首个抓完再复用，不重复请求。
# 容量上限与 `plan/tool_index._INDEX_CACHE` 同思路，避免模块级状态无界增长。
_NEWS_CACHE_TTL = 60
_NEWS_CACHE_MAX = 256
_news_cache: Dict[str, tuple] = {}        # key → (ts, items)
_news_inflight: Dict[str, threading.Event] = {}
_news_guard = threading.Lock()


def _prune_news_cache() -> None:
    """清理过期条目；仍超上限则按插入序淘汰最旧（调用方须持 `_news_guard`）。"""
    now = time.time()
    stale = [k for k, (ts, _) in _news_cache.items() if now - ts >= _NEWS_CACHE_TTL]
    for k in stale:
        _news_cache.pop(k, None)
    while len(_news_cache) > _NEWS_CACHE_MAX:
        _news_cache.pop(next(iter(_news_cache)))
def _get_policy_from_cache() -> List[Dict[str, Any]]:
    """政策新闻: 只读 DB 缓存 (scheduler 每日写入)"""
    try:
        from app.services.news_search import get_news_cache_manager
        cached = get_news_cache_manager().get_items("POLICY", "CNStock")
        if not cached:
            return []
        return [
            {"title": r["title"], "link": r.get("url", ""),
             "snippet": r.get("snippet", "") if (r.get("sentiment_score") or 0) == -999 or abs(r.get("sentiment_score") or 0) >= 3 else "",
             "source": r.get("source", ""),
             "published": r.get("published_date", ""),
             "sentiment": r.get("sentiment", "neutral"),
             "sentiment_score": r.get("sentiment_score")}
            for r in cached
        ]
    except Exception as e:
        logger.warning("读取 POLICY 缓存失败: %s", e)
        return []
def _fetch_news(symbol: str, market: str = "CNStock", name: str = "") -> List[Dict[str, Any]]:
    """真正走服务层（缓存→搜索→写入）抓一次；只被 `_get_news` 调用。"""
    try:
        from app.services.news_search import fetch_financial_news
        resp = fetch_financial_news(lang="all", market=market, symbol=symbol, name=name)
        items = []
        for lang_key in ("cn", "en"):
            for it in resp.get(lang_key) or []:
                sentiment = it.get("sentiment", "neutral")
                score = it.get("sentiment_score") or 0
                snippet = it.get("snippet", "")
                # 一票否决/强信号(|score|>=3)保留 snippet，Agent 需验证
                # 中性/弱信号靠评分就够了
                if score != -999 and abs(score) < 3:
                    snippet = ""
                items.append({
                    "title": it.get("title", ""),
                    "link": it.get("link", ""),
                    "snippet": snippet,
                    "source": it.get("source", ""),
                    "published": it.get("published", ""),
                    "sentiment": sentiment,
                    "sentiment_score": score,
                })
        return items
    except Exception as e:
        logger.warning("获取新闻失败 %s(%s): %s", symbol, market, e)
        return []
def _get_news(symbol: str, market: str = "CNStock", name: str = "") -> List[Dict[str, Any]]:
    """个股/板块新闻（60s 进程内去重 + 并发合流）。

    同 key 结果在 TTL 内直接复用；key 首个抓取未完成时，后到调用者阻塞等待并复用
    其结果——因此 `search_intel` 与 `stock_daily_analysis`（内含 bull_bear 情报）
    同批调用只打一次上游。返回值是副本，调用方可自由增删。
    key 只取 `market:symbol`：`name` 仅是搜索增强词，同一标的的新闻库是同一份，
    把它放进 key 会让「带名/不带名」两路调用各抓一遍（实测重复源之一）。
    """
    key = "%s:%s" % (market, symbol)
    with _news_guard:
        hit = _news_cache.get(key)
        if hit and time.time() - hit[0] < _NEWS_CACHE_TTL:
            return list(hit[1])
        ev = _news_inflight.get(key)
        leader = ev is None
        if leader:
            ev = threading.Event()
            _news_inflight[key] = ev
    if not leader:
        ev.wait(timeout=30)
        with _news_guard:
            hit = _news_cache.get(key)
        # 首个抓取失败时不重抓：本次上游不可用，返回空（宁缺不脏）
        return list(hit[1]) if hit else []
    try:
        items = _fetch_news(symbol, market, name)
        with _news_guard:
            _news_cache[key] = (time.time(), items)
            _prune_news_cache()
        return list(items)
    finally:
        with _news_guard:
            _news_inflight.pop(key, None)
        ev.set()
def _build_result(items: List[Dict[str, Any]], label: str) -> Dict[str, Any]:
    """评分 + 排序: 一票否决置顶, 合计≤20条"""
    from app.services.news_analysis import composite_score

    articles = [
        {"score": it.get("sentiment_score") or 0.0,
         "published_date": it.get("published", "")}
        for it in items
    ]
    score_info = composite_score(articles) if articles else {}

    veto = score_info.get("veto", False)
    veto_article = score_info.get("veto_article")

    # 分离一票否决 vs 正常
    veto_items, normal_items = [], []
    for it in items:
        sc = it.get("sentiment_score")
        if sc == -999:
            veto_items.append({**it, "_veto": True})
        else:
            normal_items.append(it)

    # 正常按时间倒序
    normal_items.sort(key=lambda x: x.get("published", ""), reverse=True)

    # 合并: 一票否决置顶, 合计≤20
    merged = veto_items + normal_items
    merged = merged[:20]

    # 时效锚点：情报必须带最新发布时间（已按 published 倒序/置顶，取最大值）
    _as_of = None
    for _it in merged:
        _p = str(_it.get("published") or "")
        if _p and (_as_of is None or _p > _as_of):
            _as_of = _p

    return {
        "label": label,
        "source": "news_search",
        "as_of": _as_of,
        "composite_score": score_info.get("composite_score", 0),
        "direction": score_info.get("direction", "中性"),
        "veto": veto,
        "veto_article": veto_article,
        "count": len(merged),
        "news": merged,
    }
def _search_stock_intel(codes: str, name: str = "") -> Union[dict, ToolResult]:
    """个股情报搜索：返回指定股票的新闻、公告、研报列表及摘要。

    Args:
        codes: 多股用逗号分隔
        name: 股票名称，如 "贵州茅台"
    """
    code_list = [c.strip() for c in codes.split(",") if c.strip()][:20]
    if not code_list:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    def _one(stock_code: str) -> Dict[str, Any]:
        items = _get_news(stock_code, "CNStock", name)
        return _build_result(items, f"个股:{stock_code}")

    if len(code_list) == 1:
        from .._provider import as_code_envelope
        return as_code_envelope(code_list[0], _one(code_list[0]))

    results = {}
    for code in code_list:
        try:
            results[code] = _one(code)
        except Exception as e:
            results[code] = {"error": str(e)}
    return {"count": len(results), "data": results}
def _search_sector_intel(market: str = "CNStock") -> dict:
    """板块情报搜索：返回指定板块的相关新闻和政策动态。

    Args:
        market: 板块名称或关键词
    """
    items = _get_news(market, market)
    return _build_result(items, f"板块:{market}")
def _search_policy_intel(market: str = "CNStock") -> dict:
    """政策情报搜索：返回最新财经政策、监管动态。

    Args:
        market: 市场或政策关键词
    """
    items = _get_policy_from_cache()
    return _build_result(items, f"政策:{market}")
def _search_comprehensive_intel(codes: str, name: str = "") -> Union[dict, ToolResult]:
    """综合情报：同时搜索个股新闻+板块动态+政策面，返回合并结果。

    Args:
        codes: 多股用逗号分隔
        name: 股票名称，如 "贵州茅台"
    """
    code_list = [c.strip() for c in codes.split(",") if c.strip()][:20]
    if not code_list:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    def _one(stock_code: str) -> dict:
        stock_items = _get_news(stock_code, "CNStock", name)
        policy_items = _get_policy_from_cache()

        seen = set()
        merged = []
        for it in stock_items + policy_items:
            t = it.get("title", "")
            if t and t not in seen:
                seen.add(t)
                merged.append(it)

        return _build_result(merged, f"综合:{stock_code}")

    return _batch_execute(_one, code_list)

@_truncated_codes(limit=20)
def search_intel(scope: Literal["stock", "sector", "policy", "all"] = "stock", codes: str = "", name: str = "",
                 market: str = "CNStock") -> Union[dict, ToolResult]:
    """情报检索统一入口：按 scope 返回个股/板块/政策的新闻情报。
    dimension: intel

    ⚠ `stock_daily_analysis` 内部已含个股情报（bull_bear 五维之一），与它同批调用得到的
      就是同一份结果；同批查询只取其一，不要为「补全情报」再单独调本工具。

    Args:
        scope: 检索范围，stock | sector | policy | all
        codes: 股票代码，多股逗号分隔（scope=stock/all 必填），如 "000001,600519"
        name: 股票名称，如 "贵州茅台"
        market: 板块名称/政策关键词（scope=sector/policy 用），如 "半导体"
    """
    s = (scope or "stock").strip().lower()
    if s == "stock":
        return _search_stock_intel(codes, name)
    if s == "sector":
        return _search_sector_intel(market)
    if s == "policy":
        return _search_policy_intel(market)
    if s == "all":
        return _search_comprehensive_intel(codes, name)
    return ToolResult(success=False, error=f"scope 无效: {scope!r}，可选 stock|sector|policy|all", metadata={"retriable": False})
