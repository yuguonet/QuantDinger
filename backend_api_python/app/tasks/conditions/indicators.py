# -*- coding: utf-8 -*-
"""
indicators.py — 指标库（ta 封装：MA/EMA/MACD/RSI/BOLL 起步，设计 §3/§4）

作用：为 DSL 的指标函数提供向量化计算 + 按 (symbol, timeframe, bar_ts) 缓存。
     定型 bar 语义：未定型（盘中形成中）bar 上的指标值标记 provisional=True，
     配合 TriggerSpec.confirm="bar_close" 判预警态（设计 §4 信号确认两态）。

关键设计：
  · **指标实现全部来自 ta（bukosabino/ta，与 pandas 3.0 兼容，实测 3.0.5 OK）**，
    无自研回退；以下口径与 ta 严格一致（黄金测试钉住）：
      MA(n)        = rolling(n, min_periods=n).mean()
      EMA(n)       = ewm(span=n, min_periods=n, adjust=False).mean()
      RSI(n)       = Wilder：up/down 的 ewm(alpha=1/n, min_periods=n, adjust=False)，
                     down==0 时 RSI=100
      MACD()       = EMA12-EMA26；MACD_SIGNAL=其 EMA9；MACD_HIST=MACD-SIGNAL
      BOLL(n)      = rolling(n).mean()，BOLL_UP/BOLL_LOW = 中轨 ± k·std(ddof=0)，k 默认 2
    （字段序列取 bar 的 open/high/low/close/volume/amount；price≡close。）
  · **增量计算的边界是 bar**：定型 bar 不重算（缓存命中零成本），未定型 bar 更新
    只使末值向量失效重算一次（ta 向量化 O(n)，n≤max_bars，默认 1024）。同一
    (symbol, timeframe, bar_ts) 内的重复取值不重复解析/计算——扫描器每 tick 求值
    N 个条件时的主开销出口就在这里。
  · bar_offset：0=当前（可能未定型）bar，1=前一 bar……CROSS 算子用 0/1 两拍。
  · NaN（窗口不足/缺历史）→ value=None → DSL 侧折算 UNDECIDABLE。

坑点：
  · 未定型 bar 的 MA/EMA/MACD 在盘中会"重画"（金叉→收盘消失），**只有 provisional
    标记 + 预警态语义**能防误触发；不要在业务层直接信未定型指标值做 trade。
  · 引擎只接受**单调递增** bar 序列：更旧的 bar 直接丢弃（序列倒退是坏拍，由
    data_quality 裁决；历史回填请整段 set_history 重建，别指望乱序插入）。
  · RSI 的 ta 口径是 Wilder 平滑（alpha=1/n），不是 SMA 口径的 RSI；对黄金值时别用
    教科书 SMA 公式对照。
  · BOLL 的 std 是 ddof=0（总体标准差），不是 pandas 默认的 ddof=1。
  · window 必须是正整数（编译期已拦；引擎内再防御，坏值返回 None 不抛）。

来源：OpenClaw assistant / 后端B条件引擎（多形态任务调度）/ 2026-11-28
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd
from ta.momentum import RSIIndicator
from ta.trend import EMAIndicator, MACD, SMAIndicator
from ta.volatility import BollingerBands

from app.tasks.types import TickContext

__all__ = ["Bar", "IndicatorEngine", "IndicatorValue"]

_FIELDS = ("open", "high", "low", "close", "volume", "amount")
_MACD_NAMES = ("MACD", "MACD_SIGNAL", "MACD_HIST")


@dataclass(frozen=True)
class Bar:
    """一根 K 线。finalized=False 表示未定型（盘中形成中）。"""
    ts: datetime
    open: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    close: Optional[float] = None
    volume: Optional[float] = None
    amount: Optional[float] = None
    finalized: bool = True

    def field(self, name: str) -> Optional[float]:
        if name == "price":
            name = "close"
        return getattr(self, name, None)


@dataclass(frozen=True)
class IndicatorValue:
    """指标取值。value=None 表示窗口不足/缺历史（→ UNDECIDABLE）。"""
    value: Optional[float]
    provisional: bool
    indicator: str
    field: str
    window: Optional[int]
    bar_ts: Optional[datetime] = None


class IndicatorEngine:
    """按 (symbol, timeframe) 持有 bar 序列 + 指标缓存。线程安全。"""

    def __init__(self, max_bars: int = 1024):
        self.max_bars = int(max_bars)
        self._lock = threading.Lock()
        self._bars: Dict[Tuple[str, str], List[Bar]] = {}
        # (symbol, timeframe, name, field, window, extra) → (signature, pd.Series)
        self._cache: Dict[Tuple[Any, ...], Tuple[Tuple[Any, ...], pd.Series]] = {}
        self._stats = {"computations": 0, "cache_hits": 0}

    # ── 数据入口 ─────────────────────────────────────────────────────

    def ingest(self, symbol: str, timeframe: str, bar: Bar) -> bool:
        """登记一根 bar（单调递增）。同 ts 覆盖（未定型→定型也算覆盖）。更旧=丢弃。"""
        key = (symbol, timeframe)
        with self._lock:
            series = self._bars.setdefault(key, [])
            if series and bar.ts < series[-1].ts:
                return False
            if series and bar.ts == series[-1].ts:
                series[-1] = bar
            else:
                series.append(bar)
            if len(series) > self.max_bars:
                del series[: len(series) - self.max_bars]
            self._cache.clear()   # 序列签名变化；逐键懒重算（见 _series_for）
            return True

    def ingest_tick(self, symbol: str, timeframe: str, tick: TickContext,
                    finalized: Optional[bool] = None) -> Bar:
        """TickContext → Bar 并登记。finalized 缺省看 tick.extra['bar_finalized']。"""
        if finalized is None:
            finalized = bool(tick.extra.get("bar_finalized", False))
        close = tick.close if tick.close is not None else tick.price
        bar = Bar(ts=tick.ts, open=tick.open, high=tick.high, low=tick.low,
                  close=close, volume=tick.volume, amount=tick.amount,
                  finalized=finalized)
        self.ingest(symbol, timeframe, bar)
        return bar

    def set_history(self, symbol: str, timeframe: str, bars: Sequence[Bar]) -> None:
        """整段重建（回填/测试）。按 ts 排序去重后覆盖。"""
        ordered = sorted(bars, key=lambda b: b.ts)
        dedup: List[Bar] = []
        for b in ordered:
            if dedup and dedup[-1].ts == b.ts:
                dedup[-1] = b
            else:
                dedup.append(b)
        with self._lock:
            self._bars[(symbol, timeframe)] = dedup[-self.max_bars:]
            self._cache.clear()

    def bars(self, symbol: str, timeframe: str) -> Tuple[Bar, ...]:
        with self._lock:
            return tuple(self._bars.get((symbol, timeframe), ()))

    # ── 指标取值（DSL env.indicator 接口形状）────────────────────────

    def value(self, name: str, field: str = "close",
              window: Optional[float] = None, extra: Tuple[float, ...] = (),
              bar_offset: int = 0, *, symbol: str = "", timeframe: str = "1m") -> IndicatorValue:
        """指标值（bar_offset 拍之前）。缺数据 → IndicatorValue(None, ...)。

        symbol 缺省（空）时仅当引擎内该 timeframe 恰有一条序列才解析（单标的
        场景便利，不猜归属）；多标的必须显式传 symbol。
        """
        name = name.upper()
        field = "close" if field == "price" else field
        if not symbol:
            with self._lock:
                cands = [k[0] for k in self._bars if k[1] == timeframe]
            if len(cands) == 1:
                symbol = cands[0]
        win = _pos_int(window)
        key = (symbol, timeframe, name, field, win, tuple(extra))
        with self._lock:
            series_bars = list(self._bars.get((symbol, timeframe), ()))
        if not series_bars:
            return IndicatorValue(None, False, name, field, win)
        if bar_offset < 0 or bar_offset >= len(series_bars):
            return IndicatorValue(None, False, name, field, win)
        if field not in _FIELDS:
            return IndicatorValue(None, False, name, field, win)
        if name in ("MA", "EMA", "RSI", "BOLL", "BOLL_UP", "BOLL_LOW") and win is None:
            return IndicatorValue(None, False, name, field, win)
        if name in _MACD_NAMES and win is not None:
            return IndicatorValue(None, False, name, field, win)
        if name not in ("MA", "EMA", "RSI", "BOLL", "BOLL_UP", "BOLL_LOW", *_MACD_NAMES):
            return IndicatorValue(None, False, name, field, win)

        sig = _signature(series_bars)
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached[0] == sig:
                computed = cached[1]
                self._stats["cache_hits"] += 1
            else:
                computed = None
        if computed is None:
            values = [b.field(field) for b in series_bars]
            s = pd.Series(values, dtype="float64")
            computed = _compute(name, win, extra, s)
            with self._lock:
                self._cache[key] = (sig, computed)
                self._stats["computations"] += 1

        idx = len(series_bars) - 1 - bar_offset
        raw = computed.iloc[idx] if idx < len(computed) else None
        val = None if raw is None or (isinstance(raw, float) and raw != raw) else float(raw)
        bar = series_bars[idx]
        return IndicatorValue(val, not bar.finalized, name, field, win, bar.ts)

    def cache_stats(self) -> Dict[str, int]:
        with self._lock:
            return dict(self._stats, cache_size=len(self._cache))

    # ── DSL 对接（绑定 symbol/timeframe 的回调）──────────────────────

    def binder(self, symbol: str, timeframe: str):
        """返回 (name, field, window, extra, bar_offset) → float|None 的回调，
        直接喂给 dsl.SimpleEvalEnv(indicator_fn=...)。"""
        def _fn(name: str, field: str, window: Optional[float],
                extra: Tuple[float, ...], bar_offset: int) -> Optional[float]:
            return self.value(name, field, window, extra, bar_offset,
                              symbol=symbol, timeframe=timeframe).value
        return _fn


# ═══════════════════════════════════════════════════════════════
#  内部：ta 计算封装
# ═══════════════════════════════════════════════════════════════

def _pos_int(v: Any) -> Optional[int]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not f.is_integer() or f < 1:
        return None
    return int(f)


def _signature(bars: Sequence[Bar]) -> Tuple[Any, ...]:
    """序列签名：长度 + 末 bar 的内容（未定型 bar 更新也触发重算）。"""
    b = bars[-1]
    return (len(bars), b.ts, b.open, b.high, b.low, b.close, b.volume, b.amount, b.finalized)


def _compute(name: str, window: Optional[int], extra: Tuple[float, ...], s: pd.Series) -> pd.Series:
    if name == "MA":
        return SMAIndicator(s, window=window).sma_indicator()
    if name == "EMA":
        return EMAIndicator(s, window=window).ema_indicator()
    if name == "RSI":
        return RSIIndicator(s, window=window).rsi()
    if name in ("BOLL", "BOLL_UP", "BOLL_LOW"):
        dev = float(extra[0]) if extra else 2.0
        bb = BollingerBands(s, window=window, window_dev=dev)
        if name == "BOLL":
            return bb.bollinger_mavg()
        return bb.bollinger_hband() if name == "BOLL_UP" else bb.bollinger_lband()
    # MACD 系（ta 的 MACD 一次算三线，缓存粒度按名字即可）
    macd = MACD(s)
    if name == "MACD":
        return macd.macd()
    if name == "MACD_SIGNAL":
        return macd.macd_signal()
    return macd.macd_diff()
