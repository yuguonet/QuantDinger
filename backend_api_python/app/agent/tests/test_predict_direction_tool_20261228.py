# -*- coding: utf-8 -*-
"""P0-5 阶段 0 补完：方向概率工具 `predict_direction_prob`（2026-12-28）。

- 封装 C3P `p_base_of(code, horizon)`，输出 p_up（calibrated）；
- 数据不足返回 null 不兜底 0.5；单票异常 fail-open 为 ok=false；
- horizon 标签经 `label_spec.hold_days` 严格校验（未知拒绝）。
"""
from __future__ import annotations

import pytest

from app.agent.chain import c3p as C3P
from app.agent.tools._provider import ToolProvider

_PREDICT = ToolProvider.get_or_build().get("predict_direction_prob")
class _PT:
    predict_direction_prob = staticmethod(_PREDICT)
PT = _PT


def test_direction_prob_returns_p_up_and_null_on_missing(monkeypatch):
    seen = {}

    def _fake(code, horizon=1):
        seen.setdefault("calls", []).append((code, horizon))
        return 0.49 if code == "600519" else None

    monkeypatch.setattr(C3P, "p_base_of", _fake)
    got = PT.predict_direction_prob("600519, 000001", "T+1")
    assert got["horizon"] == "T+1" and got["horizon_days"] == 1
    by = {x["code"]: x for x in got["items"]}
    assert by["600519"]["ok"] is True and by["600519"]["p_up"] == 0.49
    assert by["000001"]["ok"] is False and by["000001"]["p_up"] is None
    assert "p_up" in got["probability_meaning"]
    assert seen["calls"] == [("600519", 1), ("000001", 1)]


def test_direction_prob_horizon_days_and_validation(monkeypatch):
    seen = []
    monkeypatch.setattr(C3P, "p_base_of",
                        lambda code, horizon=1: seen.append(horizon) or 0.5)
    got = PT.predict_direction_prob("600519", "T+3")
    assert got["horizon_days"] == 3 and seen == [3]
    with pytest.raises(ValueError):
        PT.predict_direction_prob("600519", "T+999")
    with pytest.raises(ValueError):
        PT.predict_direction_prob("", "T+1")


def test_direction_prob_single_code_error_is_fail_open(monkeypatch):
    def _boom(code, horizon=1):
        raise RuntimeError("db down")

    monkeypatch.setattr(C3P, "p_base_of", _boom)
    got = PT.predict_direction_prob("600519", "T+1")
    it = got["items"][0]
    assert it["ok"] is False and it["p_up"] is None and "db down" in it["reason"]
