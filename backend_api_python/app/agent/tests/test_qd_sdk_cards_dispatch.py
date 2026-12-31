# -*- coding: utf-8 -*-
"""阶段 4/5 验收：卡片派发薄适配器 + 交付闸（pre_deliver + 定向修复→复验）。

· 阶段 4：active 能 block、shadow 只出 metric/不生效、崩掉的卡按 fail_mode 分流；
· 阶段 5：交付闸在 grounding/证据审查之后跑 —— 命中可修复 block → 修 1 轮 → 复验
  通过用修复稿；修不好/复验仍命中 → 贴横幅原文不改（fail-open）。
"""
from __future__ import annotations

import app.agent.qd_deliver_repair as _qdr
from app.agent.cards.runtime import CardRuntime, CardSpec, Effect
from app.agent.qd_sdk.cards import first_block, run_cards
from app.agent.qd_sdk.deliver_repair import apply_pre_deliver_gate


def _card(cid, status="active", fail_mode="fail-open"):
    return CardSpec(id=cid, name=cid, layer="test", generic=None, version=1,
                    kind="online", fail_mode=fail_mode, status=status,
                    impl="test", hooks=["pre_deliver"], metrics=[], switch_env="")


def _runtime_with(cards):
    rt = CardRuntime()
    for card, fn in cards:
        rt.register(card, "pre_deliver", fn)
    return rt


def test_active_blocks_and_shadow_does_not_take_effect():
    rt = _runtime_with([
        (_card("blocker"), lambda ctx: [Effect("block", {"message": "命中"}, terminal=True)]),
        (_card("shadow_card", status="shadow"),
         lambda ctx: [Effect("advise", "shadow 文本")]),
    ])
    effs = run_cards("pre_deliver", {"message": "x"}, runtime=rt)
    assert [e.kind for e in effs] == ["block"]
    assert first_block(effs) is not None


def test_broken_card_is_swallowed_fail_open():
    def boom(ctx):
        raise RuntimeError("card broke")

    rt = _runtime_with([(_card("broken", fail_mode="fail-open"), boom)])
    assert run_cards("pre_deliver", {"message": "x"}, runtime=rt) == []


def test_disabled_card_skipped():
    rt = _runtime_with([
        (_card("disabled", status="disabled"),
         lambda ctx: [Effect("block", "x", terminal=True)]),
    ])
    assert run_cards("pre_deliver", {"message": "x"}, runtime=rt) == []


# ── 交付闸：pre_deliver + 定向修复→复验 ─────────────────────────────────────
_BAD = "BAD 原文段落：这里是未经校验的内容，需要定向修复。"
_GOOD = "修复后的合规交付文本：只改了被点名的点，其余保持原样。"
_REPAIR_BLOCK = {"output": "校验报告：第1行命中", "success": False,
                 "metadata": {"repair": True}}
_STILL_HIT = {"output": "仍命中：第2行", "success": False, "metadata": {}}


class _Grounding:
    def __init__(self, why=None):
        self.why = why
        self.calls = []

    def guard_deliver_segment(self, text, *, base_len=0, max_total=0):
        self.calls.append(text)
        return self.why


class _Host:
    def __init__(self, responses, grounding=None):
        self._responses = list(responses)
        self._grounding = grounding or _Grounding()
        self.events = []

    def _card_dispatch(self, hook, **ctx):
        return self._responses.pop(0) if self._responses else (None, "")

    def _emit(self, event, **fields):
        self.events.append((event, fields))


def test_gate_repair_success_uses_fixed_text(monkeypatch):
    monkeypatch.setattr(_qdr, "repair_blocked_text", lambda a, r: _GOOD)
    host = _Host([(_REPAIR_BLOCK, ""), (None, "")])
    msg = apply_pre_deliver_gate(host, _BAD, "Idle")
    assert msg == _GOOD
    assert "校验报告" not in msg
    assert ("deliver_repair", {"ok": True}) in host.events


def test_gate_repair_disabled_by_env_banners_original(monkeypatch):
    """QD_DELIVER_REPAIR=0：不做定向修复，直接贴横幅（对齐 legacy 开关语义）。"""
    called = []
    monkeypatch.setattr(_qdr, "repair_blocked_text",
                        lambda a, r: called.append(1) or _GOOD)
    monkeypatch.setenv("QD_DELIVER_REPAIR", "0")
    host = _Host([(_REPAIR_BLOCK, "")])
    msg = apply_pre_deliver_gate(host, _BAD, "Idle")
    assert not called, "开关关闭时不得调用定向修复"
    assert "校验报告" in msg and _BAD in msg
    assert any(e[0] == "deliver_repair" and e[1].get("reason") == "disabled"
               for e in host.events)


def test_gate_repair_unavailable_banners_original(monkeypatch):
    monkeypatch.setattr(_qdr, "repair_blocked_text", lambda a, r: None)
    host = _Host([(_REPAIR_BLOCK, "")])
    msg = apply_pre_deliver_gate(host, _BAD, "Idle")
    assert "校验报告" in msg and _BAD in msg
    assert any(e[0] == "deliver_repair" and e[1].get("ok") is False for e in host.events)


def test_gate_revalidate_still_hit_banners_original(monkeypatch):
    monkeypatch.setattr(_qdr, "repair_blocked_text", lambda a, r: "BAD 修复稿仍然命中")
    host = _Host([(_REPAIR_BLOCK, ""), (_STILL_HIT, "")])
    msg = apply_pre_deliver_gate(host, _BAD, "Idle")
    assert _BAD in msg and "校验报告" in msg
    assert any(e[0] == "deliver_repair" and e[1].get("reason") == "still_hit"
               for e in host.events)


def test_gate_inject_appended_when_guard_passes():
    host = _Host([(None, "台账摘要")], grounding=_Grounding(None))
    msg = apply_pre_deliver_gate(host, "正文", "Idle")
    assert msg == "正文\n\n台账摘要"


def test_gate_inject_rejected_when_guard_blocks():
    host = _Host([(None, "台账摘要")],
                 grounding=_Grounding("append_unsourced_number"))
    msg = apply_pre_deliver_gate(host, "正文", "Idle")
    assert msg == "正文"
    assert any(e[0] == "card_inject_rejected" for e in host.events)
