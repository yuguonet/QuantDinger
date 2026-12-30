# -*- coding: utf-8 -*-
"""stock.py 只做补充、不做闸门（2026-12-29 用户裁定）。

背景：2026-12-28 的零命中澄清把问句碎片（「重新」「今天?」）当"简称写错"反问，
qd_service 的 clarify 分支直接 return、0 次工具调用 ⇒ 整轮执行被误拦。
用户裁定：stock.py 不产生 clarify_question、不短路执行；零命中与多候选歧义
一律不猜、不反问，是否追问用户由模型在对话里决定；能确定的实体照常补充。

锁三件事：
  · 零命中 / 多候选歧义 ⇒ 不产生 clarify（返回 None 或只保留可确定实体）；
  · 可确定的实体（6 位码、精确同名）仍补充进 effective_input；
  · 解析结果永不带 clarify_question（stock.py 不设闸门）。
"""
from __future__ import annotations

import pytest

from app.agent.domain_profiles import load_profile
from app.agent.resolvers.domain_resolvers.stock import StockResolver


class _EmptyDB:
    """所有查询都零命中/零结果的股票库桩。"""

    def get_stock(self, keyword):
        return None

    def search_stocks(self, keyword, limit=1):
        return []

    def get_all_stocks(self, status="active"):
        return []


class _CrowdDB(_EmptyDB):
    """名称模糊搜索命中多只（无法唯一确定）的股票库桩。"""

    _ROWS = [
        {"symbol": "000001", "name": "平安银行"},
        {"symbol": "601318", "name": "中国平安"},
        {"symbol": "601601", "name": "中国太保"},
        {"symbol": "600030", "name": "中信证券"},
        {"symbol": "601166", "name": "兴业银行"},
    ]

    def search_stocks(self, keyword, limit=1):
        if "平安" in str(keyword or ""):
            return self._ROWS[:limit]
        return []


class _ExactDB(_EmptyDB):
    """精确同名可查到的股票库桩。"""

    def get_stock(self, keyword):
        if keyword == "贵州茅台":
            return {"symbol": "600519", "name": "贵州茅台", "status": "active"}
        return None


def _mk(monkeypatch, db):
    import app.utils.basicinfo_db as _db_mod
    monkeypatch.setattr(_db_mod, "get_stock_basic_db", lambda: db)
    return StockResolver(load_profile("finance").resolver_profile)


@pytest.fixture()
def empty_resolver(monkeypatch):
    return _mk(monkeypatch, _EmptyDB())


@pytest.fixture()
def crowd_resolver(monkeypatch):
    return _mk(monkeypatch, _CrowdDB())


@pytest.fixture()
def exact_resolver(monkeypatch):
    return _mk(monkeypatch, _ExactDB())


@pytest.mark.parametrize("text", [
    "分析兴齐眼要",              # 拼错简称（原零命中澄清触发场景）
    "重新分析，今天?",           # 问句碎片事故原文
    "重新分析今天?",
    "分析一下这个表格",
    "分析大盘走势",
])
def test_miss_returns_none_not_clarify(empty_resolver, text):
    """零命中 ⇒ 静默放行（None），不反问、不短路。"""
    r = empty_resolver.resolve(text)
    assert r is None or not r.clarify_question


def test_ambiguous_not_clarified(crowd_resolver):
    """多候选歧义 ⇒ 不反问、不猜首个：不注入实体，返回 None。"""
    r = crowd_resolver.resolve("分析平安")
    assert r is None or not r.clarify_question
    assert r is None or not (r.entity_code or "")


def test_mixed_keeps_determined_skips_unresolvable(crowd_resolver):
    """「600519 和平安」：可确定的码照常补充，歧义片段静默跳过（整轮不拦）。"""
    r = crowd_resolver.resolve("分析600519和平安")
    assert r is not None and not r.needs_clarify
    assert r.entity_code == "600519"


def test_exact_name_still_supplemented(exact_resolver):
    """精确同名 ⇒ 仍补充 名称(代码) 进 effective_input。"""
    r = exact_resolver.resolve("分析贵州茅台")
    assert r is not None and not r.needs_clarify
    assert r.entity_code == "600519"
    assert "贵州茅台(600519)" in r.effective_input
