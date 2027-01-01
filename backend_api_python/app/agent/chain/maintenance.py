# -*- coding: utf-8 -*-
"""maintenance —— agent 盘后自维护「注册表 + 执行器」（2026-12-06）。

定位：**被 EvalWorker 每次盘后调一次的 runner，不是定时器**。scheduler 只负责
post_market_done 事件与派发 EvalWorker；agent 的周期维护（T+N 评估、统计挖掘、
技能酿造…）集中在此登记与门控；job 的业务逻辑仍留在各自模块（evaluator 等）。

边界（约束#1 / 2026-12-19 P3 边界收口）：
  · 本文件不 import `app.market_cn`；
  · 本文件**不 import plan**。

cadence：
  · daily  —— 每次 `_run_eval_cycle` 都跑（auto_evaluate 保持原语义，次数不减）。

fail-soft：每个 job 独立 try，互不影响；返回 {job_name: result}。job 失败不抛。
"""
from __future__ import annotations

from datetime import date
from typing import Any, Dict, Optional

from ..log import logger


# ---------------------------------------------------------------- jobs
def _job_auto_evaluate(run_date: date) -> Any:
    """daily：T+N 评估闭环（保持原"每次 cycle 都跑"语义）。懒 import 避免环。"""
    from .evaluator import auto_evaluate
    return auto_evaluate(days_old=1)


def _job_stat_mining(run_date: date) -> Any:
    """daily：统计层 T+1 切片挖掘 + 解读（只读 DB + 落自家 evidence；数据不足自报跳过）。"""
    from .stat_mining import run as _run, interpret as _interp
    sm = _run(horizon="T+1")
    interp = _interp(sm)
    logger.info("[maintenance] stat_mining 解读: %s", interp.get("summary"))
    for _a in interp.get("alerts") or []:
        logger.warning("[maintenance] stat_mining 提醒: %s", _a)
    return {"status": sm.get("status"), "summary": interp.get("summary"),
            "alerts": interp.get("alerts") or []}


def _job_v5_collection(run_date: date) -> Any:
    """daily：v5 盘后采集（情境帧 D1/D2，不可重建）——失败不阻塞其它 job。"""
    from .evaluator import run_v5_collection
    return run_v5_collection()


def _job_skill_brew(run_date: date) -> Any:
    """daily：技能酿造 + adapter 刷新（仅当日有 brew 时才刷新）。

    2027-01-01 酿造器已退役：brew_skills 恒返回 []，本 job 现为空操作占位
    （保留在 _JOBS 注册表以稳定 job 结构，不断链）。
    """
    from .skill_brewer import brew_skills, refresh_skill_adapter
    brewed = brew_skills(trigger="auto") or []
    hit = [r for r in brewed if r.get("status") == "brewed"]
    if hit:
        refresh_skill_adapter()
    return {"brewed": hit}


def _job_policy_brew(run_date: date) -> Any:
    """daily：用 T+N 分格命中率迭代卡片策略配置（写 overlay，不改源码）。

    必须排在 `auto_evaluate` 之后：本轮判定还没回填时迭代等于拿旧数据调参。
    无样本也会跑（用户 2026-12-21 裁定：「宁愿产生空话也不会忘记接」）——
    但样本不足时 `policy_brew` 只允许改话术、拒绝改阈值（见其模块头）。
    """
    from .policy_brew import brew
    return brew()


def _job_card_judge(run_date: date) -> Any:
    """daily：卡片裁判 —— 按「有注入 vs 无注入」的 correct 率给每张卡定性。

    这是 `Effect("metric")` 缺失的消费方：此前卡的度量只写 trace/JSONL，
    没人据此判有效/无效，`kill_criteria` 等于只写给人看。
    必须排在 `auto_evaluate` 之后（需要本轮 correct 已回填）。
    只降不升：降级写 `cards/<id>/judge.override.json`，删文件即回滚。
    """
    from .card_judge import judge
    return judge()


def _job_accuracy_baseline(run_date: date) -> Any:
    """daily：物化准确率基线快照（工作流1，2027-01-01）。

    必须排在 `auto_evaluate` 之后：verdict 还没回填时算的是旧数据。
    让「系统准确率 / 3 可治的病维度（按 horizon/claim_type/model/subject_kind 分解 +
    概率校准分桶 + 月度趋势）/ 数据健康对账（resolution 丢失、pending 积压）」成为
    盘后自动刷新的单一真源——此前这些数字全靠临时脚本按需查原始表，跑完就过时。
    fail-soft：accuracy_baseline 内部 + 此处外层双重兜底，绝不阻断主链。
    """
    from .accuracy_baseline import refresh
    return refresh()


# 注册表：(name, cadence, fn)
_JOBS = (
    ("auto_evaluate", "daily", _job_auto_evaluate),
    ("accuracy_baseline", "daily", _job_accuracy_baseline),
    ("stat_mining", "daily", _job_stat_mining),
    ("v5_collection", "daily", _job_v5_collection),
    ("skill_brew", "daily", _job_skill_brew),
    ("policy_brew", "daily", _job_policy_brew),
    ("card_judge", "daily", _job_card_judge),
)


def run_post_market_maintenance(run_date: Optional[str] = None) -> Dict[str, Any]:
    """跑一轮 agent 盘后维护。逐 job 独立 try（fail-soft），返回 {job_name: result}。

    两部分 job：
      1. `_JOBS` —— chain 内置 daily job（auto_evaluate / accuracy_baseline …），签名 fn(date)。
      2. 域 pack 声明的盘后 job —— 经 `domain_packs.wiring.post_market_jobs()` 收集
         （框架不写域名），签名 fn()，自管门控（开关/频率/去重）。如 finance 的
         tail_retrain：触发是异步的（拉起子进程即返回），不阻塞本循环。
    """
    d = date.fromisoformat(str(run_date)[:10]) if run_date else date.today()
    out: Dict[str, Any] = {}
    for name, cadence, fn in _JOBS:
        try:
            res = fn(d)
            out[name] = res
            if isinstance(res, dict) and res.get("skipped"):
                logger.info("[maintenance] %s 跳过: %s", name, res.get("skipped"))
            else:
                logger.info("[maintenance] %s 完成", name)
        except Exception as e:  # noqa: BLE001
            logger.warning("[maintenance] %s 失败(已隔离): %s: %s", name, type(e).__name__, e)
            out[name] = {"error": f"{type(e).__name__}: {e}"}

    # 域 pack 盘后 job（组合根收集，不写域名；缺席/解析失败降级为空，不阻断）
    try:
        from ..domain_packs import wiring as _wiring
        _dom_jobs = _wiring.post_market_jobs()
    except Exception as e:  # noqa: BLE001
        logger.warning("[maintenance] 域盘后 job 收集失败(已隔离): %s: %s", type(e).__name__, e)
        _dom_jobs = {}
    for name, fn in _dom_jobs.items():
        if name in out:
            continue   # 不覆盖内置同名 job
        try:
            res = fn()
            out[name] = res
            if isinstance(res, dict) and res.get("skipped"):
                logger.info("[maintenance] %s 跳过: %s", name, res.get("skipped"))
            else:
                logger.info("[maintenance] %s 完成", name)
        except Exception as e:  # noqa: BLE001
            logger.warning("[maintenance] %s 失败(已隔离): %s: %s", name, type(e).__name__, e)
            out[name] = {"error": f"{type(e).__name__}: {e}"}
    return out