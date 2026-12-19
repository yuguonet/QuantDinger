# -*- coding: utf-8 -*-
r"""A-05 / 设计 D-1：因子权重的**键名对齐**守卫（2026-10-14）。

实测结论先行（`tmp/probe_factor_weights_20261014.py`，查库不是猜）：
  · `qd_agent_weights WHERE layer='factor'` → **0 行** ⇒ 两个消费方当前都走回退常量。
    这层会随样本自愈，**getter 实现本身是对的**（不是"恒空的实现问题"）。
  · `_technical_analysis` **键自洽**：它生产的 factors 名 = 趋势/指标/量价/形态/筹码/
    流通盘，与自己的 `_DEFAULT_WEIGHTS` 键**同名** ⇒ 攒够样本自动命中，无需改键。
  · `_bull_bear_research` **现已对齐（2026-10-14 修复）**：外层 `factors` 的因子名
    改为五维评分键 ma/macd/rsi/boll/kdj，与 `_BB_DEFAULT_WEIGHTS` 键**同名** ⇒
    校准闭环可命中（剩样本层 0 行随样本自愈，getter 实现没问题）。多空论据仍完整
    保留在 output_data.bull_case/bear_case，不丢信息。

本文件的职责：
  ① 用 AST 钉死 `_technical_analysis` 的键自洽（一旦有人改了 factors 名或权重键
     而忘了另一边，这里立刻报红 —— 键名漂移正是 D-1 的成因）。
  ② 钉死 `_bull_bear_research` 的键自洽（2026-10-14 已对齐：外层 factors 名 =
     `_BB_DEFAULT_WEIGHTS` 的五维键 ma/macd/rsi/boll/kdj，双向对称断言）。
     早期这里是 `xfail(strict=True)` 台账（产出"多头:xxx"论据名、加权用五维键，
     两套不交）；修复后 XPASS 会让 strict 报错 ⇒ 已转成真实断言。
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[1]
_TA = _BACKEND / "app" / "agent" / "tools" / "finance" / "_technical_analysis.py"
_BB = _BACKEND / "app" / "agent" / "tools" / "finance" / "_bull_bear_research.py"
_STORE = _BACKEND / "app" / "agent" / "chain" / "store.py"


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _dict_keys(node: ast.Dict) -> set:
    return {k.value for k in node.keys
            if isinstance(k, ast.Constant) and isinstance(k.value, str)}


def _weight_keys(tree: ast.Module, var_name: str) -> set:
    """取 `_DEFAULT_WEIGHTS = {...}` / `_BB_DEFAULT_WEIGHTS = {...}` 的字面量键。"""
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name) and t.id == var_name and isinstance(node.value, ast.Dict):
                    return _dict_keys(node.value)
    raise AssertionError(f"未找到 {var_name} 的字典字面量（源码结构变了？需同步本守卫）")


def _factor_names(tree: ast.Module) -> set:
    """取所有 `factors.append({"name": <字面量>, ...})` 里的 name。"""
    names = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr != "append" or not isinstance(node.func.value, ast.Name):
            continue
        if node.func.value.id != "factors" or not node.args:
            continue
        arg = node.args[0]
        if not isinstance(arg, ast.Dict):
            continue
        for k, v in zip(arg.keys, arg.values):
            if (isinstance(k, ast.Constant) and k.value == "name"
                    and isinstance(v, ast.Constant) and isinstance(v.value, str)):
                names.add(v.value)
    return names


# ── ①② _technical_analysis / _bull_bear_research：键自洽守卫已退役 ──
# K1（2026-12-18）finance 层重构：两模块已删除（technical_analysis 并入
# analysis_tools 综合分析、bull_bear 五维模型退役），AST 键自洽守卫失去扫描对象。
# 若未来重建独立评分模块，键自洽守卫按原 ①② 用例样式恢复。


# ── ③ store：getter 的层与样本门槛（防止被人顺手改歪）──

def test_get_factor_weights_queries_the_factor_layer():
    src = _STORE.read_text(encoding="utf-8")
    tree = _parse(_STORE)
    fn = next(n for n in tree.body
              if isinstance(n, ast.FunctionDef) and n.name == "get_factor_weights")
    body = ast.get_source_segment(src, fn) or ""
    assert body, "没取到 get_factor_weights 源码（结构变了？需同步本守卫）"
    # ★ 必须**逐处**查，不能只查"出现过一次"：函数里有两条 SELECT（带 skill_name /
    #   不带），只改其中一条的 layer 时，"出现过 factor" 仍成立 ⇒ 另一条分支静默
    #   查错层（变异 M3-store-layer 就是这么漏过去的）。
    layers = set(re.findall(r"layer\s*=\s*'([a-z_]+)'", body))
    assert layers == {"factor"}, f"get_factor_weights 查的层是 {sorted(layers)}（应只有 factor）"
    assert "sample_count" in body, "丢了最小样本门槛 ⇒ 一两条样本就当校准值用（会误判）"
