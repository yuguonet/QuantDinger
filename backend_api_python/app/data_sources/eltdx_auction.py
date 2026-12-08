# -*- coding: utf-8 -*-
"""
eltdx_auction — 通达信集合竞价全量拉取 + CNStock 落库（写侧作业）

═══════════════════════════════════════════════════════════════
  用途: 用 eltdx（Rust 驱动 7709 协议）拉全 A 股票的集合竞价数据，
        UPSERT 落本地 CNStock 库按年分表：
          auction_series_YYYY — 竞价过程点（早盘 09:15~09:25 + 尾盘 14:57~15:00）
          auction_0925_YYYY   — 正式撮合快照：09:25 开盘 + 15:00 收盘（close_* 列）
                                同一 (date,symbol) 一行含两个快照，PK 不拆分
  定位: 本文件是竞价数据的**唯一落点**：写侧作业（fetch_all/save_all 幂等重跑）
        与只读查询（query_snapshots/query_series）同处一室，但两者不互相调用；
        agent tools 层只调 query_*，不自己写 SQL/摸连接池（分层收口）。

  关键设计点:
  1. series.points 实测是**全天**快照流（sh600000 191 点 09:15~14:59），
     不是文档暗示的"纯竞价过程"⇒ 必须按时间过滤两段竞价窗口，
     否则连续竞价点污染竞价语义、数据量翻数倍。
  2. 实测点时间_label：早盘 09:15:00~09:24:57（末点 09:24:57，09:25 成交在
     snapshot_0925）；尾盘 14:57:01~14:59:58（沪深主板实测）。过滤用
     [09:15:00, 09:25:00] ∪ [14:57:00, 15:00:00]，字符串比较即可。
  3. auction_data() 不接受代码列表（实测 ProtocolError），只能逐票调。
     当日全量 fetch_all 走批量路径：auction_data 单票内部 4 次往返
     （握手/series/撮合/快照），其中握手复用 day、撮合用 opening_match_today
     批量、昨收用 get_snapshots 分批（实测 5585 码单次触发 7709 断流），
     只剩 series(0x056a) 逐票并发（无批量 API）⇒ 往返 4→1。
     eltdx 批量内部并发上限 = pool_size，故默认 pool_size 由 4 提到 8
     （60 票实测 pool=1→6.3s / 4→9.7s抖动 / 8→3.4s / 16→4.5s / 24 超时）。
     历史日 pre_close 来自 all_history.price_base_raw_f32，批量快照取不到
     当日昨收 ⇒ 历史日仍走 fetch_one 逐票，避免语义漂移。
  4. 主键 (trade_date, symbol, time_seconds)：重跑/补采幂等覆盖；
     0925 表主键 (trade_date, symbol)。
  5. 全 A 代码表 codes.all_a_shares() 实测 5585 个，格式 'sh600000'/'sz000001'
     （含 sh689009 等 CDR），直接传给 auction_data。
  6. 15:00 收盘撮合不在 auction_data() 内（其 snapshot_0925 只取 opening_matches[0]，
     series 末帧 14:59:51）。收盘笔是逐笔流里 time_minutes=900 且 status_raw != 8 的
     普通 trade（eltdx 无 closing_match 语义）。通道按日期分流：
       - 当天 15:01 定稿走 0x0fc5 trades.today（历史归档 0x0fc6 当日尚未生成）；
       - 历史日期/补采走 0x0fc6 trades.history_batch 两页（start=0/1800，最新页在前）。
     两页是因为收盘笔 index 实测最高到 1795，逼近 1800 边界，必须防溢出。

  易错点:
  - 单位：matched_volume / open_volume 是**手**（eltdx 文档）；
    open_amount 是元；pre_close_price 除权日是调整后参考价，不等于昨收不复权价。
  - 历史日部分票 series 有快照但无 09:25 撮合（实测 sz000001 2026-11-28 全空），
    落库允许 snapshot 缺失（该行字段为 NULL），不要伪造。
  - 15:00 收盘价 ≠ 日线 close：实测 002579 日线 close=22.32 只是 14:57 末笔连续竞价，
    真收盘价 22.37 在 15:00 撮合笔里（price_delta_raw=+5 分）。分析收盘必须用 close 表。
  - 阈值（并发/超时/批次）全部走 env，禁止硬编码。QD_ELTDX_POOL_SIZE=8 /
    SNAPSHOT_BATCH=200 / MATCH_BATCH=200 / SERIES_WORKERS=pool*2。
═══════════════════════════════════════════════════════════════
"""
from __future__ import annotations

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.utils.logger import get_logger
from psycopg2.extras import execute_values

logger = get_logger(__name__)

# 竞价窗口（字符串 HH:MM:SS 比较，闭区间）
_OPEN_START, _OPEN_END = "09:15:00", "09:25:00"
_TAIL_START, _TAIL_END = "14:57:00", "15:00:00"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _pool_size() -> int:
    return max(1, _env_int("QD_ELTDX_POOL_SIZE", 8))


def _snapshot_batch() -> int:
    """当日快照批量大小：实测全量 5585 单次 get_snapshots 触发 7709 断流，须分批。"""
    return max(1, _env_int("QD_ELTDX_SNAPSHOT_BATCH", 200))


def _match_batch() -> int:
    """撮合批量大小：opening_match_* 单批码数（内部并发上限仍受 pool_size 约束）。"""
    return max(1, _env_int("QD_ELTDX_MATCH_BATCH", 200))


def _series_workers() -> int:
    """竞价 series 逐票并发线程数（series 无批量 API，只能并发逐票）。"""
    return max(1, _env_int("QD_ELTDX_SERIES_WORKERS", _pool_size() * 2))


def _timeout() -> float:
    return max(1.0, _env_float("QD_ELTDX_TIMEOUT", 8.0))


def _write_batch() -> int:
    return max(1, _env_int("QD_ELTDX_WRITE_BATCH", 500))


def _client():
    """建一个 eltdx 客户端（每次作业一个，with 上下文关闭）。"""
    from eltdx import TdxClient
    return TdxClient(timeout=_timeout(), pool_size=_pool_size(), probe_hosts=False)


def _year_table(prefix: str, day: str) -> str:
    return "%s_%s" % (prefix, day[:4])


def _is_auction(label: str) -> bool:
    s = (label or "")[:8]
    return bool(s) and ((_OPEN_START <= s <= _OPEN_END) or (_TAIL_START <= s <= _TAIL_END))


def _phase(label: str) -> str:
    s = (label or "")[:8]
    return "open" if s <= _OPEN_END else "tail"


def _num(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _int(v: Any) -> Optional[int]:
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _norm_code(code: str) -> Tuple[str, str]:
    """'sh600000' → ('sh600000', '600000')；裸码补前缀按交易所推断。"""
    c = (code or "").strip().lower()
    if len(c) > 2 and c[:2] in ("sh", "sz", "bj"):
        return c, c[2:]
    if c.startswith("6"):
        return "sh" + c, c
    if c.startswith(("0", "3")):
        return "sz" + c, c
    if c.startswith(("8", "4", "9")):
        return "bj" + c, c
    return c, c


def get_pool():
    from app.utils.db_market import get_market_db_manager
    mgr = get_market_db_manager()
    mgr.ensure_market_db("CNStock")
    return mgr._get_pool("CNStock")


def _is_today(day: str) -> bool:
    return day == datetime.now().strftime("%Y-%m-%d")


def _tick_get(tick: Any, name: str) -> Any:
    """兼容 TradeTick 对象与 to_jsonable(dict) 两种逐笔载体。"""
    if isinstance(tick, dict):
        return tick.get(name)
    return getattr(tick, name, None)


def _close_row(hit: Any, day: str, full: str, symbol: str) -> Dict[str, Any]:
    """逐笔收盘成交 → 落库行（TradeTick 与 dict 共用）。"""
    price = _num(_tick_get(hit, "price"))
    volume = _num(_tick_get(hit, "volume"))
    return {
        "trade_date": day, "symbol": symbol, "code": full,
        "close_price": price,
        "close_price_milli": _int(_tick_get(hit, "price_milli")),
        "close_volume": volume,
        "close_amount": _num(price * volume * 100
                             if price is not None and volume is not None else None),
        "order_count": _int(_tick_get(hit, "order_count")),
        "status_raw": _int(_tick_get(hit, "status_raw")),
        "side": _tick_get(hit, "side") or "",
        "event_kind": _tick_get(hit, "event_kind") or "",
        "price_delta_raw": _int(_tick_get(hit, "price_delta_raw")),
    }


def _close_today_one(code: str, day: str, cli, page_size: int) -> Dict[str, Any]:
    """当天收盘撮合：0x0fc5 当日通道逐票取（today_batch 不支持批量）。

    0x0fc6 历史归档在 15:01 尚未生成，故当天必须走 0x0fc5。start=0 是最新页；
    收盘笔后面可能还有 15:05-15:30 盘后固定价格成交，超过一页时再翻 start=1800。
    """
    full, symbol = _norm_code(code)
    try:
        for start in (0, page_size):
            page = cli.trades.today(full, start=start, count=page_size)
            ticks = getattr(page, "ticks", None) or ()
            for t in ticks:
                if (getattr(t, "time_minutes", None) == 900
                        and getattr(t, "status_raw", None) != 8):
                    return {"row": _close_row(t, day, full, symbol), "error": None}
            if len(ticks) < page_size:
                break
        return {"row": None, "error": None}
    except Exception as e:
        return {"row": None, "error": "%s: %s" % (type(e).__name__, e)}


def fetch_one(code: str, day: str, cli=None) -> Dict[str, Any]:
    """单票拉竞价：返回 {series:[...], snapshot:{...}}，失败返回 error。

    通道选择（2026-12-03 盘中实测）：auction_data 显式传日期走历史通道，
    当日盘中快照字段（snapshot_0925/pre_close/open_*）全为 None；不传日期走
    实时通道，09:25 撮合后即有完整快照。故 day=今天时不传日期，历史日才传。"""
    from eltdx import to_jsonable

    full, symbol = _norm_code(code)
    own = cli is None
    c = cli
    try:
        if own:
            c = _client()
            c.__enter__()
        data = (to_jsonable(c.helpers.auction_data(full) if _is_today(day)
                            else c.helpers.auction_data(full, day))
                if c is not None else {})
        pts = ((data.get("series") or {}).get("points")) or []
        series = []
        for p in pts:
            label = (p.get("time_label") or "")[:8]
            if not _is_auction(label):
                continue
            series.append({
                "trade_date": day,
                "symbol": symbol,
                "code": full,
                "phase": _phase(label),
                "time_label": label,
                "time_seconds": _int(p.get("time_seconds")),
                "price": _num(p.get("price")),
                "price_milli": _int(p.get("price_milli")),
                "matched_volume": _num(p.get("matched_volume")),
                "unmatched_volume": _num(p.get("unmatched_volume")),
                "unmatched_signed_raw": _int(p.get("unmatched_signed_raw")),
                "unmatched_direction_raw": _int(p.get("unmatched_direction_raw")),
            })
        snap = data.get("snapshot_0925") or {}
        row = {
            "trade_date": day,
            "symbol": symbol,
            "code": full,
            "pre_close_price": _num(data.get("pre_close_price")),
            "open_price": _num(data.get("open_price")),
            "open_volume": _num(data.get("open_volume")),
            "open_amount": _num(data.get("open_amount")),
            "open_change_pct": _num(data.get("open_change_pct")),
            "match_price": _num(snap.get("price")),
            "match_volume": _num(snap.get("volume")),
            "order_count": _int(snap.get("order_count")),
            "status_raw": _int(snap.get("status_raw")),
            "side": snap.get("side") or "",
            "event_kind": snap.get("event_kind") or "",
        }
        return {"series": series, "snapshot": row, "error": None}
    except Exception as e:
        return {"series": [], "snapshot": None, "error": "%s: %s" % (type(e).__name__, e)}
    finally:
        if own and c is not None:
            try:
                c.__exit__(None, None, None)
            except Exception:
                pass


def _pct(price: Optional[float], base: Optional[float]) -> Optional[float]:
    """与 eltdx.helpers._pct 同口径（涨跌幅百分数）。"""
    if price is None or not base:
        return None
    return (price - base) / base * 100.0


def _series_point_rows(full: str, symbol: str, day: str,
                       points: Iterable[Any]) -> List[Dict[str, Any]]:
    """竞价过程点 → 落库行（过滤非竞价窗口）。当日/历史共用。"""
    out: List[Dict[str, Any]] = []
    for p in points:
        label = (p.get("time_label") or "")[:8]
        if not _is_auction(label):
            continue
        out.append({
            "trade_date": day, "symbol": symbol, "code": full,
            "phase": _phase(label), "time_label": label,
            "time_seconds": _int(p.get("time_seconds")),
            "price": _num(p.get("price")),
            "price_milli": _int(p.get("price_milli")),
            "matched_volume": _num(p.get("matched_volume")),
            "unmatched_volume": _num(p.get("unmatched_volume")),
            "unmatched_signed_raw": _int(p.get("unmatched_signed_raw")),
            "unmatched_direction_raw": _int(p.get("unmatched_direction_raw")),
        })
    return out


def _snap_row_from_tick(tick: Any, day: str, full: str, symbol: str,
                        pre_close: Optional[float]) -> Dict[str, Any]:
    """09:25 撮合 tick → 快照行，与 auction_data 当日口径一致。"""
    price = _num(_tick_get(tick, "price"))
    amount = _tick_get(tick, "trade_amount_yuan")
    return {
        "trade_date": day, "symbol": symbol, "code": full,
        "pre_close_price": pre_close,
        "open_price": price,
        "open_volume": _num(_tick_get(tick, "volume")),
        "open_amount": round(float(amount), 2) if amount is not None else None,
        "open_change_pct": _pct(price, pre_close),
        "match_price": price,
        "match_volume": _num(_tick_get(tick, "volume")),
        "order_count": _int(_tick_get(tick, "order_count")),
        "status_raw": _int(_tick_get(tick, "status_raw")),
        "side": _tick_get(tick, "side") or "",
        "event_kind": _tick_get(tick, "event_kind") or "",
    }


def _fetch_open_batch(cli, all_codes: List[str], day: str):
    """当日通道批量拉：撮合批量 + 昨收快照批量 + series 逐票并发。

    auction_data 单票内部 4 次往返（握手/series/撮合/快照），这里握手复用 day、
    撮合与快照改为批量，只剩 series 逐票 → 往返 4→1。eltdx 批量 API 内部并发
    上限 = pool_size，故需调大 QD_ELTDX_POOL_SIZE 才吃满。
    """
    from eltdx import to_jsonable

    total = len(all_codes)
    series_rows: List[Dict[str, Any]] = []
    snap_rows: List[Dict[str, Any]] = []
    failed: List[Dict[str, str]] = []
    t0 = time.perf_counter()

    mb = _match_batch()
    match_by_code: Dict[str, Any] = {}
    match_fail: set = set()
    for i in range(0, total, mb):
        chunk = all_codes[i:i + mb]
        try:
            got = cli.trades.opening_match_today(chunk, batch_size=mb)
            for c in chunk:
                tick = (got or {}).get(c)
                if tick is not None:
                    match_by_code[c] = tick
        except Exception as e:
            match_fail.update(chunk)
            for c in chunk:
                failed.append({"code": c, "error": "match: %s: %s" % (type(e).__name__, e)})
        if (i + len(chunk)) % 1000 == 0 or i + len(chunk) >= total:
            logger.info("[eltdx] 撮合批量 %d/%d: 命中 %d, %.1fs",
                        min(i + len(chunk), total), total, len(match_by_code),
                        time.perf_counter() - t0)

    sb = _snapshot_batch()
    pre_by_symbol: Dict[str, Optional[float]] = {}
    quote_fail: set = set()
    for i in range(0, total, sb):
        chunk = all_codes[i:i + sb]
        try:
            qs = cli.quotes.get_snapshots(chunk) or []
            for q in qs:
                pre_by_symbol[str(_tick_get(q, "code") or "")] = _num(_tick_get(q, "pre_close_price"))
        except Exception as e:
            quote_fail.update(chunk)
            for c in chunk:
                failed.append({"code": c, "error": "quote: %s: %s" % (type(e).__name__, e)})

    def _series_one(code: str):
        full, symbol = _norm_code(code)
        try:
            s = cli.auctions.series(full, None)
            return _series_point_rows(full, symbol, day, (to_jsonable(s).get("points")) or []), None
        except Exception as e:
            return [], "%s: %s" % (type(e).__name__, e)

    series_fail: set = set()
    workers = _series_workers()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_series_one, c): c for c in all_codes}
        for i, fut in enumerate(as_completed(futs), 1):
            code = futs[fut]
            rows, err = fut.result()
            if err:
                series_fail.add(code)
                failed.append({"code": code, "error": "series: " + err})
            series_rows.extend(rows)
            if i % 500 == 0 or i == total:
                logger.info("[eltdx] 竞价 series %d/%d: 过程点 %d, %.1fs",
                            i, total, len(series_rows), time.perf_counter() - t0)

    # 与 fetch_one 语义逐一对齐：任一路失败 ⇒ 整票不落（原 error 票不落）；
    # 三路全成功但当日尚无撮合 ⇒ 落一行字段全 NULL 的快照行（fetch_one 恒产
    # row，12-03 实盘 5586 快照中 121 票 open_price 为空即此类 NULL 行）。
    for c in all_codes:
        if c in match_fail or c in quote_fail or c in series_fail:
            continue
        full, symbol = _norm_code(c)
        snap_rows.append(_snap_row_from_tick(
            match_by_code.get(c), day, full, symbol, pre_by_symbol.get(symbol)))
    return series_rows, snap_rows, failed


def fetch_all(day: str, codes: Optional[Iterable[str]] = None,
              limit: Optional[int] = None) -> Dict[str, Any]:
    """全 A（或指定 codes）拉竞价，返回 {series, snapshots, stats}。

    当日走批量路径（撮合+快照批量、series 逐票并发）；历史日 auction_data 的
    pre_close 取自 all_history.price_base_raw_f32，批量快照拿不到当日昨收，
    故历史日仍走 fetch_one 逐票，避免语义漂移。
    """
    with _client() as cli:
        if codes is None:
            all_codes = list(cli.codes.all_a_shares())
        else:
            all_codes = [_norm_code(x)[0] for x in codes]
    if limit is not None:
        all_codes = all_codes[:max(0, int(limit))]
    total = len(all_codes)
    failed: List[Dict[str, str]] = []
    t0 = time.perf_counter()
    with _client() as cli:
        if _is_today(day):
            series_rows, snap_rows, failed = _fetch_open_batch(cli, all_codes, day)
        else:
            series_rows: List[Dict[str, Any]] = []
            snap_rows: List[Dict[str, Any]] = []
            workers = _series_workers()
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {ex.submit(fetch_one, code, day, cli): code for code in all_codes}
                for i, fut in enumerate(as_completed(futs), 1):
                    code = futs[fut]
                    try:
                        r = fut.result()
                    except Exception as e:
                        r = {"error": "%s: %s" % (type(e).__name__, e)}
                    if r.get("error"):
                        failed.append({"code": code, "error": r["error"]})
                        continue
                    series_rows.extend(r.get("series") or [])
                    if r.get("snapshot"):
                        snap_rows.append(r["snapshot"])
                    if i % 500 == 0 or i == total:
                        logger.info("[eltdx] 竞价拉取 %d/%d: 过程点 %d, 快照 %d, 失败 %d, %.1fs",
                                    i, total, len(series_rows), len(snap_rows),
                                    len(failed), time.perf_counter() - t0)
    return {
        "series": series_rows,
        "snapshots": snap_rows,
        "stats": {
            "day": day, "codes": total, "series_rows": len(series_rows),
            "snapshot_rows": len(snap_rows), "failed": len(failed),
            "failed_sample": failed[:10], "elapsed_sec": round(time.perf_counter() - t0, 1),
        },
    }


def fetch_close_all(day: str, codes: Optional[Iterable[str]] = None,
                    limit: Optional[int] = None) -> Dict[str, Any]:
    """批量拉 15:00 正式收盘撮合（当天 0x0fc5，历史 0x0fc6）。

    eltdx 无 closing_match 语义：收盘笔是逐笔流里 time_minutes=900 且
    status_raw != 8 的普通 trade。通道按日期分流：
      - 当天：trades.today 逐票并发（0x0fc6 历史归档 15:01 尚未生成）；
      - 历史：trades.history_batch 两页（start=0/1800，最新页在前）。
    """
    from eltdx import to_jsonable

    with _client() as cli:
        if codes is None:
            all_codes = list(cli.codes.all_a_shares())
        else:
            all_codes = [_norm_code(x)[0] for x in codes]
    if limit is not None:
        all_codes = all_codes[:max(0, int(limit))]
    total = len(all_codes)
    rows: List[Dict[str, Any]] = []
    missing: List[str] = []
    failed: List[Dict[str, str]] = []
    t0 = time.perf_counter()
    page_size = _env_int("QD_ELTDX_TRADE_PAGE", 1800)
    batch_size = _env_int("QD_ELTDX_TRADE_BATCH", 8)
    same_day = _is_today(day)
    with _client() as cli:
        if same_day:
            # 当日 15:00 撮合走 0x0fc5；today_batch 不支持批量，逐票并发。
            workers = max(1, _env_int("QD_ELTDX_CLOSE_WORKERS", _pool_size() * 2))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {ex.submit(_close_today_one, code, day, cli, page_size): code
                        for code in all_codes}
                for i, fut in enumerate(as_completed(futs), 1):
                    code = futs[fut]
                    try:
                        r = fut.result()
                    except Exception as e:
                        r = {"row": None, "error": "%s: %s" % (type(e).__name__, e)}
                    if r.get("error"):
                        failed.append({"code": code, "error": r["error"]})
                    elif r.get("row"):
                        rows.append(r["row"])
                    else:
                        missing.append(_norm_code(code)[1])
                    if i % 500 == 0 or i == total:
                        logger.info("[eltdx] 收盘撮合拉取 %d/%d: 命中 %d, 缺失 %d, 失败 %d, %.1fs",
                                    i, total, len(rows), len(missing), len(failed),
                                    time.perf_counter() - t0)
        else:
            for i in range(0, total, batch_size):
                chunk = all_codes[i:i + batch_size]
                try:
                    batches = cli.trades.history_batch(
                        chunk, day, start=0, count=page_size,
                        batch_size=max(1, batch_size))
                    batches2 = cli.trades.history_batch(
                        chunk, day, start=page_size, count=page_size,
                        batch_size=max(1, batch_size))
                except Exception as e:
                    failed.extend({"code": c, "error": "%s: %s" % (type(e).__name__, e)}
                                  for c in chunk)
                    continue
                for full in chunk:
                    symbol = _norm_code(full)[1]
                    pages = (batches.get(full), batches2.get(full))
                    hit = None
                    for b in pages:
                        if b is None:
                            continue
                        for t in (to_jsonable(b).get("ticks") or []):
                            if t.get("time_minutes") == 900 and t.get("status_raw") != 8:
                                hit = t
                                break
                        if hit:
                            break
                    if not hit:
                        missing.append(symbol)
                        continue
                    rows.append(_close_row(hit, day, full, symbol))
                if (i + len(chunk)) % 500 == 0 or i + len(chunk) >= total:
                    logger.info("[eltdx] 收盘撮合拉取 %d/%d: 命中 %d, 缺失 %d, 失败 %d, %.1fs",
                                min(i + len(chunk), total), total, len(rows),
                                len(missing), len(failed), time.perf_counter() - t0)
    return {
        "closes": rows,
        "stats": {
            "day": day, "codes": total, "close_rows": len(rows),
            "missing": len(missing), "missing_sample": missing[:10],
            "failed": len(failed), "failed_sample": failed[:10],
            "elapsed_sec": round(time.perf_counter() - t0, 1),
        },
    }


_SERIES_COLS = ("trade_date", "symbol", "code", "phase", "time_label", "time_seconds",
                "price", "price_milli", "matched_volume", "unmatched_volume",
                "unmatched_signed_raw", "unmatched_direction_raw")
_SNAP_COLS = ("trade_date", "symbol", "code", "pre_close_price", "open_price",
              "open_volume", "open_amount", "open_change_pct", "match_price",
              "match_volume", "order_count", "status_raw", "side", "event_kind")
_SNAP_CLOSE_COLS = ("close_price", "close_price_milli", "close_volume", "close_amount",
                    "close_order_count", "close_status_raw", "close_side",
                    "close_event_kind", "close_price_delta_raw")
_SNAP_ALL_COLS = _SNAP_COLS + _SNAP_CLOSE_COLS


def _ensure_table(cur, name: str, cols: str, pk: str) -> None:
    cur.execute('CREATE TABLE IF NOT EXISTS "%s" (%s, PRIMARY KEY (%s))' % (name, cols, pk))
    cur.execute('CREATE INDEX IF NOT EXISTS "ix_%s_date" ON "%s" (trade_date)' % (name, name))


def _ensure_cols(cur, table: str, cols: Tuple[str, ...], defs: Dict[str, str]) -> None:
    """幂等加列（旧表升级用）：仅补缺失列，不动已有数据与主键。"""
    for c in cols:
        cur.execute('SELECT 1 FROM information_schema.columns '
                    'WHERE table_name=%s AND column_name=%s', (table, c))
        if not cur.fetchone():
            cur.execute('ALTER TABLE "%s" ADD COLUMN %s %s' % (table, c, defs[c]))


def _merged_snaps(snaps: List[Dict[str, Any]],
                  close_by_symbol: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 15:00 收盘撮合并入 09:25 快照行（同 symbol 一行两快照，close_* 前缀）。"""
    def _close_fields(cl: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "close_price": cl.get("close_price"),
            "close_price_milli": cl.get("close_price_milli"),
            "close_volume": cl.get("close_volume"),
            "close_amount": cl.get("close_amount"),
            "close_order_count": cl.get("order_count"),
            "close_status_raw": cl.get("status_raw"),
            "close_side": cl.get("side"),
            "close_event_kind": cl.get("event_kind"),
            "close_price_delta_raw": cl.get("price_delta_raw"),
        }

    out: List[Dict[str, Any]] = []
    seen = set()
    for s in snaps:
        row = dict(s)
        cl = close_by_symbol.get(str(s.get("symbol")))
        row.update(_close_fields(cl) if cl else {c: None for c in _SNAP_CLOSE_COLS})
        out.append(row)
        seen.add(str(s.get("symbol")))
    for symbol, cl in close_by_symbol.items():
        if symbol in seen:
            continue
        row = {c: cl.get(c) for c in ("trade_date", "symbol", "code")}
        row.update({c: None for c in _SNAP_COLS if c not in row})
        row.update(_close_fields(cl))
        out.append(row)
    return out


def _upsert(cur, table: str, cols: Tuple[str, ...], rows: List[Dict[str, Any]], pk: str) -> int:
    parts = pk.split(", ")
    update = ", ".join("%s = EXCLUDED.%s" % (c, c) for c in cols if c not in parts)
    sql = ('INSERT INTO "%s" (%s) VALUES %%s ON CONFLICT (%s) DO UPDATE SET %s'
           % (table, ", ".join(cols), pk, update))
    batch = _write_batch()
    n = 0
    for i in range(0, len(rows), batch):
        chunk = rows[i:i + batch]
        execute_values(cur, sql, [tuple(r.get(c) for c in cols) for r in chunk])
        n += len(chunk)
    return n


def save_all(data: Dict[str, Any], dry_run: bool = False,
             closes: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """UPSERT 落库（按年分表）。dry_run 只报数不写。closes 为 15:00 收盘撮合数据。"""
    day = data.get("stats", {}).get("day") or ""
    series = data.get("series") or []
    snaps = data.get("snapshots") or []
    close_rows = (closes or {}).get("closes") or []
    if not day:
        return {"error": "day 缺失"}
    if dry_run:
        return {"dry_run": True, "series": len(series), "snapshots": len(snaps),
                "closes": len(close_rows)}
    t_s = _year_table("auction_series", day)
    t_p = _year_table("auction_0925", day)
    close_by_symbol = {str(r.get("symbol")): r for r in close_rows}
    # 主站实测（2026-12-02 全量）：少数票同一 time_seconds 返回两帧快照
    # （如 601608 09:24:35 未匹配量 673/684），同批 INSERT 会触发 PG
    # ON CONFLICT 重复主键。按主键保序去重、保留末帧（数据更新），是清洗
    # 而非兜底：不丢点、不伪造，仅合并主站重帧。
    dedup: Dict[Tuple[str, str, Any], Dict[str, Any]] = {}
    for r in series:
        dedup[(str(r.get("trade_date")), str(r.get("symbol")), r.get("time_seconds"))] = r
    series = list(dedup.values())
    pool = get_pool()
    with pool.connection() as conn:
        with conn.cursor() as cur:
            _ensure_table(cur, t_s,
                          "trade_date DATE NOT NULL, symbol VARCHAR(10) NOT NULL, "
                          "code VARCHAR(12) NOT NULL, phase VARCHAR(8) NOT NULL, "
                          "time_label VARCHAR(8) NOT NULL, time_seconds INTEGER NOT NULL, "
                          "price DOUBLE PRECISION, price_milli INTEGER, "
                          "matched_volume DOUBLE PRECISION, unmatched_volume DOUBLE PRECISION, "
                          "unmatched_signed_raw INTEGER, unmatched_direction_raw INTEGER",
                          "trade_date, symbol, time_seconds")
            _ensure_table(cur, t_p,
                          "trade_date DATE NOT NULL, symbol VARCHAR(10) NOT NULL, "
                          "code VARCHAR(12) NOT NULL, pre_close_price DOUBLE PRECISION, "
                          "open_price DOUBLE PRECISION, open_volume DOUBLE PRECISION, "
                          "open_amount DOUBLE PRECISION, open_change_pct DOUBLE PRECISION, "
                          "match_price DOUBLE PRECISION, match_volume DOUBLE PRECISION, "
                          "order_count INTEGER, status_raw INTEGER, "
                          "side VARCHAR(16), event_kind VARCHAR(32)",
                          "trade_date, symbol")
            close_defs = {
                "close_price": "DOUBLE PRECISION", "close_price_milli": "INTEGER",
                "close_volume": "DOUBLE PRECISION", "close_amount": "DOUBLE PRECISION",
                "close_order_count": "INTEGER", "close_status_raw": "INTEGER",
                "close_side": "VARCHAR(16)", "close_event_kind": "VARCHAR(32)",
                "close_price_delta_raw": "INTEGER",
            }
            _ensure_cols(cur, t_p, _SNAP_CLOSE_COLS, close_defs)
            n_s = _upsert(cur, t_s, _SERIES_COLS, series, "trade_date, symbol, time_seconds")
            n_p = _upsert(cur, t_p, _SNAP_ALL_COLS, _merged_snaps(snaps, close_by_symbol),
                          "trade_date, symbol")
        conn.commit()
    return {"series_table": t_s, "series_rows": n_s,
            "snapshot_table": t_p, "snapshot_rows": n_p,
            "close_merged": len(close_by_symbol)}


def _query_snap_rows(day: str, codes: Optional[Iterable[str]],
                     cols: Tuple[str, ...]) -> List[Dict[str, Any]]:
    table = _year_table("auction_0925", day)
    pool = get_pool()
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT 1 FROM information_schema.tables WHERE table_name=%s', (table,))
            if not cur.fetchone():
                return []
            cur.execute('SELECT 1 FROM information_schema.columns '
                        'WHERE table_name=%s AND column_name=%s', (table, "close_price"))
            usable = cols if cur.fetchone() else tuple(c for c in cols if c in _SNAP_COLS)
            if codes:
                syms = [_norm_code(c)[1] for c in codes]
                cur.execute(
                    'SELECT %s FROM "%s" WHERE trade_date = %%s AND symbol = ANY(%%s) '
                    'ORDER BY symbol' % (", ".join(usable), table), (day, syms))
            else:
                cur.execute(
                    'SELECT %s FROM "%s" WHERE trade_date = %%s ORDER BY symbol'
                    % (", ".join(usable), table), (day,))
            return [dict(zip(usable, r)) for r in cur.fetchall()]


def query_snapshots(day: str, codes: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """只读：查某日撮合快照（09:25 开盘 + close_* 收盘，上层工具取数用，不写库）。"""
    return _query_snap_rows(day, codes, _SNAP_ALL_COLS)


def query_closes(day: str, codes: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """只读：查某日 15:00 正式收盘撮合（从撮合快照表 close_* 列映射，接口不变）。"""
    map_cols = ("trade_date", "symbol", "code",
                "close_price", "close_price_milli", "close_volume", "close_amount",
                "close_order_count", "close_status_raw", "close_side",
                "close_event_kind", "close_price_delta_raw")
    rows = _query_snap_rows(day, codes, map_cols)
    out: List[Dict[str, Any]] = []
    for r in rows:
        if r.get("close_price") is None:
            continue
        out.append({
            "trade_date": r.get("trade_date"), "symbol": r.get("symbol"), "code": r.get("code"),
            "close_price": r.get("close_price"), "close_price_milli": r.get("close_price_milli"),
            "close_volume": r.get("close_volume"), "close_amount": r.get("close_amount"),
            "order_count": r.get("close_order_count"), "status_raw": r.get("close_status_raw"),
            "side": r.get("close_side"), "event_kind": r.get("close_event_kind"),
            "price_delta_raw": r.get("close_price_delta_raw"),
        })
    return out


def query_series(day: str, codes: Optional[Iterable[str]] = None,
                 phase: str = "") -> List[Dict[str, Any]]:
    """只读：查某日竞价过程点（phase=open/tail 可过滤）。"""
    table = _year_table("auction_series", day)
    cols = ("trade_date", "symbol", "phase", "time_label", "time_seconds",
            "price", "matched_volume", "unmatched_volume",
            "unmatched_direction_raw")
    where = "trade_date = %s"
    args: List[Any] = [day]
    if codes:
        where += " AND symbol = ANY(%s)"
        args.append([_norm_code(c)[1] for c in codes])
    if phase in ("open", "tail"):
        where += " AND phase = %s"
        args.append(phase)
    pool = get_pool()
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT %s FROM "%s" WHERE %s ORDER BY symbol, time_seconds'
                        % (", ".join(cols), table, where), args)
            return [dict(zip(cols, r)) for r in cur.fetchall()]


def run(day: str = "", codes: Optional[Iterable[str]] = None,
        limit: Optional[int] = None, dry_run: bool = False,
        write: bool = True, close_only: bool = False,
        fetch_close: bool = True) -> Dict[str, Any]:
    """作业入口：拉取 → 落库 → 返回统计。day 缺省今天。close_only 只补 15:00 收盘。

    fetch_close=False 供开盘/尾盘中途（09:25/14:59 拍）跳过 15:00 撮合拉取——
    该时点逐笔流里尚无 15:00 tick，全量拉取纯耗主站。"""
    day = (day or datetime.now().strftime("%Y-%m-%d"))[:10]
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return {"error": "day 应为 YYYY-MM-DD: %s" % day}
    t0 = time.perf_counter()
    result: Dict[str, Any] = {}
    closes = None
    if fetch_close or close_only:
        try:
            closes = fetch_close_all(day, codes=codes, limit=limit)
            result["close_stats"] = closes["stats"]
        except Exception as e:
            result["close_error"] = "%s: %s" % (type(e).__name__, e)
            logger.error("[eltdx] 收盘撮合拉取失败: %s", e)
    if not close_only:
        data = fetch_all(day, codes=codes, limit=limit)
        result["stats"] = data["stats"]
    if write:
        try:
            if close_only:
                existing = query_snapshots(day, codes)
                result["saved"] = save_all({"stats": {"day": day}, "snapshots": existing},
                                           dry_run=dry_run, closes=closes)
            else:
                result["saved"] = save_all(data, dry_run=dry_run, closes=closes)
        except Exception as e:
            result["save_error"] = "%s: %s" % (type(e).__name__, e)
            logger.error("[eltdx] 落库失败: %s", e)
    result["elapsed_sec"] = round(time.perf_counter() - t0, 1)
    logger.info("[eltdx] 竞价作业完成: %s", result)
    return result


def _main(argv: List[str]) -> int:
    import argparse
    import json
    p = argparse.ArgumentParser(description="eltdx 全 A 集合竞价拉取落库")
    p.add_argument("--date", default="", help="交易日 YYYY-MM-DD，默认今天")
    p.add_argument("--codes", default="", help="逗号分隔代码（调试用），缺省全 A")
    p.add_argument("--limit", type=int, default=None, help="只拉前 N 只（调试用）")
    p.add_argument("--dry-run", action="store_true", help="只拉取不落库")
    p.add_argument("--no-write", action="store_true", help="只拉取落库外的统计")
    p.add_argument("--close-only", action="store_true", help="只补 15:00 收盘撮合（不重拉竞价）")
    p.add_argument("--no-close", action="store_true", help="跳过 15:00 收盘撮合拉取（开盘/尾盘中途用）")
    a = p.parse_args(argv)
    codes = [x.strip() for x in a.codes.split(",") if x.strip()] or None
    r = run(a.date, codes=codes, limit=a.limit,
            dry_run=a.dry_run, write=not a.no_write and not a.dry_run,
            close_only=a.close_only, fetch_close=not a.no_close)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    return 1 if r.get("error") or r.get("save_error") else 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
