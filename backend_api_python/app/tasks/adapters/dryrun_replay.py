# -*- coding: utf-8 -*-
"""
dryrun_replay.py — dry-run 条件历史回放引擎（多形态任务调度设计 §13.3#9）

作用：POST /api/cron/jobs/dry-run 的回放实现（替换 P0 占位）。输入
     trigger_spec(+condition)+days，输出触发历史（时间/价位/次数）。经
     components.set_dry_run_hook 注入，registry.dry_run 做 spec 校验后调用本 hook
     （hook 口径：fn(spec: dict, days: int) -> {"triggers": [...]}）。

与「B 的回放引擎接口」的对接说明（重要）：
     任务书提及 B 留有 `dsl_compile/replay_repaired` 接口——**核对 B 的报告与
     代码后确认这两个名字并不存在**（B 交付的是条件引擎原语）。本模块按**实际
     接口**接线，回放 = B 原语的组合应用：
       · dsl.compile_expr / parser.compile_job —— 表达式编译（含 price 型折叠）
       · indicators.IndicatorEngine + dsl.SimpleEvalEnv —— 逐 bar 求值（三态 Kleene）
     语义与 scanner 对齐：trigger_expr 与 condition_expr **都须 TRUE** 才算命中；
     edge=命中置 fired 位、确定性 FALSE 才复位（U 不改状态）；level=按
     remind_interval_sec 重复（契约 G）。

数据流（market 型）：
  history_provider(symbol, timeframe, days) → bars
      → IndicatorEngine.set_history → 逐 bar SimpleEvalEnv 求值
      → edge/level 状态机 → {ts, symbol, price, ...} 触发历史 + 次数统计

坑点：
  · **无历史数据优雅降级**：返回可解释空结果 + reason（no_history /
    no_history_provider / type_not_replayable / market_level_not_replayable），
    绝不报 500、也绝不假装有数据。
  · 默认 history_provider 只接 **1d**（market_cn.auto.core.data.kline.fetch_kline_db，
    前复权日K）；1m 历史源不接——需要时注入 history_provider 扩展，不猜口径。
  · 状态词（ST/ZT/DT/SUSPENDED）回放期按 **UNDECIDABLE** 处理（历史 bar 无状态源，
    不猜涨跌停边界）；含状态词的条件回放会是 U（输出 notes 里注明）。
  · 市场级聚合条件（LIMIT_UP_COUNT 等）不进逐标的历史回放（§13.5#16 独立路径），
    返回专门 reason。
  · 回放用**收盘定型 bar**（finalized=True），故 confirm 态恒为 confirmed。

来源：OpenClaw assistant / 集成F / 2026-11-29
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

TZ_CN = timezone(timedelta(hours=8))

#: history_provider 口径：(symbol, timeframe, days) -> [bar-like dict]
HistoryProvider = Callable[[str, str, int], Sequence[Mapping[str, Any]]]
#: agent 型回放取数口径：(days) -> [结论记录 dict]（agent_trigger.poll_records 同构）
AgentFetcher = Callable[[int], Sequence[Mapping[str, Any]]]

_hook_installed = False


# ═══════════════════════════════════════════════════════════════
#  默认数据源（惰性 import；无 DB/无 market_cn 环境降级）
# ═══════════════════════════════════════════════════════════════

def default_history_provider(symbol: str, timeframe: str, days: int):
    """默认历史源：market_cn 日K（fetch_kline_db，前复权）。仅支持 1d。

    返回 bar-like dict 列表（time/open/high/low/close/volume）；取数失败返回 []。
    """
    tf = str(timeframe or "1d").lower()
    if tf not in ("1d", "d", "day", "1day"):
        return []
    try:
        from app.market_cn.auto.core.data.kline import fetch_kline_db
        return list(fetch_kline_db(symbol, days=int(days)) or [])
    except Exception as e:                              # noqa: BLE001
        logger.debug("[dryrun] 历史取数失败 %s: %s", symbol, e)
        return []


def default_agent_fetcher(days: int):
    """默认 agent 型回放取数：复用 AgentTriggerAdapter.poll_records（读 qd_agent_claims）。"""
    try:
        from ..triggers.agent_trigger import get_default_agent_trigger
        adapter = get_default_agent_trigger()
        since = datetime.now(TZ_CN) - timedelta(days=int(days))
        return list(adapter.poll_records(since=since, limit=500) or [])
    except Exception as e:                              # noqa: BLE001
        logger.debug("[dryrun] agent 结论取数失败: %s", e)
        return []


# ═══════════════════════════════════════════════════════════════
#  回放主入口
# ═══════════════════════════════════════════════════════════════

def replay_triggers(spec: Mapping[str, Any], days: int = 30, *,
                    history_provider: Optional[HistoryProvider] = None,
                    agent_fetcher: Optional[AgentFetcher] = None,
                    now_fn: Optional[Callable[[], datetime]] = None) -> Dict[str, Any]:
    """条件历史回放。返回 dict（契约 F：{triggers:[{ts,price,...}]} + 解释性字段）。"""
    days = max(1, min(int(days or 30), 365))
    spec = dict(spec or {})
    condition = spec.pop("condition", None)     # 契约 F body {spec, condition, days}
    base = {"days": days, "triggers": [], "count": 0}
    ttype = str(spec.get("type") or "cron")
    try:
        if ttype in ("price", "indicator"):
            return _replay_market(spec, condition, days,
                                  history_provider or default_history_provider, base)
        if ttype == "agent":
            return _replay_agent(spec, days, agent_fetcher or default_agent_fetcher, base)
        return dict(base, reason=f"type_not_replayable: {ttype} 型无市场/结论历史可回放"
                                 "（时间型按 cron 语义排点，不消费行情历史；"
                                 "event 型依赖运行时事件流）")
    except Exception as e:                              # noqa: BLE001
        # 用户表达式/参数类错误：可解释返回（registry 只包一层，形态不改）
        logger.info("[dryrun] 回放拒绝: %s: %s", type(e).__name__, e)
        return dict(base, error=f"{type(e).__name__}: {e}")


# ── market（price/indicator）型：逐 bar 回放 ─────────────────────

def _to_bar(row: Mapping[str, Any]):
    from ..conditions.indicators import Bar
    ts = row.get("time") or row.get("ts")
    if not isinstance(ts, datetime):
        try:
            ts = datetime.fromisoformat(str(ts))
        except Exception:                              # noqa: BLE001
            return None
    def _f(key):
        try:
            v = row.get(key)
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None
    return Bar(ts=ts, open=_f("open"), high=_f("high"), low=_f("low"),
               close=_f("close"), volume=_f("volume"), amount=_f("amount"),
               finalized=True)     # 历史 bar 恒定型（回放 confirm=confirmed）


def _replay_market(spec: dict, condition: Any, days: int,
                   provider: HistoryProvider, base: dict) -> Dict[str, Any]:
    from ..conditions import dsl, indicators, parser
    from ..types import EvalResult, TriggerSpec

    ts_spec = TriggerSpec.from_dict(spec)
    try:
        compiled = parser.compile_job(ts_spec, condition if isinstance(condition, str) else None,
                                      job_id=0, name="dry-run")
    except dsl.ExprSyntaxError as e:
        return dict(base, error=f"条件/表达式非法: {e}")
    if compiled.kind == "market":
        return dict(base, reason="market_level_not_replayable: 市场级聚合条件"
                                 "（LIMIT_UP_COUNT 等）走独立求值路径（§13.5#16），"
                                 "无逐标的历史回放")
    if compiled.trigger_expr is None and compiled.condition_expr is None:
        return dict(base, reason="no_expr: 该 spec 无形态表达式且无 condition，无可回放内容")

    symbols = sorted(compiled.symbols) or sorted(str(s) for s in (ts_spec.symbols or ()) if str(s).strip())
    if not symbols:
        return dict(base, reason="no_symbols: 未指定 symbols，无法取历史")

    notes: List[str] = []
    triggers: List[Dict[str, Any]] = []
    evaluated = 0
    bars_total = 0
    mode = compiled.trigger_mode.value if hasattr(compiled.trigger_mode, "value") \
        else str(compiled.trigger_mode)
    remind = int(compiled.remind_interval_sec or 1800)

    for symbol in symbols:
        rows = provider(symbol, compiled.timeframe, days) or []
        bars = [b for b in (_to_bar(r) for r in rows) if b is not None]
        bars.sort(key=lambda b: b.ts)
        if not bars:
            notes.append(f"{symbol}: 无历史数据（{days} 天内）")
            continue
        bars_total += len(bars)
        engine = indicators.IndicatorEngine()
        engine.set_history(symbol, compiled.timeframe, bars)
        tail_base = engine.binder(symbol, compiled.timeframe)
        fired = False
        last_fire: Optional[datetime] = None
        for i, bar in enumerate(bars):
            # 坑点：IndicatorEngine 的 bar_offset 以**序列末尾**为基准（0=最后一根），
            # 回放逐根求值需把相对偏移换算成距末尾的绝对偏移（offset + tail）
            tail = len(bars) - 1 - i

            def _ind_fn(name, field, window, extra, offset, _tail=tail, _base=tail_base):
                return _base(name, field, window, extra, offset + _tail)
            fields = {
                "price": bar.close, "open": bar.open, "high": bar.high,
                "low": bar.low, "close": bar.close, "volume": bar.volume,
                "amount": bar.amount,
            }
            if i > 0 and bars[i - 1].close:
                try:
                    fields["pct_chg"] = (bar.close - bars[i - 1].close) / bars[i - 1].close * 100.0
                except (TypeError, ZeroDivisionError):
                    fields["pct_chg"] = None
            else:
                fields["pct_chg"] = None

            def _field_fn(name: str, offset: int, _bars=bars, _i=i):
                j = _i - int(offset)
                return _bars[j].field(name) if 0 <= j < len(_bars) else None

            # 状态词：历史 bar 无状态源 → 不给值（UNDECIDABLE，不猜涨跌停/ST）
            env = dsl.SimpleEvalEnv(fields=fields, statuses={},
                                    indicator_fn=_ind_fn, field_fn=_field_fn)
            results = []
            for expr in (compiled.trigger_expr, compiled.condition_expr):
                if expr is not None:
                    results.append(expr.evaluate(env))
            if not results:
                continue
            evaluated += 1
            hit = all(r == EvalResult.TRUE for r in results)
            definite_false = any(r == EvalResult.FALSE for r in results)
            if hit:
                if mode == "level":
                    if last_fire is None or (bar.ts - last_fire).total_seconds() >= remind:
                        triggers.append(_trigger_row(symbol, bar, results))
                        last_fire = bar.ts
                elif not fired:
                    triggers.append(_trigger_row(symbol, bar, results))
                    fired = True
                    last_fire = bar.ts
            elif definite_false and fired:
                fired = False        # edge 复位（U 不复位，契约 G）

    out = dict(base)
    out["triggers"] = triggers
    out["count"] = len(triggers)
    out["symbols"] = symbols
    out["timeframe"] = compiled.timeframe
    out["trigger_mode"] = mode
    out["evaluated_bars"] = evaluated
    out["bars_total"] = bars_total
    out["notes"] = notes
    out["engine"] = "app.tasks.conditions（dsl.compile_expr/IndicatorEngine 逐bar回放，集成F）"
    if not evaluated and not triggers:
        out.setdefault("reason", "no_history: 回放窗口内无可评估历史数据（"
                                 + "；".join(notes) + "）")
    return out


def _trigger_row(symbol: str, bar, results: Sequence[Any]) -> Dict[str, Any]:
    return {
        "ts": bar.ts.isoformat(),
        "symbol": symbol,
        "price": bar.close,
        "pct_chg": None,
        "detail": {"eval": [str(r) for r in results], "bar_finalized": True},
    }


# ── agent 型：结论历史回放（qd_agent_claims）─────────────────────

def _replay_agent(spec: dict, days: int, fetcher: AgentFetcher,
                  base: dict) -> Dict[str, Any]:
    from ..triggers.agent_trigger import match_filter

    flt = spec.get("agent_filter")
    if not isinstance(flt, dict) or not flt:
        return dict(base, error="agent 型必须提供 agent_filter 对象")
    records = fetcher(days) or []
    triggers: List[Dict[str, Any]] = []
    for rec in records:
        if not match_filter(flt, rec):
            continue
        ts = rec.get("ts")
        triggers.append({
            "ts": ts.isoformat() if isinstance(ts, datetime) else str(ts),
            "subject": rec.get("subject"),
            "conclusion": rec.get("conclusion"),
            "confidence": rec.get("confidence"),
            "claim_id": rec.get("claim_id"),
            "event_id": rec.get("event_id"),
        })
    out = dict(base)
    out["triggers"] = triggers
    out["count"] = len(triggers)
    out["evaluated_events"] = len(records)
    out["engine"] = "agent_trigger.match_filter × qd_agent_claims 结论历史（集成F）"
    if not records:
        out["reason"] = "no_history: 回放窗口内无分析结论记录（qd_agent_claims 为空或无 DB）"
    return out


# ═══════════════════════════════════════════════════════════════
#  hook 安装（routes/cron.py dry-run 端点调用；幂等）
# ═══════════════════════════════════════════════════════════════

def make_hook(history_provider: Optional[HistoryProvider] = None,
              agent_fetcher: Optional[AgentFetcher] = None) -> Callable[..., Dict[str, Any]]:
    """构造 registry.dry_run 口径的 hook：fn(spec, days) -> dict。"""
    def _hook(spec: Mapping[str, Any], days: int = 30) -> Dict[str, Any]:
        return replay_triggers(spec, days,
                               history_provider=history_provider,
                               agent_fetcher=agent_fetcher)
    _hook.__name__ = "dryrun_replay_hook"
    return _hook


def install_hook(history_provider: Optional[HistoryProvider] = None,
                 agent_fetcher: Optional[AgentFetcher] = None) -> Callable[..., Dict[str, Any]]:
    """注入 components.set_dry_run_hook（幂等：重复安装覆盖为同语义 hook）。"""
    global _hook_installed
    from .. import components
    hook = make_hook(history_provider, agent_fetcher)
    components.set_dry_run_hook(hook)
    _hook_installed = True
    logger.info("[dryrun] 条件历史回放 hook 已注入（components.set_dry_run_hook）")
    return hook
