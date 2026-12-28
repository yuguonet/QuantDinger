# -*- coding: utf-8 -*-
"""去领域耦合守卫（2026-12-28）：追问补码的**实体指代词面**必须住卡片。

守三件事：
  1. 框架 `qd_service` 的指代核心词只有域中性说法（该股/这只/那个股…一律不许
     写进主框架，约束第 2 条）；
  2. finance 卡声明后行为冻结：`_followup_re()` 仍能命中"该股怎么样"；
  3. 卡片不声明 ⇒ 只认中性词（新域无需改框架即可接入）；卡片给坏正则也不炸主链。
"""
from __future__ import annotations

import pytest

from app.agent import domain_profiles as dp
from app.agent import qd_service as S

_ENTITY_WORDS = ("该股", "该票", "这只", "那只", "这支", "那支", "这个股", "那个股")


def test_framework_core_has_no_entity_words():
    """主框架的核心词面不得含实体专属指代（领域词只能来自卡片）。"""
    pat = S._FOLLOWUP_CORE_RE.pattern
    leaked = [w for w in _ENTITY_WORDS if w in pat]
    assert not leaked, "主框架写死了实体指代词: %s" % leaked


def test_finance_card_keeps_behavior():
    """finance 卡声明后，旧行为一字不变（"该股/这只"仍算追问）。"""
    rx = S._followup_re()
    for msg in ("该股怎么样", "这只还能拿吗", "那个股明天如何"):
        assert rx.search(msg), "finance 卡声明失效，追问识别回退: %r" % msg
    for msg in ("明天买什么股?", "写一段跑马灯代码并运行"):
        assert not rx.search(msg), "非追问问句被误判: %r" % msg


def test_card_without_declaration_falls_back_to_core(monkeypatch):
    """新域卡片未声明该键 ⇒ 只认中性词（框架零改动即可接入新领域）。"""
    class _Prof:
        policy = {"horizon_default": "T+3"}      # 没有 followup_reference_words

    monkeypatch.setattr(dp, "registered_domains", lambda: ("__fake_dom__",))
    monkeypatch.setattr(dp, "load_profile", lambda dom: _Prof())
    monkeypatch.setattr(dp, "epoch", lambda: 10 ** 9)   # 绕过 epoch 缓存
    try:
        rx = S._followup_re()
        # 只含实体专属说法、不含中性词（"怎么样"属中性核心词，不能用它做判据）
        assert not rx.search("该股明日能拿吗"), "未声明的域不应识别实体专属指代"
        assert rx.search("它明天还能涨吗") and rx.search("再分析一下")
    finally:
        S._FOLLOWUP_RE_CACHE.update(epoch=-1, re=S._FOLLOWUP_CORE_RE)


def test_bad_card_regex_does_not_break(monkeypatch):
    """卡片给了坏正则 ⇒ 退回核心词，不抛异常（主链不被卡片拖垮）。"""
    class _Prof:
        policy = {"followup_reference_words": "该股("}   # 未闭合分组

    monkeypatch.setattr(dp, "registered_domains", lambda: ("__fake_dom__",))
    monkeypatch.setattr(dp, "load_profile", lambda dom: _Prof())
    monkeypatch.setattr(dp, "epoch", lambda: 10 ** 9 + 1)
    try:
        rx = S._followup_re()
        assert rx is S._FOLLOWUP_CORE_RE
    finally:
        S._FOLLOWUP_RE_CACHE.update(epoch=-1, re=S._FOLLOWUP_CORE_RE)


@pytest.mark.parametrize("msg,ok", [
    ("再分析一下", True),        # 中性词（既有行为，冒烟同款）
    ("它明天还能涨吗", True),
    ("明天买什么股?", False),     # 全市场筛选：不补码
])
def test_public_gate_unchanged(msg, ok):
    """对外闸门行为回归（同 qd_smoke / test_p1_audit_fixes 口径）。"""
    assert S._followup_allows_code(msg) is ok