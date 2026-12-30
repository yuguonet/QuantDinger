# -*- coding: utf-8 -*-
"""time.py 只做补充、不做拦截（2026-12-29 用户裁定）。

背景：原「语义异常澄清」在 finance 域行情语境下、相对日词落在非交易日时
反问"查最近收盘日还是做开盘规划"，chat 阶段 clarfy 非空直接不进执行。
用户裁定：与 stock.py 一样只做补充（时间词就地标注），不产生 clarify_question。

锁两件事：
  · 非交易日「今天」/ 指向非交易日的「明天」都不再反问，仍返回带标注的 effective_input；
  · 非交易日的口径只靠标注承载（非交易日/最近已收盘交易日）。
"""
from __future__ import annotations

from datetime import datetime

from app.agent.resolvers.time import TimeResolver


def _resolver(now: datetime):
    return TimeResolver(domain="finance", now=now)


def test_non_trading_day_today_not_clarified():
    """周六问「今天行情」：不反问，只标注（非交易日 + 最近已收盘交易日）。"""
    r = _resolver(datetime(2026, 12, 26, 10, 0)).resolve("今天行情怎么样")
    assert r is not None and not r.clarify_question
    assert "今天(" in r.effective_input and "非交易日" in r.effective_input


def test_tomorrow_non_trading_not_clarified():
    """周五问「明天行情」：指向周末也不反问，只标注下一交易日。"""
    r = _resolver(datetime(2026, 12, 25, 15, 30)).resolve("明天行情怎么样")
    assert r is not None and not r.clarify_question
    assert "明天(" in r.effective_input


def test_weekday_on_trading_day_annotates_only():
    """交易日正常标注（零行为变更）。"""
    r = _resolver(datetime(2026, 12, 29, 10, 0)).resolve("昨天大盘怎么样")
    assert r is not None and not r.clarify_question
    assert "昨天(" in r.effective_input
