# -*- coding: utf-8 -*-
"""A1：CardRuntime / registry 单测。"""
from __future__ import annotations
from ...paths import AGENT_ROOT, backend_root

import os
import sys
from pathlib import Path

sys.path.insert(0, str(backend_root()))

from app.agent.cards.runtime import CardRuntime, CardSpec, Effect
from app.agent.cards import registry


def _card(cid="t", status="shadow", kind="online", env="QD_T_CARD"):
    return CardSpec(id=cid, name=cid, layer="meta", generic=True, version=1,
                    kind=kind, fail_mode="fail-open", status=status,
                    impl="", hooks=[], metrics=[], switch_env=env,
                    switch_default=status)


def test_manifest_validate_required_fields():
    errs = registry._validate({"id": "x"}, Path("x"))
    assert any("缺字段" in e for e in errs)


def test_effective_status_env_overrides_manifest():
    c = _card(status="shadow")
    os.environ.pop("QD_T_CARD", None)
    assert c.effective_status() == "shadow"
    os.environ["QD_T_CARD"] = "active"
    assert c.effective_status() == "active"
    os.environ["QD_T_CARD"] = "off"
    assert c.effective_status() == "disabled"
    os.environ.pop("QD_T_CARD", None)


def test_emit_filters_disabled_and_orders():
    rt = CardRuntime()
    c1 = _card("c1", status="shadow")
    c2 = _card("c2", status="shadow")
    seen = []
    rt.register(c1, "pre_action", lambda ctx: (seen.append("c1") or [Effect("advise", "1")]), 10)
    rt.register(c2, "pre_action", lambda ctx: (seen.append("c2") or [Effect("advise", "2")]), 50)
    rt.begin_turn("r1")
    os.environ["QD_T_CARD"] = "off"
    out = rt.emit("pre_action", {"run_id": "r1"})
    assert out == [] and seen == []
    os.environ["QD_T_CARD"] = "shadow"
    out = rt.emit("pre_action", {"run_id": "r1"})
    assert seen == ["c2", "c1"]
    assert [e.status for e in out] == ["shadow", "shadow"]
    os.environ.pop("QD_T_CARD", None)


def test_global_budget_drops_active_inject():
    rt = CardRuntime()
    c = _card("big", status="active")
    rt.register(c, "pre_deliver",
                lambda ctx: [Effect("inject_context", "x" * 10000)], 10)
    rt.begin_turn("r2")
    os.environ["QD_CARD_CTX_BUDGET"] = "10"
    out = rt.emit("pre_deliver", {"run_id": "r2"})
    assert out and out[0].status == "active"
    assert out[0].effects == []
    os.environ.pop("QD_CARD_CTX_BUDGET", None)


def test_prompt_card_switch():
    registry.reset_for_tests()
    rt = CardRuntime()
    cards = registry.load_registry(rt, force=True)
    assert any(c.id == "self_check" for c in cards)
    os.environ["QD_CARD_SELFCHECK"] = "on"
    txt = rt.prompt_text()
    assert "回答前" in txt
    os.environ["QD_CARD_SELFCHECK"] = "off"
    assert "回答前" not in rt.prompt_text()
    os.environ.pop("QD_CARD_SELFCHECK", None)