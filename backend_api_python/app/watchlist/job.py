# -*- coding: utf-8 -*-
"""app/watchlist/job.py — 每日盘后刷新 + 接管统计（方案 §4.3 / §3.3 可观测性）

- 挂**既有 scheduler 盘后档期**（`market_cn/scheduler.py` 已有 15:30 / 17:00 / 17:25 三档），
  复用 `once_per_day` 守卫、失败重试与降级，**不新起调度器**
- 输出**接管统计 + 标签年龄**：上级（auto/agent）停摆是**最危险的静默失败模式**
  （不报错，只是标签悄悄退化成系统自算）⇒ `接管率突升 = 一线故障信号`

纪律：本文件**不 import** `app.agent.*` / `app.market_cn.auto.*`。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from app.utils.logger import get_logger
from app.watchlist import store
from app.watchlist.api import write_system_facts
from app.watchlist.render import trading_age_days

logger = get_logger(__name__)


def takeover_report(asof: Optional[str] = None) -> Dict[str, Any]:
    """接管统计：哪些票由 system 接管（上级答案已失效或从未给出）、失效多久、年龄多少。

    口径统一：
      - `higher` / `expired` 都只统计 `source <> 'system'` 且 `trade_date <= asof` 的行；
      - `higher_active` / `higher_expired` 均按**票**去重计数（同一票多来源失效只算 1 票）；
      - `items` 仍保留每票每来源的明细行（状态 expired/active）。
    """
    asof = asof or datetime.now().strftime("%Y-%m-%d")
    higher = store.fetch_higher_grade_latest(asof=asof)   # 未失效的高级行
    expired = store.fetch_expired_by_grade(asof)          # 已失效的高级行

    # 接管率口径：scope 与 higher/expired **必须同口径** = 仅 watchlist 内。
    # 否则全表的 auto 标签会让 higher_active 远超 scope，接管率算出负值（失真）。
    scope_set = set(store.list_watchlist_symbols())

    items: List[Dict[str, Any]] = []
    expired_symbols: set = set()
    for row in expired:
        if (row["market"], row["symbol"]) not in scope_set:
            continue
        expired_symbols.add((row["market"], row["symbol"]))
        items.append({
            "market": row["market"], "symbol": row["symbol"],
            "source": row["source"], "grade": row["grade"],
            "expires_at": row.get("expires_at"),
            "age_trading_days": trading_age_days(row.get("updated_at"), asof),
            "state": "expired",
        })
    for (market, symbol), row in higher.items():
        if (market, symbol) not in scope_set:
            continue
        items.append({
            "market": market, "symbol": symbol,
            "source": row["source"], "grade": row["grade"],
            "expires_at": row.get("expires_at"),
            "age_trading_days": trading_age_days(row.get("updated_at"), asof),
            "state": "active",
        })

    scope = len(scope_set)
    expired_n = len(expired_symbols)
    active_higher = sum(1 for i in items if i["state"] == "active")
    report = {
        "asof": asof,
        "scope": scope,
        "higher_active": active_higher,
        "higher_expired": expired_n,
        #: 接管率 = 无有效高级答案的票 / 全部自选票
        "takeover_rate": round((scope - active_higher) / scope, 4) if scope else None,
        "items": items,
    }
    if expired_n:
        logger.warning("[label] 接管告警: %d 票高级标签已失效（接管率 %.1f%%）",
                       expired_n, (report["takeover_rate"] or 0) * 100)
    return report


def run_daily(asof: Optional[str] = None) -> Dict[str, Any]:
    """每日盘后 job：预测分衰减巡检（必要时自动重标上线）+ system 全量刷新 + 接管统计。

    产品口径（用户裁定）：**只保当前/未来预测力**。重标后立刻全量刷当前自选分，历史分不回写。
    """
    cal_stats: Dict[str, Any] = {}
    try:
        from app.watchlist.calibrate import run_auto_calibrate
        cal_stats = run_auto_calibrate()
        if (cal_stats.get("recal") or {}).get("applied"):
            logger.info("[label] 自动重标已上线 score_version=%s",
                        cal_stats["recal"].get("score_version"))
    except Exception as e:
        logger.warning("[label] 自动标定巡检失败（不影响刷分）: %s", e)

    stats = write_system_facts(asof=asof)
    report = takeover_report(asof=stats.get("asof"))
    stats["takeover"] = {
        k: report[k] for k in ("scope", "higher_active", "higher_expired", "takeover_rate")
    }

    # 兜底清理孤儿标签：移出自选 / 历史遗留 / 其他入口删 watchlist 行后，
    # 不在任何用户自选的标签立即回收（防复发；亦为接管率口径一致性兜底）。
    try:
        orphan_n = store.delete_orphan_labels()
        if orphan_n:
            logger.info("[label] 孤儿标签清理: 删除 %d 条", orphan_n)
        stats["orphan_cleaned"] = orphan_n
    except Exception as e:
        logger.warning("[label] 孤儿标签清理失败（不影响刷分）: %s", e)
        stats["orphan_cleaned"] = None

    # 过期标签 TTL 回收：回收过期 >30 天的行（与孤儿清理正交；保留近期过期给 stale 显示）
    try:
        expired_n = store.delete_expired_labels(older_than_days=30)
        if expired_n:
            logger.info("[label] 过期标签回收(>30d): 删除 %d 条", expired_n)
        stats["expired_cleaned"] = expired_n
    except Exception as e:
        logger.warning("[label] 过期标签回收失败（不影响刷分）: %s", e)
        stats["expired_cleaned"] = None

    det = cal_stats.get("detect") or {}
    rec = cal_stats.get("recal") or {}
    stats["calibrate"] = {
        "auc": det.get("auc"),
        "should_refit": det.get("should_refit"),
        "applied": rec.get("applied"),
        "score_version": rec.get("score_version") or det.get("score_version"),
    }
    logger.info("[label] 每日 job 完成: %s cal=%s", stats["takeover"], stats["calibrate"])
    return stats
