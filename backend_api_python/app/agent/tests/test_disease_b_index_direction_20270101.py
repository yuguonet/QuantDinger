# -*- coding: utf-8 -*-
"""工作流2·病B守卫：无方向模型支撑的 subject 不产 direction claim（2027-01-01）。

指数/板块无方向模型（c3p.resolve_subject 只认 stock），方向预测胜率 ~16% 是噪音。
修复：SubjectProfile.direction_kinds 声明有模型支撑的 kind；finance 声明 ("stock",)，
extract_claims 对名单外 kind 能力降级不产 direction claim（level 等其他 claim 不受影响）。
direction_kinds 为空 = 域未声明 = 保持原行为（向后兼容）。
"""
from __future__ import annotations

from app.agent.chain.claims import extract_claims

_DIR_TEXT = "T+1看多(把握65%) / T+3看空 / T+5中性"


def test_stock_direction_claim_still_produced():
    out = extract_claims("分析600519", _DIR_TEXT, domain="finance")
    dirs = [c for c in out if c["claim_type"] == "direction"]
    assert len(dirs) >= 2
    assert all(c["subject_kind"] == "stock" for c in dirs)


def test_index_direction_claim_suppressed():
    out = extract_claims("分析大盘", _DIR_TEXT, domain="finance")
    assert not any(c["claim_type"] == "direction" for c in out), \
        "指数无方向模型，不应产 direction claim"


def test_index_subject_still_resolved_but_no_direction():
    """guess_subject 仍返回 index（测试守卫不动），只是不产 direction claim。"""
    from app.agent.chain.claims import guess_subject
    assert guess_subject("分析大盘", "", "finance")[1] == "index"


def test_direction_kinds_empty_keeps_legacy_behavior(monkeypatch):
    """域未声明 direction_kinds（空）⇒ 保持原行为，index 仍产 direction（向后兼容）。"""
    import dataclasses
    import app.agent.domain_profiles as dp
    from app.agent.domain_profiles import finance as fin
    new_sub = dataclasses.replace(fin.PROFILE.subject, direction_kinds=())
    new_prof = dataclasses.replace(fin.PROFILE, subject=new_sub)
    monkeypatch.setitem(dp._PROFILES, "finance", new_prof)
    out = extract_claims("分析大盘", _DIR_TEXT, domain="finance")
    assert any(c["claim_type"] == "direction" for c in out)
