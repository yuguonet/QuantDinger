# -*- coding: utf-8 -*-
"""校验环计数器面板（原则 7：校验环必须自证在工作）。

供周报脚本（scripts/weekly_panel.py）读取——没有流量的校验环 = 坏掉的校验环。
原预算函数（check_budget / budget_wrapup_hint / add_day_usage 等）随 legacy 执行核
退役，本文件只保留面板渲染三函数。
"""

from typing import Dict

# 汇总来源：trace 事件（verify_done / verify_skipped / budget_exceeded /
# hallucination_blocked / replan）+ grounding 拒收。键名稳定，供周报脚本聚合。
PANEL_KEYS = (
    "runs",                 # 总 run 数
    "verify_seen",          # 进入 verify 的次数
    "verify_skipped",       # 直通（无数字）次数
    "verify_pass",          # PASS
    "verify_repair",        # REPAIR_ONCE
    "verify_degrade",       # DEGRADE
    "grounding_rejects",    # 数字溯源拒收次数
    "hallucination_blocks", # 幻觉调用拦截次数
    "budget_exceeded",      # 预算超限次数
    "replans",              # replan 次数
)


def empty_panel() -> Dict[str, int]:
    return {k: 0 for k in PANEL_KEYS}


def bump(panel: dict, key: str, n: int = 1) -> dict:
    """安全自增（未知键忽略，防拼写漂移污染面板）。"""
    if key in PANEL_KEYS:
        panel[key] = int(panel.get(key, 0)) + int(n or 0)
    return panel


def render_panel(panel: dict) -> str:
    """渲染面板为可读文本（周报/日志用）。"""
    p = dict(empty_panel()); p.update({k: v for k, v in (panel or {}).items() if k in PANEL_KEYS})
    p["runs"] = p.get("runs", 0)
    lines = ["═══ 校验环 / 成本计数器面板 ═══"]
    for k in PANEL_KEYS:
        lines.append("  %-20s %d" % (k + ":", p.get(k, 0)))
    # 自证警示：校验环有 run 但零流量＝断了
    if p.get("runs", 0) > 0 and p.get("verify_seen", 0) == 0 and p.get("verify_skipped", 0) == 0:
        lines.append("  ⚠ 校验环零流量（有 run 但 verify 从未触发）——校验环可能已断链")
    return "\n".join(lines)
