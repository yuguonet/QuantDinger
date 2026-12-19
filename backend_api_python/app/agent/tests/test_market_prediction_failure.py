# -*- coding: utf-8 -*-
"""D22：市场研判失败走显式错误契约，不生成伪中性预测或完整报告。"""
import importlib

_model = importlib.import_module("app.agent.skills.market-prediction.scripts._model")
_run = importlib.import_module("app.agent.skills.market-prediction.scripts.run")


def test_inner_judge_failure_has_no_fake_prediction(monkeypatch):
    judge = importlib.import_module("app.agent.skills._p_up_judge")
    monkeypatch.setattr(judge, "judge_p_up", lambda *args, **kwargs: {
        "ok": False, "reason": "offline judge unavailable"})
    out = _model.predict_market_direction({})
    assert out["ok"] is False
    assert "offline judge unavailable" in out["error"]
    for key in ("direction", "p_up", "confidence", "score"):
        assert key not in out


def test_outer_entry_uses_standard_error_without_building_report(monkeypatch):
    monkeypatch.setattr(_run, "compute_all_factors", lambda: {})
    monkeypatch.setattr(_run, "predict_market_direction", lambda _factors: {
        "ok": False, "error": "offline judge unavailable", "reason": "LLM研判失败"})

    def _forbid(*args, **kwargs):
        raise AssertionError("失败结果不得进入 build_skill_report")

    monkeypatch.setattr(_run, "build_skill_report", _forbid)
    monkeypatch.setattr(_run, "assess_model_health", _forbid)
    out = _run.predict_market()
    assert out["ok"] is False
    assert "offline judge unavailable" in out["error"]
    assert "预测失败" in out["analysis"]
    for key in ("direction", "score", "confidence"):
        assert key not in out
