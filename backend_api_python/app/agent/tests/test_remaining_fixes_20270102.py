# -*- coding: utf-8 -*-
"""剩余项最小修复守卫（2027-01-02）：P0-5 / P0-6 / P0-7 / P1-1 / P1-5 / P1-12。

- P0-5：① 扫描放宽（unresolvable 且无 resolution 也扫）；② 判据②读 last_bar_date（不是 as_of）；
- P0-6：回评取数显式 adjust="none"（不复权，与 universe_stats 裸 close 对齐）；
- P0-7：退出日按交易日历（nth_trading_day）定位，停牌错位/数据未到 ⇒ truncated；
- P1-1：域未知 ⇒ 不做域特定交付核对（_delivery_check_enabled False）；
- P1-5：会话条数 ≥90% 上限有告警（_session_limit 单一解析点）；
- P1-12：tail 对拍基线已落 data/metrics（非 tmp）。
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest


# ── P0-7 / P0-6：交易日历定位 + adjust="none" ────────────────────────────

class _FakeAdapter:
    def __init__(self, bars):
        self._bars = bars
        self.calls = []

    def get_daily_bars(self, code, n=30, adjust=""):
        self.calls.append({"code": code, "n": n, "adjust": adjust})
        return list(self._bars)


def _cal_bars(days):
    return [{"date": d.isoformat(), "open": 10.0, "high": 10.5, "low": 9.5,
             "close": 10.0 + i, "volume": 100} for i, d in enumerate(days)]


def test_p0_7_exit_by_trading_calendar_and_adjust_none(monkeypatch):
    from app.agent.chain import adapter as _adapter
    from app.agent.chain.evaluator import _get_actual_return
    from app.utils.trading_calendar import nth_trading_day

    exec_d = date(2026, 12, 1)
    days = [exec_d] + [nth_trading_day(exec_d, k) for k in range(1, 7)]
    ad = _FakeAdapter(_cal_bars(days))
    monkeypatch.setattr(_adapter, "domain_adapter", lambda: ad)

    r = _get_actual_return("600519", exec_d, 3)
    assert r is not None
    assert ad.calls and ad.calls[0]["adjust"] == "none", "回评必须显式要不复权"
    assert r["exit_date"] == nth_trading_day(exec_d, 3).isoformat()
    assert r["truncated"] is False
    assert r["last_bar_date"] == days[-1].isoformat()


def test_p0_7_suspension_marks_truncated(monkeypatch):
    """目标退出日停牌（bar 缺失）⇒ 退出 bar 晚于目标日 ⇒ truncated=True（不得定论）。"""
    from app.agent.chain import adapter as _adapter
    from app.agent.chain.evaluator import _get_actual_return
    from app.utils.trading_calendar import nth_trading_day

    exec_d = date(2026, 12, 1)
    t1 = nth_trading_day(exec_d, 1)
    t3 = nth_trading_day(exec_d, 3)
    t4 = nth_trading_day(exec_d, 4)
    ad = _FakeAdapter(_cal_bars([exec_d, t1, t3, t4]))   # T+2 停牌，无 bar
    monkeypatch.setattr(_adapter, "domain_adapter", lambda: ad)

    r = _get_actual_return("600519", exec_d, 2)
    assert r is not None
    assert r["exit_date"] == t3.isoformat()
    assert r["truncated"] is True, "目标日停牌导致的错位必须标 truncated"


def test_p0_7_missing_tail_marks_truncated(monkeypatch):
    """数据没走到目标日（尾部缺失）⇒ truncated=True。"""
    from app.agent.chain import adapter as _adapter
    from app.agent.chain.evaluator import _get_actual_return
    from app.utils.trading_calendar import nth_trading_day

    exec_d = date(2026, 12, 1)
    t1 = nth_trading_day(exec_d, 1)
    ad = _FakeAdapter(_cal_bars([exec_d, t1]))
    monkeypatch.setattr(_adapter, "domain_adapter", lambda: ad)

    r = _get_actual_return("600519", exec_d, 3)
    assert r is not None
    assert r["truncated"] is True


# ── P0-5：判据② 读 last_bar_date；扫描放宽 ───────────────────────────────

def _claim(fail_n):
    return {"id": 9, "claim_type": "direction", "subject": "600519",
            "subject_kind": "stock", "horizon": "T+1",
            "predicted": {"dir": "bullish"}, "verify_fail_count": fail_n}


def test_p0_5_last_bar_date_stale_fires_delisted(monkeypatch):
    from app.agent.chain import resolver as rs
    from app.agent.domain_packs.finance.resolver import resolve_finance

    stale = (date.today() - timedelta(days=40)).isoformat()
    monkeypatch.setattr(rs, "fetch_actual", lambda *a, **k: {
        "pct": -5.0, "dir": "bearish", "as_of": stale, "last_bar_date": stale,
        "source": "x", "hold_days": 1, "hold_days_expected": 1,
        "truncated": False, "windows": {}})
    res = resolve_finance(_claim(5), date.today(), use_judge=False, deps=rs._resolver_deps())
    assert res["verdict"] == "delisted" and res["verdict_score"] == 0.0


def test_p0_5_recent_last_bar_not_delisted_even_if_as_of_stale(monkeypatch):
    """判据②必须读 last_bar_date：as_of 陈旧但最后一根 K 线是新的 ⇒ 不判退市。"""
    from app.agent.chain import resolver as rs
    from app.agent.domain_packs.finance.resolver import resolve_finance

    stale = (date.today() - timedelta(days=40)).isoformat()
    monkeypatch.setattr(rs, "fetch_actual", lambda *a, **k: {
        "pct": 2.0, "dir": "bullish", "as_of": stale,
        "last_bar_date": date.today().isoformat(),
        "source": "x", "hold_days": 1, "hold_days_expected": 1,
        "truncated": False, "windows": {}})
    res = resolve_finance(_claim(5), date.today(), use_judge=False, deps=rs._resolver_deps())
    assert res["verdict"] != "delisted"


def test_p0_5_scan_includes_unresolvable_without_resolution():
    """结构守卫：扫描条件必须含 unresolvable 且无 resolution 的分支（否则不可达）。"""
    src = Path(__file__).resolve().parents[1] / "chain" / "account_store.py"
    text = src.read_text(encoding="utf-8")
    assert "c.status = 'unresolvable'" in text
    assert "NOT EXISTS (SELECT 1 FROM qd_agent_resolutions r" in text


# ── P1-1：域未知不做域特定核对 ─────────────────────────────────────────

def test_p1_1_delivery_check_disabled_when_domain_unknown():
    from app.agent.qd_sdk.agent import SDKBridgeAgent

    assert SDKBridgeAgent._delivery_check_enabled(
        SimpleNamespace(_run_domains=lambda: [])) is False
    assert SDKBridgeAgent._delivery_check_enabled(
        SimpleNamespace(_run_domains=lambda: ["finance"])) is True


# ── P1-5：会话上限单一解析点 ─────────────────────────────────────────────

def test_p1_5_session_limit_parsing(monkeypatch):
    from app.agent.qd_sdk.agent import SDKBridgeAgent
    monkeypatch.delenv("QD_SDK_SESSION_LIMIT", raising=False)
    assert SDKBridgeAgent._session_limit(object()) == 400
    monkeypatch.setenv("QD_SDK_SESSION_LIMIT", "0")
    assert SDKBridgeAgent._session_limit(object()) == 0
    monkeypatch.setenv("QD_SDK_SESSION_LIMIT", "abc")
    assert SDKBridgeAgent._session_limit(object()) == 400


# ── P1-12：对拍基线落 data/metrics ───────────────────────────────────────

def test_p1_12_tail_replay_baseline_in_data_metrics():
    p = Path(__file__).resolve().parents[1] / "data" / "metrics" / "tail_replay_result_20270101.json"
    assert p.exists() and p.stat().st_size > 0
