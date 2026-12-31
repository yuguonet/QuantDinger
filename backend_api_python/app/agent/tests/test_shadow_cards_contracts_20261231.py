# -*- coding: utf-8 -*-
"""shadow 卡最小契约回归（2026-12-31 预测单一真源合并配套）。

背景：P1 卡片审计发现两类问题——
  1. 死钩子：`ledger` / `web_ref` 注册了 SDK 路径**从不派发**的 hook
     （on_compact / on_replan），Effect 从未被应用（死注册）；
  2. shadow 卡无最小测试：`ledger` 的覆盖率指标、`web_ref` 的停用语义
     都没有"坏了会红"的回归用例。

本测试锁定（坏了即红）：
  · on_compact / on_replan 不再有任何订阅（死钩子清零）；
  · `ledger` 只注册已派发钩子（post_action / pre_deliver / post_deliver），
    且 pre_deliver 产出 ledger_coverage_data / tool_call_total 两指标 + 注入；
  · `web_ref` manifest 与 switch 一致停用语义（status=disabled、hooks 空、
    switch default=off），module.register 不再注册任何 hook。
"""
from __future__ import annotations

import pytest


@pytest.fixture()
def runtime_with_cards():
    """全新 runtime + 全量卡片装载（不污染进程级单例）。"""
    from app.agent.cards.runtime import CardRuntime
    from app.agent.cards.registry import load_registry
    rt = CardRuntime()
    load_registry(rt, force=True)
    return rt


def test_dead_hooks_have_no_subscriptions(runtime_with_cards):
    """on_compact / on_replan 是 SDK 路径从不派发的死钩子——清零后不得再有订阅。"""
    rt = runtime_with_cards
    assert rt._hooks.subscriptions("on_compact") == [], \
        "on_compact 死钩子复活（ledger/web_ref 曾在此死注册）"
    assert rt._hooks.subscriptions("on_replan") == [], \
        "on_replan 死钩子复活（web_ref 曾在此死注册）"


def test_ledger_registers_only_dispatched_hooks(runtime_with_cards):
    """ledger 只注册已派发钩子，且 pre_deliver 产出两指标 + 注入。"""
    from app.agent.cards.ledger import module as led
    rt = runtime_with_cards
    subs = [s for s in rt._hooks._items.values()
            if s.owner is not None and s.owner.id == "ledger"]
    hooks = sorted(s.hook for s in subs)
    assert hooks == ["post_action", "post_deliver", "pre_deliver"], \
        f"ledger 注册钩子异常: {hooks}"
    # pre_deliver 契约：两指标 + inject_context（shadow 卡照常执行，宿主不应用 Effect）
    effs = led._on_pre_deliver({"run_id": "test-ledger-contract"})
    kinds = [e.kind for e in effs]
    assert "metric" in kinds and "inject_context" in kinds
    metrics = {e.payload.get("metric") for e in effs if e.kind == "metric"}
    assert {"ledger_coverage_data", "tool_call_total"} <= metrics


def test_web_ref_disabled_contract():
    """web_ref 停用语义三处一致：manifest status=disabled、hooks 空、switch off。

    此前 status: active 与 switch default: off 并存，registry 的 _status_and_default
    会把二者对齐成 disabled，但 manifest 仍谎报 active——本测试锁定诚实终态。
    """
    from pathlib import Path
    import yaml
    cdir = Path(__file__).resolve().parents[1] / "cards" / "web_ref"
    data = yaml.safe_load((cdir / "card.yaml").read_text(encoding="utf-8"))
    assert data["status"] == "disabled", "web_ref manifest 不得再谎报 active"
    assert data["hooks"] == [], "web_ref 无已派发钩子，hooks 必须为空"
    assert str(data["switch"]["default"]).lower() == "off", \
        "web_ref switch 默认必须 off（2026-12-24 用户裁定关停）"
    # module.register 不得注册任何 hook（死注册已清）
    from app.agent.cards.runtime import CardRuntime
    rt = CardRuntime()
    from app.agent.cards.web_ref import module as wr
    card = rt.card("web_ref")
    if card is None:
        # registry 未装载时直接构造 spec 验证 register 无副作用
        from app.agent.cards.runtime import CardSpec
        card = CardSpec(id="web_ref", name="web_ref", layer="cognition",
                        generic=True, version=1, kind="online",
                        fail_mode="fail-open", status="disabled",
                        impl="app/agent/cards/web_ref/module.py", hooks=[],
                        metrics=[], switch_env="QD_WEB_REF", switch_default="off")
    wr.register(rt, card)
    assert rt._hooks.subscriptions("on_replan") == [], \
        "web_ref.register 不得再注册 on_replan（死注册）"
