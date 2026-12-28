# -*- coding: utf-8 -*-
"""E（2026-12-28 缺陷分析 P1-1）：僵尸契约对账守卫。

背景：两次同型事故（route 卡挂在不存在的 `plan_lint` 派发上永不执行；
`record_forge` 无调用方 ⇒ `lookup_forge` 恒 None）都是"契约留桩 + 派发点不
留守卫"。本文件把三类"静默分叉"变成红灯：

  1. **钩子对账**：卡片注册的每个 hook，宿主源码里必须存在 `_card_dispatch("hook")`
     调用点（漏派发 = 卡片永不执行，route 卡事故复发）；
  2. **恒空契约**：`plan_prerun` 报告**不得再产出**预选时代字段
     （`selected/skill/plan_text/plan_mode/reference_skills/parsed/llm_selected`
     ——2026-12-28 已按"删字段而非留桩"清理，复活须改本测试）；
  3. **字段/扩展点存活**：`_qd_task_spec` / `_qd_forged_name` / `_qd_force_s_name`
     已删（不得再以代码形式出现）；`events.py` 已整体删除（零生产者零订阅者）。
"""
from __future__ import annotations

import re
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (AGENT_DIR / rel).read_text(encoding="utf-8")


# ── 1. 钩子对账 ─────────────────────────────────────────────────────────────

def test_registered_card_hooks_are_dispatched_by_host():
    """卡片注册的 hook ⊆ 宿主派发点（漏派发 = 卡片永不执行）。"""
    from app.agent.cards.registry import load_registry
    from app.agent.cards.runtime import CardRuntime

    rt = CardRuntime()
    load_registry(rt, force=True)
    registered = {sub.hook for sub in rt._hooks._items.values()
                  if str(sub.subscriber).startswith("card:")}
    assert registered, "卡片注册表为空——扫描失败或装配被跳过"

    hosts = "\n".join(_read(f) for f in ("qd_agent.py", "qd_budgeting.py"))
    dispatched = set(re.findall(r'_card_dispatch\(\s*"([a-z_]+)"', hosts, re.S))
    assert dispatched, "宿主派发点扫描为空——正则/文件名漂移"

    missing = sorted(registered - dispatched)
    assert not missing, (
        "以下 hook 只有卡片注册、宿主从不派发（卡片永不执行）：%s" % missing)


# ── 2. plan 报告恒空契约 ────────────────────────────────────────────────────

class _Face:
    def reset_run_activation(self):  # noqa: D401 —— 桩：调用即通过
        pass


class _PlanHost:
    last_user_query = ""
    messages = []
    _qd_run_domains = []
    _qd_pending_run_domains = []
    last_plan_report = {}
    _qd_run_phase_value = "idle"
    _tool_face = _Face()


def _plan_report(monkeypatch) -> dict:
    from app.agent import domain_router
    from app.agent.qd_plan import PlanService
    # 路由总开关关（source=off）⇒ 不调 LLM，报告走通用分支
    monkeypatch.setattr(domain_router, "route_domains",
                        lambda *a, **k: {"source": "off", "domains": []})
    return PlanService(_PlanHost()).plan_prerun("随便问一句")


def test_plan_report_has_no_preselect_fields(monkeypatch):
    """预选退役后报告**不再产出**预选字段（2026-12-28 清理：删字段而非留恒空桩）。

    此前保留 `selected/skill/plan_text/plan_mode` 恒空串，读侧无法区分"没人写"
    与"写空了"，且 `skill=""` 派生的 G 门会永久关掉 BM25 自动注入技能正文。
    """
    rep = _plan_report(monkeypatch)
    for key in ("selected", "skill", "plan_text", "plan_mode",
                "reference_skills", "parsed", "llm_selected"):
        assert key not in rep, f"{key} 已随预选退役删除，不得复活（恒空桩）"
    # 活的字段：域事实照常产出（卡片装配依赖它）
    assert "domains" in rep and "route_signal" in rep


# ── 3. 已删字段 / 扩展点存活 ────────────────────────────────────────────────

def test_removed_zombie_fields_have_no_code_usage():
    """`_qd_task_spec` 等僵尸字段已删——不得以代码形式复活（注释/文档提及不算）。"""
    patterns = ("getattr(self, \"_qd_task_spec\"", "self._qd_task_spec",
                "getattr(self._host, \"_qd_task_spec\"")
    for rel in ("qd_agent.py", "qd_aftercare.py", "qd_service.py"):
        src = _read(rel)
        for pat in patterns:
            assert pat not in src, f"{rel} 仍有僵尸字段代码用法：{pat}"
    forged = ("self._qd_forged_name", "self._qd_force_s_name")
    src = _read("qd_agent.py")
    for pat in forged:
        assert pat not in src, f"qd_agent.py 仍有锻造状态桩：{pat}"


def test_events_bus_module_is_gone():
    """`events.py` 已删（2026-12-28）：它的唯一用途是 chain→plan 的共现重建通知，
    而 `plan_cooc` 早已删除 ⇒ 模块零生产者零订阅者。复活必须显式改本测试。"""
    assert not (AGENT_DIR / "events.py").exists(), "events.py 已删除（死扩展点），不得复活"
    hits = []
    for p in AGENT_DIR.rglob("*.py"):
        if "__pycache__" in p.parts or "tests" in p.parts:
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"from \.events import|from \.\.events import|agent\.events\.", text):
            hits.append(str(p.relative_to(AGENT_DIR)))
    assert not hits, "仍有模块 import 已删除的 events.py：%s" % hits