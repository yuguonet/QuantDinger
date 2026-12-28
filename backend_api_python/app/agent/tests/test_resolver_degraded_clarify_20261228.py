# -*- coding: utf-8 -*-
"""P0-4（2026-12-28）：实体解析降级不再静默 fail-open。

缺陷分析口径：`bridge.resolve` 解析异常时原样返回空 info 继续执行——量化投顾场景
下"标的没核对就出结论"比"多问一句"贵得多。本文件锁定三条行为：

  ① strict 域（卡片 `policy.subject_resolve_strict`）解析失败 + 问句带标代码形态
     ⇒ `clarify` 非空（调用方 `_run_sync` 会短路反问，不进执行）；
  ② 同一失败但没有代码形态的泛问句 ⇒ 只标 `degraded`，仍放行（不误拦大盘类问题）；
  ③ 解析健康时 `degraded=False`、`clarify` 不变（零行为回归）。
"""
from __future__ import annotations


class _BoomResolver:
    """模拟标的目录库不可用：resolve 恒抛异常（域标签代理应记下 finance）。"""

    def resolve(self, text):
        raise RuntimeError("stock_directory down")


class _HealthyResolver:
    def resolve(self, text):
        return None


def _patch_finance(monkeypatch, resolver):
    from app.agent.resolvers import bridge
    monkeypatch.setitem(bridge._build(), "finance", resolver)


def test_strict_domain_degraded_with_code_clarifies(monkeypatch):
    from app.agent.resolvers import bridge

    _patch_finance(monkeypatch, _BoomResolver())
    info = bridge.resolve("600519 明天怎么看")
    assert info["degraded"] is True
    assert "finance" in info["degraded_domains"]
    assert info["clarify"], "strict 域解析失败 + 标的代码 ⇒ 必须转澄清"


def test_strict_domain_degraded_without_code_stays_open(monkeypatch):
    from app.agent.resolvers import bridge

    _patch_finance(monkeypatch, _BoomResolver())
    info = bridge.resolve("今天大盘怎么样")
    assert info["degraded"] is True
    assert info["clarify"] == "", "无代码形态的泛问句不转澄清（避免矫枉过正）"


def test_healthy_resolve_is_not_degraded(monkeypatch):
    from app.agent.resolvers import bridge

    _patch_finance(monkeypatch, _HealthyResolver())
    info = bridge.resolve("今天大盘怎么样")
    assert info["degraded"] is False
    assert info["degraded_domains"] == []
    assert info["clarify"] == ""