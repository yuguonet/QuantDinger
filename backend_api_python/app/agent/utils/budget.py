# -*- coding: utf-8 -*-
"""
成本硬预算 + 校验环计数器面板（提智方案 阶段 0.9，原则 7「校验环必须自证在工作」）。

两条预算线（超限优雅收尾：已完成的阶段产物交出去，不硬崩）：
  ① 单 run 工具调用预算 —— AGENT_RUN_TOOL_CALL_BUDGET（默认 60）
  ② 单用户日 token 配额 —— AGENT_DAY_TOKEN_QUOTA（默认 2_000_000，按 user/session 记账）

【2026-12-04 用户裁定：删除原「单 run token 预算（AGENT_RUN_TOKEN_BUDGET，默认
200_000）」熔断线】该线按单轮问答量级标定（正常盘面 run 约 5~40K），多阶段大
任务每步 input 复利（~10k+/步）在 11~21 步处命中 200k 即被软收尾成半成品——
运行账本 2026-10~12 实测 48 例 budget_wrapped 中 46 例爆此线（coverage 常见 3/5）。
token 此后仅作观测记账（qd_agent._qd_run_tokens → trace），不再构成闸。

设计取舍：
- 阈值全部走 env（可覆盖），代码内零硬编码；默认值取「足够跑完正常任务、能拦住
  失控复读」的量级（正常盘面分析 run 约 5~40K token，见 2026-09 实测）。
- 预算**只降级不静默**：超限时置 state 标记 + 记 trace（`budget_exceeded`），
  执行侧读到标记即注入「立即收尾」提示并停止新探索（软收尾），不 raise（避免
  像 900s 硬超时那样把已成型的交付物整份丢掉）。
- 计数器面板：把校验环（verify/grounding）与预算事件的计数汇总，供 run trace 与
  周报脚本（scripts/weekly_panel.py）读取 —— 没有流量的校验环 = 坏掉的校验环。
"""

import os
from typing import Dict, Optional


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


# ── 两条预算线（env 可覆盖）；2026-12-04 删除单 run token 线（用户裁定）──
def run_tool_call_budget() -> int:
    return max(1, _int_env("AGENT_RUN_TOOL_CALL_BUDGET", 60))


def day_token_quota() -> int:
    return max(1000, _int_env("AGENT_DAY_TOKEN_QUOTA", 2_000_000))


# ── 记账（进程内，按 key；多 worker 各自记账，不做跨进程聚合）──
_DAY_USAGE: Dict[str, int] = {}
_DAY_STAMP: str = ""


def _today() -> str:
    import datetime as _dt
    return _dt.datetime.now().strftime("%Y-%m-%d")


def _rollover() -> None:
    """日切自动重置（不依赖外部调度器）。"""
    global _DAY_STAMP
    d = _today()
    if d != _DAY_STAMP:
        _DAY_USAGE.clear()
        _DAY_STAMP = d


def add_day_usage(key: str, tokens: int) -> int:
    """累加某记账键（user:<id> / session:<id>）的当日 token 用量，返回值。"""
    if not key:
        return 0
    _rollover()
    try:
        _DAY_USAGE[key] = int(_DAY_USAGE.get(key, 0)) + int(tokens or 0)
    except (TypeError, ValueError):
        pass
    return _DAY_USAGE.get(key, 0)


def get_day_usage(key: str) -> int:
    _rollover()
    return int(_DAY_USAGE.get(key, 0))


def reset_day_usage() -> None:
    """日切重置（由调度/cron 每日调用）。"""
    _DAY_USAGE.clear()


def check_budget(*, tool_calls: int = 0, day_tokens: int = 0) -> Optional[str]:
    """返回超限原因字符串（None=未超限）。按 ①→② 顺序判，取首个命中。

    原 run_tokens 参数与判定已于 2026-12-04 删除（见模块头注释）；token 转纯观测。
    """
    if tool_calls and tool_calls > run_tool_call_budget():
        return "run_tool_calls:%d/%d" % (tool_calls, run_tool_call_budget())
    if day_tokens and day_tokens > day_token_quota():
        return "day_token:%d/%d" % (day_tokens, day_token_quota())
    return None


def budget_wrapup_hint(reason: str) -> str:
    """超限时的软收尾提示。

    2026-10-12：本模块此前**零消费方**，提示语还停在 smolagents 时代
    （让模型调 `final_answer(...)`）——mimoagent 执行核没有这个工具，照抄会
    诱导模型去调一个不存在的工具。改为框架中立的"直接给文字结论"。
    2026-10-14：文案外置 prompts/wrapup.yaml（与模型收尾指令合二为一减少冗余）；
    前缀「（本轮已触及成本上限：」是 `qd_config.TRANSIENT_CONTROL_MARKERS` 约定，
    **不可改**（改了瞬态清理/熔断识别会失效）。
    """
    from ..prompts import load_prompt_doc
    return load_prompt_doc("wrapup")["budget_hint"].format(reason=reason)


# ═══════════════════════════════════════════════════════════════════════════
#  计数器面板（原则 7：校验环自证在工作）
# ═══════════════════════════════════════════════════════════════════════════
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


