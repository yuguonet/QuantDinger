# -*- coding: utf-8 -*-
"""web_search_tools —— 联网搜索工具薄包装（引擎/限流/消毒能力在 `retrieve/web_search.py`）。

四层分工：搜索能力（AnySearch/DeepSeek/Bocha/SearXNG 适配、缓存、时效过滤、
结果消毒）在 `retrieve.web_search` 组件；这里只保留模型可见的工具函数与 schema。
"""
from __future__ import annotations

from ..retrieve.web_search import web_search as _impl


def web_search(query: str, count: int = 8, freshness: str = "pm") -> dict:
    """
    联网搜索 — 获取互联网实时信息。任何工具无法覆盖的查询（天气、新闻、百科、实时数据等）都可使用。

    Args:
        query: 搜索关键词，支持自然语言（如 "2025年央行降准最新消息"）
        count: 返回结果数量，1-10，默认 8
        freshness: 时效过滤（pd=当天, pw=本周, pm=本月, py=今年，空=不限），默认 pm（本月）

    Returns:
        搜索结果列表 + AI 摘要（如有）
    """
    return _impl(query, count=count, freshness=freshness)
