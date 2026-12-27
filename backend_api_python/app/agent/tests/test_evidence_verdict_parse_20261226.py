# -*- coding: utf-8 -*-
"""parse_evidence_verdict 否定式/回声式「暂不判断」误判 hold 的回归（2026-12-26）。

实测 trace（run f20aa7de3374）：审查员明明给出「环境闸多条件一致且证据链≥2，
置信度足够」这类**可交付**口径，交付却被贴「未通过证据自审·环境闸多条件一致
且证据链≥2，置信度足够。」横幅 —— 旧正则只要出现 `暂不判断[:：]` 就判 hold。
修复后：只把肯定式的「暂不判断：<理由>」当 hold；否定前缀/否定答复/提问回声
（否、无需…）都不算；否定优先对真 hold 仍成立。
"""
from __future__ import annotations

from app.agent.qd_grounding import parse_evidence_verdict


def test_negated_hold_phrase_is_not_hold():
    for t in (
        "③ 无需暂不判断：环境闸多条件一致且证据链≥2，置信度足够。④ 结论可交付。",
        "③ 不需要暂不判断：置信度高、证据≥2 条。④ 结论可交付。",
        "③ 是否需要暂不判断：否，环境闸多条件一致且证据链≥2，置信度足够。④ 结论可交付。",
        "③ 暂不判断：否（置信度高、证据≥2 条）。④ 结论可交付。",
        "③ 暂不判断：不需要，结论可交付。",
        "③ 无需作出暂不判断：证据链 2 条，结论可交付。",
    ):
        v = parse_evidence_verdict(t)
        assert v["verdict"] == "pass", (t, v)


def test_negated_hold_without_pass_phrase_is_unknown_not_hold():
    v = parse_evidence_verdict(
        "③ 无需暂不判断：环境闸多条件一致且证据链≥2，置信度足够。")
    assert v["verdict"] == "unknown", v


def test_true_hold_still_wins_over_pass_phrase():
    v = parse_evidence_verdict("不能说结论可交付，暂不判断：证据不足")
    assert v["verdict"] == "hold" and "证据不足" in v["reason"], v

    v2 = parse_evidence_verdict("③ 暂不判断：置信度0.4，证据链 1 条")
    assert v2["verdict"] == "hold", v2


def test_question_echo_yes_is_hold_and_reason_stripped():
    v = parse_evidence_verdict(
        "③ 是否需要暂不判断：是。结论仅支撑关闸本身，无关闸后可交付买点数据。")
    assert v["verdict"] == "hold", v
    assert v["reason"].startswith("结论仅支撑关闸本身"), v
    assert not v["reason"].startswith("是"), v


def test_question_echo_without_yes_is_not_hold():
    v = parse_evidence_verdict(
        "③ 是否需要暂不判断：环境闸多条件一致且证据链≥2，置信度足够。")
    assert v["verdict"] != "hold", v


def test_plain_pass_and_unknown():
    assert parse_evidence_verdict("④ 结论可交付。")["verdict"] == "pass"
    assert parse_evidence_verdict("")["verdict"] == "unknown"
    assert parse_evidence_verdict("嗯……再说吧")["verdict"] == "unknown"