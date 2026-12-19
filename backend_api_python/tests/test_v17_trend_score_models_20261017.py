# -*- coding: utf-8 -*-
r"""V17：趋势评分**双模型身份标识**守卫（2026-10-17）。

★ 背景（tmp/llm_four_dimension_audit_20261017.md 审计实锤）
  「分析600519」实测：`_technical_analysis` 综合 34 分看空（趋势维 17），
  `_bull_bear_research` 多空 50 分中性（trend_score 52）——同一只股票、同一天
  数据，两个工具给出矛盾结论，最终报告把矛盾误诊为"多空因子对冲"。
  根因**不是**某一方算错，而是两套评分模型输出**同名键 `trend_score` 却无
  身份标识**，下游无法区分口径：
    · analysis_tools._analyze_trend   → 复合共振模型（多指标加权+共振过滤+
      背离+量能，trend_composite）
    · _bull_bear_research._analyze_trend → 五维加权模型（ma/macd/rsi/boll/kdj
      × _BB_DEFAULT_WEIGHTS，校准命名空间 _bull_bear_research，bb5_weighted）
  两模型并存是**设计使然**（各自服务不同消费方与校准闭环，2026-10-14
  D-1 键名对齐即有定论，见 test_v9_factor_weight_keys_20261014.py）。

★ 修复方式（最小改动、零降智）
  不做"统一"（那会删掉 bull_bear 的校准模型，违反禁止降智红线），而是给两个
  输出各加 `score_model` 自证身份 + docstring 交叉声明。本守卫钉死三件事：
    ① 两个模型的 `score_model` 键必须存在且取值不同（身份不丢）；
    ② bull_bear 不得被改成转调 analysis_tools（防"好心合并"删模型）；
    ③ 数值行为用合成数据对拍（不联网），确认两边都能正常出分。

★ 测试纪律
  合成 OHLCV（同 test_v7 惯例）：网络抖会让测试假红，而我们要守的是
  "算法与身份是否在位"，与数据真假无关。
"""
from __future__ import annotations

import ast
import math
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[1]

# K1（2026-12-18）finance 层重构：_bull_bear_research 模块已删——五维加权模型
# （bb5_weighted）随之退役，仅复合共振模型留存于 analysis_tools._analyze_trend。
# 本守卫改为锁：① 复合模型 score_model 身份证在位；② docstring 交叉声明仍提醒
# "曾有五维口径"（防后人再建同名键无标识的模型）；③ 合成数据下出分正常。
_TAG_COMPOSITE = "trend_composite(共振+背离+量能+波动)"


def _ohlcv(n: int = 130):
    """合成 OHLCV：趋势 + 双周期波动 + 微噪（复刻 test_v7 的生成器口径）。"""
    highs, lows, closes, volumes = [], [], [], []
    v = 10.0
    for i in range(n):
        v += math.sin(i / 5.0) * 0.35 + math.cos(i / 13.0) * 0.2
        v *= 1.001
        c = round(v, 4)
        closes.append(c)
        highs.append(round(c + 0.3 + 0.1 * math.sin(i / 3.0), 4))
        lows.append(round(max(0.5, c - 0.3 - 0.1 * math.cos(i / 4.0)), 4))
        volumes.append(int(1_000_000 + 200_000 * math.sin(i / 7.0)))
    return {"high": highs, "low": lows, "close": closes, "volume": volumes}


@pytest.fixture()
def _patched_ohlcv(monkeypatch):
    """把 analysis_tools 的 _fetch_ohlcv 换成合成数据（隔离网络）。"""
    from app.agent.tools.finance import analysis_tools
    data = _ohlcv()
    monkeypatch.setattr(analysis_tools, "_fetch_ohlcv", lambda code, days: data)
    return analysis_tools


def test_composite_model_self_identifies(_patched_ohlcv):
    """① 复合模型必须带 score_model 身份证（身份标识不丢）。"""
    analysis_tools = _patched_ohlcv
    a = analysis_tools._analyze_trend("600519")
    assert "error" not in a, f"canonical 模型异常: {a}"
    assert a.get("score_model") == _TAG_COMPOSITE, (
        f"复合模型身份证被改/丢了: {a.get('score_model')!r}")


def test_docstring_declares_historical_bb5_caliber():
    """② docstring 交叉声明：提醒"曾有五维加权口径"，防新建同名键无标识模型。"""
    src = Path(analysis_tools_path()).read_text(encoding="utf-8")
    assert "_bull_bear_research" in src and "五维加权模型" in src, (
        "docstring 丢失历史双口径声明——后人可能再建同名键 trend_score 无标识")


def analysis_tools_path() -> Path:
    return _BACKEND / "app" / "agent" / "tools" / "finance" / "analysis_tools.py"


def test_composite_model_produces_score(_patched_ohlcv):
    """③ 合成数据下复合模型正常出分（0-100，关键键在位）。"""
    analysis_tools = _patched_ohlcv
    a = analysis_tools._analyze_trend("600519")
    s = a.get("trend_score")
    assert isinstance(s, (int, float)) and 0 <= s <= 100, f"分数异常: {s}"
    assert a.get("trend"), "缺趋势判定"
    assert "resonance" in a, "复合模型丢了共振结构"
