# -*- coding: utf-8 -*-
"""D9：单标的多维工具聚合按 out 实际覆盖补缺，不依赖循环残留变量。"""
from app.agent.plan import tool_plan
from app.agent import tools as tools_pkg


def _run_with_docs(monkeypatch, registry, available):
    monkeypatch.setattr(tools_pkg, "_TOOL_REGISTRY", registry, raising=False)
    monkeypatch.delenv("QD_PRESELECT_SINGLE_DOMAINS", raising=False)
    return tool_plan.single_target_default_tools("分析 600519", set(available))


def test_table_backfills_dimension_missing_from_out(monkeypatch):
    def documented_quote():
        """dimension: quote"""

    def undocumented_kline():
        """K线数据。"""

    registry = {"documented_quote": documented_quote, "get_kline": undocumented_kline}
    out = _run_with_docs(monkeypatch, registry, registry)
    # 旧逻辑残留 _t=documented_quote 且已在 out，导致 kline 永远补不进。
    assert out == ["documented_quote", "get_kline"]


def test_one_tool_covering_two_dimensions_is_not_duplicated(monkeypatch):
    def daily_analysis():
        """dimension: tech,chip"""

    registry = {"stock_daily_analysis": daily_analysis}
    out = _run_with_docs(monkeypatch, registry, registry)
    assert out == ["stock_daily_analysis"]


def test_no_documented_dimensions_keeps_table_fallback(monkeypatch):
    def quote():
        """行情。"""

    def kline():
        """K线。"""

    registry = {"get_realtime_quote": quote, "get_kline": kline}
    out = _run_with_docs(monkeypatch, registry, registry)
    assert out == ["get_realtime_quote", "get_kline"]
