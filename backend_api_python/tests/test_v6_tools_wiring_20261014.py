# -*- coding: utf-8 -*-
"""tools 接线链 G2/G6/G5 守卫（2026-10-14，来自 `tools接线审核_20261014.md`）。

这些用例**先红后绿**：写的时候对应缺陷都还在代码里，改完才转绿。
每条都标注了它钉的是报告里的哪一项，以及为什么这条规则值得钉死。

  G2  lint R4 的中间分支（remain<MIN_FACE 但未达 R4b）必须**留痕**，
      行为可以不变，但"发现了零相关却什么都不记"会让观测与行为脱钩。
  G6  parse_tool_names 兜底的裸子串匹配要加词边界（前缀误捞）。
  G5  成本闸词表与域词典必须**单源派生**，否则同一个决策两个事实源。
"""
from __future__ import annotations

from app.agent.plan.tool_plan import (
    lint_selection,
    parse_tool_names,
)


# ────────────────────────────────────────────────────────────────── G2


def test_lint_mid_branch_leaves_a_trace() -> None:
    """G2【中高】R4 中间分支（remain<MIN_FACE 但未达 R4b）必须留痕。

    构造：selected=4、受保护 2 个 ⇒ pruned=2、remain=2(<MIN_FACE=3)、
    ratio=0.5(<MISSELECT_RATIO=0.7) ⇒ 既不走 R4b 也不走裁剪，落到中间分支。
    原实现该分支什么都不做：不裁、不记、不告警 ⇒ `to_trace()` 里 pruned=[]
    会被读成"没发现零相关"，与实际（发现了但决策被丢弃）相反。
    """
    rep = lint_selection(
        query="把这份名单按拼音排个序",          # 中性：不触发任何数据域，避免 R1 补位
        selected=["sort_a", "sort_b", "sort_c", "sort_d"],
        available_names=["sort_a", "sort_b", "sort_c", "sort_d", "other_x"],
        index={"zzz_token": {"other_x"}},         # 必须非空（R4 段要求），但不命中正文
        plan_text="goal: 排序并输出名单",
        protected_names=["sort_a", "sort_b"],
        parsed=True,
    )
    assert any("R4" in w for w in rep.warnings), (
        f"R4 中间分支没有留痕（warnings={rep.warnings}）—— "
        f"发现了零相关工具却既不裁也不记，观测与行为脱钩")
    # 行为必须保持不变：中间分支是"不裁"，修复只补留痕
    assert rep.pruned == [], f"中间分支应维持不裁，实际裁了 {rep.pruned}"


# ────────────────────────────────────────────────────────────────── G6


def test_parse_tool_names_fallback_is_word_boundary_aware() -> None:
    """G6【低】兜底的目录逐字扫描必须按词边界匹配，不能裸子串。

    `get_fund_flow` 是 `get_fund_flow_daily` 的前缀 ⇒ 正文只提后者时两者都被捞进，
    噪声被推给下游 lint。
    """
    valid = ["get_fund_flow", "get_fund_flow_daily"]
    text = "建议用 get_fund_flow_daily 看主力资金"
    got = parse_tool_names(text, valid, max_tools=10)
    assert got == ["get_fund_flow_daily"], (
        f"兜底子串匹配把前缀名一起捞了：{got}（应为 ['get_fund_flow_daily']）")


def test_parse_tool_names_still_matches_plain_mention() -> None:
    """G6 反向：加词边界后，正文里的独立提及仍要捞得到（防过度收紧）。"""
    valid = ["get_fund_flow", "get_fund_flow_daily"]
    got = parse_tool_names("建议用 get_fund_flow 看资金", valid, max_tools=10)
    assert got == ["get_fund_flow"], f"独立提及捞不到了：{got}"


# ────────────────────────────────────────────────────────────────── G5


def test_gate_hints_are_derived_from_domain_dictionary() -> None:
    """G5【已退役·2026-12-05】域特征闸门（_DEFAULT_HINTS 词表）随闸门整体退役。

    原断言"域词典词 ⊆ 闸门词表"在一级域化后本就空转（DATA_DOMAINS 关键词元组
    恒为 ()，空集对空集恒真）；闸门退役后词表已删除，本用例同步移除——
    保留此登记防止用历史口径复活断言。词面路由的责任已归预选 LLM + lint。
    """