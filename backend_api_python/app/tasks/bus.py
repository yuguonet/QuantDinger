# -*- coding: utf-8 -*-
"""
bus.py — 数据事件总线（设计 §13.2#4 数据驱动 push / §13.5#15「事件只是唤醒」）

作用：realtime_snapshot 落库/mark_event 收尾 → 发布数据事件 → 条件扫描器被唤醒。
     行情型与事件型统一为同一 push 管道，差异只在条件表达式（§13.2#4）。

核心原则（§13.5#15，勿删）：
  **事件只是唤醒提示，状态真源在 DB。** 扫描器被唤醒后读表内最新状态再求值；
  丢一个事件 = 晚一拍被兜底唤醒，不漏判。因此总线是"尽力而为"语义：
  不持久化、不保证不丢、不阻塞生产者——丢了无害，兜底扫描兜住。

关键设计：
  · **双通道唤醒**：①事件 push（低延迟=数据延迟）②周期兜底扫描（默认 45s，
    即使事件全丢也能醒来读 DB）。stream() 把两条通道合成一个事件流：
    消费者只写一个 for 循环。
  · **单进程事件队列**（Flask 调试阶段单进程为主）：threading + queue.Queue。
    跨进程通道（PG LISTEN/NOTIFY 或 Redis pub/sub，docker-compose 有 redis）只留
    接口（attach_transport / publish_remote），实现随集成阶段接线，见下注释。
  · **有界队列防溢出**（L1 类竞态教训：补救路径也要捕 queue.Full）：publish 永不
    阻塞、永不抛异常；队列满 → 丢最旧 + dropped 计数，主路径与补救路径的两次
    put_nowait 全部捕获 queue.Full。生产者是数据任务收尾线程，绝不能被扫描器拖住。

坑点：
  · 回调（subscribe）在 publish 线程同步执行，必须快速返回（置位/入队），重活在
    消费者线程做——沿用 market_cn/auto/events.py 的同款约定。
  · queue.Queue.get(timeout) 的唤醒有 OS 调度误差，兜底间隔是"至少"语义；
    测试用短间隔注入，别用真 45s。
  · **兜底唤醒自身必须推进计时基准**（2026-12-17 修）：基准若只在 publish 时推进，
    45s 无事件后 `wait = max(0, deadline-now)` 恒为 0 ⇒ get(timeout=0) 立即空返
    ⇒ 再发一条 fallback …变成**无间隔热循环**，扫描线程常占 GIL（实测把同进程
    纯 Python 重活拖慢数十倍，全量 pytest 表现为"卡在某个百分比"）。
  · 事件 payload 里的行情只当提示；scanner 求值要以 TickContext/DB 快照为准。
  · 事件顺序：同 symbol 的事件按发布序消费（单队列天然保序）；不同 symbol 间无序。

来源：OpenClaw assistant / 后端B条件引擎（多形态任务调度）/ 2026-11-28
"""
from __future__ import annotations

import itertools
import queue
import threading
import time
from dataclasses import dataclass, field as dc_field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional

from app.tasks.types import TickContext

__all__ = ["DataEvent", "DataEventBus", "KIND_TICK", "KIND_MARKET_REFRESH",
           "KIND_SOURCE_HB", "KIND_FALLBACK", "KIND_CUSTOM"]

#: 事件种类
KIND_TICK = "tick"                        # 单 symbol 行情拍（TickContext）
KIND_MARKET_REFRESH = "market_refresh"    # 市场级数据刷新（情绪/涨跌停统计，§13.5#16）
KIND_SOURCE_HB = "source_hb"              # 采集器心跳（data_quality 源健康）
KIND_FALLBACK = "fallback"                # 兜底扫描唤醒（非真实数据事件）
KIND_CUSTOM = "custom"                    # mark_event 收编的事件型（事件名在 payload）


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class DataEvent:
    """一条数据事件。payload 只是唤醒提示（真源在 DB）。"""
    kind: str
    ts: datetime
    symbol: Optional[str] = None
    timeframe: Optional[str] = None
    tick: Optional[TickContext] = None
    payload: Dict[str, Any] = dc_field(default_factory=dict)
    seq: int = 0


class DataEventBus:
    """进程内数据事件总线：publish/subscribe + 有界队列 + 兜底唤醒流。"""

    def __init__(self, maxsize: int = 4096, fallback_interval_sec: float = 45.0):
        self._q: "queue.Queue[DataEvent]" = queue.Queue(maxsize=maxsize)
        self._maxsize = maxsize
        self.fallback_interval_sec = float(fallback_interval_sec)
        self._seq = itertools.count(1)
        self._lock = threading.Lock()
        self._subs: List[Callable[[DataEvent], None]] = []
        self._stats = {"published": 0, "dropped": 0, "fallback_wakes": 0, "delivered": 0}
        # 兜底唤醒计时基准：最近一次「事件到达 或 兜底唤醒」的时刻。
        # ⚠ 两侧都要推进（旧实现只有 publish 推进 ⇒ stream 在 45s 无事件后空转）。
        self._last_activity_mono = time.monotonic()
        self._transport = None   # 跨进程通道（集成阶段接线，见 attach_transport）

    # ── 发布侧（采集线程/调度线程调用；永不阻塞、永不抛）─────────────

    def publish(self, event: DataEvent) -> bool:
        """发布事件。返回 True=入队成功；False=队列满已丢弃（丢最旧补救）。"""
        ev = DataEvent(kind=event.kind, ts=event.ts, symbol=event.symbol,
                       timeframe=event.timeframe, tick=event.tick,
                       payload=dict(event.payload), seq=next(self._seq))
        with self._lock:
            self._stats["published"] += 1
            self._last_activity_mono = time.monotonic()
            subs = list(self._subs)
        for fn in subs:
            try:
                fn(ev)
            except Exception:
                # 回调异常不拖垮发布（回调只许置位/入队，重活在消费线程）
                pass
        try:
            self._q.put_nowait(ev)
        except queue.Full:
            # 补救：丢最旧腾位。⚠️ 两次 put_nowait 都必须捕 queue.Full（L1 教训）
            try:
                self._q.get_nowait()
                with self._lock:
                    self._stats["dropped"] += 1
            except queue.Empty:
                pass
            try:
                self._q.put_nowait(ev)
            except queue.Full:
                with self._lock:
                    self._stats["dropped"] += 1
                return False
        return True

    def publish_tick(self, tick: TickContext) -> bool:
        """行情拍快捷发布（realtime_snapshot 落库点调用）。"""
        return self.publish(DataEvent(kind=KIND_TICK, ts=tick.ts, symbol=tick.symbol,
                                      timeframe=tick.timeframe, tick=tick))

    def publish_market_refresh(self, values: Optional[Dict[str, Any]] = None, *,
                               ts: Optional[datetime] = None) -> bool:
        """市场级数据刷新（LIMIT_UP_COUNT 等聚合值，§13.5#16 独立路径）。"""
        return self.publish(DataEvent(kind=KIND_MARKET_REFRESH, ts=ts or _utcnow(),
                                      payload=dict(values or {})))

    # ── 订阅侧 ────────────────────────────────────────────────────────

    def subscribe(self, fn: Callable[[DataEvent], None]) -> None:
        """注册唤醒回调（publish 线程同步执行，必须快速返回）。重复注册幂等。"""
        with self._lock:
            if fn not in self._subs:
                self._subs.append(fn)

    def unsubscribe(self, fn: Callable[[DataEvent], None]) -> None:
        with self._lock:
            if fn in self._subs:
                self._subs.remove(fn)

    def get(self, timeout: Optional[float] = None) -> Optional[DataEvent]:
        """取一条事件（None=超时）。"""
        try:
            ev = self._q.get(timeout=timeout)
        except queue.Empty:
            return None
        with self._lock:
            self._stats["delivered"] += 1
        return ev

    def drain(self, max_items: int = 256) -> List[DataEvent]:
        """非阻塞批量取（扫描器一次唤醒处理一批）。"""
        out: List[DataEvent] = []
        for _ in range(max_items):
            ev = self.get(timeout=0)
            if ev is None:
                break
            out.append(ev)
        return out

    def stream(self, stop: Optional[threading.Event] = None) -> Iterator[DataEvent]:
        """事件流：真实事件 + 每 fallback_interval_sec 一条兜底唤醒。

        消费者模板：
            for ev in scanner_bus.stream(stop=stop_evt):
                handle(ev)          # ev.kind == 'fallback' 时走 DB 全量对账
        """
        while stop is None or not stop.is_set():
            deadline = self._last_activity_mono + self.fallback_interval_sec
            wait = max(0.0, deadline - time.monotonic())
            ev = self.get(timeout=wait)
            if ev is not None:
                yield ev
                continue
            with self._lock:
                self._stats["fallback_wakes"] += 1
                # ★ 兜底自身推进基准（2026-12-17 空转根因）：不推进的话本分支
                #   每轮都算出 wait=0，stream 退化成无间隔热循环 ⇒ 扫描线程常占
                #   GIL（全量 pytest"卡死"的真因）。推进后恢复"每 interval 一次"。
                self._last_activity_mono = time.monotonic()
                seq = next(self._seq)
            yield DataEvent(kind=KIND_FALLBACK, ts=_utcnow(), seq=seq)

    # ── 观测 ──────────────────────────────────────────────────────────

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return dict(self._stats, queued=self._q.qsize(), maxsize=self._maxsize)

    # ── 跨进程通道（接口预留，集成阶段接线）──────────────────────────
    #
    # 方案 A：PG LISTEN/NOTIFY —— publish_remote 把事件 NOTIFY 到频道
    #        `qd_data_events`，独立 worker 进程 psycopg2 LISTEN 后回灌本地
    #        DataEventBus.publish（配合 §13.2#8 leader 选主）。
    # 方案 B：Redis pub/sub —— requirements 已有 redis>=5，docker-compose 有
    #        redis；publish_remote PUBLISH，订阅线程 SUBSCRIBE 后回灌。
    # 两者都只是"唤醒提示"通道，丢消息无害（45s 兜底扫描 + DB 真源），因此可以
    # 用 at-most-once 的轻实现，不需要可靠队列。

    def attach_transport(self, transport: Any) -> None:
        """挂跨进程传输层（须实现 publish_remote(event)）；未挂时本进程自治。"""
        self._transport = transport

    def publish_remote(self, event: DataEvent) -> bool:
        """跨进程转发（未挂传输层时仅本地）。"""
        ok = self.publish(event)
        if self._transport is not None:
            try:
                self._transport.publish_remote(event)
            except Exception:
                # 跨进程通道尽力而为：本地已入队，远端丢一拍由兜底补
                return ok
        return ok
