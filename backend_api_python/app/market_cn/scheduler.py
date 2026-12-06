"""
market_cn 数据刷新调度器 v4 — 全 fire-and-forget

一个调度线程管时间，到点拉 worker 线程，跑完就退。
没有 daemon 循环，没有 while True 空转。

调度线程每 10 秒检查一次，到期的任务拉新线程执行。
"""

import os
import threading
import logging
import time as _time
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from typing import Callable

logger = logging.getLogger(__name__)

TZ_CN = timezone(timedelta(hours=8))

_KLINE_COVERAGE_DEFAULT = 0.90
_KLINE_COVERAGE_ROUNDS = 4
_KLINE_RETRY_DEFAULT_SEC = 300
_KLINE_OBSERVE_ROUNDS_DEFAULT = 2


def _kline_retry_sec() -> int:
    """K线缺口补拉的轮间冷却秒数（QD_KLINE_RETRY_SEC，默认 300=5min）。"""
    try:
        raw = int(os.getenv("QD_KLINE_RETRY_SEC", "") or _KLINE_RETRY_DEFAULT_SEC)
    except (TypeError, ValueError):
        return _KLINE_RETRY_DEFAULT_SEC
    return raw if raw > 0 else _KLINE_RETRY_DEFAULT_SEC


def _kline_observe_rounds() -> int:
    """严格观察「新增0」的轮数（QD_KLINE_OBSERVE_ROUNDS，默认 2）。

    观察期内要求上一轮补拉新增 0 才判齐；过了观察期，剩余缺口是远端
    常态拉不到的停牌/退市票，覆盖率达标即放行。env 非法或 <0 回退默认。
    """
    try:
        raw = int(os.getenv("QD_KLINE_OBSERVE_ROUNDS", "") or _KLINE_OBSERVE_ROUNDS_DEFAULT)
    except (TypeError, ValueError):
        return _KLINE_OBSERVE_ROUNDS_DEFAULT
    return raw if raw >= 0 else _KLINE_OBSERVE_ROUNDS_DEFAULT


def _kline_coverage_min() -> float:
    """1D/1m 覆盖率达标线（QD_KLINE_COVERAGE_MIN，默认 0.90）。

    停牌/退市票当日无 bar 属常态；不可能也不要求全齐。env 非法或越界
    (<=0 / >1) 一律回退默认，不让配置错误把盘后批卡死。
    """
    try:
        raw = float(os.getenv("QD_KLINE_COVERAGE_MIN", "") or _KLINE_COVERAGE_DEFAULT)
    except (TypeError, ValueError):
        return _KLINE_COVERAGE_DEFAULT
    return raw if 0.0 < raw <= 1.0 else _KLINE_COVERAGE_DEFAULT


def _kline_coverage_ok(have_1d: int, have_1m: int, total: int) -> bool:
    """目标交易日 1D+1m 覆盖率是否双达标（单一判据，两处消费）。"""
    if total <= 0:
        return False
    min_ratio = _kline_coverage_min()
    return have_1d >= total * min_ratio and have_1m >= total * min_ratio


def _kline_settled(have_1d: int, have_1m: int, total: int,
                   last_added: int, attempt: int = 0) -> bool:
    """到位判据：覆盖率达标 AND（已过观察期 OR 上一轮补拉新增 0）。

    观察期（前 N 轮，QD_KLINE_OBSERVE_ROUNDS）内严格按「新增0」确认远端
    无缺口可补；观察期后缺口只剩远端常态拉不到的停牌/退市票，它们零星
    吐数使新增恒不为 0，覆盖率达标即放行。attempt=0 表示不启用观察期豁免
    （外部只读调用走纯严格判据）。`status=error` 是部分标的失败，只要
    written 如实计入即可，不否决收敛。首轮 last_added=-1 不判齐。
    """
    if not _kline_coverage_ok(have_1d, have_1m, total):
        return False
    if attempt > _kline_observe_rounds():
        return True
    return last_added == 0


_emotion_last_ts = 0.0
_EMOTION_MIN_INTERVAL = 1800


# ═══════════════════════════════════════════════════════════
#  跨重启"今日已完成"标记 (2026-09-18 事故修复①)
#  问题: once_per_day 任务的 daily_done 是内存标记, backend 重启后丢失,
#        启动补跑会重复触发 dragon_scan 等 → 并发 DELETE+INSERT 死锁丢信号。
#  解决: 完成标记持久化到 DB (qd_scheduler_done), 重启后跳过已完成的今日任务。
# ═══════════════════════════════════════════════════════════

def _ensure_sched_done_table(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS qd_scheduler_done (
            task_name   VARCHAR(40) NOT NULL,
            trade_date  DATE NOT NULL,
            done_at     TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (task_name, trade_date)
        )
    """)


def scheduler_task_done(task_name: str, trade_date: str) -> bool:
    """DB 持久化标记: 该任务今日是否已完成 (跨重启生效)。读取失败→保守返回 False(允许补跑)。"""
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            _ensure_sched_done_table(cur)
            cur.execute(
                "SELECT 1 FROM qd_scheduler_done WHERE task_name = %s AND trade_date = %s",
                (task_name, trade_date),
            )
            ok = bool(cur.fetchone())
            cur.close()
        return ok
    except Exception as e:
        logger.warning("[scheduler] 读取完成标记失败(保守补跑): %s", e)
        return False


def mark_scheduler_task_done(task_name: str, trade_date: str):
    """标记今日任务已完成 (幂等)。写入失败→忽略(下次补跑兜底), 不抛。"""
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            _ensure_sched_done_table(cur)
            cur.execute(
                "INSERT INTO qd_scheduler_done (task_name, trade_date) VALUES (%s, %s) "
                "ON CONFLICT (task_name, trade_date) DO NOTHING",
                (task_name, trade_date),
            )
            cur.execute(
                "DELETE FROM qd_scheduler_done WHERE trade_date < (CURRENT_DATE - 60)"
            )
            db.commit()
            cur.close()
        logger.info("[scheduler] 标记完成: %s @ %s", task_name, trade_date)
    except Exception as e:
        logger.warning("[scheduler] 标记完成失败(忽略): %s", e)


def _done_row_name(r):
    """从游标行取 task_name。游标是 RealDictCursor → 行为 dict, 勿用 r[0] (KeyError: 0)。"""
    if isinstance(r, dict):
        return r.get("task_name")
    try:
        return r[0]
    except Exception:
        return None


def scheduler_done_names(task_prefix: str, trade_date: str) -> set:
    """批量取 trade_date 当日已标记的 task_name 集合 (prefix 过滤)。失败→空集(保守补跑)。

    2026-09-29: 原实现 r[0] 对 RealDictCursor 行抛 KeyError: 0 ⇒ 批量读恒失败 ⇒
    daily_scan 每 60s「保守补跑」全市场重复扫描。改为按列名取。
    """
    from app.utils.db import get_db_connection
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            _ensure_sched_done_table(cur)
            # prefix 经 LIKE 转义: 调用方传 "daily_scan@" 这类无通配前缀, 只在末尾补 %
            cur.execute(
                "SELECT task_name FROM qd_scheduler_done "
                "WHERE trade_date = %s AND task_name LIKE %s",
                (trade_date, task_prefix + "%"),
            )
            names = set()
            for r in cur.fetchall():
                n = _done_row_name(r)
                if n:
                    names.add(n)
            cur.close()
        return names
    except Exception as e:
        logger.warning("[scheduler] 批量读完成标记失败(保守补跑): %s", e)
        return set()


# ═══════════════════════════════════════════════════════════
#  时段判断
# ═══════════════════════════════════════════════════════════


def _is_trading_time():
    now = datetime.now()
    if now.weekday() >= 5:
        return False
    t = now.hour * 100 + now.minute
    return (900 <= t <= 1131) or (1300 <= t <= 1501)


def _is_dragon_fast_window():
    now = datetime.now()
    if now.weekday() >= 5:
        return False
    t = now.hour * 100 + now.minute
    return 930 <= t < 1000


# ═══════════════════════════════════════════════════════════
#  工具函数
# ═══════════════════════════════════════════════════════════


def _run_all(tag, fns):
    for fn in fns:
        try:
            fn()
        except Exception as e:
            logger.warning("[%s] %s 失败: %s", tag, fn.__name__, e)


def _refresh_emotion_safe():
    global _emotion_last_ts
    now = _time.time()
    if now - _emotion_last_ts < _EMOTION_MIN_INTERVAL:
        return
    try:
        from app.market_cn.emotion import refresh_emotion_cycle
        refresh_emotion_cycle()
        _emotion_last_ts = now
    except Exception as e:
        logger.warning("[emotion] refresh_emotion_cycle 失败: %s", e)


# ═══════════════════════════════════════════════════════════
#  数据刷新函数
# ═══════════════════════════════════════════════════════════


def _refresh_dragon_pools():
    from app.market_cn.dragon_limit import refresh_zt_pool, refresh_dt_pool, refresh_broken_board
    _run_all("dragon_pools", [refresh_zt_pool, refresh_dt_pool, refresh_broken_board])


def _refresh_fast():
    from app.market_cn.index import (
        refresh_index_realtime, refresh_northbound_realtime,
        refresh_market_fund_flow_realtime, refresh_sector_fund_flow,
    )
    from app.market_cn.china_market import refresh_hot_sectors
    from app.market_cn.dragon_limit import refresh_hot_rank
    _run_all("fast", [
        refresh_index_realtime, refresh_northbound_realtime,
        refresh_market_fund_flow_realtime, refresh_sector_fund_flow,
        refresh_hot_sectors, refresh_hot_rank,
    ])


def _refresh_slow():
    from app.market_cn.china_market import refresh_fear_greed
    from app.data_providers.global_market import refresh_global_sentiment
    _run_all("slow", [refresh_fear_greed, refresh_global_sentiment])
    _refresh_emotion_safe()


def _refresh_post_market():
    from app.market_cn.dragon_limit import refresh_dragon_tiger
    from app.market_cn.index import refresh_northbound_daily, refresh_market_fund_flow_daily
    _run_all("post_market", [
        refresh_dragon_tiger, refresh_northbound_daily,
        refresh_market_fund_flow_daily,
    ])
    _refresh_emotion_safe()


def _refresh_sector_daily():
    """板块日级统计，依赖 1D 日线数据，必须在 backfill 1D 之后调用。"""
    from app.market_cn.sector_history import collect_sector_daily
    try:
        collect_sector_daily()
    except Exception as e:
        logger.warning("[sector_daily] collect_sector_daily 失败: %s", e)


def _save_dragon_hot_daily(retries=3):
    """龙虎榜 & 热榜持久化 — 每天 17:00 调用 (LHB(D) 交易所 ~17:00-17:30 发布)。

    龙虎榜 2026-10-27 起走 app/data_sources/cn_stock_putdb.sync_dragon_tiger
    （coord_pool dragon_tiger 多源 + cnd_dragon_tiger_list UPSERT）；热榜仍走
    dragon_tiger_store.save_daily(include_dragon_tiger=False)。
    当日榜未发布(total=0)时 10min 间隔重试(最多 retries 次尝试, 默认 3 保持旧路径);
    盘后流水线传 retries=1: 只拉一次, 未拉到打 warning 报告即结束, 不阻塞后续步骤,
    由 not_before=17:00 保证唯一拉取机会落在发布时刻之后 (用户 2026-11-20 裁定)。
    必须先于 dragon_scan 完成落库 —— 2026-09-18 调度重排: 榜先落库、扫描后跑,
    杜绝"策略消费 LHB 时当日榜缺失"的时序错位 (hub.lhb 时效纪律配套)。
    """
    from app.data_sources.cn_stock_putdb import sync_dragon_tiger
    from app.market_cn.dragon_tiger_store import save_daily
    from app.utils.trading_calendar import is_trading_day
    today = datetime.now().strftime("%Y-%m-%d")
    # 三池落库（2026-10-31）：涨跌停/炸板按日恒定，收盘后落一次即可；此后分析
    # 读库 1~2ms。此前每次运行都要重走 akshare，三池合计 ~12s（冷进程）。
    # 与龙虎榜同一作业但不共用重试：池在 15:00 就固化，不存在"尚未发布"。
    try:
        from app.data_sources.cn_stock_putdb import sync_limit_pools
        lp = sync_limit_pools(days=1)
        logger.info("[dragon_hot_daily] 三池落库: written=%s skipped=%s errors=%s",
                    lp.get("written"), lp.get("skipped"), lp.get("errors"))
    except Exception as e:
        logger.warning("[dragon_hot_daily] 三池落库失败(不影响龙虎榜): %s", e)
    try:
        retries = max(1, int(retries))
    except (TypeError, ValueError):
        retries = 3
    for attempt in range(1, retries + 1):
        try:
            dt = sync_dragon_tiger()
            hr_result = save_daily(include_dragon_tiger=False)
            hr = hr_result.get("hot_rank", {})
            logger.info(
                "[dragon_hot_daily] 完成: 龙虎榜 %d/%d, 热榜 %d/%d, 状态=%s",
                dt.get("written", 0), dt.get("total", 0),
                hr.get("written", 0), hr.get("total", 0),
                dt.get("status", "unknown"),
            )
            # 拿到当日榜 / 非交易日 / 已到最后一次尝试 → 结束; 否则等 10min 重试
            if dt.get("total", 0) > 0 or not is_trading_day(today) or attempt >= retries:
                if dt.get("total", 0) > 0:
                    _mark_event("lhb", today)
                else:
                    logger.warning(
                        "[dragon_hot_daily] 报告: 当日龙虎榜未拉到(total=0, attempts=%d/%d, "
                        "status=%s, 目标=%s); 不再重试",
                        attempt, retries, dt.get("status", "unknown"), today,
                    )
                return
            logger.warning("[dragon_hot_daily] 当日龙虎榜尚未发布(attempt %d/%d), 10min 后重试",
                           attempt, retries)
            _time.sleep(600)
        except Exception as e:
            logger.error("[dragon_hot_daily] 执行失败: %s", e)
            return


def _refresh_daily():
    # 2026-11-01 起指数日线**不再写 kline_1D**：单一事实源 = kline_index_5m
    # （由 _sync_index_minute 盘后同步），读侧走 cn_stock_ext.aggregate_daily_df 5m→1D 聚合。
    # 原 sync_index_daily（远端拉日线 + 只写当日无回补，导致 198 个交易日只落 44 天）
    # 已摘除，index_daily.py 移入 del/index_daily_20261101/。勿再加回。
    from app.market_cn.index import refresh_northbound_holdings
    _run_all("daily", [refresh_northbound_holdings])


def _refresh_policy():
    from app.market_cn.china_market import refresh_policy
    refresh_policy()


def _refresh_realtime_snapshot():
    """盘中: 全市场实时行情快照原始数据采集 + 派生资金流今日行。"""
    from app.market_cn.realtime_snapshot import collect_realtime_snapshot
    collect_realtime_snapshot()
    # ── 接线 task scanner：采集完成后发 tick 事件，唤醒条件求值 ──
    #    （scheduler 是 market_cn 域，bus 是 tasks 域的公共事件通道；
    #     import 延迟 + 失败静默，不污染数据采集主链路）
    try:
        from app.tasks.scanner import get_default_scanner
        from app.tasks.types import TickContext
        bus = get_default_scanner().bus
        # 从 DB 快照表批量取刚采集的行，逐只发 tick 事件
        from app.utils.db_market import get_market_db_manager
        mgr = get_market_db_manager()
        pool = mgr._get_pool("CNStock")
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    'SELECT symbol, time, "last", open, high, low, volume '
                    'FROM realtime_snapshot WHERE time >= NOW() - INTERVAL \'2 minutes\''
                )
                rows = cur.fetchall()
        for row in rows:
            bus.publish_tick(TickContext(
                symbol=str(row[0]),
                ts=row[1],
                timeframe="1m",
                price=float(row[2]) if row[2] else None,
                open=float(row[3]) if row[3] else None,
                high=float(row[4]) if row[4] else None,
                low=float(row[5]) if row[5] else None,
                close=float(row[2]) if row[2] else None,
                volume=float(row[6]) if row[6] else None,
            ))
    except Exception:
        pass  # 接线失败不影响数据采集主链路
    # 2026-09-26: 资金流是 snapshot 的派生视图, 采集后就地刷新今日行 (幂等)。
    # 失败不影响快照; 不另开分时任务。
    try:
        from app.market_cn.fund_flow_api import update_intraday_fund_flow
        update_intraday_fund_flow()
    except Exception as e:
        try:
            from app.market_cn.scheduler import logger as _lg
        except Exception:
            import logging
            _lg = logging.getLogger("scheduler")
        _lg.warning("[fund_flow] 盘中派生刷新失败(不影响 snapshot): %s", e)


def _mark_event(name: str, date: str = None):
    """数据任务完成后打事件点 (策略 ScanSpec.after_events 消费; 见 auto/events.py)。

    2026-11-29 集成：事件到任务总线的转发不在本函数内联（曾内联直转，与
    bridge.install 的 subscribe 转发双重发事件，已回退）——由
    app/tasks/adapters/bridge.py 的 install_event_forwarder 经
    auto.events.subscribe 订阅转发（带 event_id，消费方可去重）。
    """
    try:
        from app.market_cn.auto.events import mark_event
        if date is None:
            from app.utils.trading_calendar import last_finish_trading_day
            date = last_finish_trading_day()
        mark_event(name, date)
    except Exception as e:
        logger.warning("[events] mark %s 失败: %s", name, e)


# 进程内已扫缓存 (2026-09-29): DB 批量读抖动时仍不重复全市场扫描
# {trade_date: {strategy_key, ...}}。与 qd_scheduler_done 双写/双读, 任一命中即视为已完成。
_daily_scanned: dict = {}
# dispatch 维护的空闲标志: 当日已扫完 → 间隔退避 1800s + 压掉空转 INFO (2026-09-29)
_daily_scan_state = {"pending": True}


def _daily_scan_interval() -> int:
    """兜底轮询间隔 (主触发已改为 mark_event 推送, 见 _daily_scan_wake_worker):
    有未扫策略 → 300s (兜底重启/deriver 自愈); 当日已扫完 → 1800s (仅防漏)。"""
    return 300 if _daily_scan_state.get("pending", True) else 1800


# ── 事件推送唤醒 (2026-11-24) ─────────────────────────────────
# 原 60s 盲轮询: 数据就绪后最多等 60s, 空转期间每 60s 查一次 done/事件表。
# 改为 mark_event(数据任务收尾) → 置位 → 2s 去抖 → 立即分发;
# 兜底轮询保留, 覆盖「重启后事件未 mark」「deriver 自愈」等无推送路径。
_scan_wake = threading.Event()
_scan_wake_started = False
_daily_scan_dispatch_lock = threading.Lock()


def _wake_daily_scan(name: str = "", date: str = ""):
    """events.mark_event 订阅回调: 只置位, 不阻塞数据任务线程 (重活在 worker 里)。"""
    _scan_wake.set()


def _daily_scan_wake_worker():
    while True:
        _scan_wake.wait()
        _scan_wake.clear()
        _time.sleep(2.0)      # 去抖: daily_1d / lhb 连续 mark 合并成一次分发
        _scan_wake.clear()
        try:
            _daily_scan_dispatch()
        except Exception:
            logger.exception("[daily_scan] 事件唤醒分发失败(等兜底轮询重试)")


def _start_daily_scan_wake():
    """幂等启动推送 worker 并订阅事件 (由 start() 调用)。"""
    global _scan_wake_started
    if _scan_wake_started:
        return
    _scan_wake_started = True
    from app.market_cn.auto import events
    events.subscribe(_wake_daily_scan)
    threading.Thread(target=_daily_scan_wake_worker, daemon=True,
                     name="daily-scan-wake").start()
    logger.info("[daily_scan] 事件推送已启用 (mark_event → 2s 去抖分发)")


def _daily_scan_dispatch():
    """盘后扫描分发入口: 单飞保护 (兜底轮询与事件推送可能同时到达)。"""
    if not _daily_scan_dispatch_lock.acquire(blocking=False):
        return
    try:
        _daily_scan_dispatch_locked()
    finally:
        _daily_scan_dispatch_lock.release()


def _daily_scan_dispatch_locked():
    """盘后扫描分发 (2026-09-29): 策略 after_events/fire_at 就绪即触发 keys 子集。

    取代 dragon_scan 17:25 硬编码 —— 触发声明在策略 ScanSpec / config.json schedule,
    数据任务 mark_event, 本函数只做「就绪集 ∩ 未扫描」分发。无就绪时 cheap 返回。
    完成标记按 **target 交易日** 记 (勿用自然日: 早盘补跑 target=昨日)。
    """
    from app.market_cn.auto.sched import daily_fire_ready, enabled_daily_keys
    from app.market_cn.auto.scan import run_scan
    from app.utils.trading_calendar import last_finish_trading_day

    target = last_finish_trading_day()
    keys = enabled_daily_keys()
    if not keys:
        _daily_scan_state["pending"] = False
        return
    done = set(scheduler_done_names("daily_scan@", target))
    done |= _daily_scanned.get(target, set())
    ready = []
    reasons = {}
    still_pending = []
    for key in keys:
        if f"daily_scan@{key}" in done or key in _daily_scanned.get(target, set()):
            continue
        still_pending.append(key)
        ok, reason = daily_fire_ready(key, date=target)
        reasons[key] = reason
        if ok:
            ready.append(key)
    _daily_scan_state["pending"] = bool(still_pending)
    if not ready:
        return
    logger.info("[daily_scan] 就绪触发 keys=%s target=%s | %s", ready, target, reasons)
    # target 显式下传: 与完成标记同一交易日, 15:00 翻转边界不标旧日/扫新日
    result = run_scan(keys=tuple(ready), target=target)
    status = result.get("status") if isinstance(result, dict) else None
    if status in ("ok", "no_active_strategy"):
        _daily_scanned.setdefault(target, set()).update(ready)
        logger.info("[daily_scan] 完成 %s → %s", ready, result)
    else:
        # data_not_ready 等: 不标记, 下一轮重试 (run_scan 内部 wait_data 兜 1D)
        logger.warning("[daily_scan] 未完成(不标记, 下轮重试): %s → %s", ready, result)
    # 重算 pending: 扫成功且 ready 覆盖了全部待扫 → 退避
    if status in ("ok", "no_active_strategy"):
        remaining = [k for k in still_pending if k not in set(ready)]
        _daily_scan_state["pending"] = bool(remaining)


def _dragon_strategy_monitor():
    """盘中: 自动策略组状态机 (开盘gap判定/预确认/收盘确认/出场检测/组对账)"""
    from app.market_cn.auto.monitor import run_monitor_safe
    run_monitor_safe()


def _dragon_strategy_knife_scan(slot=None):
    """盘中窗口: 窗口策略扫描 (按 slot 触发)。

    slot = {"hm": "HH:MM", "keys": [...]} —— 本次只跑这批策略 (None = 兼容旧的全量调用)。
    时刻与策略集合来自 auto/sched.py 事实源, 由 _intraday_trigger_slots() 分组:
      14:30 → knife_catch + tail_oversold(尾盘批)
    knife_catch: 14:56 终审; tail_oversold: 14:50 起每分钟滚动预览 + 14:56 终审。
    """
    from app.market_cn.auto.scan import run_scan_knife
    if slot:
        run_scan_knife(keys=tuple(slot["keys"]))
    else:
        run_scan_knife()


def _refresh_backfill_1m():
    """盘后: 回填当日 1m K 线（coordinate_market_kline 多源批量 → kline_1m）"""
    from app.data_sources.cn_stock_putdb import run_1m
    run_1m()


def _sync_index_minute():
    """盘后: 指数 5m K线同步 → kline_index_5m (指数分钟不可回补, 只能向前攒;
    幂等 upsert, ~104 交易日滑动窗口断采一周可补回)。
    2026-10-29 起接 app/data_sources/cn_stock_putdb.sync（写侧作业：直接调
    coord_index 取数后落库；读侧在 cn_stock_ext）。"""
    try:
        from app.data_sources.cn_stock_putdb import sync
        r = sync()
        logger.info("[index_minute] 指数 5m 同步: %s", r)
    except Exception as e:
        logger.error("[index_minute] 执行失败: %s", e)


def _sync_index_fflow():
    """盘后/盘中: 指数大盘资金流同步 → kline_index_fflow (EM 1分钟累计, 当日240根/指数;
    只能向前攒, 盘中每5分钟全日重写幂等)。
    2026-10-29 起接 app/data_sources/cn_stock_putdb.sync_index_fflow（目标日=今天，
    已收官跳过、未收官每轮全日重写）。"""
    try:
        from app.data_sources.cn_stock_putdb import sync_index_fflow
        r = sync_index_fflow()
        logger.info("[index_fflow] 指数资金流同步: %s", r)
    except Exception as e:
        logger.error("[index_fflow] 执行失败: %s", e)


def _refresh_backfill_1d() -> dict:
    """覆写 1D（coordinate_market_kline 多源批量 → kline_1D），返回 {status, written, skipped}。"""
    from app.data_sources.cn_stock_putdb import run_1d
    return run_1d()


def _refresh_adj_factors():
    from app.data_sources.provider.adjustment import update_all_factors
    count = update_all_factors()
    logger.info("[adj_factors] 全量更新完成: %d 只股票", count)


def _morning_batch():
    """早盘日级串行: 复权因子(6:00) → 政策新闻。"""
    _refresh_adj_factors()
    _refresh_policy()


# 盘后批次完成事件，EvalWorker 等此事件后再执行回溯验证
import threading as _threading
post_market_done = _threading.Event()

def _run_kline_settlement(target: str) -> bool:
    """K线基座回填 + 收敛闭环（1m→1D，同判据），返回是否收敛到位。

    从 _post_market_batch 等价抽出（2026-11-20，盘后流水线 P0）：旧批处理和流水线
    @kline 步骤共用同一判据，避免两处复制 60 行致口径漂移。收敛后 mark
    daily_1d/minute_1m（沿用原行为）；未收敛只记 error、不标记，留给重启补跑。
    """
    # ── K线基座优先（2026-10-27 用户裁定：1D 紧跟 1m，不等中段任务）──
    # 1m K线回填 (每标的240条)；minute_1m/daily_1d 完成标记在补拉闭环到位后统一打
    _refresh_backfill_1m()

    # K线补拉闭环（1D+1m 同判据）：增量缺口回填（run_1d/run_1m 只拉缺失标的），
    # 未收敛则按 QD_KLINE_RETRY_SEC（默认 5min）一轮补拉到位。覆盖率判据 = trading_calendar 目标日 +
    # 库内 distinct symbol（stock_kline_coverage）；2026-10-27 报障「1D 只有
    # 1504/5223 且无人补拉」即缺这层闭环 —— 之前跑一次就走、失败也标完成。
    from app.data_sources.cn_stock_putdb import (
        run_1d, run_1m, stock_kline_coverage,
    )
    result_1d = run_1d()
    if result_1d.get("written", 0) > 0:
        logger.info("[post_market] 1D 写入 %d 条", result_1d["written"])
    else:
        logger.info("[post_market] 1D 无新数据 (skipped=%s)", result_1d.get("skipped"))
    # 判据 = 覆盖率达标 AND（过观察期 OR 本轮补拉新增 0）。
    # 前 QD_KLINE_OBSERVE_ROUNDS 轮严格看「新增0」防远端陆续吐数时提前放行；
    # 之后缺口只剩远端拉不到的停牌/退市票，新增恒不为 0，覆盖率达标即放行。
    # status=error 只记 warning（部分标的失败），不否决 written 的实际新增。
    kline_complete = False
    last_added = -1
    for attempt in range(1, _KLINE_COVERAGE_ROUNDS + 1):
        have_1d, total = stock_kline_coverage("1D")
        have_1m, _ = stock_kline_coverage("1m")
        cov_ok = _kline_coverage_ok(have_1d, have_1m, total)
        if _kline_settled(have_1d, have_1m, total, last_added, attempt=attempt):
            kline_complete = True
            logger.info("[post_market] K线到位且收敛 1D=%d 1m=%d /%d "
                        "(覆盖率 %.0f%%, 第 %d 轮, 上轮新增 %d)",
                        have_1d, have_1m, total, _kline_coverage_min() * 100,
                        attempt, last_added)
            break
        logger.warning("[post_market] K线未收敛 1D=%d 1m=%d /%d "
                       "(覆盖率%s, 上轮新增 %s)，%dmin 后补拉缺口 (attempt %d)",
                       have_1d, have_1m, total,
                       "达标" if cov_ok else "未达标", last_added,
                       _kline_retry_sec() // 60, attempt)
        _time.sleep(_kline_retry_sec())
        # 每轮无条件补拉两类缺口：1D/1m 各自独立看收敛，不能因一类达标就停另一类。
        added = 0
        for tf, fn in (("1D", run_1d), ("1m", run_1m)):
            r = fn(force=True)          # 缺口补拉：旁路防重守卫，只拉缺失标的
            n = int(r.get("written", 0) or 0)
            added += n
            if r.get("status") != "ok":
                logger.warning("[post_market] %s 补拉部分失败(status=%s, written=%d)，"
                               "按实际新增计入收敛判据", tf, r.get("status"), n)
            if n > 0:
                logger.info("[post_market] %s 补拉写入 %d 条", tf, n)
        last_added = added
    if not kline_complete:
        have_1d, total = stock_kline_coverage("1D")
        have_1m, _ = stock_kline_coverage("1m")
        kline_complete = _kline_settled(have_1d, have_1m, total, last_added,
                                        attempt=_KLINE_COVERAGE_ROUNDS)
        if kline_complete:
            logger.info("[post_market] 末轮补拉后到位且收敛 1D=%d 1m=%d /%d",
                        have_1d, have_1m, total)
    if kline_complete:
        _mark_event("daily_1d", target)
        _mark_event("minute_1m", target)
    else:
        logger.error("[post_market] K线 3 轮后仍未齐（覆盖率门槛 %.0f%%），"
                     "daily_1d/minute_1m 不标记完成",
                     _kline_coverage_min() * 100)
    return kline_complete


def _post_market_batch():
    """盘后日级串行: 1m → 1D（K线基座优先）→ 指数5m/资金流/日档/北向 → 板块统计，重试至数据到位后退出。"""
    from app.utils.trading_calendar import last_finish_trading_day
    target = last_finish_trading_day()

    kline_complete = _run_kline_settlement(target)

    # ── 中段任务（不挡 K线补拉）──
    # 指数 5m K线同步 (kline_index_5m, 指数分钟只能向前攒, 不可回补)
    _sync_index_minute()

    # 指数大盘资金流同步 (kline_index_fflow, EM 1分钟累计, 只能向前攒)
    _sync_index_fflow()
    _mark_event("index_fflow", target)

    _refresh_daily()
    _refresh_post_market()

    # 检测数据是否到位
    # 北向资金自 2024-08 起停止披露（index.py:265：两腿恒 0 为占位值，
    # get_northbound_daily 末条恒为 2024-08-16），以 nb_date >= target 作就绪
    # 判据永远为假 ⇒ northbound event 永不 mark。停更即视为结构性到位：
    # 不再查北向、不再拿它当初次就绪条件，直接标记到位；龙虎榜 dt 仍作等待判据。
    dt_date = ""
    try:
        from app.market_cn.dragon_limit import get_dragon_tiger
        dt = get_dragon_tiger()
        if dt and isinstance(dt, list) and len(dt) > 0:
            dt_date = dt[0].get("date", "") if isinstance(dt[0], dict) else ""
    except Exception:
        pass
    _mark_event("northbound", target)

    if dt_date >= target:
        logger.info("[post_market] 中段数据到位 (dt=%s, 北向=停披露视为到位, 目标=%s)",
                    dt_date, target)
    else:
        logger.info("[post_market] 龙虎榜未到 (dt=%s, 北向=停披露视为到位, 目标≥%s)，"
                    "10min 后重试", dt_date, target)
        _time.sleep(600)
        _refresh_post_market()  # 重试一次

    # 板块热度每日统计（依赖 1D 日线，必须在最后执行）
    _refresh_sector_daily()

    # 自选股标签 system 自算 (grade=1 兜底, 全量自选股并集) —— 放在最后:
    # 必须等 1D 日线到位; 复用本批次的 once_per_day 守卫与跨重启完成标记, 不另起调度器。
    # 失败不影响盘后批次结论 (标签是展示层兜底, 不参与任何策略判定)。
    try:
        from app.watchlist.job import run_daily as _label_run_daily
        _stats = _label_run_daily()
        logger.info("[label] 每日标签刷新: scope=%s written=%s skipped=%s failed=%s 接管=%s",
                    _stats.get("scope"), _stats.get("written"), _stats.get("skipped"),
                    _stats.get("failed"), _stats.get("takeover"))
    except Exception:
        logger.error("[label] 每日标签刷新失败 (不影响盘后批次)")
        import traceback as _tb
        logger.error(_tb.format_exc())

    # 通知 EvalWorker: 仅当 K线就绪才叫醒（缺 K 线的回溯验证是假数据）；
    # 未齐 ⇒ 返回 error，_task_result_ok=False ⇒ 不写完成标记 ⇒ 重启补跑兜底
    # （2026-10-27 报障根因之二：此前返回 None 恒判成功，1D 半截也被标 done）。
    if kline_complete:
        post_market_done.set()
        logger.info("[post_market] 盘后批次完成，已通知 EvalWorker")
    else:
        logger.error("[post_market] K线未齐，不通知 EvalWorker；本次不标完成，等补跑")
    return {"status": "ok" if kline_complete else "error"}


# ═══════════════════════════════════════════════════════════
#  盘后完成检测
# ═══════════════════════════════════════════════════════════





# ═══════════════════════════════════════════════════════════
#  Task 定义
# ═══════════════════════════════════════════════════════════


@dataclass
class Task:
    name: str
    fn: Callable                  # 要执行的函数
    interval: int                 # 间隔秒数
    trading_only: bool = True     # 仅盘中执行
    last_run: float = 0.0         # 上次执行时间戳
    running: bool = False         # 是否有线程在跑（防重入）
    once_per_day: bool = False    # 一天只跑一次
    daily_done: str = ""          # 一天一次的日期标记
    trigger_hour: int = -1        # 定时触发: 小时 (-1=不定时)
    trigger_minute: int = 0       # 定时触发: 分钟
    once_per_slot: bool = False   # 多触发点: 每个 slot 各跑一次 (盘中窗口策略组)
    slots_done: set = field(default_factory=set)   # 当日已完成的 slot 时刻集合
    # P1-3②: slot 失败可重试 {hm: {"n": 次数, "ts": 上次失败时间}}
    slots_fail: dict = field(default_factory=dict)


def _dragon_interval():
    return 60 if _is_dragon_fast_window() else 300


# ── 盘中窗口策略组触发时刻: 以 auto/sched.py 分段声明为唯一事实源 ──
# (config.json schedule 段 → 各策略 first 的最早者; 接线 2026-09-09 用户批准)
_knife_slot_cache = {"date": "", "slots": []}
SLOT_GAP_MIN = 30        # 相邻首拍间隔 <= 30min 合并为同一批
SLOT_RETRY_MAX = 5       # P1-3②: 单 slot 当日最多重试次数
SLOT_RETRY_BACKOFF_SEC = 180  # 失败后退避, 防 10s 死磕


def _hm_to_min(hm):
    """“HH:MM” → 当日分钟数 (用于时刻比较/聚类)。"""
    try:
        h, m = str(hm).split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return -1


def _intraday_trigger_slots():
    """盘中窗口策略组的**多个**触发点: [{"hm": "HH:MM", "keys": [...]}, ...] (hm 升序)。

    事实源 = auto/sched.py::all_schedules() (策略 ScanSpec / config.json schedule 段)。
    只排**已启用**策略 —— 停用策略不占触发点 (过滤是消费方职责, sched 只给事实源)。

    ★ 相邻 <= SLOT_GAP_MIN 的首拍合并为一批: 尾盘 14:30(knife_catch) + 14:50(tail_oversold)
      **必须**合并 —— 拆开则 14:30 批 sleep 到 15:00, 14:50 批因 `running` 防重入被
      跳过 ⇒ tail_oversold 当天一次都不跑。批次触发时刻 = 组内最早首拍。
    ★ 为什么不用 min(): 旧实现把所有策略压成一个时刻, 早盘/停用策略 (lead_chase
      09:40) 会把尾盘组拉到 09:40 ⇒ 09:40 触发后死等 start_hm=14:50 ⇒ 40min 超时
      放弃且 once_per_day 已标记 ⇒ 当日 knife_catch/tail_oversold 全天 0 信号
      (2026-09-28 实证 13:39:28「等待超时, 放弃本次」)。

    按天缓存 (all_schedules 会 autodiscover, 勿每 10s 调)。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    if _knife_slot_cache["date"] == today:
        return _knife_slot_cache["slots"]

    first_of = {}          # key -> (首拍, 末拍)
    try:
        from app.market_cn.auto.sched import all_schedules
        from app.market_cn.auto.strategies import is_enabled
        for key, times in all_schedules().items():
            if not times or not is_enabled(key):
                continue
            first_of[key] = (times[0], times[-1])
    except Exception as e:
        # 2026-09-29 P1-3①: 失败**不写按天缓存** —— 旧实现在此缓存空 slots,
        # 当日 knife/tail 全天零触发且无法自愈。返回空但下一轮 10s 重试。
        logger.warning("[scheduler] 读取 sched 时刻表失败, 不缓存(下轮重试): %s", e)
        return []

    slots = []
    for key, (first, _last) in sorted(first_of.items(), key=lambda kv: _hm_to_min(kv[1][0])):
        if slots and _hm_to_min(first) - _hm_to_min(slots[-1]["hm"]) <= SLOT_GAP_MIN:
            slots[-1]["keys"].append(key)
            if _hm_to_min(first) < _hm_to_min(slots[-1]["hm"]):
                slots[-1]["hm"] = first
        else:
            slots.append({"hm": first, "keys": [key]})
    for s in slots:
        s["keys"] = sorted(s["keys"])

    _knife_slot_cache.update(date=today, slots=slots)
    logger.info("[scheduler] 盘中触发点 (sched 事实源): %s",
                " | ".join(f"{s['hm']}={'+'.join(s['keys'])}" for s in slots) or "无")
    return slots


def _next_pending_slot(task, now_dt=None):
    """取一个「时刻已到 且 当日未跑过」的 slot; 无则 None。

    2026-09-29 P1-3②: 失败 slot 不标完成 —— 退避 SLOT_RETRY_BACKOFF_SEC 后重试,
    最多 SLOT_RETRY_MAX 次; 用尽才放弃并标完成 (防 timeout/no_snapshot 永久丢触发,
    也防 10s 空转死磕同一 slot)。
    """
    now_dt = now_dt or datetime.now()
    today = now_dt.strftime("%Y-%m-%d")
    hm_now = now_dt.strftime("%H:%M")
    now_ts = _time.time()
    for slot in _intraday_trigger_slots():
        hm = slot["hm"]
        if hm > hm_now:
            break                       # 升序, 后面的都还没到点
        if hm in task.slots_done:
            continue
        if scheduler_task_done(f"{task.name}@{hm}", today):   # 跨重启守卫
            task.slots_done.add(hm)
            continue
        fail = task.slots_fail.get(hm)
        if fail:
            if fail.get("n", 0) >= SLOT_RETRY_MAX:
                logger.warning("[%s@%s] 失败 %d 次后放弃当日重试", task.name, hm, fail["n"])
                task.slots_done.add(hm)
                mark_scheduler_task_done(f"{task.name}@{hm}", today)
                continue
            if now_ts - fail.get("ts", 0.0) < SLOT_RETRY_BACKOFF_SEC:
                continue
        return slot
    return None


def _task_trigger_hm(task):
    """任务的日级触发时刻 "HH:MM"; 无定时触发返回 None。

    多触发点任务 (once_per_slot) **不走这里** —— 时刻来自 _intraday_trigger_slots()。
    """
    if task.once_per_slot:
        return None
    if task.trigger_hour >= 0:
        return f"{task.trigger_hour:02d}:{task.trigger_minute:02d}"
    return None


def _save_fund_flow_daily():
    """资金流日度落库: 把最近 7 个交易日的 1m 派生资金流补齐(幂等、自愈)。

    为什么独立成任务而不并入 `_post_market_batch`:
      ① 后者要串行回填 1m(5221 标的 x 240 条) + 日线 + 龙虎榜, 跑完时刻不定;
         本任务放 17:10 与之解耦, 互不拖累;
      ② days=7 的"自愈"语义与 batch 的"仅当天"不同 —— 容许补前几天,
         任一天失败/漏跑, 只要还在窗口内下次自动补上。

    大盘表、个股表与板块表一起补：盘中每 180s 只写「截至当时」的当日行，收盘后必须
    由 kline_1m 全天值覆盖定稿，否则半截净额会固化成收盘读数；历史缺日也在
    这里自愈。三者口径同为 kline_1m 量价方向净额（板块按 stock_basic_info
    成分映射聚合，source='kline_1m'）。
    """
    try:
        from app.market_cn.fund_flow_api import (
            backfill_stock_from_1m, backfill_market_from_1m, backfill_sector_from_1m)
        r = backfill_stock_from_1m(days=7)
        r_market = backfill_market_from_1m(days=7)
        r_sector = backfill_sector_from_1m(days=7)
        logger.info("[fund_flow_daily] stock=%s market=%s sector=%s",
                    r, r_market, r_sector)
        _mark_event("fund_flow")
    except Exception as e:
        logger.warning("[fund_flow_daily] 失败: %s", e)


def _save_tail_scores_daily():
    """P0-A GBDT 粗筛分数盘后落库（接入闭环 [a]，2026-11-23）。

    纯本地计算（无 LLM 往返）：调 agent wheel compute_scores 得当日 top-K，
    经 wheels/gbdt_tail/store.upsert 写 qd_tail_scores。
    - 启用开关 QD_TAIL_SCORES_ENABLED（默认 0，显式开才跑）——粗筛是旁路，不默认占资源；
    - top-K QD_TAIL_SCORES_K（默认 200）、宇宙 QD_TAIL_SCORES_UNIVERSE（默认空=全市场）；
    - 触发时刻由 Task 的 trigger_hour/minute 控制，晚于 post_market_batch(15:30) 日线定稿；
    - 幂等由 scheduler 主循环的 once_per_day + qd_scheduler_done 统一处理，此处不重复；
    - fail-open：任何异常记 warning 不抛（落库失败不影响其他盘后任务）。
    """
    if (os.getenv("QD_TAIL_SCORES_ENABLED", "0") or "0").strip() != "1":
        return
    try:
        from app.agent.wheels.gbdt_tail import score as gbdt_score
        from app.agent.wheels.gbdt_tail import store as gbdt_store
        k = int(os.getenv("QD_TAIL_SCORES_K", "200") or 200)
        universe = (os.getenv("QD_TAIL_SCORES_UNIVERSE", "") or "").strip()
        result = gbdt_score.compute_scores(top_k=k, universe=universe)
        n = gbdt_store.upsert_scores(result)
        logger.info("[tail_scores_daily] as_of=%s rows=%s model_ver=%s",
                    result.get("as_of"), n, (result.get("meta") or {}).get("model_ver"))
    except Exception as e:
        logger.warning("[tail_scores_daily] 失败(忽略): %s: %s", type(e).__name__, e)


def _save_tail_recall_daily():
    """P0-A tail_recall 诊断回填（§4.3 轮子层独立归因，2026-11-23）。

    对 qd_tail_scores 的打分日，用成熟后的次日行情算 tail_recall@K / precision@K
    写入 qd_tail_recall（分数错是轮子的锅，与 agent 引用对错分账）。
    - 放 17:30 —— 晚于 17:20 分数落库；标签未成熟（次日 bar 未入库）时 wheel 内部 fail-open 跳过；
    - 启用开关 QD_TAIL_RECALL_ENABLED（默认 0）；Ks 走 QD_TAIL_RECALL_KS（默认 20,50,100,200）；
    - 幂等由 wheel 的 UNIQUE(score_date,model_ver,k) + ON CONFLICT DO NOTHING 保证；
    - fail-open：任何异常记 warning 不抛。
    """
    if (os.getenv("QD_TAIL_RECALL_ENABLED", "0") or "0").strip() != "1":
        return
    try:
        from app.agent.wheels.gbdt_tail.recall_diag import run_daily
        ks_raw = (os.getenv("QD_TAIL_RECALL_KS", "20,50,100,200") or "20,50,100,200")
        ks = tuple(int(x) for x in ks_raw.split(",") if x.strip())
        result = run_daily(ks=ks)
        if "error" in (result or {}):
            logger.warning("[tail_recall_daily] 跳过: %s", result["error"])
        else:
            logger.info("[tail_recall_daily] %s", result)
    except Exception as e:
        logger.warning("[tail_recall_daily] 失败(忽略): %s: %s", type(e).__name__, e)


def _plan_cooc_weekly():
    """周级重建「工具预选共现权重」（闭环补线 A2，默认周五盘后）。

    补的是断掉的中段：在线攒对（`plan_stats.record_task_calls` → JSONL）与
    qd_agent_traces 历史都在写，读侧 `qd_plan.rank_candidates` 也在读，但中间的
    `plan_cooc.build_weights` 此前**只有手动 CLI**（scripts/plan_eval.py /
    plan_cooc.__main__）能触发 ⇒ 不手动跑，共现排序永远吃冷启动/旧快照。
    本任务把「合并两路配对 → build_weights → 原子落盘」接进调度（复用
    `plan_cooc.build_and_save_weights`，读侧 get_weights 按 mtime 立即生效）。

    - 开关 `QD_PRESELECT_COOC_SCHED`（默认 1 启用；=0 关闭）；
    - 仅配置的星期几真跑（`QD_PRESELECT_COOC_DOW`，默认 4=周五）；其余交易日
      no-op，返回 None（scheduler 视为成功并标记当日完成，不重复触发）；
    - fail-open：异常记 warning 不抛（读侧本就 fail-open 退化，不拖累其他盘后任务）。
    """
    if (os.getenv("QD_PRESELECT_COOC_SCHED", "1") or "1").strip() != "1":
        return None
    try:
        dow = int(os.getenv("QD_PRESELECT_COOC_DOW", "4") or 4)
    except ValueError:
        dow = 4
    if datetime.now().weekday() != dow:          # 0=周一 … 4=周五 … 6=周日
        return None
    try:
        from app.agent.plan.plan_cooc import build_and_save_weights
        logger.info("[plan_cooc_weekly] %s", build_and_save_weights())
    except Exception as e:
        logger.warning("[plan_cooc_weekly] 失败(忽略): %s: %s", type(e).__name__, e)
    return None


def _auction_job(tag: str, fetch_close: bool):
    """eltdx 集合竞价落库共用入口（三拍同体，仅日志标签与 close 开关不同）。

    幂等 UPSERT：09:25 拍写入的过程点会被 15:01 拍覆盖补全；
    当天走实时通道（eltdx_auction.fetch_one 内部裁决），close 仅 15:01 拉取。"""
    from app.data_sources.eltdx_auction import run
    r = run(fetch_close=fetch_close)
    logger.info("[scheduler] auction_%s: %s", tag, r)


def _auction_open_daily():
    """09:25 开盘竞价拍：全A过程点+开盘快照（实时通道），不拉收盘撮合。"""
    try:
        _auction_job("open", fetch_close=False)
    except Exception as e:
        logger.warning("[auction_open] 失败(忽略): %s: %s", type(e).__name__, e)


def _auction_close_1501():
    """15:01 收盘定稿拍：全量重跑补尾盘全段+15:00 正式撮合 close_*（幂等覆盖）。"""
    try:
        _auction_job("close_1501", fetch_close=True)
    except Exception as e:
        logger.warning("[auction_close_1501] 失败(忽略): %s: %s", type(e).__name__, e)


# 任务列表
TASKS = [
    # 盘中周期任务
    Task("realtime_snapshot", _refresh_realtime_snapshot, interval=60, trading_only=True),
    Task("dragon_pools", _refresh_dragon_pools, interval=300, trading_only=True),
    Task("fast",         _refresh_fast,         interval=300, trading_only=True),
    Task("slow",         _refresh_slow,         interval=1800, trading_only=True),
    # 盘中资金流轮询 (kline_index_fflow, 每5分钟全日重写幂等; EM delay host 滞后
    # ~15分钟, 实时主站封锁自动回退, 解封后延迟降为秒级; 盘后 batch 终校准)
    Task("fflow_intraday", _sync_index_fflow, interval=300, trading_only=True),
    # 日级任务 (定时触发，一天一次)
    Task("morning_batch",     _morning_batch,     interval=86400, trading_only=False, once_per_day=True, trigger_hour=6,  trigger_minute=0),
    Task("post_market_batch", _post_market_batch, interval=86400, trading_only=False, once_per_day=True, trigger_hour=15, trigger_minute=30),
    # 龙虎榜落库 17:00 (LHB ~17:00-17:30 发布, 未发布自动重试)。完成后 mark_event("lhb"),
    # 盘后策略按 ScanSpec.after_events 消费 (不再依赖固定 17:25 时刻)。
    Task("dragon_hot_daily",  _save_dragon_hot_daily, interval=86400, trading_only=False, once_per_day=True, trigger_hour=17, trigger_minute=0),
    # 自动策略组: 盘后扫描(事件驱动分发) + 盘中状态机(60s)
    # 2026-09-29: dragon_scan 17:25 硬编码 → daily_scan 按策略 after_events/fire_at 就绪触发
    # (auto/sched.py::daily_fire_ready + auto/events.py). 数据任务 mark_event, 本任务 60s 扫就绪集。
    # 2026-11-24: 主触发改为 mark_event 推送(_start_daily_scan_wake), 本 Task 的 interval 仅作兜底,
    #              实际间隔由 _daily_scan_interval() 动态给出 (未扫完 300s / 已扫完 1800s)。
    Task("daily_scan",    _daily_scan_dispatch,    interval=60, trading_only=False),
    # knife_scan 触发时刻由 auto/sched.py 分段声明决定 (config.json schedule 段为事实源,
    # 见 _knife_trigger_hm; Task 上的 trigger_* 仅作 sched 不可用时的兜底)
    # 盘中窗口策略组: **多触发点** (每个 slot 各跑一次, 时刻/策略集合来自 sched 事实源)。
    # 不再用 trigger_hour 单一时刻 —— 那会让 09:40(lead_chase) 把尾盘组拉早 (见 _intraday_trigger_slots)。
    Task("knife_scan",     _dragon_strategy_knife_scan, interval=86400, trading_only=True, once_per_slot=True),
    Task("dragon_monitor", _dragon_strategy_monitor, interval=60,   trading_only=True),
    # 资金流日度落库 (2026-09-27 用户裁定): `kline_15m` 已作废 => 1m 是唯一可用分钟源。
    # 放 17:10 —— 晚于 post_market_batch(15:30, 内含 1m 回填), 与之解耦;
    # days=7 自愈: 当日 1m 未到位则自动跳过, 次日补上。
    Task("fund_flow_daily", _save_fund_flow_daily, interval=86400, trading_only=False, once_per_day=True, trigger_hour=17, trigger_minute=10),
    # P0-A GBDT 粗筛分数落库 (2026-11-23, 接入闭环 [a]): 放 17:20 —— 晚于日线定稿与资金流,
    # 纯本地无 LLM; 默认关闭(QD_TAIL_SCORES_ENABLED=1 才跑), 幂等复用 qd_scheduler_done。
    Task("tail_scores_daily", _save_tail_scores_daily, interval=86400, trading_only=False, once_per_day=True, trigger_hour=17, trigger_minute=20),
    # P0-A tail_recall 诊断回填 (2026-11-23, §4.3 轮子层归因): 17:30 —— 晚于 17:20 分数落库;
    # 标签成熟才回填(跳过未成熟日); 默认关闭(QD_TAIL_RECALL_ENABLED=1 才跑)。
    Task("tail_recall_daily", _save_tail_recall_daily, interval=86400, trading_only=False, once_per_day=True, trigger_hour=17, trigger_minute=30),
    # 预选共现权重周级重建（闭环补线 A2）：默认周五 17:40 —— 晚于日线定稿 + tail_* 数据任务，
    # 且周五收盘后是最新一周调用留痕的收口点。开关 QD_PRESELECT_COOC_SCHED（默认 1）、
    # 星期 QD_PRESELECT_COOC_DOW（默认 4=周五）；非配置星期五 no-op，幂等复用 qd_scheduler_done。
    Task("plan_cooc_weekly", _plan_cooc_weekly, interval=86400, trading_only=False, once_per_day=True, trigger_hour=17, trigger_minute=40),
    # eltdx 集合竞价落库 (2026-12-03 用户拍板三拍): 09:25 开盘快照
    # + 15:01 收盘定稿(close_*)。三拍全幂等 UPSERT; 15:01 拍须落在 _is_trading_time
    # 窗口右端 1501 内, 10s 轮询在该分钟内必有触发机会。
    Task("auction_open",       _auction_open_daily,  interval=86400, trading_only=True, once_per_day=True, trigger_hour=9,  trigger_minute=25),
    Task("auction_close_1501", _auction_close_1501,  interval=86400, trading_only=True, once_per_day=True, trigger_hour=15, trigger_minute=1),
]


def _post_pipeline_enabled() -> bool:
    """盘后流水线总开关 (QD_POST_PIPELINE=1 启用)。默认 0 = 现状逐字保留。"""
    raw = (os.getenv("QD_POST_PIPELINE", "0") or "0").strip()
    if raw == "1":
        return True
    if raw in ("", "0"):
        return False
    logger.warning("[scheduler] QD_POST_PIPELINE=%r 非法(仅 0/1)，回退 0", raw)
    return False


def _run_post_pipeline():
    """流水线 Task 入口（延迟 import 避免与 scheduler 循环依赖）。"""
    from app.market_cn.post_pipeline import run_post_pipeline
    return run_post_pipeline()


def _apply_post_pipeline_switch():
    """开关=1 时用一条流水线替换 4 个盘后任务（3 数据任务 + daily_scan 60s 轮询）。

    P1 起流水线 ⑥ 直接派发一次性 daily_scan worker，故 60s 轮询任务同步删除 —— 空转消失。
    被替换任务的**函数体全部保留**（_post_market_batch/_save_dragon_hot_daily/_save_fund_flow_daily/
    _daily_scan_dispatch），开关关闭时 TASKS 原样注册 ⇒ 逐字回滚。
    """
    if not _post_pipeline_enabled():
        return
    replaced = {"post_market_batch", "dragon_hot_daily", "fund_flow_daily", "daily_scan"}
    kept = [t for t in TASKS if t.name not in replaced]
    kept.append(Task("post_pipeline", _run_post_pipeline, interval=86400,
                     trading_only=False, once_per_day=True,
                     trigger_hour=15, trigger_minute=30))
    TASKS[:] = kept
    logger.info("[scheduler] QD_POST_PIPELINE=1: 3 个盘后数据任务 + daily_scan 轮询并入 post_pipeline 流水线")


_apply_post_pipeline_switch()


def _get_interval(task: Task) -> int:
    """动态间隔（dragon / daily_scan 自适应）。"""
    if task.name == "dragon_pools":
        return _dragon_interval()
    if task.name == "daily_scan":
        return _daily_scan_interval()
    return task.interval


# ═══════════════════════════════════════════════════════════
#  Worker（跑完就退）
# ═══════════════════════════════════════════════════════════


def _task_result_ok(result) -> bool:
    """任务返回值是否视为成功 (None=无返回值的函数也算成功)。

    2026-09-29 P1-3②: run_scan_knife 的 timeout/no_snapshot 不抛异常,
    旧 _worker 无条件标完成 ⇒ 漏触发永不重试。失败状态不标记 → 可重试。
    """
    if result is None:
        return True
    if isinstance(result, dict):
        return result.get("status") in (None, "ok", "no_active_strategy", "no_intraday_strategy")
    return True


def _worker(task: Task, slot=None):
    """执行单个任务，完成后退出。slot 不为 None 时是多触发点任务的一次触发。

    完成标记只在**成功**后写入 (P1-3②); 失败留给 _next_pending_slot 退避重试。
    """
    tag = f"{task.name}@{slot['hm']}" if slot else task.name
    ok = False
    try:
        result = task.fn(slot) if slot is not None else task.fn()
        ok = _task_result_ok(result)
        if not ok:
            logger.warning("[%s] 未成功(status=%s), 不标记完成、稍后重试",
                           tag, (result or {}).get("status") if isinstance(result, dict) else "?")
        # 跨重启守卫: 成功完成才标记, 失败不标记→当日仍可被补跑重试
        if ok:
            if slot is not None:
                task.slots_done.add(slot["hm"])
                task.slots_fail.pop(slot["hm"], None)
                mark_scheduler_task_done(tag, datetime.now().strftime("%Y-%m-%d"))
            elif task.once_per_day:
                mark_scheduler_task_done(task.name, datetime.now().strftime("%Y-%m-%d"))
    except Exception as e:
        ok = False
        # 接线错误 (ImportError/AttributeError/ModuleNotFoundError) = 代码缺陷, 不是业务失败。
        # 2026-10-09 审计 B-1: dragon_monitor 因 import 不存在的 run_monitor_safe 每 60s
        # 抛一次, 被这里降级成一行 "执行失败" ⇒ 盘中链整条停摆却看不出是代码问题。
        # 故: 接线错误打完整 traceback + 显式点名, 绝不与业务失败混为一谈。
        if isinstance(e, (ImportError, AttributeError, ModuleNotFoundError)):
            logger.exception("[%s] 接线错误(import/属性不存在) —— 这是代码缺陷, 非业务失败; "
                             "该任务实际未执行, 其覆盖能力全部停摆", tag)
        else:
            logger.error("[%s] 执行失败: %s", tag, e)
    finally:
        if slot is not None and not ok:
            fail = task.slots_fail.setdefault(slot["hm"], {"n": 0, "ts": 0.0})
            fail["n"] = int(fail.get("n", 0)) + 1
            fail["ts"] = _time.time()
        task.running = False
    logger.debug("[%s] 线程退出", tag)


# ═══════════════════════════════════════════════════════════
#  调度线程（唯一常驻线程）
# ═══════════════════════════════════════════════════════════


def _kline_day_complete() -> bool:
    """1D+1m 目标日是否到位（覆盖率单一判据）。查库失败 ⇒ False（保守补跑）。"""
    try:
        from app.data_sources.cn_stock_putdb import stock_kline_coverage
        have_1d, total = stock_kline_coverage("1D")
        have_1m, _ = stock_kline_coverage("1m")
        return _kline_coverage_ok(have_1d, have_1m, total)
    except Exception:
        return False


def _scheduler_loop():
    """每 10 秒检查一次，到期任务拉新线程执行。"""
    logger.info("[scheduler] 调度线程启动，每 10 秒检查一次")

    now_dt = datetime.now()
    today = now_dt.strftime("%Y-%m-%d")

    # 首次立即执行周期任务（尊重 trading_only：夜里/非交易时段重启不拉起盘中任务
    # ——2026-10-27 报障「重启后重复写库」：旧版无视 trading_only，22:00 重启也
    # 立即跑 fflow_intraday 等盘中任务，整段重写已收官数据）。
    for task in TASKS:
        if task.once_per_day:
            continue
        if task.trading_only and not _is_trading_time():
            logger.info("[scheduler] 启动跳过(非盘中, trading_only): %s", task.name)
            continue
        _launch(task)

    # 启动补跑：日级任务触发时刻已过且未执行过，立即补跑。
    # post_market_batch 延迟 60s：它末尾会唤醒 EvalWorker，与 mq-worker 的启动
    # 导入相撞（2026-09 规避）——延迟到 worker 初始化落定后再跑。2026-10-27 报障
    # 「重启后没有回填入库」即此前直接 continue 跳过本任务，当天盘后批次永不补跑。
    def _delayed_launch(t, delay=60):
        def _run():
            _time.sleep(delay)
            # 注意: daily_done 不能作本线程的跳过判据 —— 调度前已把它当"认领"
            # 写成 today（防主循环 10s tick 抢跑），自己再判它 == 今日已完成
            # 会**自锁跳过、补跑永不执行**（2026-10-27 22:29 日志复现）。
            if t.running:
                return
            logger.info("[scheduler] 延迟补跑启动: %s", t.name)
            _launch(t)
        threading.Thread(target=_run, daemon=True, name="catchup-%s" % t.name).start()

    from app.utils.trading_calendar import is_trading_day
    for task in TASKS:
        trig = _task_trigger_hm(task) if task.once_per_day else None
        if not trig:
            continue
        if now_dt.strftime("%H:%M") < trig:
            continue
        if not is_trading_day(today):
            continue
        # 跨重启守卫: 今日已完成则跳过启动补跑 (防重复扫描→并发死锁丢信号)。
        # 例外（2026-10-27）: post_market_batch 的完成标记可能由旧代码在 K线
        # 未齐时写入（返回 None 恒判成功）⇒ **数据事实优先**，K线未齐仍补跑。
        if scheduler_task_done(task.name, today):
            if task.name == "post_market_batch" and not _kline_day_complete():
                logger.warning("[scheduler] %s 已标完成但 K线未齐，数据事实优先，补跑",
                               task.name)
            else:
                task.daily_done = today
                logger.info("[scheduler] 跳过启动补跑(今日已完成): %s", task.name)
                continue
        if task.name == "post_market_batch":
            task.daily_done = today        # 防主循环 10s tick 抢跑（防重入）
            logger.info("[scheduler] 启动补跑(延迟 60s): %s (今日 %02d:%02d 已过)",
                        task.name, task.trigger_hour, task.trigger_minute)
            _delayed_launch(task)
            continue
        logger.info("[scheduler] 启动补跑: %s (今日 %02d:%02d 已过)",
                    task.name, task.trigger_hour, task.trigger_minute)
        _launch(task)

    # P1 启动补扫兜底（仅总开关=1）：流水线已完成但 scan 指令此前丢失（进程在派发后崩溃）
    # ⇒ 补发一次日线扫描。判据只用 qd_scheduler_done，不查事件表、不抢正在跑的流水线。
    if _post_pipeline_enabled():
        try:
            from app.market_cn.post_pipeline import catchup_dispatch_scan_if_needed
            logger.info("[scheduler] 启动补扫检查: %s", catchup_dispatch_scan_if_needed())
        except Exception as e:
            logger.warning("[scheduler] 启动补扫检查失败(不影响主线程): %s", e)

    while True:
        _time.sleep(10)
        now = _time.time()
        now_dt = datetime.now()
        today = now_dt.strftime("%Y-%m-%d")

        for task in TASKS:
            # 已有线程在跑 → 跳过
            if task.running:
                continue

            # 一天一次 + 今天已跑 → 跳过
            if task.once_per_day and task.daily_done == today:
                continue
            # 跨重启守卫 (防御): 内存标记丢失但 DB 已记录完成 → 跳过
            if task.once_per_day and scheduler_task_done(task.name, today):
                task.daily_done = today
                continue

            # ── 多触发点任务 (盘中窗口策略组): 每个 slot 独立触发一次 ──
            #    必须早于下面的 interval 分支: slot 任务不受 interval(86400) 限制,
            #    否则第一个 slot 跑完后第二个 slot 会被「间隔未到」跳过。
            if task.once_per_slot:
                # 2026-09-29 P1-3④: 此分支会 continue, 吃不到下面的 once_per_day/
                # trading_only 检查 —— 非交易日必须在此挡掉, 否则周末空跑。
                from app.utils.trading_calendar import is_trading_day
                if task.trading_only and not is_trading_day(today):
                    continue
                slot = _next_pending_slot(task, now_dt)
                if slot is None:
                    continue
                _launch(task, slot)
                continue

            # 日级定时任务：未到触发时刻 → 跳过 (knife_scan 时刻来自 sched 事实源)
            if task.once_per_day:
                trig = _task_trigger_hm(task)
                if trig and now_dt.strftime("%H:%M") < trig:
                    continue
                # 非交易日跳过
                from app.utils.trading_calendar import is_trading_day
                if not is_trading_day(today):
                    continue

            # 盘中限制
            if task.trading_only and not _is_trading_time():
                continue

            # 周期间隔未到 → 跳过
            if not task.once_per_day:
                interval = _get_interval(task)
                if now - task.last_run < interval:
                    continue

            _launch(task)


def _launch(task: Task, slot=None):
    """拉起 worker 线程。slot 不为 None 时只跑该 slot 的策略批。"""
    task.running = True
    task.last_run = _time.time()
    if task.once_per_day:
        task.daily_done = datetime.now().strftime("%Y-%m-%d")

    tag = f"{task.name}@{slot['hm']}" if slot else task.name
    t = threading.Thread(target=_worker, args=(task, slot), daemon=False, name=f"work-{tag}")
    t.start()
    interval = _get_interval(task)
    # daily_scan 空转不刷 INFO (2026-09-29): 真正扫描时由 dispatch 打「就绪触发/完成」
    if task.name == "daily_scan" and not _daily_scan_state.get("pending", True):
        logger.debug("[scheduler] → %s (空闲退避 %ds)", tag, interval)
    else:
        logger.info("[scheduler] → %s (间隔 %ds)", tag, interval)


# ═══════════════════════════════════════════════════════════
#  入口
# ═══════════════════════════════════════════════════════════


def bridge_startup():
    """qd_jobs 登记桥（集成F 2026-11-29，新增函数，不动既有 TASKS 逻辑）。

    只做「登记/可见性/事件转发」（TASKS 元数据 → qd_jobs system 任务 +
    mark_event → app/tasks/bus），**不迁移执行** —— 调度循环继续原样运行
    （稳定性优先）。实现在 app/tasks/adapters/bridge.py；失败只记日志，
    绝不影响调度循环。详见 .openclaw/tmp/report_integration_f.md。
    """
    try:
        from app.tasks.adapters.bridge import install as _bridge_install
        return _bridge_install()
    except Exception as e:
        logger.warning("[scheduler] qd_jobs 登记桥未启动: %s", e)
        return None


def start():
    """应用启动时调用。只拉一个调度线程。"""
    logger.info("[scheduler] market_cn 调度器启动 (v4 全 fire-and-forget)")
    logger.info("[scheduler] 任务: %s", ", ".join(t.name for t in TASKS))

    t = threading.Thread(target=_scheduler_loop, daemon=True, name="scheduler")
    t.start()

    # daily_scan 主触发走事件推送 (mark_event → 立即分发), 兜底轮询见 TASKS
    _start_daily_scan_wake()

    # 集成F: TASKS → qd_jobs 登记桥（可见性/事件转发, 不迁移执行; 失败不影响调度）
    bridge_startup()
