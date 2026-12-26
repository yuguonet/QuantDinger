# -*- coding: utf-8 -*-
"""P1 审计修复回归（2026-12-26）。

覆盖：H5 C3P 逐 claim / H6 评估健康 / H7 冻结系数保护 / H8 域卡片覆盖校验 /
B1 deliverables 绑定 / B2 域词收口 / B3 适配器走组合根 / B7 卡片去技能参数名 /
M3 sampler 热榜 n / M4 窗口截断保护。
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest


# ── H5 ────────────────────────────────────────────────────────────────────────

def test_h5_c3p_per_claim_evidence_and_horizon(monkeypatch, tmp_path):
    from app.agent.chain import c3p
    monkeypatch.setenv("QD_C3P_ENABLED", "1")
    monkeypatch.setenv("QD_PAIR_DIR", str(tmp_path))
    monkeypatch.setenv("QD_C3P_MAX_CLAIMS", "2")
    ev_calls, pb_calls, pairs = [], [], []

    monkeypatch.setattr(c3p, "current_frame", lambda *a, **k: {"as_of": "2026-10-12"})

    def fake_extract(**kw):
        subj = kw.get("subject")
        ev_calls.append((subj, (kw.get("claim") or {}).get("horizon")))
        return {"ev_ver": "ev1", "condition_key": f"ck-{subj}", "falsifiers": []}

    def fake_pb(code, horizon=1):
        pb_calls.append((code, horizon))
        return 0.5

    monkeypatch.setattr(c3p, "extract_evidence", fake_extract)
    monkeypatch.setattr(c3p, "p_base_of", fake_pb)
    monkeypatch.setattr(c3p._cfd, "coefs_for", lambda ck, refresh=False: None)
    monkeypatch.setattr(c3p._agg, "record_pair",
                        lambda *a, **k: pairs.append((a, k)))

    def _claim(code, hz):
        return {"claim_type": "direction", "subject": code, "subject_kind": "stock",
                "horizon": hz, "predicted": {"direction": "up"}}

    r = c3p.run_for_decision(
        user_query="q", answer="a", tracked=True, decision_id=1,
        claim_ids=[11, 12],
        claims=[_claim("600519", "T+1"), _claim("000001", "T+3")],
        as_of="2026-10-12")

    assert ev_calls == [("600519", "T+1"), ("000001", "T+3")], \
        "证据必须逐 claim 抽取（不能复用 works[0]）"
    assert pb_calls == [("600519", 1), ("000001", 3)], \
        "对照臂 p_base 必须按 claim 自身 horizon 取"
    assert len(pairs) == 2
    assert pairs[0][1]["condition_key"] == "ck-600519"
    assert pairs[1][1]["condition_key"] == "ck-000001"
    assert pairs[1][1]["extra"]["subject"] == "000001"
    assert pairs[1][1]["extra"]["horizon"] == "T+3"
    assert r["n_pairs"] == 2 and r["degraded"] is True
    assert r["evidence"]["condition_key"] == "ck-600519"


# ── H6 ────────────────────────────────────────────────────────────────────────

def test_h6_eval_cycle_reads_evaluation_errors(monkeypatch):
    from app.agent.chain import evaluator as E
    from app.agent.chain import maintenance as M
    monkeypatch.setattr(E, "_persist_worker_health", lambda *a, **k: None)
    monkeypatch.setattr(E, "_worker_health", {
        "total_runs": 0, "total_successes": 0, "total_failures": 0,
        "consecutive_failures": 0, "last_run_at": "",
        "last_success_at": None, "last_error": None})

    monkeypatch.setattr(M, "run_post_market_maintenance",
                        lambda *a, **k: {"auto_evaluate": {
                            "evaluation": {"evaluated": 5, "errors": 0}}})
    r_ok = E._run_eval_cycle()
    assert r_ok["status"] == "ok" and E._worker_health["last_success_at"]

    monkeypatch.setattr(M, "run_post_market_maintenance",
                        lambda *a, **k: {"auto_evaluate": {
                            "evaluation": {"evaluated": 0, "errors": 1,
                                           "error": "db down"}}})
    r_err = E._run_eval_cycle()
    assert r_err["status"] == "error", \
        "evaluation 子键有错必须判失败（旧判据只看顶层 error）"
    assert E._worker_health["total_failures"] == 1
    assert E._worker_health["consecutive_failures"] == 1
    assert "db down" in (E._worker_health["last_error"] or "")


# ── H7 ────────────────────────────────────────────────────────────────────────

def test_h7_horizon_weights_restored_on_exception_and_success(monkeypatch):
    from app.agent.chain.frozen_predict import predict as P
    from app.agent.chain.frozen_predict import model as M
    calls = []

    monkeypatch.setattr(P, "_horizon_weights", lambda h: {"pred_bias": 9.9})
    monkeypatch.setattr(M, "load_pred_weights",
                        lambda data=None: calls.append(data) or True)

    def boom(*a, **k):
        raise RuntimeError("bad features")

    monkeypatch.setattr(P, "stock_raw_features", boom)
    klines = [{"date": "2026-01-01"}] * P.MIN_BARS
    with pytest.raises(RuntimeError):
        P.predict_next_day(klines, [], horizon=2)
    assert calls[0] == {"pred_bias": 9.9}
    assert calls[-1] is None, "异常路径也必须还原冻结 T+1 系数"

    # 正常路径同样还原
    calls.clear()
    monkeypatch.setattr(P, "stock_raw_features", lambda *a, **k: {})
    monkeypatch.setattr(P, "beta_regime", lambda *a, **k: {"regime": "x", "beta": 0.1})
    monkeypatch.setattr(P, "zhuang_signal", lambda *a, **k: {"score": 0.0})
    monkeypatch.setattr(M, "predict_from_features",
                        lambda **k: {"p_up": 0.5, "score": 50.0,
                                     "exp_ret_bp": 0.0, "breakdown": {}})
    out = P.predict_next_day(klines, [], horizon=2)
    assert out is not None and out["horizon"] == 2
    assert calls == [{"pred_bias": 9.9}, None]


# ── H8 ────────────────────────────────────────────────────────────────────────

def test_h8_enabled_domain_card_coverage_fail_fast():
    from app.agent.domain_profiles import (
        ProfileCoverageError, _check_enabled_coverage, load_profile,
    )
    _check_enabled_coverage({k: load_profile(k) for k in ("finance", "code")})
    with pytest.raises(ProfileCoverageError):
        _check_enabled_coverage({})   # 默认 enabled 的 finance 缺卡 ⇒ coverage_gap


# ── B1 ────────────────────────────────────────────────────────────────────────

def test_b1_deliverables_binding_domain_gated():
    from app.agent.domain_packs import wiring
    assert wiring.resolve("finance", "deliverables") is not None
    assert wiring.deliverables(["finance"], "分析3只股票") == ["3 只股票"]
    assert wiring.deliverables(["code"], "分析3只股票") == []
    assert wiring.deliverables([], "分析3只股票") == ["3 只股票"]


# ── B2 ────────────────────────────────────────────────────────────────────────

def test_b2_followup_and_code_pattern_are_card_driven(monkeypatch):
    from app.agent import qd_service as S
    from app.agent.chain import claims as C

    monkeypatch.setattr(C, "classify_domain", lambda q, a="": "finance")
    assert S._followup_allows_code("继续分析一下") is True
    monkeypatch.setattr(C, "classify_domain", lambda q, a="": "code")
    assert S._followup_allows_code("继续分析一下") is False
    monkeypatch.setattr(C, "classify_domain", lambda q, a="": "general")
    assert S._followup_allows_code("继续分析一下") is True

    rx = S._subject_code_re()
    assert rx is not None and any(
        m.group(0) == "600519" for m in rx.finditer("分析600519"))

    single, screen, rules = S._skill_signals()
    assert "单只" in single and "全市场" in screen and rules


# ── B3 ────────────────────────────────────────────────────────────────────────

def test_b3_domain_adapter_goes_through_wiring():
    from app.agent.chain.adapter import domain_adapter
    ad = domain_adapter()
    assert ad is not None and hasattr(ad, "get_daily_bars")
    assert domain_adapter("no_such_domain") is None


# ── B7 ────────────────────────────────────────────────────────────────────────

def test_b7_regime_card_emits_intent_without_skill_param():
    from app.agent.cards.regime_winrate import module as R
    text, gap, _n = R._fmt_cell(
        "trend_up", "low",
        [("T+1", {"days": 10, "hits": 1, "n": 10, "by_verdict": {}}, 0.6)])
    assert gap is not None and gap < 0
    assert "收紧意图" in text
    assert "max_candidates" not in text and "kwargs" not in text


# ── M3 ────────────────────────────────────────────────────────────────────────

def test_m3_sampler_hot_rank_respects_n(monkeypatch):
    from app.agent.chain import sampler
    from app.agent.tools._provider import ToolProvider as TP

    class _Prov:
        def get(self, name):
            if name == "stock_rank":
                return lambda view="hot", date="": {
                    "count": 5, "total": 5,
                    "stocks": [{"code": f"60000{i}"} for i in range(5)]}
            return None

    monkeypatch.setattr(TP, "get_or_build", classmethod(lambda cls: _Prov()))
    src = sampler._default_sources()
    out = src["hot_rank"](3)
    assert out["count"] == 3 and len(out["stocks"]) == 3
    assert out["total"] == 5


# ── M4 ────────────────────────────────────────────────────────────────────────

def test_m4_capped_window_not_covering_from_date_returns_none(monkeypatch):
    from app.agent.chain import adapter as A
    from app.agent.chain import evaluator as E

    base = date(2026, 11, 1)
    rows = [{"date": (base + timedelta(days=i)).isoformat(),
             "open": 10.0, "high": 11.0, "low": 9.0,
             "close": 10.0 + i, "volume": 100} for i in range(10)]

    class _Ad:
        def get_daily_bars(self, code, n=30):
            return rows[:n]

    monkeypatch.setattr(A, "domain_adapter", lambda *a, **k: _Ad())
    monkeypatch.setenv("QD_EVAL_KLINE_MAX", "10")
    assert E._get_actual_return("600000", date(2020, 1, 1), 3) is None

    monkeypatch.setenv("QD_EVAL_KLINE_MAX", "500")
    assert E._get_actual_return("600000", base, 3) is not None