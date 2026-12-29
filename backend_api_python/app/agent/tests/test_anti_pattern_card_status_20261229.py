# -*- coding: utf-8 -*-
"""anti_pattern 卡裁判覆盖与熔断口径对齐回归（2026-12-29 实盘循环）。

根因链（trace 实证 run e910ca62c45d）：
  1. step5 read_artifact 传 24 段 json_paths（上限 16）→ 参数可修正失败；
     生产断路器 tool_fail 首败豁免（不 ban），但 **anti_pattern 卡** 自己的
     `tool_fail_ban` 规则按「任意失败即永久 ban」记账；
  2. 裁判 12-28 已把 anti_pattern 判为 shadow（gap=-0.06），但
     `CardSpec.effective_status()` 取值顺序 `env > switch_default > status`
     让 manifest 的 switch.default=active 架空了裁判覆盖 → 卡片仍按 active
     在 execute_action 前置拦截，read_artifact 改正为 16 段仍被拒（step6/9…）；
  3. 阻断在 `_execute_action_impl` 之前返回，生产 no_progress（含 5 次摘除
     工具面）根本没机会计数 ⇒ 模型同参重发到 step19 步数将尽，共 14 步空转。

本文件钉住：裁判覆盖压过 manifest switch.default；shadow 卡不应用 block；
anti_pattern 的 tool_fail 记账跟随宿主熔断台账（单一 owner）。
"""
from __future__ import annotations

import json
import types

from app.agent.cards.anti_pattern import module as ap
from app.agent.cards.registry import _status_and_default
from app.agent.cards.runtime import CardSpec, Effect, Emission


def _write_override(cdir, status="shadow", expires="2099-01-01"):
    (cdir / "judge.override.json").write_text(
        json.dumps({"status": status, "reason": "test", "expires": expires}),
        encoding="utf-8",
    )


def test_judge_override_supersedes_manifest_switch_default(tmp_path):
    data = {"status": "active", "switch": {"env": "QD_CARD_X", "default": "active"}}
    _write_override(tmp_path)
    st, default = _status_and_default(data, tmp_path)
    assert (st, default) == ("shadow", "shadow")
    card = CardSpec(id="x", name="x", layer="", generic=True, version=1,
                    kind="online", fail_mode="fail-open", status=st, impl="",
                    switch_env="QD_CARD_X", switch_default=default)
    assert card.effective_status() == "shadow"


def test_expired_or_missing_override_keeps_manifest_precedence(tmp_path):
    data = {"status": "active", "switch": {"env": "QD_CARD_X", "default": "active"}}
    _write_override(tmp_path, expires="2020-01-01")
    assert _status_and_default(data, tmp_path) == ("active", "active")
    (tmp_path / "judge.override.json").unlink()
    # 无覆盖时保留原优先级：web_ref 型（manifest active + switch off）仍关停
    web_ref = {"status": "active", "switch": {"env": "QD_WEB_REF", "default": "off"}}
    assert _status_and_default(web_ref, tmp_path) == ("active", "off")


def test_shadow_card_block_effect_not_applied():
    from app.agent.qd_agent import QDAgent

    def _apply(status):
        host = types.SimpleNamespace(
            trace=None, _card_metric=lambda *a, **k: None,
            _qd_cards_active=[], _qd_cards_injected=[])
        card = CardSpec(id="anti_pattern", name="ap", layer="", generic=True,
                        version=2, kind="online", fail_mode="fail-open",
                        status=status, impl="", switch_env="QD_CARD_ANTIPATTERN",
                        switch_default=status)
        em = Emission(card=card, status=status, effects=[
            Effect("block", {"message": "该工具本轮已失败，不再调用"}, terminal=True)])
        return QDAgent._card_apply(host, [em], phase="pre_action")

    assert _apply("shadow")[0] is None, "shadow 卡不应应用 block"
    assert _apply("active")[0] is not None, "active 卡 block 应生效（对照）"


def test_tool_fail_ban_follows_host_ledger_not_card_own_store():
    """宿主台账无 read_artifact（可修正参数错误首败豁免）⇒ 卡片不拦。"""
    rid = "test-ap-ledger-1"
    action = {"tool": "read_artifact", "params": {"json_paths": "a,b"}}
    # 1) 宿主台账里没有 read_artifact（生产断路器未 ban）→ 不 fire
    host = types.SimpleNamespace(_qd_banned_tools={})
    effs = ap._on_pre_action({"run_id": rid, "action": action, "agent": host,
                              "step": 2, "step_limit": 20})
    assert not any(e.kind == "block" for e in effs)

    # 2) 宿主台账登记了 read_artifact → 卡片的 tool_fail_ban 规则命中（口径同步）
    host2 = types.SimpleNamespace(_qd_banned_tools={"read_artifact": "exec failed"})
    effs2 = ap._on_pre_action({"run_id": rid, "action": action, "agent": host2,
                               "step": 3, "step_limit": 20})
    assert any(e.kind == "block" for e in effs2)

    # 3) 台账清空（如换 run）后卡片 store 的旧失败被覆盖，不再误 ban
    effs3 = ap._on_pre_action({"run_id": "test-ap-ledger-2", "action": action,
                               "agent": types.SimpleNamespace(_qd_banned_tools={}),
                               "step": 2, "step_limit": 20})
    assert not any(e.kind == "block" for e in effs3)
