# -*- coding: utf-8 -*-
"""num_linter 未来日期「证据豁免」回归（2026-12-26）。

回归场景（2026-12-26 实测拦截）：2026-12-25 收盘参考写「下一交易日 2026-12-28」——
`screen_candidates` 的 `next_trade_day` / `valid_to`（T+1/T+3/T+5 持有截止日）是
交易日历标签、恒晚于数据日，且在**本轮工具输出原文**里出现 ⇒ 不是编造。
num_linter 的 `lint_future_dates` 必须按本轮语料豁免（口径同 qd_agent 日期编造检测的
语料豁免）；语料里没有的未来日期仍拦；语料取不到（空）时不豁免（保守）。
"""
from __future__ import annotations

from datetime import date

from app.agent.cards.num_linter.module import _on_pre_deliver, lint_future_dates

_TODAY = date(2026, 12, 26)
_ANSWER = (
    "## 2026-12-25 收盘参考（下一交易日 2026-12-28）\n"
    "正文\n"
    "下一交易日（2026-12-28）盘前若炸板率回落 <30% 再跑 screen_candidates 重判。"
)
_CORPUS = ('{"ok":true,"day":"2026-12-25","next_trade_day":"2026-12-28",'
           '"valid_to":{"T+1":"2026-12-28","T+3":"2026-12-30","T+5":"2027-01-04"}}')


def test_future_date_flagged_without_corpus():
    hits = lint_future_dates(_ANSWER, today=_TODAY)
    assert [h["date"] for h in hits] == ["2026-12-28", "2026-12-28"]
    assert [h["line"] for h in hits] == [1, 3]


def test_future_date_in_corpus_is_exempt():
    assert lint_future_dates(_ANSWER, today=_TODAY, corpus=_CORPUS) == []


def test_future_date_not_in_corpus_still_flagged():
    text = "## 2026-12-25 收盘参考（下一交易日 2026-12-29）"
    hits = lint_future_dates(text, today=_TODAY, corpus=_CORPUS)
    assert [h["date"] for h in hits] == ["2026-12-29"]


def test_empty_corpus_does_not_exempt():
    assert lint_future_dates(_ANSWER, today=_TODAY, corpus="") != []


def test_forecast_horizon_date_is_exempt_in_forecast_context():
    """2026-12-28 E2E：预测型交付的「明日（YYYY-MM-DD）/T+1 走势判断」是 horizon 标签。"""
    today = date(2026, 12, 28)
    assert lint_future_dates(
        "**明日（2026-12-29）1日走势判断：中性偏多（把握 55%）**", today=today) == []
    # 无预测语境的数据陈述式未来日期仍拦（数据幻象）
    assert [h["date"] for h in lint_future_dates(
        "2026-12-29 收盘 1530", today=today)] == ["2026-12-29"]
    # 超出近端交易日窗口的未来日期仍拦
    assert [h["date"] for h in lint_future_dates(
        "明日（2099-01-01）走势判断", today=today)] == ["2099-01-01"]


def test_on_pre_deliver_uses_agent_corpus_for_exemption():
    # 用远未来日期，避免测试随本机时钟日期漂移（_on_pre_deliver 的 today 取 date.today()）
    far = "2099-01-01"
    answer = f"## 收盘参考（下一交易日 {far}）\n下一交易日（{far}）盘前复核。"
    corpus = f'{{"next_trade_day":"{far}"}}'

    class _Agent:
        def observation_corpus(self):
            return corpus

    effs = _on_pre_deliver({"message": answer, "agent": _Agent()})
    assert not any(e.kind == "block" for e in effs), "语料含该日期 ⇒ 证据豁免，不拦截"

    class _NoCorpus:
        def observation_corpus(self):
            return ""

    effs2 = _on_pre_deliver({"message": answer, "agent": _NoCorpus()})
    assert any(e.kind == "block" for e in effs2), "语料为空 ⇒ 保守不豁免，仍拦截"

    effs3 = _on_pre_deliver({"message": answer})     # 无 agent（取不到语料）
    assert any(e.kind == "block" for e in effs3), "无 agent ⇒ 不豁免，仍拦截"