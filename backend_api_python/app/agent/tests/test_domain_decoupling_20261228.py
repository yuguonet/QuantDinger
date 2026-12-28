# -*- coding: utf-8 -*-
"""去领域耦合回归（2026-12-28）：框架侧词表/形态由域卡片声明，框架只做聚合。

覆盖：
  1. `utils/case_memory`：CASE_TAGS / 规则词表来自卡片 `policy.case_tags` /
     `policy.case_tag_rules`；无卡片 ⇒ 空（不写领域词）；
  2. `chain/judgment`：代码形态 / 方向词 / 抽取提示来自卡片 `policy.judgment`；
     无卡片 ⇒ 抽取关闭（looks_like_holds False / sanitize 空）；
  3. `utils/delivery_coverage`：代码计数正则聚合 `subject.code_pattern`；
  4. `utils/grounding`：非数据标识符代码形态聚合 `policy.identifier_code_pattern`
     （不扩大到任意 6 位数字）。
"""
from __future__ import annotations

from app.agent.chain import judgment as J
from app.agent.utils import case_memory as CM
from app.agent.utils import delivery_coverage as DC
from app.agent.utils import grounding as G


def test_case_tags_come_from_finance_card():
    assert tuple(CM.CASE_TAGS) == ("诊个股", "选股", "板块复盘", "大盘研判",
                                   "交易确认", "止损复核")
    assert CM.classify_case_tags("帮我看看贵州茅台明天走势") == ["诊个股"]
    assert CM.classify_case_tags("那现在呢") == []


def test_case_tags_empty_when_no_card(monkeypatch):
    from app.agent import domain_profiles as dp
    try:
        monkeypatch.setattr(dp, "registered_domains", lambda: ())
        CM._TAXONOMY_CACHE.update(epoch=-1, tags=(), rules=())
        assert CM.classify_case_tags("分析600519") == []
        assert tuple(CM.CASE_TAGS) == ()
    finally:
        CM._TAXONOMY_CACHE.update(epoch=-1, tags=(), rules=())


def test_judgment_cfg_from_card():
    assert J.looks_like_holds("分析600519") is True
    assert J.looks_like_holds("写个跑马灯") is False
    got = J._sanitize_picks({"picks": [
        {"code": "600519", "expect": "up"},
        {"code": "123456", "expect": "up"},      # 非卡片代码形态 ⇒ 丢
    ]})
    assert [p["code"] for p in got] == ["600519"]
    assert got[0]["direction"] == "看多"
    assert J._judgment_cfg()["actions"]["看多"] == "buy"


def test_judgment_disabled_when_no_card(monkeypatch):
    from app.agent import domain_profiles as dp
    old = dict(J._J_CFG_CACHE)
    try:
        monkeypatch.setattr(dp, "registered_domains", lambda: ())
        J._J_CFG_CACHE.update(epoch=-1, cfg=None)
        assert J.looks_like_holds("分析600519") is False
        assert J._sanitize_picks({"picks": [{"code": "600519"}]}) == []
    finally:
        J._J_CFG_CACHE.update(old)


def test_delivery_coverage_code_re_uses_card_pattern():
    assert DC._code_re().findall("标的 600519 与 000001") == ["600519", "000001"]


def test_grounding_identifier_code_pattern_stays_narrow():
    ranges = G._non_data_ranges("代码 300346 与数量 123456")
    covered = lambda word: any(s <= "代码 300346 与数量 123456".index(word) < e
                               for s, e in ranges)
    assert covered("300346") is True
    assert covered("123456") is False, "非卡片声明的 6 位数字不得当标识符豁免"
