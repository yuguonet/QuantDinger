# -*- coding: utf-8 -*-
"""交付前校验「定向修复」与分位误报语境豁免回归（2026-12-26）。

- 布林带 %B 的「带内 X% 分位」/「全市场分位前 X%」不是统计分位 ⇒ 不判「未标期间」；
- 真·分位没带期间仍命中；
- num_linter 命中 block 带 `repair: True`（宿主据此先试 1 轮定向修复）；
  复验轮（ctx revalidate=True）不重复落 metric/annotate；
- `_card_apply` 把 block payload 的 `repair` 透传进 block.metadata；
- `repair_blocked_text`：成功（含代码块剥壳）/ 拒绝空、原样、缩水、复述报告、异常。
"""
from __future__ import annotations

import types

import pytest

import app.agent.llm as llm_mod
from app.agent.cards.num_linter.module import (
    _on_pre_deliver, lint_percentile_without_period)
from app.agent.cards.runtime import CardSpec, Effect, Emission
from app.agent.qd_agent import QDAgent
from app.agent.qd_deliver_repair import repair_blocked_text

_BOLL = "布林带：价格处于带内 40.66% 分位，带宽 16.36%"
_FLAG = "该股在行业中处于 75% 分位，偏高"
_FIXED = "## 标题\n" + "内容 " * 40 + "（已补期间）"


def test_bollinger_band_percentile_is_not_flagged():
    assert lint_percentile_without_period(_BOLL) == []
    assert lint_percentile_without_period("候选池全市场分位前 15%") == []


def test_real_percentile_without_period_still_flagged():
    hits = lint_percentile_without_period(_FLAG)
    assert [h["kind"] for h in hits] == ["percentile_no_period"]


def test_block_payload_marks_repair_and_revalidate_skips_metrics():
    effs = _on_pre_deliver({"message": _FLAG})
    blocks = [e for e in effs if e.kind == "block"]
    assert len(blocks) == 1 and blocks[0].payload.get("repair") is True
    assert any(e.kind == "metric" for e in effs)

    effs2 = _on_pre_deliver({"message": _FLAG, "revalidate": True})
    assert [e.kind for e in effs2] == ["block"], "复验轮不重复落 metric/annotate"


def _fake_resp(content):
    return types.SimpleNamespace(content=content)


def test_repair_blocked_text_success_and_fences(monkeypatch):
    seen = {}

    def _complete(messages, **kw):
        seen["messages"] = messages
        seen["kw"] = kw
        return _fake_resp("```\n" + _FIXED + "\n```")

    monkeypatch.setattr(llm_mod, "complete", _complete)
    got = repair_blocked_text(_FLAG, "【交付前校验·拦截】\n- 第1行...")
    assert got == _FIXED
    assert seen["kw"]["temperature"] == 0.0


@pytest.mark.parametrize("content", ["", "<same>", "【交付前校验·拦截】又贴回来了", "短"])
def test_repair_rejects_unusable_output(monkeypatch, content):
    if content == "<same>":
        content = _FLAG
    monkeypatch.setattr(llm_mod, "complete",
                        lambda *a, **k: _fake_resp(content))
    assert repair_blocked_text(_FLAG, "报告") is None


def test_repair_swallows_exception(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("llm down")

    monkeypatch.setattr(llm_mod, "complete", _boom)
    assert repair_blocked_text(_FLAG, "报告") is None


def test_card_apply_passes_repair_flag_through_block_metadata():
    card = CardSpec(id="num_linter", name="x", layer="immunity", generic=True,
                    version=3, kind="online", fail_mode="fail-open",
                    status="active", impl="", hooks=["pre_deliver"],
                    metrics=[], switch_env="", switch_default="")
    em = Emission(card=card, status="active", effects=[
        Effect("block", {"message": "【交付前校验·拦截】", "repair": True},
               terminal=True)])
    host = types.SimpleNamespace(trace=None, _qd_cards_active=[],
                                 _qd_cards_injected=[])
    block, _inj = QDAgent._card_apply(host, [em], phase="pre_deliver")
    assert block and block["metadata"].get("repair") is True
    assert "【交付前校验·拦截】" in block["output"]


def test_card_apply_aggregates_multiple_blocks():
    """2026-12-28 E2E 审核：多卡同 hook block 不再后者覆盖前者（报告须合并）。"""
    def _card(cid, prio=0):
        return CardSpec(id=cid, name=cid, layer="eval", generic=True,
                        version=1, kind="online", fail_mode="fail-open",
                        status="active", impl="", hooks=["pre_deliver"],
                        metrics=[], switch_env="", switch_default="")

    ems = [
        Emission(card=_card("prediction"), status="active", effects=[
            Effect("block", {"message": "【预测件不完整】缺动作建议", "repair": True},
                   terminal=True)]),
        Emission(card=_card("num_linter"), status="active", effects=[
            Effect("block", {"message": "【交付前校验·拦截】第1行", "repair": True},
                   terminal=True)]),
    ]
    host = types.SimpleNamespace(trace=None, _qd_cards_active=[],
                                 _qd_cards_injected=[])
    block, _inj = QDAgent._card_apply(host, ems, phase="pre_deliver")
    assert block["metadata"].get("repair") is True
    assert block["metadata"].get("cards") == ["prediction", "num_linter"]
    assert "【预测件不完整】" in block["output"]
    assert "【交付前校验·拦截】" in block["output"]