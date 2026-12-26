# -*- coding: utf-8 -*-
"""check_grounding 规则②（价格/金额类加严）回归（2026-12-26）。

发现：命中规则②分支时 f-string 引用了未定义名 `decimal_nums` ⇒ NameError 被
`qd_grounding._grounding_violation` 的 except 吞掉 ⇒ 规则②恒不生效（静默失效）。
修复后按文档口径重测：小数数值 ≥4 且可溯源率 <50% ⇒ 拒收。
"""
from __future__ import annotations

from app.agent.utils.grounding import check_grounding

# 含 4 个小数（仅 10.1 在语料）+ 4 个整数（全在语料）⇒ 总量可溯源率 5/8=62.5% ≥30%
# （规则①放行），小数可溯源率 1/4=25% <50% ⇒ 规则②拒收。
_TEXT = "数值 100、200、300、400，另见 10.1、20.3、30.7、40.9。"
_CORPUS = '{"a":100,"b":200,"c":300,"d":400,"e":10.1}'


def test_decimal_strict_rule_rejects_without_name_error():
    ok, guide = check_grounding(_TEXT, _CORPUS)
    assert ok is False
    assert "价格/金额类" in (guide or "")