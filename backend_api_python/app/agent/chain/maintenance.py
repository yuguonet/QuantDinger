# -*- coding: utf-8 -*-
"""maintenance —— agent 盘后自维护「注册表 + 执行器」（2026-12-06）。

定位：**被 EvalWorker 每次盘后调一次的 runner，不是定时器**。scheduler 只负责
post_market_done 事件与派发 EvalWorker；agent 的周期维护（T+N 评估、共现权重周级
重建…）集中在此登记与门控；job 的业务逻辑仍留在各自模块（evaluator / plan_cooc …）。

边界（约束#1：外部不反向依赖 agent 内部）：
  · 本文件不 import `app.market_cn`；
  · 反向：`market_cn/scheduler.py` 也不再 import 任何 agent 内部函数——
    历史 `scheduler._plan_cooc_weekly` 已迁入本文件的 weekly job。

cadence：
  · daily  —— 每次 `_run_eval_cycle` 都跑（auto_evaluate 保持原语义，次数不减）。
  · weekly —— **ISO 周幂等**：本周走到配置 DOW(默认周五) 之后的第一次盘后跑执行一次，
              以 week-key 标记防同周重跑。比「today==周五」更抗停摆：若整周都没跑到，
              下一周重建时会从全量历史重算（build_and_save_weights 读全量，非增量），
              单周漏跑无实质损失。

fail-soft：每个 job 独立 try，互不影响；返回 {job_name: result}。job 失败不抛。
"""
from __future__ import annotations
from ..paths import AGENT_ROOT, backend_root

import json
import os
from datetime import date
from pathlib import Path
from typing import Any, Dict, Optional

from ..log import logger
from ..qd_config import _safe_env_int as _safe_env_int

# 周幂等状态（app/agent/traces/ 下，与 _observe 台账 / trace_adapter / final_answers
# 同域）。根锚 **app/agent**（AGENT_ROOT），不随 cwd、也不用 backend 根 —— 与 agent
# 子项目其它运行产物一致（app/agent 是子项目根）。
_STATE_PATH = AGENT_ROOT / "traces" / "maintenance_state.json"


def _iso_week(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def _load_state() -> dict:
    try:
        if _STATE_PATH.exists():
            return json.loads(_STATE_PATH.read_text(encoding="utf-8")) or {}
    except Exception as e:  # noqa: BLE001
        logger.warning("[maintenance] 状态读取失败(忽略): %s", e)
    return {}


def _save_state(state: dict) -> None:
    try:
        _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _STATE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_STATE_PATH)  # 原子替换
    except Exception as e:  # noqa: BLE001
        logger.warning("[maintenance] 状态落盘失败(忽略): %s", e)


# ---------------------------------------------------------------- jobs
def _job_auto_evaluate(run_date: date, state: dict) -> Any:
    """daily：T+N 评估闭环（保持原"每次 cycle 都跑"语义）。懒 import 避免环。"""
    from .evaluator import auto_evaluate
    return auto_evaluate(days_old=1)


def _job_stat_mining(run_date: date, state: dict) -> Any:
    """daily：统计层 T+3 切片挖掘 + 解读（只读 DB + 落自家 evidence；数据不足自报跳过）。"""
    from .stat_mining import run as _run, interpret as _interp
    sm = _run(horizon="T+1")
    interp = _interp(sm)
    logger.info("[maintenance] stat_mining 解读: %s", interp.get("summary"))
    for _a in interp.get("alerts") or []:
        logger.warning("[maintenance] stat_mining 提醒: %s", _a)
    return {"status": sm.get("status"), "summary": interp.get("summary"),
            "alerts": interp.get("alerts") or []}


def _job_v5_collection(run_date: date, state: dict) -> Any:
    """daily：v5 盘后采集（情境帧 D1/D2，不可重建）——失败不阻塞其它 job。"""
    from .evaluator import run_v5_collection
    return run_v5_collection()


def _job_skill_brew(run_date: date, state: dict) -> Any:
    """daily：技能酿造 + adapter 刷新（仅当日有 brew 时才刷新）。"""
    from .skill_brewer import brew_skills, refresh_skill_adapter
    brewed = brew_skills(trigger="auto") or []
    hit = [r for r in brewed if r.get("status") == "brewed"]
    if hit:
        refresh_skill_adapter()
    return {"brewed": hit}


def _job_plan_cooc(run_date: date, state: dict) -> Any:
    """weekly：共现权重重建（ISO 周幂等 + DOW 门控）。原 scheduler._plan_cooc_weekly 迁入。"""
    if (os.getenv("QD_PLAN_COOC_SCHED", "1") or "1").strip() != "1":
        return {"skipped": "sched_off"}
    try:
        dow = _safe_env_int("QD_PLAN_COOC_DOW", 4)
    except ValueError:
        dow = 4
    if run_date.weekday() < dow:                 # 本周尚未到执行日（0=周一…4=周五）
        return {"skipped": "before_dow"}
    wk = _iso_week(run_date)
    if state.get("plan_cooc_week") == wk:
        return {"skipped": "already_this_week", "week": wk}
    from ..plan.plan_cooc import build_and_save_weights
    res = build_and_save_weights()
    state["plan_cooc_week"] = wk
    _save_state(state)   # 成功才记周；失败下轮重试
    return res


# 注册表：(name, cadence, fn)
_JOBS = (
    ("auto_evaluate", "daily", _job_auto_evaluate),
    ("stat_mining", "daily", _job_stat_mining),
    ("v5_collection", "daily", _job_v5_collection),
    ("skill_brew", "daily", _job_skill_brew),
    ("plan_cooc", "weekly", _job_plan_cooc),
)


def run_post_market_maintenance(run_date: Optional[str] = None) -> Dict[str, Any]:
    """跑一轮 agent 盘后维护。逐 job 独立 try（fail-soft），返回 {job_name: result}。"""
    d = date.fromisoformat(str(run_date)[:10]) if run_date else date.today()
    state = _load_state()
    out: Dict[str, Any] = {}
    for name, cadence, fn in _JOBS:
        try:
            res = fn(d, state)
            out[name] = res
            if isinstance(res, dict) and res.get("skipped"):
                logger.info("[maintenance] %s 跳过: %s", name, res.get("skipped"))
            else:
                logger.info("[maintenance] %s 完成", name)
        except Exception as e:  # noqa: BLE001
            logger.warning("[maintenance] %s 失败(已隔离): %s: %s", name, type(e).__name__, e)
            out[name] = {"error": f"{type(e).__name__}: {e}"}
    return out