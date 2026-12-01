# -*- coding: utf-8 -*-
"""
data_quality.py — 数据质量闸（设计 §13.4 三件套 / 契约 D 的 data_quality 字段口径）

作用：触发管线的输入侧一等公民。数据事件 → [数据质量闸] → 条件求值 → 动作。
     输出 DataQuality 三态（types.py）：
       CONFIRMED 新鲜/完整/自洽 → 正常求值，全动作放行
       DEGRADED  数据存疑（延迟/单点异常）→ 可求值，但仅 alert 类动作（trade 冻结）
       BLOCKED   数据缺失/源挂 → 不求值，run 记 data_unavailable

三件套：
  1. 新鲜度：每 symbol 带数据年龄（观测时间戳），超龄降级（软阈值→DEGRADED，
     硬阈值→BLOCKED）。原则：**no data, no decision**——从没见过的 symbol = BLOCKED。
  2. 自洽性（坏价检测）：价格非正 / 超涨跌停物理边界 / 秒级序列倒退 / 跳变幅度异常
     → DEGRADED（宁可漏触发不假触发）。注意：自洽性异常**只降级不升级**，
     疑似坏点剔除是采集层的事，本闸只做裁决与留痕。
  3. 源健康：采集器心跳 watchdog；注册为 required 的源整体挂 → 全局 BLOCKED 并带
     原因（不让数百条件拿旧数据乱判）。

关键设计：
  · evaluate(symbol) 聚合顺序：源健康（全局 BLOCKED）> 新鲜度 > 自洽性；
    BLOCKED > DEGRADED > CONFIRMED（只降不升）。
  · 时间源可注入（clock），全部阈值可配（QualityConfig）；默认值是保守起步值，
    属 §12.5「性能/阈值 P2 实测定阈值」范畴，不要当精确科学。
  · explain() 给出裁决理由列表（写入 run 的 eval_trace，§13.3#10）。

坑点：
  · 状态未知 ≠ 健康：symbol 从未观测过时返回 BLOCKED('no_data')，不是 CONFIRMED。
  · 自洽性检测里的「跳变」判定只对相邻有效观测做；观测被倒退拒绝时不更新 last_price，
    否则一次坏拍会污染后续跳变基线。
  · pct_chg 与价格一致性：prev_close 缺失时跳过该项（不猜 prev_close）。
  · 本模块不持有 DB 连接、不看日历：调用方负责在非交易时段豁免新鲜度（用 now 注入
    或暂停 observe）。

来源：OpenClaw assistant / 后端B条件引擎（多形态任务调度）/ 2026-11-28
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field as dc_field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from app.tasks.types import DataQuality, TickContext

__all__ = ["DataQualityGate", "QualityConfig", "QualityReport"]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class QualityConfig:
    """阈值配置。默认值=保守起步（P2 实测后调，见 §12.5）。"""
    # 新鲜度：数据年龄 > degrade_sec → DEGRADED；> block_sec → BLOCKED
    freshness_degrade_sec: float = 180.0
    freshness_block_sec: float = 900.0
    # 自洽性：坏价/跳变检测
    max_tick_jump_pct: float = 15.0        # 相邻观测价格跳变阈值（%）
    limit_pct: float = 20.0                # 单拍 pct_chg 物理边界（%，±(limit+eps)）
    limit_eps_pct: float = 0.5             # 边界容差
    pct_mismatch_eps: float = 1.0          # pct_chg 与价格推算不一致容差（%）
    # 源健康：心跳超龄 → 全局 BLOCKED
    source_max_age_sec: float = 300.0


@dataclass(frozen=True)
class QualityReport:
    """一次质量裁决的完整现场（进 eval_trace）。"""
    quality: DataQuality
    symbol: Optional[str]
    checked_at: datetime
    reasons: tuple = ()

    @property
    def ok(self) -> bool:
        return self.quality is DataQuality.CONFIRMED


@dataclass
class _SymbolState:
    last_ts: Optional[datetime] = None
    last_price: Optional[float] = None
    last_prev_close: Optional[float] = None
    issues: List[str] = dc_field(default_factory=list)   # 自洽性问题留痕（滚动）


class DataQualityGate:
    """数据质量闸。线程安全（scanner 与采集线程并发访问）。"""

    def __init__(self, config: Optional[QualityConfig] = None,
                 clock: Optional[Callable[[], datetime]] = None):
        self.config = config or QualityConfig()
        self._clock = clock or _utcnow
        self._lock = threading.Lock()
        self._symbols: Dict[str, _SymbolState] = {}
        # source → {"ts": datetime, "required": bool, "down_reason": str|None}
        self._sources: Dict[str, Dict[str, Any]] = {}

    # ── 观测入口（采集侧/事件侧） ────────────────────────────────────

    def observe_tick(self, tick: TickContext) -> QualityReport:
        """登记一拍行情并顺带做自洽性检测（跳变/倒退会记进该 symbol 的 issues）。"""
        now = self._clock()
        reasons: List[str] = []
        with self._lock:
            st = self._symbols.setdefault(tick.symbol, _SymbolState())
            self._self_consistency(st, tick, reasons)
            regressed = (st.last_ts is not None and tick.ts is not None and tick.ts < st.last_ts)
            if not regressed:
                # 坏拍（序列倒退）不更新基线——否则会污染后续跳变检测
                if st.last_ts is None or tick.ts is not None:
                    st.last_ts = tick.ts or now
                if tick.price is not None and tick.price > 0:
                    st.last_price = float(tick.price)
                    st.last_prev_close = _num(tick.extra.get("previous_close")) or st.last_prev_close
            st.issues = (st.issues + reasons)[-10:]
        return self.explain(tick.symbol, now=now, extra_reasons=reasons)

    def heartbeat(self, source: str, ts: Optional[datetime] = None) -> None:
        """采集器心跳：源存活刷新。"""
        with self._lock:
            src = self._sources.setdefault(source, {"required": False, "down_reason": None})
            src["ts"] = ts or self._clock()
            src["down_reason"] = None

    def register_source(self, source: str, required: bool = True) -> None:
        """注册数据源；required=True 的源超龄/被标记挂 → 全局 BLOCKED。"""
        with self._lock:
            src = self._sources.setdefault(source, {"ts": None, "down_reason": None})
            src["required"] = required

    def mark_source_down(self, source: str, reason: str = "") -> None:
        """显式标记源挂（采集器自杀/看门狗触发时调用）。"""
        with self._lock:
            src = self._sources.setdefault(source, {"ts": None, "required": True})
            src["down_reason"] = reason or "source_down"

    # ── 裁决 ─────────────────────────────────────────────────────────

    def evaluate(self, symbol: Optional[str] = None, now: Optional[datetime] = None) -> DataQuality:
        """输出 DataQuality 枚举（契约口径）。symbol=None 只看全局（源健康）。"""
        return self.explain(symbol, now=now).quality

    def explain(self, symbol: Optional[str] = None, now: Optional[datetime] = None,
                extra_reasons: Optional[List[str]] = None) -> QualityReport:
        now = now or self._clock()
        reasons: List[str] = list(extra_reasons or [])
        quality = DataQuality.CONFIRMED

        # 1) 源健康（全局）：任一 required 源挂/超龄 → BLOCKED
        with self._lock:
            sources = {k: dict(v) for k, v in self._sources.items()}
            sym_state = self._symbols.get(symbol) if symbol else None
            sym_state = dict(
                last_ts=sym_state.last_ts if sym_state else None,
                last_price=sym_state.last_price if sym_state else None,
                last_prev_close=sym_state.last_prev_close if sym_state else None,
                issues=list(sym_state.issues) if sym_state else [],
            )

        for name, src in sources.items():
            if not src.get("required"):
                continue
            if src.get("down_reason"):
                quality = max(quality, DataQuality.BLOCKED, key=_qrank)
                reasons.append("source_down:%s(%s)" % (name, src["down_reason"]))
                continue
            ts = src.get("ts")
            age = _age_sec(ts, now)
            if age is None:
                quality = max(quality, DataQuality.BLOCKED, key=_qrank)
                reasons.append("source_never_seen:%s" % name)
            elif age > self.config.source_max_age_sec:
                quality = max(quality, DataQuality.BLOCKED, key=_qrank)
                reasons.append("source_stale:%s(age=%.0fs)" % (name, age))

        if symbol is None:
            return QualityReport(quality, None, now, tuple(reasons))

        # 2) 新鲜度：no data, no decision
        age = _age_sec(sym_state["last_ts"], now)
        if age is None:
            quality = max(quality, DataQuality.BLOCKED, key=_qrank)
            reasons.append("no_data:%s" % symbol)
        elif age > self.config.freshness_block_sec:
            quality = max(quality, DataQuality.BLOCKED, key=_qrank)
            reasons.append("stale:%s(age=%.0fs)" % (symbol, age))
        elif age > self.config.freshness_degrade_sec:
            quality = max(quality, DataQuality.DEGRADED, key=_qrank)
            reasons.append("delayed:%s(age=%.0fs)" % (symbol, age))

        # 3) 自洽性：坏点嫌疑 → DEGRADED
        for issue in sym_state["issues"]:
            quality = max(quality, DataQuality.DEGRADED, key=_qrank)
            reasons.append("suspect:%s" % issue)

        return QualityReport(quality, symbol, now, tuple(reasons))

    # ── 自洽性内部 ────────────────────────────────────────────────────

    def _self_consistency(self, st: _SymbolState, tick: TickContext, reasons: List[str]) -> None:
        cfg = self.config
        price = _num(tick.price)
        prev_close = _num(tick.extra.get("previous_close"))
        pct = _num(tick.pct_chg)

        if price is not None and price <= 0:
            reasons.append("bad_price:%s(price=%s)" % (tick.symbol, tick.price))
        if pct is not None and abs(pct) > cfg.limit_pct + cfg.limit_eps_pct:
            reasons.append("limit_breach:%s(pct_chg=%.2f%%)" % (tick.symbol, pct))
        if price and prev_close and pct is not None and prev_close > 0:
            implied = (price / prev_close - 1.0) * 100.0
            if abs(implied - pct) > cfg.pct_mismatch_eps:
                reasons.append("pct_mismatch:%s(%.2f%% vs %.2f%%)" % (tick.symbol, implied, pct))

        # 序列倒退：ts 比上一拍还旧 → 坏拍（不更新基线）
        if st.last_ts is not None and tick.ts is not None and tick.ts < st.last_ts:
            reasons.append("seq_regression:%s(%s < %s)" % (tick.symbol, tick.ts, st.last_ts))
        elif (st.last_price is not None and price is not None and price > 0
              and st.last_price > 0):
            jump = abs(price / st.last_price - 1.0) * 100.0
            at_limit = pct is not None and abs(pct) >= cfg.limit_pct - cfg.limit_eps_pct
            if jump > cfg.max_tick_jump_pct and not at_limit:
                reasons.append("price_jump:%s(%.2f%%)" % (tick.symbol, jump))


# ── 小工具 ──────────────────────────────────────────────────────────

def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    return None


def _age_sec(ts: Optional[datetime], now: datetime) -> Optional[float]:
    if ts is None:
        return None
    if ts.tzinfo is None and now.tzinfo is not None:
        ts = ts.replace(tzinfo=now.tzinfo)
    return max(0.0, (now - ts).total_seconds())


def _qrank(q: DataQuality) -> int:
    return {DataQuality.CONFIRMED: 0, DataQuality.DEGRADED: 1, DataQuality.BLOCKED: 2}[q]
