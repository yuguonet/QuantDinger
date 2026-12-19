# -*- coding: utf-8 -*-
"""
fund_flow_api.py — 资金流**唯一出入口** (2026-09-29 收口)

覆盖三类对象 x 实时/日线:
  1. 大盘   market_fund_flow_realtime / market_fund_flow_history
  2. 个股   stock_fund_flow_realtime  / stock_fund_flow_history
  3. 行业/概念 sector_fund_flow_realtime / sector_fund_flow_history
             (board_type = industry | concept)

★ 取数源统一 (2026-09-29 用户裁定, 勿再混源):
  实时/盘中  一律由 **realtime_snapshot** 量价方向近似派生 (approx=True, 零外网)
  日线/历史  一律由 **kline_1m** 量价方向近似派生 (approx=True)
  板块       由 stock_basic_info 成分映射 + 上述个股净额聚合, 不再打东财/新浪板块接口
             按日落库走 backfill_sector_from_1m (scheduler 盘后调用, source='kline_1m')

口径 (不编造):
  net = Σ 符号(Δ价) x Δ量 x 价  (涨计流入 / 跌计流出 / 平 0)
  super/large/mid/small = None (快照/1m 拍不到单型分类, 不编造)
  source = realtime_snapshot | kline_1m
  approx = True

出入口纪律:
  - 业务/agent/auto **只 import 本模块** 取资金流, 勿直连 index.get_*_fund_flow /
    tape.get_fund_flow_* / fund_flow_local (后者仅作本模块内部实现细节);
  - market_data_api 的 market_flow / stock_flow* 为薄门面, 亦转发到本模块;
  - 历史表在 market DB (db_market / CNStock 池), 读写走 _pool()。

历史表:
  qd_fund_flow_market / qd_fund_flow_stock / qd_fund_flow_sector
  KEEP_DAYS_DEFAULT=1200 (约 3.3 年, 勿 30 天滚动清掉研究库)

用法
----
    from app.market_cn.fund_flow_api import (
        market_fund_flow_realtime, market_fund_flow_history,
        stock_fund_flow_realtime, stock_fund_flow_history,
        sector_fund_flow_realtime, sector_fund_flow_history,
    )
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from app.utils.logger import get_logger

logger = get_logger(__name__)

# 2026-09-27 30 -> 1200 (约 3.3 年): `qd_fund_flow_stock` 是本地分钟 K 线回填的
# 研究历史库(2024-01-23 起 ~570 个交易日), 原 30 天滚动裁剪会把它整体清空。
# 三张表统一用本值: 大盘/板块现有仅 5 / 48 行, 抬高无压力, 少一个常量少一处漏改。
KEEP_DAYS_DEFAULT = 1200
# 盘中派生节流: 全市场聚合 ~10s+, 勿每 60s 跑
INTRADAY_MIN_INTERVAL_SEC = 180
_LAST_INTRADAY_TS = 0.0
KEEP_DAYS_MIN = 5
# 读口 clamp 上限: 不抬高的话 days>30 仍会被静默截断(7 个读口共用本值)。
KEEP_DAYS_MAX = 1200

T_MARKET = "qd_fund_flow_market"
T_STOCK = "qd_fund_flow_stock"
T_SECTOR = "qd_fund_flow_sector"


# ================================================================
# 0. 表
# ================================================================

def _pool():
    from app.utils.db_market import get_market_db_manager
    mgr = get_market_db_manager()
    mgr.ensure_market_db("CNStock")
    return mgr._get_pool("CNStock")


def ensure_fund_flow_tables() -> None:
    """幂等建三张资金流历史表。"""
    with _pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {T_MARKET} (
                    trade_date  DATE PRIMARY KEY,
                    main_net    DOUBLE PRECISION,
                    super_net   DOUBLE PRECISION,
                    large_net   DOUBLE PRECISION,
                    mid_net     DOUBLE PRECISION,
                    small_net   DOUBLE PRECISION,
                    main_pct    DOUBLE PRECISION,
                    turnover    DOUBLE PRECISION,
                    inflow      DOUBLE PRECISION,
                    outflow     DOUBLE PRECISION,
                    source      TEXT,
                    raw         JSONB,
                    updated_at  TIMESTAMPTZ DEFAULT NOW()
                )""")
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {T_STOCK} (
                    trade_date  DATE NOT NULL,
                    code        VARCHAR(16) NOT NULL,
                    main_net    DOUBLE PRECISION,
                    super_net   DOUBLE PRECISION,
                    large_net   DOUBLE PRECISION,
                    mid_net     DOUBLE PRECISION,
                    small_net   DOUBLE PRECISION,
                    turnover    DOUBLE PRECISION,
                    source      TEXT,
                    approx      BOOLEAN DEFAULT FALSE,
                    updated_at  TIMESTAMPTZ DEFAULT NOW(),
                    PRIMARY KEY (trade_date, code)
                )""")
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {T_SECTOR} (
                    trade_date   DATE NOT NULL,
                    board_type   VARCHAR(16) NOT NULL,
                    code         VARCHAR(32) NOT NULL,
                    name         TEXT,
                    change_pct   DOUBLE PRECISION,
                    main_net     DOUBLE PRECISION,
                    main_pct     DOUBLE PRECISION,
                    in_net       DOUBLE PRECISION,
                    out_net      DOUBLE PRECISION,
                    turnover     DOUBLE PRECISION,
                    lead_stock   TEXT,
                    lead_pct     DOUBLE PRECISION,
                    source       TEXT,
                    updated_at   TIMESTAMPTZ DEFAULT NOW(),
                    PRIMARY KEY (trade_date, board_type, code)
                )""")
        conn.commit()
        try:
            with _pool().connection() as conn2:
                with conn2.cursor() as cur2:
                    cur2.execute(f"ALTER TABLE {T_MARKET} ADD COLUMN IF NOT EXISTS turnover DOUBLE PRECISION")
                    cur2.execute(f"ALTER TABLE {T_MARKET} ADD COLUMN IF NOT EXISTS inflow DOUBLE PRECISION")
                    cur2.execute(f"ALTER TABLE {T_MARKET} ADD COLUMN IF NOT EXISTS outflow DOUBLE PRECISION")
                    try:
                        # 2026-09-26 由按年分表改为单表
                        cur2.execute(
                            f"CREATE INDEX IF NOT EXISTS idx_rtsnapshot_sym_time "
                            f'ON realtime_snapshot (symbol, time)')
                    except Exception:
                        pass
                conn2.commit()
        except Exception:
            pass


def _clamp_days(days: int) -> int:
    try:
        d = int(days)
    except Exception:
        d = KEEP_DAYS_DEFAULT
    return max(KEEP_DAYS_MIN, min(KEEP_DAYS_MAX, d))


# ================================================================
# 0.5 统一取数源 (2026-09-29)
#   实时 <- realtime_snapshot ; 日线 <- kline_1m
#   板块 <- stock_basic_info 成分 x 上述个股净额
# ================================================================

_sector_maps_cache = {"ts": 0.0, "industry": {}, "concept": {}}
_SECTOR_MAPS_TTL = 300


def _sector_maps(board_type: str = "industry", force: bool = False) -> Dict[str, set]:
    """{板块名: {stock_code, ...}} 来自 stock_basic_info.industry/concepts。

    industry/concepts 可为多值逗号分隔 —— 一票可属多板块。
    """
    import time as _time
    board_type = (board_type or "industry").lower()
    if board_type not in ("industry", "concept"):
        board_type = "industry"
    now = _time.time()
    if (not force and _sector_maps_cache[board_type]
            and now - _sector_maps_cache["ts"] < _SECTOR_MAPS_TTL):
        return _sector_maps_cache[board_type]
    industry_map: Dict[str, set] = {}
    concept_map: Dict[str, set] = {}
    try:
        with _pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT symbol, industry, concepts FROM stock_basic_info "
                    "WHERE status = 'active'")
                for sym, industry, concepts in cur.fetchall():
                    sym = str(sym or "").strip()
                    if not sym:
                        continue
                    for ind in str(industry or "").split(","):
                        ind = ind.strip()
                        if ind:
                            industry_map.setdefault(ind, set()).add(sym)
                    for c in str(concepts or "").split(","):
                        c = c.strip()
                        if c:
                            concept_map.setdefault(c, set()).add(sym)
    except Exception as e:
        logger.warning("[fund_flow_api] 板块成分映射失败: %s", e)
        return {}
    _sector_maps_cache.update(ts=now, industry=industry_map, concept=concept_map)
    return industry_map if board_type == "industry" else concept_map


# 单日全市场 snapshot 个股净额：行业/概念两次聚合用的是**同一份**全市场结果，
# 旧实现各算一次（实测单次 ~6.5s，白花一半）。它是「日 + 库内快照」的纯只读派生，
# 按日做短 TTL 记忆：60s 内的复用不改变结论（盘中快照本身约每分钟才更新一拍），
# 且同一轮里行业/概念的口径因此严格同源。空结果不缓存，避免把源故障固化一整个 TTL。
_SNAP_NETS_TTL_S = float(os.getenv("QD_FLOW_SNAP_NETS_TTL", "60") or 0)
_SNAP_NETS_MAX = 2
_SNAP_NETS_CACHE: Dict[str, Any] = {}
_SNAP_NETS_LOCK = threading.Lock()


def _stock_nets_from_snapshot(date: Optional[str] = None) -> Dict[str, Dict[str, float]]:
    """单日全市场 snapshot 量价方向净额 -> {code: {net, turnover}}（按日短 TTL 记忆）。

    缓存只影响「同一份快照被重复聚合」的场景；跨日/跨 TTL 一律重算，
    不把旧快照当日快照用（那是口径错，不是性能优化）。
    """
    day = str(date or datetime.now().strftime("%Y-%m-%d"))[:10]
    if _SNAP_NETS_TTL_S > 0:
        with _SNAP_NETS_LOCK:
            hit = _SNAP_NETS_CACHE.get(day)
        if hit and time.time() - hit[0] <= _SNAP_NETS_TTL_S:
            return hit[1]
    sql = (
        "WITH t AS ("
        "  SELECT symbol, \"last\", volume,"
        "         lag(volume) OVER (PARTITION BY symbol ORDER BY time) AS pvol,"
        "         lag(\"last\") OVER (PARTITION BY symbol ORDER BY time) AS plast"
        "  FROM realtime_snapshot WHERE time::date=%s"
        "    AND symbol NOT LIKE '688%%'"
        "    AND symbol NOT LIKE '8%%'"
        "    AND symbol NOT LIKE '4%%'"
        "    AND symbol NOT LIKE '92%%'"
        "), s AS ("
        "  SELECT symbol,"
        "         sum(CASE WHEN \"last\" > plast THEN (volume-pvol)*\"last\""
        "                  WHEN \"last\" < plast THEN -(volume-pvol)*\"last\""
        "                  ELSE 0 END) AS net,"
        "         sum((volume-pvol)*\"last\") AS turnover"
        "  FROM t WHERE pvol IS NOT NULL AND volume > pvol AND plast IS NOT NULL"
        "  GROUP BY symbol"
        ") SELECT symbol, net, turnover FROM s WHERE turnover < 200000000000"
    )
    out: Dict[str, Dict[str, float]] = {}
    try:
        with _pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (str(day)[:10],))
                for sym, net, to in cur.fetchall():
                    if not sym:
                        continue
                    out[str(sym)] = {"net": float(net or 0), "turnover": float(to or 0)}
    except Exception as e:
        logger.warning("[fund_flow_api] snapshot 个股净额失败(%s): %s", day, e)
    if _SNAP_NETS_TTL_S > 0 and out:
        with _SNAP_NETS_LOCK:
            _SNAP_NETS_CACHE[day] = (time.time(), out)
            while len(_SNAP_NETS_CACHE) > _SNAP_NETS_MAX:
                _SNAP_NETS_CACHE.pop(next(iter(_SNAP_NETS_CACHE)))
    return out


def _stock_nets_from_kline1m_day(day: str) -> Dict[str, Dict[str, float]]:
    """单日全市场 1m 量价方向净额 -> {code: {net, turnover}}。"""
    rows = _stock_flows_from_1m_day(day)
    return {str(code): {"net": float(net), "turnover": float(amt)}
            for code, net, amt in rows}


def _kline1m_days(n: int, as_of: Optional[str] = None) -> List[str]:
    """kline_1m 最近 n 个交易日 (升序)。"""
    n = max(1, int(n or 1))
    year = datetime.now().year
    table = _kline_1m_year_table(year)
    sql = (f"SELECT DISTINCT time::date FROM {table} WHERE time::date <= %s "
           f"ORDER BY 1 DESC LIMIT %s")
    try:
        with _pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (str(as_of or datetime.now().strftime("%Y-%m-%d"))[:10], n))
                days = [str(r[0])[:10] for r in cur.fetchall()]
        return list(reversed(days))
    except Exception as e:
        logger.warning("[fund_flow_api] 1m 日期列表失败: %s", e)
        return []


def _aggregate_sector(board_type: str,
                      day_nets: List[tuple]) -> List[Dict[str, Any]]:
    """day_nets = [(date, {code: {net, turnover}, ...}), ...] -> 板块行。"""
    members = _sector_maps(board_type)
    if not members:
        return []
    code_to_sectors: Dict[str, list] = {}
    for name, codes in members.items():
        for c in codes:
            code_to_sectors.setdefault(str(c), []).append(name)
    out: List[Dict[str, Any]] = []
    for day, nets in day_nets:
        acc = {name: {"net": 0.0, "turnover": 0.0, "n": 0} for name in members}
        for code, v in (nets or {}).items():
            for name in code_to_sectors.get(str(code), ()):
                a = acc[name]
                a["net"] += float(v.get("net") or 0)
                a["turnover"] += float(v.get("turnover") or 0)
                a["n"] += 1
        for name, a in acc.items():
            if a["n"] <= 0:
                continue
            net, to = a["net"], a["turnover"]
            pct = (net / to * 100.0) if to > 0 else 0.0
            out.append({
                "trade_date": day,
                "board_type": board_type,
                "code": name,
                "name": name,
                "change_pct": None,
                "main_net": round(net, 2),
                "main_pct": round(pct, 2),
                "in_net": round(max(net, 0.0), 2),
                "out_net": round(max(-net, 0.0), 2),
                "turnover": round(to, 2),
                "lead_stock": "",
                "lead_pct": None,
                "source": "",
                "approx": True,
                "nsym": a["n"],
            })
    return out



def _prune(cur, table: str, keep_days: int, extra_where: str = "",
           extra_params: tuple = ()) -> int:
    cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    cur.execute(f"DELETE FROM {table} WHERE trade_date < %s{extra_where}",
                (cutoff,) + tuple(extra_params))
    return cur.rowcount


# ================================================================
# 1. 大盘
# ================================================================

def market_fund_flow_realtime(force: bool = False) -> Dict[str, Any]:
    """大盘实时资金流 — **realtime_snapshot** 量价方向近似 (2026-09-29 收口)。

    Returns:
        {trade_date, main_net, super_net, large_net, mid_net, small_net,
         main_pct, inflow, outflow, turnover, direction, source, approx}
        失败时 {source:"none", error}
    """
    day = datetime.now().strftime("%Y-%m-%d")
    nets = _stock_nets_from_snapshot(day)
    if not nets:
        return {"source": "none", "error": "empty snapshot",
                "trade_date": day, "approx": True}
    net = sum(v["net"] for v in nets.values())
    to = sum(v["turnover"] for v in nets.values())
    inflow = sum(v["net"] for v in nets.values() if v["net"] > 0)
    outflow = sum(-v["net"] for v in nets.values() if v["net"] < 0)
    pct = (net / to * 100.0) if to > 0 else 0.0
    return {
        "trade_date": day,
        "main_net": round(net, 2),
        "super_net": None, "large_net": None,
        "mid_net": None, "small_net": None,
        "main_pct": round(pct, 2),
        "inflow": round(inflow, 2), "outflow": round(outflow, 2),
        "turnover": round(to, 2),
        "inflow_yi": round(inflow / 1e8, 2), "outflow_yi": round(outflow / 1e8, 2),
        "net_yi": round(net / 1e8, 2), "turnover_yi": round(to / 1e8, 2),
        "net_pct": round(pct, 2),
        "direction": "inflow" if net > 0 else ("outflow" if net < 0 else "flat"),
        "source": "realtime_snapshot", "approx": True,
        "nsym": len(nets),
    }


def market_fund_flow_history(days: int = 30, as_of: Optional[str] = None,
                             prefer_db: bool = True) -> List[Dict[str, Any]]:
    """大盘历史日线 — **kline_1m** 量价方向近似 (2026-09-29 收口, 不再混源)。

    Args:
        days: 5~1200
        as_of: 截止日 YYYY-MM-DD (含)
        prefer_db: True=库优先; False=强制由 kline_1m 重算后写库再读
    """
    days = _clamp_days(days)
    ensure_fund_flow_tables()
    if prefer_db:
        rows = _load_market_db(days, as_of)
        if rows:
            return rows
    rows = _market_from_kline1m(days, as_of)
    if rows:
        upsert_market(rows)
    return _load_market_db(days, as_of) or rows


def _fetch_market_daily(days: int) -> List[Dict[str, Any]]:
    from app.market_cn.index import get_market_fund_flow_daily
    try:
        raw = get_market_fund_flow_daily(days=days, force=True) or []
    except Exception as e:
        logger.warning("[fund_flow_api] 大盘日线远端失败: %s", e)
        return []
    out = []
    for r in raw:
        out.append({
            "trade_date": str(r.get("date") or "")[:10],
            "main_net": _f(r.get("main_net")),
            "super_net": _f(r.get("super_net")),
            "large_net": _f(r.get("large_net")),
            "mid_net": _f(r.get("mid_net")),
            "small_net": _f(r.get("small_net")),
            "main_pct": _f(r.get("main_pct")),
            "source": "eastmoney",
        })
    return [r for r in out if r["trade_date"]]


def _incomplete_kline1m(row: Dict[str, Any]) -> bool:
    """写入闸门第二道：带 coverage 且明确 complete=False 的 kline_1m 行禁止落库。

    只拦「行自带 coverage 且标记不全」的；DB 读回的行没有 coverage（未知），放行，
    避免误伤历史回填/远端行。第一道在 _market_from_kline1m/_stock_from_kline1m。
    """
    return (str(row.get("source") or "") == "kline_1m"
            and isinstance(row.get("coverage"), dict)
            and row["coverage"].get("complete") is False)


def upsert_market(rows: List[Dict[str, Any]]) -> int:
    if not rows:
        return 0
    ensure_fund_flow_tables()
    n = 0
    with _pool().connection() as conn:
        with conn.cursor() as cur:
            for r in rows:
                if _incomplete_kline1m(r):
                    logger.warning("[fund_flow_api] %s 覆盖不全，upsert_market 跳过落库",
                                   r.get("trade_date"))
                    continue
                cur.execute(
                    f"""INSERT INTO {T_MARKET}
                        (trade_date, main_net, super_net, large_net, mid_net,
                         small_net, main_pct, turnover, inflow, outflow, source, updated_at)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, NOW())
                        ON CONFLICT (trade_date) DO UPDATE SET
                          main_net=EXCLUDED.main_net, super_net=EXCLUDED.super_net,
                          large_net=EXCLUDED.large_net, mid_net=EXCLUDED.mid_net,
                          small_net=EXCLUDED.small_net, main_pct=EXCLUDED.main_pct, turnover=EXCLUDED.turnover,
                          inflow=EXCLUDED.inflow, outflow=EXCLUDED.outflow,
                          source=EXCLUDED.source, updated_at=NOW()""",
                    (r["trade_date"], r.get("main_net"), r.get("super_net"),
                     r.get("large_net"), r.get("mid_net"), r.get("small_net"),
                     r.get("main_pct"),
                     r.get("turnover"), r.get("inflow"), r.get("outflow"),
                     r.get("source")),
                )
                n += 1
            _prune(cur, T_MARKET, KEEP_DAYS_DEFAULT)
        conn.commit()
    return n


def _market_freshness(hist: List[Dict[str, Any]], days: int,
                      as_of: Optional[str] = None) -> Dict[str, Any]:
    """大盘历史行相对「取数目标日」的新鲜度（读侧标注，不改写历史行）。

    目标日唯一口径是 trading_calendar.current_data_day()：交易日 09:15 后取今日，
    否则上一交易日。不能用 is_in_quote_session（午休会静默退回昨日），也不能用
    last_finish_trading_day（盘中会退回昨日）；显式 as_of 用于历史回测场景。

    易误解点：stale=True 在盘中属正常状态（今日全天值要等收盘后落库），不代表
    数据错误；它约束的是「不得把库里末行方向当作目标日方向」。日历不可用时
    freshness=unknown 并带 error，不猜一个目标日。
    """
    out: Dict[str, Any] = {
        "target_day": None, "last_trade_date": None, "stale": None,
        "lag_trading_days": None, "missing_dates": [], "freshness": "unknown",
    }
    try:
        from app.utils.trading_calendar import current_data_day, trade_date_range
        target = str(as_of)[:10] if as_of else current_data_day()
    except Exception as e:
        logger.warning("[fund_flow_api] 交易日历不可用, 新鲜度判为 unknown: %s", e)
        out["error"] = f"trading_calendar unavailable: {type(e).__name__}"
        return out
    out["target_day"] = target
    if not hist:
        return out
    last = str(hist[-1].get("trade_date") or "")[:10]
    out["last_trade_date"] = last
    if not last:
        return out
    have = {str(r.get("trade_date") or "")[:10] for r in hist}
    try:
        start = (datetime.strptime(target, "%Y-%m-%d")
                 - timedelta(days=max(days, 5) * 3)).strftime("%Y-%m-%d")
        window = trade_date_range(start, target)[-max(days, 5):]
        out["missing_dates"] = [d for d in window if d not in have]
        out["lag_trading_days"] = max(0, len(trade_date_range(last, target)) - 1)
    except Exception as e:
        logger.warning("[fund_flow_api] 交易日区间计算失败: %s", e)
        out["error"] = f"trade_date_range failed: {type(e).__name__}"
        return out
    stale = last < target
    out["stale"] = stale
    out["freshness"] = "stale" if stale else "fresh"
    return out


def market_flow_summary(days: int = 5, as_of: Optional[str] = None) -> Dict[str, Any]:
    """大盘资金方向摘要 —— **只关心流入/流出**, 不区分主力/全量。

    Returns:
        {trade_date, direction, net_yi, turnover_yi, pct, history:[...], note}
        另附新鲜度：{target_day, last_trade_date, stale, lag_trading_days,
        missing_dates, freshness}。freshness=stale 时末行不是目标日，方向不可
        当作目标日方向；freshness=unknown 时目标日未知，同样不可外推。
    """
    hist = market_fund_flow_history(days=days, as_of=as_of)
    if not hist:
        return {"direction": "unknown", "history": [],
                "note": "no data (snapshot/remote empty)",
                **_market_freshness(hist, days, as_of)}
    last = hist[-1]
    net = _f(last.get("main_net")) or 0.0
    to = _f(last.get("turnover_yi"))
    if to is None:
        to = abs(_f(last.get("main_net")) or 0)  # 远端日线可能无 turnover
    direction = last.get("direction") or (
        "inflow" if net > 0 else ("outflow" if net < 0 else "flat"))
    # 近 N 日方向序列 (便于判断是否持续流出)
    seq = [r.get("direction") or ("inflow" if (r.get("main_net") or 0) > 0 else
           ("outflow" if (r.get("main_net") or 0) < 0 else "flat"))
           for r in hist]
    def _yi(x):
        x = _f(x)
        return None if x is None else round(x / 1e8, 2)

    # 兼容: 库里 turn/inflow/outflow 可能是元; hist 项也可能已带 *_yi
    inflow_yi = last.get("inflow_yi")
    if inflow_yi is None and _f(last.get("inflow")) is not None:
        inflow_yi = _yi(last.get("inflow"))
    outflow_yi = last.get("outflow_yi")
    if outflow_yi is None and _f(last.get("outflow")) is not None:
        outflow_yi = _yi(last.get("outflow"))
    return {
        "trade_date": last.get("trade_date"),
        "direction": direction,
        "inflow_yi": inflow_yi,
        "outflow_yi": outflow_yi,
        "net_yi": last.get("net_yi") if last.get("net_yi") is not None
                  else round(net / 1e8, 2),
        "turnover_yi": last.get("turnover_yi"),
        "net_pct": last.get("net_pct") if last.get("net_pct") is not None
                   else last.get("main_pct"),
        "pct": last.get("main_pct"),
        "direction_seq": seq,
        "history": hist,
        "note": last.get("note") or "量价方向近似: 流入/流出/净额/净占比, 非主力单型",
        **_market_freshness(hist, days, as_of),
    }


def _load_market_db(days: int, as_of: Optional[str]) -> List[Dict[str, Any]]:
    sql = (f"SELECT trade_date, main_net, super_net, large_net, mid_net, small_net, "
           f"main_pct, source, turnover, inflow, outflow FROM {T_MARKET} WHERE 1=1")
    args: list = []
    if as_of:
        sql += " AND trade_date <= %s"
        args.append(str(as_of)[:10])
    sql += " ORDER BY trade_date DESC LIMIT %s"
    args.append(days)
    with _pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(args))
            rows = cur.fetchall()
    out = []
    for r in rows:
        to = _f(r[8])
        inflow = _f(r[9])
        outflow = _f(r[10])
        net = _f(r[1]) or 0.0
        out.append({
            "trade_date": str(r[0])[:10], "main_net": net,
            "super_net": _f(r[2]), "large_net": _f(r[3]), "mid_net": _f(r[4]),
            "small_net": _f(r[5]), "main_pct": _f(r[6]), "source": r[7],
            "turnover": to, "inflow": inflow, "outflow": outflow,
            "turnover_yi": round(to / 1e8, 2) if to else None,
            "inflow_yi": round(inflow / 1e8, 2) if inflow else None,
            "outflow_yi": round(outflow / 1e8, 2) if outflow else None,
            "net_yi": round(net / 1e8, 2),
            "net_pct": _f(r[6]),
            "direction": ("inflow" if net > 0 else ("outflow" if net < 0 else "flat")),
        })
    return list(reversed(out))


# ================================================================
# 2. 个股
# ================================================================

def stock_fund_flow_realtime(code: str, date: Optional[str] = None,
                             prefer: str = "snapshot") -> Dict[str, Any]:
    """个股实时/当日资金流 — **realtime_snapshot** 量价方向近似 (2026-09-29 收口)。

    prefer 参数保留兼容, 只有 snapshot 一条腿 (远端通道已从出入口摘除)。
    """
    code = (code or "").strip()
    if not code:
        return {"code": "", "error": "empty code"}
    try:
        from app.market_cn.fund_flow_local import get_fund_flow_from_snapshot
        d = get_fund_flow_from_snapshot(code, date=date)
        if d and d.get("points", 0) > 0:
            d["scope"] = "stock"
            d["source"] = "realtime_snapshot"
            d["approx"] = True
            d["trade_date"] = (date or datetime.now().strftime("%Y-%m-%d"))
            return d
    except Exception as e:
        logger.warning("[fund_flow_api] snapshot 资金流失败(%s): %s", code, e)
    return {"code": code, "error": "empty snapshot", "approx": True, "source": "realtime_snapshot",
            "trade_date": date or datetime.now().strftime("%Y-%m-%d")}


def stock_fund_flow_history(code: str, days: int = 30,
                            prefer_db: bool = True) -> List[Dict[str, Any]]:
    """个股历史日线 — **kline_1m** 量价方向近似 (2026-09-29 收口, 不再混源)。"""
    code = (code or "").strip()
    days = _clamp_days(days)
    ensure_fund_flow_tables()
    if prefer_db:
        rows = _load_stock_db(code, days)
        if rows:
            return rows
    rows = _stock_from_kline1m(code, days)
    if rows:
        upsert_stock(rows)
    return _load_stock_db(code, days) or rows


def _fetch_stock_daily(code: str, days: int) -> List[Dict[str, Any]]:
    """CLI 同步用：取个股日线资金流（现由 tape 走本地 kline_1m 派生）。"""
    from app.market_cn.tape import get_fund_flow_daily
    try:
        d = get_fund_flow_daily(code, days=days) or {}
    except Exception as e:
        logger.warning("[fund_flow_api] 个股日线取数失败(%s): %s", code, e)
        return []
    items = d.get("data") or d.get("rows") or d.get("list") or []
    if isinstance(items, dict):
        items = items.get("data") or []
    src = d.get("source") or "kline_1m"
    out = []
    for r in items:
        if not isinstance(r, dict):
            continue
        out.append({
            "trade_date": str(r.get("date") or r.get("trade_date") or "")[:10],
            "code": code,
            "main_net": _f(r.get("main_net")),
            "super_net": _f(r.get("super_net")),
            "large_net": _f(r.get("large_net")),
            "mid_net": _f(r.get("mid_net")),
            "small_net": _f(r.get("small_net")),
            # turnover 必须带上：缺它则落库后在 _load_stock_db 里永远算不出占比
            "turnover": _f(r.get("turnover")),
            "source": src,
            "approx": src != "eastmoney",
        })
    return [r for r in out if r["trade_date"]]


def upsert_stock(rows: List[Dict[str, Any]]) -> int:
    if not rows:
        return 0
    ensure_fund_flow_tables()
    n = 0
    with _pool().connection() as conn:
        with conn.cursor() as cur:
            for r in rows:
                if not r.get("code") or not r.get("trade_date"):
                    continue
                if _incomplete_kline1m(r):
                    logger.warning("[fund_flow_api] %s %s 覆盖不全，upsert_stock 跳过落库",
                                   r.get("code"), r.get("trade_date"))
                    continue
                cur.execute(
                    f"""INSERT INTO {T_STOCK}
                        (trade_date, code, main_net, super_net, large_net,
                         mid_net, small_net, turnover, source, approx, updated_at)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, NOW())
                        ON CONFLICT (trade_date, code) DO UPDATE SET
                          main_net=EXCLUDED.main_net, super_net=EXCLUDED.super_net,
                          large_net=EXCLUDED.large_net, mid_net=EXCLUDED.mid_net,
                          small_net=EXCLUDED.small_net,
                          -- ⚠ 快照来源的行不带 turnover, 直接 EXCLUDED 会把回填值刷成 NULL
                          turnover=COALESCE(EXCLUDED.turnover, {T_STOCK}.turnover),
                          source=EXCLUDED.source,
                          approx=EXCLUDED.approx, updated_at=NOW()""",
                    (r["trade_date"], r["code"], r.get("main_net"), r.get("super_net"),
                     r.get("large_net"), r.get("mid_net"), r.get("small_net"),
                     r.get("turnover"), r.get("source"), bool(r.get("approx"))),
                )
                n += 1
            _prune(cur, T_STOCK, KEEP_DAYS_DEFAULT)
        conn.commit()
    return n


# ================================================================
# 2'. 日度落库: 由 kline_1m 派生 (2026-09-27 用户裁定)
# ================================================================
# 背景: `kline_15m` 已被判定作废(复权口径/日内高低价/覆盖三处与日线不符),
# `kline_1m` 成为唯一可用分钟源。已有能力都做不了「全市场日度落库」:
#   - `_flow_from_1m_day()`    全市场**汇总**, 返回单个 dict(市场级);
#   - `_stock_from_kline1m()`  逐票派生, N 次查询, 5221 票不可行。
# 本段补「单日全市场批量聚合 -> upsert」+ 最近 N 日缺失自愈,
# 由 scheduler 每日调用, 长期攒出可判定的样本量(1m 现有仅 ~110 交易日)。
MIN_SYMBOLS_PER_DAY_STORE = 3000   # 当日覆盖票数低于此值 => 源未就绪, 不落库

# ── 写入闸门（2026-12-11 根因修复）──────────────────────────────────────────
# 背景: 2026-12-01 17:11 写入时当日 1m 只回填了约 13 分钟，`_flow_from_1m_day`
#   按残缺数据算出 turnover=882 亿（正常 ~1.3 万亿）并**永久留库**（写入即定稿，
#   之后再无重算）。个股侧早有覆盖率闸门（MIN_SYMBOLS_PER_DAY_STORE），大盘侧漏了。
# 判据（写入前判，不达标即拒绝落库，宁缺勿脏）:
#   ① 末日 bar 必须到收盘前 LAST_BAR_MIN_HM（14:57），否则视为未回填完；
#   ② 大盘: 覆盖票数 ≥ MIN_SYMBOLS_PER_DAY_STORE；个股: 当日 bar 数 ≥ MIN_STOCK_BARS_1M。
# 拒绝后该日无完整行：快照兜底会写 source=snapshot_approx 的盘中/全天行（口径不同
#   但 turnover 完整），刷新记录 leave missing_dates 可见，不会被误当完整日。
LAST_BAR_MIN_HM = "14:57"
MIN_STOCK_BARS_1M = 180            # 个股当日 1m 最少 bar 数（正常 240，留 60 根容错）


def _kline_1m_day_ready(day: str,
                        min_symbols: int = MIN_SYMBOLS_PER_DAY_STORE) -> Dict[str, Any]:
    """轻量覆盖度判定（只查 max(time) + 覆盖票数），供批量落库前闸门复用。

    用于「已经自己聚合过、没有走 _flow_from_1m_day」的写入路径：
    upsert_stock_day_from_1m / backfill_sector_from_1m。判据与 _flow_from_1m_day
    的 coverage 同源（末日 bar ≥ 14:57 ∧ 覆盖票数 ≥ 阈值）。
    """
    day_s = str(day)[:10]
    year = int(day_s[:4])
    table = _kline_1m_year_table(year)
    try:
        with _pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT max(time), count(DISTINCT symbol) FROM {table} "
                    f"WHERE time >= %s::timestamp AND time < %s::timestamp + interval '1 day'",
                    (day_s, day_s))
                mx, nsym = cur.fetchone()
    except Exception as e:
        logger.warning("[fund_flow_api] %s 1m 覆盖度查询失败: %s", day_s, e)
        return {"complete": False, "nsym": 0, "last_bar": None, "error": str(e)}
    last_bar = str(mx)[:16] if mx else None
    complete = bool(last_bar and last_bar >= f"{day_s} {LAST_BAR_MIN_HM}"
                    and int(nsym or 0) >= int(min_symbols))
    return {"complete": complete, "nsym": int(nsym or 0), "last_bar": last_bar}


def _stock_flows_from_1m_day(day: str) -> list:
    """单日全市场 1m 派生个股资金流 -> [(code, main_net, turnover), ...]。

    ★ 口径与 `_flow_from_1m_day` **完全一致**(同一 SQL 的个体化版本):
        ref = 前一根 close (首根用 open)
        net = Σ(volume*close) 按 close vs ref 取符号
        amt = Σ(volume*close)
      清洗同样剔除 688*/8*/4*/92* 与 amt >= 2000 亿。
    ⚠ psycopg2 参数化里 LIKE 字面量的 % 必须写成 %%。
    """
    table = _kline_1m_year_table(int(str(day)[:4]))
    sql = (
        "WITH t AS ("
        "  SELECT symbol, open, close, volume,"
        "         lag(close) OVER (PARTITION BY symbol ORDER BY time) AS pc"
        f"  FROM {table} WHERE time::date = %s"
        "    AND symbol NOT LIKE '688%%' AND symbol NOT LIKE '8%%'"
        "    AND symbol NOT LIKE '4%%' AND symbol NOT LIKE '92%%'"
        "), s AS ("
        # ⚠ ref 必须取 pc(前一根 close)。写成 close 会让 239/240 根 bar 落入
        #   ELSE 0 分支 => 全天净额只由开盘首根决定(线上 _flow_from_1m_day 原有此 bug)。
        "  SELECT symbol, CASE WHEN pc IS NOT NULL THEN pc ELSE open END AS ref,"
        "         close, volume FROM t WHERE volume > 0 AND close > 0"
        "), p AS ("
        "  SELECT symbol,"
        "         sum(CASE WHEN close > ref THEN volume * close"
        "                  WHEN close < ref THEN -(volume * close)"
        "                  ELSE 0 END) AS net,"
        "         sum(volume * close) AS amt"
        "  FROM s GROUP BY symbol"
        ") SELECT symbol, net, amt FROM p WHERE amt > 0 AND amt < 200000000000"
    )
    try:
        with _pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (str(day)[:10],))
                return [(r[0], float(r[1]), float(r[2])) for r in cur.fetchall()]
    except Exception as e:
        logger.warning("[fund_flow_api] 1m 个股批量聚合失败(%s): %s", day, e)
        return []


def upsert_stock_day_from_1m(day: str) -> int:
    """把某交易日全市场 1m 派生资金流落库(幂等 UPSERT)。返回写入行数。

    ⚠ 不复用 `upsert_stock()`: 它是**逐行** execute(5221 票 => 5221 次往返),
      这里走 `execute_values` 批量。字段语义保持一致(含 turnover 的 COALESCE 保护,
      否则快照来源的行会把回填值刷成 NULL)。
    ⚠ 不做 `_prune`: 现网 `KEEP_DAYS_DEFAULT=1200`(约 3.3 年) 远大于本段数据跨度,
      且落库只补最近几天, 无裁剪必要 —— 少一次全表 DELETE。
    """
    import psycopg2.extras as _pgx
    day = str(day)[:10]
    rows = _stock_flows_from_1m_day(day)
    if len(rows) < MIN_SYMBOLS_PER_DAY_STORE:
        logger.warning("[fund_flow_api] %s 覆盖票数 %d < %d => 跳过落库(源未就绪)",
                       day, len(rows), MIN_SYMBOLS_PER_DAY_STORE)
        return 0
    # 写入闸门（2026-12-11）：票数够但 1m 只到半日（如只回填到 10:00）同样不落库
    cov = _kline_1m_day_ready(day)
    if not cov.get("complete"):
        logger.warning("[fund_flow_api] %s 1m 覆盖不全(last_bar=%s, nsym=%s) => 跳过落库",
                       day, cov.get("last_bar"), cov.get("nsym"))
        return 0
    ensure_fund_flow_tables()
    payload = [(day, code, net, amt, "kline_1m", True) for code, net, amt in rows]
    with _pool().connection() as conn:
        with conn.cursor() as cur:
            _pgx.execute_values(
                cur,
                f"""INSERT INTO {T_STOCK}
                    (trade_date, code, main_net, turnover, source, approx, updated_at)
                    VALUES %s
                    ON CONFLICT (trade_date, code) DO UPDATE SET
                      main_net=EXCLUDED.main_net,
                      turnover=COALESCE(EXCLUDED.turnover, {T_STOCK}.turnover),
                      source=EXCLUDED.source, approx=EXCLUDED.approx, updated_at=NOW()""",
                payload, page_size=2000, template="(%s,%s,%s,%s,%s,%s,NOW())")
        conn.commit()
    return len(payload)


def backfill_stock_from_1m(days: int = 7) -> Dict[str, Any]:
    """最近 N 个交易日「缺失或残缺」的 1m 资金流落库(每日调度调用, 自愈)。

    判据: 该日在 1m 源里有数据, 但库里 `source='kline_1m'` 的行数 < 阈值
          => 视为未落库/残缺(如盘中只落了一半), 重算覆盖。
    自愈性: 任一天失败或漏跑, 只要还在最近 N 天内, 下次调度自动补上。
    """
    days = max(1, min(int(days), 60))
    year = datetime.now().year
    today = datetime.now().strftime("%Y-%m-%d")
    try:
        with _pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT DISTINCT time::date FROM {_kline_1m_year_table(year)} "
                    f"WHERE time::date <= %s ORDER BY 1 DESC LIMIT %s",
                    (today, days))
                src_days = [str(r[0])[:10] for r in cur.fetchall()]
                have = {}
                if src_days:
                    cur.execute(
                        f"SELECT trade_date, COUNT(*) FROM {T_STOCK} "
                        f"WHERE trade_date IN %s AND coalesce(source, '') = 'kline_1m' "
                        f"GROUP BY 1", (tuple(src_days),))
                    have = {str(r[0])[:10]: int(r[1]) for r in cur.fetchall()}
    except Exception as e:
        logger.warning("[fund_flow_api] 落库候选日查询失败: %s", e)
        return {"error": repr(e)[:160]}

    todo = [d for d in src_days if have.get(d, 0) < MIN_SYMBOLS_PER_DAY_STORE]
    written = []
    for d in todo:
        written.append({"day": d, "rows": upsert_stock_day_from_1m(d)})
    logger.info("[fund_flow_api] 1m 日度落库: 候选 %d 天, 需补 %d 天, 写入 %s",
                len(src_days), len(todo), written)
    return {"source_days": src_days, "todo": todo, "written": written}


def backfill_market_from_1m(days: int = 7) -> Dict[str, Any]:
    """最近 N 个交易日 qd_fund_flow_market 缺日补齐与末日定稿（每日调度，自愈）。

    为什么末日恒重算：盘中 update_intraday_fund_flow 每 180s 把「截至当时」的
    累计净额写进当日行，而本表没有 until 列可区分半截与全天。只补缺日会把
    14:5x 的半截值永久固化成当日收盘值。

    口径：一律 _flow_from_1m_day（kline_1m 量价方向净额），不接 _fetch_market_daily
    （东财主力净额），遵守本模块头注「勿再混源」。源侧无该日 1m 数据则跳过，
    下次调度仍在窗口内时自动补上。
    """
    days = max(1, min(int(days), 60))
    year = datetime.now().year
    today = datetime.now().strftime("%Y-%m-%d")
    try:
        with _pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT DISTINCT time::date FROM {_kline_1m_year_table(year)} "
                    f"WHERE time::date <= %s ORDER BY 1 DESC LIMIT %s",
                    (today, days))
                src_days = sorted(str(r[0])[:10] for r in cur.fetchall())
                have = set()
                if src_days:
                    cur.execute(
                        f"SELECT trade_date FROM {T_MARKET} WHERE trade_date IN %s",
                        (tuple(src_days),))
                    have = {str(r[0])[:10] for r in cur.fetchall()}
    except Exception as e:
        logger.warning("[fund_flow_api] 大盘落库候选日查询失败: %s", e)
        return {"error": repr(e)[:160]}
    if not src_days:
        return {"source_days": [], "todo": [], "written": []}
    todo = [d for d in src_days if d not in have or d == src_days[-1]]
    written = []
    for d in todo:
        row = _flow_from_1m_day(d)
        if row:
            written.append({"day": d, "rows": upsert_market([row])})
    logger.info("[fund_flow_api] 大盘 1m 日度落库: 候选 %d 天, 需补 %d 天, 写入 %s",
                len(src_days), len(todo), written)
    return {"source_days": src_days, "todo": todo, "written": written}


def backfill_sector_from_1m(days: int = 7,
                            board_types: Optional[List[str]] = None) -> Dict[str, Any]:
    """最近 N 个交易日板块资金流按 1m 同源落库（每日调度调用，自愈）。

    口径与大盘/个股盘后定稿一致：_stock_flows_from_1m_day -> _aggregate_sector
    -> upsert_sector，source='kline_1m'；成分取 stock_basic_info 当前快照。
    判据与 backfill_stock_from_1m 同型：源侧覆盖票数不足则跳过（半截 1m
    不固化），缺日与末日在窗口内自动补。一个交易日只算一次全市场个股净额，
    供 industry / concept 两种成分映射复用。
    """
    days = max(1, min(int(days), 60))
    bts = sorted({str(b).strip().lower() for b in (board_types or ["industry", "concept"])
                  if str(b).strip().lower() in ("industry", "concept")})
    if not bts:
        return {"source_days": [], "todo": [], "written": []}
    src_days = _recent_1m_days(days=days)
    if not src_days:
        return {"source_days": [], "todo": [], "written": []}
    last_day = src_days[-1]
    try:
        with _pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT trade_date, board_type, COUNT(*) FROM {T_SECTOR} "
                    f"WHERE trade_date IN %s AND coalesce(source, '') = 'kline_1m' "
                    f"GROUP BY 1, 2", (tuple(src_days),))
                have = {(str(r[0])[:10], str(r[1])): int(r[2]) for r in cur.fetchall()}
    except Exception as e:
        logger.warning("[fund_flow_api] 板块落库候选日查询失败: %s", e)
        return {"error": repr(e)[:160]}
    todo = [(d, bt) for d in src_days for bt in bts
            if (d, bt) not in have or d == last_day]
    written: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for day in src_days:
        need = [bt for bt in bts if (day, bt) not in have or day == last_day]
        if not need:
            continue
        nets = _stock_nets_from_kline1m_day(day)
        if len(nets) < MIN_SYMBOLS_PER_DAY_STORE:
            logger.warning("[fund_flow_api] 板块 %s 覆盖票数 %d < %d => 跳过落库(源未就绪)",
                           day, len(nets), MIN_SYMBOLS_PER_DAY_STORE)
            skipped.append({"day": day, "nsym": len(nets)})
            continue
        cov = _kline_1m_day_ready(day)
        if not cov.get("complete"):
            logger.warning("[fund_flow_api] 板块 %s 1m 覆盖不全(last_bar=%s) => 跳过落库",
                           day, cov.get("last_bar"))
            skipped.append({"day": day, "nsym": len(nets),
                            "last_bar": cov.get("last_bar")})
            continue
        for bt in need:
            rows = _aggregate_sector(bt, [(day, nets)])
            for r in rows:
                r["source"] = "kline_1m"
            written.append({"day": day, "board_type": bt, "rows": upsert_sector(rows)})
    logger.info("[fund_flow_api] 板块 1m 日度落库: 候选 %d 天, 需补 %d 项, 写入 %s, 跳过 %s",
                len(src_days), len(todo), written, skipped)
    return {"source_days": src_days, "todo": todo, "written": written, "skipped": skipped}


def _load_stock_db(code: str, days: int) -> List[Dict[str, Any]]:
    with _pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT trade_date, main_net, super_net, large_net, mid_net, "
                f"small_net, turnover, source, approx FROM {T_STOCK} "
                # ⚠ 2026-09-27: `kline_15m` 源已被用户判定作废（复权口径/日内高低价/覆盖
                #   三处与日线不符），其 188 万行已改标记为 `kline_15m_void` 保留备查。
                #   读口必须排除，否则作废数据会照旧被返回（本函数原本不按 source 过滤）。
                f"WHERE code=%s AND coalesce(source, '') <> 'kline_15m_void' "
                f"ORDER BY trade_date DESC LIMIT %s",
                (code, days))
            rows = cur.fetchall()
    out = []
    for r in rows:
        main_net, turnover = _f(r[1]), _f(r[6])
        out.append({
            "trade_date": str(r[0])[:10], "code": code,
            "main_net": main_net, "super_net": _f(r[2]), "large_net": _f(r[3]),
            "mid_net": _f(r[4]), "small_net": _f(r[5]), "turnover": turnover,
            "main_pct": _pct(main_net, turnover),
            "source": r[7], "approx": bool(r[8]),
        })
    return list(reversed(out))


# ================================================================
# 3. 行业 / 概念
# ================================================================

def sector_fund_flow_realtime(board_type: str = "industry",
                              indicator: str = "今日") -> List[Dict[str, Any]]:
    """行业/概念板块实时资金流 — **realtime_snapshot 成分聚合** (2026-09-29 收口)。

    board_type: industry | concept
    indicator: 今日 / 3日 / 5日 / 10日 (对最近 N 个有 snapshot 的交易日求和)
    """
    board_type = (board_type or "industry").lower()
    if board_type not in ("industry", "concept"):
        board_type = "industry"
    n_map = {"今日": 1, "3日": 3, "5日": 5, "10日": 10}
    n = n_map.get(indicator or "今日", 1)
    dts = list(reversed(_snap_days(n)))
    if not dts:
        return []
    day_nets = [(d, _stock_nets_from_snapshot(d)) for d in dts]
    rows = _aggregate_sector(board_type, day_nets)
    # 2026-12-12 修正：多周期（3/5/10日）必须按板块**累计**成一行，而不是逐日分块
    #   （原实现 day_nets 直接产行 ⇒ indicator=5日 返回 5×板块数 行，与 docstring「求和」不符）。
    if n > 1:
        agg: Dict[str, Dict[str, Any]] = {}
        last_day = dts[-1] if dts else None
        for r in rows:
            k = str(r.get("name") or "")
            if not k:
                continue
            if k not in agg:
                a = dict(r)
                a["trade_date"] = last_day
                agg[k] = a
            else:
                a = agg[k]
                for f in ("main_net", "in_net", "out_net", "turnover"):
                    a[f] = round(float(a.get(f) or 0) + float(r.get(f) or 0), 2)
                a["nsym"] = max(int(a.get("nsym") or 0), int(r.get("nsym") or 0))
        for a in agg.values():
            to = float(a.get("turnover") or 0)
            a["main_pct"] = round(float(a.get("main_net") or 0) / to * 100, 2) if to > 0 else 0.0
        rows = list(agg.values())
    for r in rows:
        r["source"] = "realtime_snapshot"
        r["indicator"] = indicator
    rows.sort(key=lambda x: -(x.get("main_net") or 0))
    return rows


def upsert_sector(rows: List[Dict[str, Any]]) -> int:
    """写板块资金流派生表（同主键 ON CONFLICT DO UPDATE：后写覆盖）。

    2026-12-12 用户裁定：**盘中实时近似 → 盘后 1m 定稿覆盖** 是正确顺序
    （实时快照本就不精确；盘后 backfill_sector_from_1m 以 kline_1m 重算覆盖，
    source 随之变为 kline_1m，表里最终留下的是定稿值）。
    """
    if not rows:
        return 0
    ensure_fund_flow_tables()
    n = 0
    with _pool().connection() as conn:
        with conn.cursor() as cur:
            for r in rows:
                if not r.get("code"):
                    continue
                cur.execute(
                    f"""INSERT INTO {T_SECTOR}
                        (trade_date, board_type, code, name, change_pct,
                         main_net, main_pct, in_net, out_net, turnover,
                         lead_stock, lead_pct, source, updated_at)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, NOW())
                        ON CONFLICT (trade_date, board_type, code) DO UPDATE SET
                          name=EXCLUDED.name, change_pct=EXCLUDED.change_pct,
                          main_net=EXCLUDED.main_net, main_pct=EXCLUDED.main_pct,
                          in_net=EXCLUDED.in_net, out_net=EXCLUDED.out_net,
                          turnover=EXCLUDED.turnover, lead_stock=EXCLUDED.lead_stock,
                          lead_pct=EXCLUDED.lead_pct, source=EXCLUDED.source,
                          updated_at=NOW()""",
                    (r.get("trade_date"), r.get("board_type") or "industry",
                     r.get("code"), r.get("name"), r.get("change_pct"),
                     r.get("main_net"), r.get("main_pct"), r.get("in_net"),
                     r.get("out_net"), r.get("turnover"), r.get("lead_stock"),
                     r.get("lead_pct"), r.get("source")),
                )
                n += 1
            _prune(cur, T_SECTOR, KEEP_DAYS_DEFAULT)
        conn.commit()
    return n


def sector_fund_flow_history(board_type: str = "industry", days: int = 30,
                             top_n: int = 0,
                             prefer_db: bool = True) -> List[Dict[str, Any]]:
    """行业/概念历史日线 — **kline_1m 成分聚合** (2026-09-29 收口, 不再快照累积/远端)。

    返回按 trade_date 升序的板块行; top_n>0 时每个交易日只留 main_net 前 N。
    """
    board_type = (board_type or "industry").lower()
    if board_type not in ("industry", "concept"):
        board_type = "industry"
    days = _clamp_days(days)
    ensure_fund_flow_tables()
    dts = _kline1m_days(days)
    if not dts:
        return []
    day_nets = [(d, _stock_nets_from_kline1m_day(d)) for d in dts]
    rows = _aggregate_sector(board_type, day_nets)
    for r in rows:
        r["source"] = "kline_1m"
    if top_n and top_n > 0:
        by_date: Dict[str, List] = {}
        for r in rows:
            by_date.setdefault(r["trade_date"], []).append(r)
        rows = []
        for d in sorted(by_date):
            rows.extend(sorted(by_date[d], key=lambda x: -(x.get("main_net") or 0))[:top_n])
    return sorted(rows, key=lambda x: (x["trade_date"], -(x.get("main_net") or 0)))


def sync_fund_flow_history(days: int = 30,
                           codes: Optional[List[str]] = None,
                           board_types: Optional[List[str]] = None,
                           with_sector_today: bool = True) -> Dict[str, Any]:
    """取数 + 入库 + 裁剪。可被 scheduler / CLI 调用。

    Args:
        days: 5~30
        codes: 个股列表 (空则不同步个股)
        board_types: ["industry","concept"]; 空则不刷板块
        with_sector_today: True 时若 board_types 非空则把板块资金流落库。
            参数名沿用历史，实际覆盖窗口由 QD_SECTOR_SYNC_INDICATOR 指定
            （默认 10日 = realtime_snapshot 保留 QD_SNAPSHOT_KEEP_TDAYS 个交易日），使 qd_fund_flow_sector
            留下按日序列而不是只有当日一行。只写本地 snapshot 派生口径，不打远端。

    Returns:
        {"days", "market", "stock", "sector", "pruned_note"}
    """
    days = _clamp_days(days)
    ensure_fund_flow_tables()
    summary = {"days": days, "market": 0, "stock": 0, "sector": 0}

    # 大盘
    mrows = _fetch_market_daily(days)
    if mrows:
        summary["market"] = upsert_market(mrows)

    # 个股
    codes = list(codes or [])
    scount = 0
    for c in codes:
        rows = _fetch_stock_daily(c, days)
        if rows:
            scount += upsert_stock(rows)
    summary["stock"] = scount

    # 板块 (历史靠快照; 今日拉一遍)
    btypes = list(board_types or [])
    qcount = 0
    if with_sector_today and btypes:
        indicator = os.getenv("QD_SECTOR_SYNC_INDICATOR", "") or "10日"
        for bt in btypes:
            rows = sector_fund_flow_realtime(board_type=bt, indicator=indicator)
            qcount += upsert_sector(rows)
    summary["sector"] = qcount
    summary["pruned_note"] = f"history keep last {days} days (5~30)"
    return summary



# ================================================================
# 5. Snapshot 回退 (EM 远端不可用时, realtime_snapshot 近似日汇总)
# ================================================================

def _snap_days(limit: int) -> List[str]:
    """snapshot 表最近 N 个日期 (降序)。"""
    try:
        with _pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT DISTINCT time::date FROM realtime_snapshot "
                    f"ORDER BY 1 DESC LIMIT %s", (limit,))
                return [str(r[0])[:10] for r in cur.fetchall()]
    except Exception as e:
        logger.warning("[fund_flow_api] snapshot 日期列表失败: %s", e)
        return []


def _market_from_snapshot(days: int, as_of: Optional[str] = None) -> List[Dict[str, Any]]:
    """全市场按日净流向 (量价方向近似, **方向优先**, 不做主力分类)。

    清洗 (2026-09-26, 对齐 Sina 量级):
      - 剔除 688* (科创板 volume 脏数据, 会把成交额放大百倍);
      - 剔除北交所/老三板 8*/4*/92* (非沪深两市, 与 Sina 口径不一致);
      - 成交额 sanity: 单票当日 turnover > 2000 亿 → 丢弃 (脏量)。
    输出含 net_yi / turnover_yi (亿元) 与 direction (inflow|outflow|flat)。
    """
    days = _clamp_days(days)
    dts = _snap_days(days)
    if as_of:
        dts = [d for d in dts if d <= str(as_of)[:10]]
    out = []
    # 2026-09-26 由按年分表改为单表 realtime_snapshot
    sql = (
        "WITH t AS ("
        "  SELECT symbol, time, \"last\", volume,"
        "         lag(volume) OVER (PARTITION BY symbol ORDER BY time) AS pvol,"
        "         lag(\"last\") OVER (PARTITION BY symbol ORDER BY time) AS plast"
        f"  FROM realtime_snapshot WHERE time::date=%s"
        "    AND symbol NOT LIKE '688%%'"          # 脏 volume
        "    AND symbol NOT LIKE '8%%'"
        "    AND symbol NOT LIKE '4%%'"
        "    AND symbol NOT LIKE '92%%'"
        "), s AS ("
        "  SELECT symbol,"
        "         sum(CASE WHEN \"last\" > plast THEN (volume-pvol)*\"last\""
        "                  WHEN \"last\" < plast THEN -(volume-pvol)*\"last\""
        "                  ELSE 0 END) AS net,"
        "         sum((volume-pvol)*\"last\") AS turnover"
        "  FROM t WHERE pvol IS NOT NULL AND volume > pvol AND plast IS NOT NULL"
        "  GROUP BY symbol"
        ") SELECT coalesce(sum(net),0), coalesce(sum(turnover),0), count(*),"
        "         coalesce(sum(CASE WHEN net > 0 THEN net ELSE 0 END),0),"
        "         coalesce(sum(CASE WHEN net < 0 THEN -net ELSE 0 END),0) FROM s"
        " WHERE turnover < 200000000000"           # 2000 亿 sanity
    )
    try:
        with _pool().connection() as conn:
            with conn.cursor() as cur:
                for d in dts:
                    cur.execute(sql, (d,))
                    net, turnover, nsym, inflow, outflow = cur.fetchone()
                    net = float(net or 0)
                    turnover = float(turnover or 0)
                    inflow = float(inflow or 0)
                    outflow = float(outflow or 0)
                    pct = (net / turnover * 100.0) if turnover > 0 else 0.0
                    if net > 0:
                        direction = "inflow"
                    elif net < 0:
                        direction = "outflow"
                    else:
                        direction = "flat"
                    out.append({
                        "trade_date": d,
                        "main_net": round(net, 2),
                        "super_net": None, "large_net": None,
                        "mid_net": None, "small_net": None,
                        "main_pct": round(pct, 2),
                        "inflow_yi": round(inflow / 1e8, 2),
                        "outflow_yi": round(outflow / 1e8, 2),
                        "net_yi": round(net / 1e8, 2),
                        "turnover_yi": round(turnover / 1e8, 2),
                        "net_pct": round(pct, 2),
                        "turnover": round(turnover, 2),
                        "inflow": round(inflow, 2),
                        "outflow": round(outflow, 2),
                        "direction": direction,
                        "source": "snapshot_approx",
                        "approx": True,
                        "note": f"量价方向近似(非主力分类) nsym={nsym}; 已剔688/北交所/脏量",
                    })
    except Exception as e:
        logger.warning("[fund_flow_api] 大盘 snapshot 汇总失败: %s", e)
    return out


def _stock_from_snapshot(code: str, days: int) -> List[Dict[str, Any]]:
    """个股按日 snapshot 近似 (fund_flow_local 同口径)。"""
    from app.market_cn.fund_flow_local import get_fund_flow_from_snapshot
    out = []
    for d in _snap_days(days):
        try:
            r = get_fund_flow_from_snapshot(code, date=d)
        except Exception:
            continue
        if not r or not r.get("points"):
            continue
        out.append({
            "trade_date": d, "code": code,
            "main_net": float(r.get("total_main_net") or 0),
            "super_net": None, "large_net": None,
            "mid_net": None, "small_net": None,
            "source": "snapshot_approx", "approx": True,
        })
    return out


# ================================================================
# helpers
# ================================================================





# ================================================================
# 7. 1m OHLCV 资金流 (2026-09-26: 日度/历史主源, 优先于 realtime_snapshot)
# ================================================================
# 口径: 额 ≈ volume * close; 方向 = sign(close - prev_close) (首根用 close vs open)。
# volume 为分钟成交量(股)。已剔 688*/北交所脏样本与极端成交额。
# kline_1m 多为**盘后回填** —— 盘中当日可能尚无 1m, 由 snapshot 派生兜底。

def _kline_1m_year_table(year: int) -> str:
    return f"kline_1m_{year}"


def _flow_from_1m_day(day: str, code: Optional[str] = None,
                      until: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """单日 1m OHLCV → 流入/流出/净额/净占比。code=None 全市场。

    until="HH:MM" 时只累计该时刻前（同刻口径，大盘校准层用；返回 dict 带 until 键）。
    时间谓词用范围（可走 time 索引）；`time::date =` 写法不可 sargable，勿改回。
    """
    year = int(str(day)[:4])
    table = _kline_1m_year_table(year)
    day_s = str(day)[:10]
    where = "time >= %s::timestamp AND time < %s::timestamp + interval '1 day'"
    args: list = [day_s, day_s]
    if until:
        where += " AND time <= %s::timestamp"
        args.append(f"{day_s} {str(until)[:5]}")
    if code:
        where += " AND symbol = %s"
        args.append(code)
    else:
        # 清洗: 与 snapshot 同口径
        # psycopg2: 参数化查询里 LIKE 字面量 % 必须写成 %%
        where += (" AND symbol NOT LIKE '688%%'"
                  " AND symbol NOT LIKE '8%%'"
                  " AND symbol NOT LIKE '4%%'"
                  " AND symbol NOT LIKE '92%%'")
    sql = (
        "WITH t AS ("
        "  SELECT symbol, time, open, close, volume,"
        "         lag(close) OVER (PARTITION BY symbol ORDER BY time) AS pc,"
        # 覆盖度（2026-12-11 写入闸门）：末日 bar + 总 bar 数，随同一次扫描取出
        "         max(time) OVER () AS mx, count(*) OVER () AS nb"
        f"  FROM {table} WHERE {where}"
        "), s AS ("
        "  SELECT symbol,"
        # ⚠ 2026-09-27 修复: 原为 `THEN close`, 与 `close > ref` 恒等价 =>
        #   实测 240 根 bar 中 239 根落入 ELSE 0, 全天净额只由开盘首根决定。
        #   正确的 ref 是**前一根 close**(pc), 首根才用 open。
        "         CASE WHEN pc IS NOT NULL THEN pc ELSE open END AS ref,"
        "         close, volume, mx, nb"
        "  FROM t"
        "), d AS ("
        "  SELECT symbol,"
        "         CASE WHEN close > ref THEN volume * close"
        "              WHEN close < ref THEN -(volume * close)"
        "              ELSE 0 END AS net,"
        "         volume * close AS amt, mx, nb"
        "  FROM s WHERE volume > 0 AND close > 0"
        "), p AS ("
        "  SELECT symbol, sum(net) AS net, sum(amt) AS amt,"
        "         max(mx) AS mx, max(nb) AS nb FROM d GROUP BY symbol"
        ") SELECT coalesce(sum(net),0), coalesce(sum(amt),0), count(*),"
        "        coalesce(sum(CASE WHEN net>0 THEN net ELSE 0 END),0),"
        "        coalesce(sum(CASE WHEN net<0 THEN -net ELSE 0 END),0),"
        "        max(mx), max(nb) "
        " FROM p WHERE amt < 200000000000"
    )
    try:
        with _pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(args))
                net, amt, nsym, inflow, outflow, mx, nb = cur.fetchone()
    except Exception as e:
        logger.warning("[fund_flow_api] 1m 资金流失败(%s): %s", day, e)
        return None
    net = float(net or 0)
    amt = float(amt or 0)
    inflow = float(inflow or 0)
    outflow = float(outflow or 0)
    pct = _pct(net, amt)
    direction = "inflow" if net > 0 else ("outflow" if net < 0 else "flat")
    # 写入闸门：完整日 = 末日 bar 到 14:57 且覆盖达标（口径见文件头 LAST_BAR_MIN_HM 段）
    last_bar = str(mx)[:16] if mx is not None else None
    last_ok = bool(last_bar) and last_bar >= f"{day_s} {LAST_BAR_MIN_HM}"
    if code:
        complete = last_ok and int(nb or 0) >= MIN_STOCK_BARS_1M
    else:
        complete = last_ok and int(nsym or 0) >= MIN_SYMBOLS_PER_DAY_STORE
    coverage = {"nsym": int(nsym or 0), "nbars": int(nb or 0),
                "last_bar": last_bar, "complete": bool(complete)}
    out = {
        "trade_date": str(day)[:10],
        "main_net": round(net, 2),
        "super_net": None, "large_net": None, "mid_net": None, "small_net": None,
        "main_pct": pct,
        "net_pct": pct,
        "inflow": round(inflow, 2), "outflow": round(outflow, 2),
        "turnover": round(amt, 2),
        "inflow_yi": round(inflow / 1e8, 2),
        "outflow_yi": round(outflow / 1e8, 2),
        "net_yi": round(net / 1e8, 2),
        "turnover_yi": round(amt / 1e8, 2),
        "direction": direction,
        "source": "kline_1m",
        "approx": True,
        "until": (str(until)[:5] if until else None),
        "coverage": coverage,
        "note": f"1m OHLCV 量价方向近似 nsym={nsym} (非主力单型)",
    }
    return out


def _recent_1m_days(code: Optional[str] = None, days: int = 30) -> List[str]:
    """最近 N 个有 1m 数据的交易日（升序）。当年表不足时回退上一年表。"""
    days = _clamp_days(days)
    now = datetime.now()
    cutoff = (now - timedelta(days=days * 3)).strftime("%Y-%m-%d")
    upper = now.strftime("%Y-%m-%d")
    year = now.year
    kept: List[str] = []
    try:
        with _pool().connection() as conn:
            with conn.cursor() as cur:
                for yt in (year, year - 1):
                    want = days - len(kept)
                    if want <= 0:
                        break
                    table = _kline_1m_year_table(yt)
                    cur.execute("SELECT to_regclass(%s)", (table,))
                    if cur.fetchone()[0] is None:
                        continue
                    if code:
                        cur.execute(
                            f"SELECT DISTINCT time::date FROM {table} "
                            f"WHERE symbol=%s AND time::date BETWEEN %s AND %s "
                            f"ORDER BY 1 DESC LIMIT %s",
                            (code, cutoff, upper, want))
                    else:
                        cur.execute(
                            f"SELECT DISTINCT time::date FROM {table} "
                            f"WHERE time::date BETWEEN %s AND %s "
                            f"ORDER BY 1 DESC LIMIT %s",
                            (cutoff, upper, want))
                    kept.extend(str(r[0])[:10] for r in cur.fetchall())
    except Exception as e:
        logger.warning("[fund_flow_api] 1m 日期列表失败(%s): %s", code or "market", e)
        return []
    return sorted(set(kept))[-days:]


def _market_from_kline1m(days: int, as_of: Optional[str] = None) -> List[Dict[str, Any]]:
    """最近 N 个交易日 (从 kline_1m)。**覆盖不全的日拒绝返回**（写入闸门）。"""
    dts = _recent_1m_days(days=days)
    if as_of:
        dts = [d for d in dts if d <= str(as_of)[:10]]
    rows = []
    for d in dts:
        r = _flow_from_1m_day(d)
        if not r:
            continue
        cov = r.get("coverage") or {}
        if cov.get("complete") is False:
            # 2026-12-11 根因修复：1m 未回填完时算出的行不得以完整日身份落库
            logger.warning(
                "[fund_flow_api] %s 1m 覆盖不全(nsym=%s, last_bar=%s, turnover=%.2f亿)，"
                "拒绝作为日线落库", d, cov.get("nsym"), cov.get("last_bar"),
                float(r.get("turnover_yi") or 0))
            continue
        rows.append(r)
    return rows


def _stock_from_kline1m(code: str, days: int) -> List[Dict[str, Any]]:
    """个股最近 N 日 1m 资金流（覆盖不全的日同样拒绝，口径同大盘）。"""
    out = []
    for d in _recent_1m_days(code=code, days=days):
        r = _flow_from_1m_day(d, code=code)
        if not r:
            continue
        cov = r.get("coverage") or {}
        if cov.get("complete") is False:
            logger.warning(
                "[fund_flow_api] %s %s 1m 覆盖不全(bars=%s, last_bar=%s)，拒绝落库",
                code, d, cov.get("nbars"), cov.get("last_bar"))
            continue
        out.append({
            "trade_date": r["trade_date"], "code": code,
            "main_net": r["main_net"],
            "super_net": None, "large_net": None,
            "mid_net": None, "small_net": None,
            "main_pct": r["main_pct"], "net_pct": r["net_pct"],
            "inflow": r["inflow"], "outflow": r["outflow"],
            "turnover": r["turnover"],
            "inflow_yi": r["inflow_yi"], "outflow_yi": r["outflow_yi"],
            "net_yi": r["net_yi"], "turnover_yi": r["turnover_yi"],
            "direction": r["direction"],
            "source": "kline_1m", "approx": True,
        })
    return out



# ================================================================
# 6. 盘中跟拍 (snapshot 采集后调用) / 收盘定稿
# ================================================================

def update_intraday_fund_flow(codes: Optional[List[str]] = None) -> Dict[str, Any]:
    """**每拍 snapshot 之后**刷新「今日」资金流行 (幂等 UPSERT)。

    设计 (2026-09-26 用户裁定):
      - 不另开分时落库任务 —— 快照已是 60s 原始序列, 资金流是它的派生视图;
      - 每次全量重算当日 (清洗 688/北交所/脏量), 写 qd_fund_flow_market 一行;
      - codes 非空时顺带刷新这些票的今日个股行 (默认只刷大盘, 控制成本)。
      - 任何异常只打日志, **绝不拖垮 snapshot 采集**。

    Returns:
        {"ok", "trade_date", "direction", "net_yi", "net_pct", "elapsed"}
    """
    import time as _time
    t0 = _time.time()
    global _LAST_INTRADAY_TS
    if (_time.time() - _LAST_INTRADAY_TS) < INTRADAY_MIN_INTERVAL_SEC and not codes:
        return {"ok": True, "skipped": True,
                "reason": f"throttle {INTRADAY_MIN_INTERVAL_SEC}s",
                "elapsed": 0.0}
    day = datetime.now().strftime("%Y-%m-%d")
    try:
        # ⚠ 按「当日精确匹配」取行，不能用 `if not rows` 兜底 (2026-11-24 修):
        #   _clamp_days(1) 被夹到下限 KEEP_DAYS_MIN=5 天，历史 1m 非空 ⇒ rows 恒非空，
        #   snapshot 兜底永不触发；且 _market_from_kline1m 返回**升序**，rows[0] 是窗口内
        #   最旧的一天 ⇒ 盘中每拍都在重写 7 天前的行，今日行永远不落库。
        #   正确语义: 今日无 1m(盘中常态，1m 盘后才回填) 就退到 snapshot 派生的今日行。
        row = next((r for r in _market_from_kline1m(1, as_of=day)
                    if r.get("trade_date") == day), None)
        if row is None:
            row = next((r for r in _market_from_snapshot(1, as_of=day)
                        if r.get("trade_date") == day), None)
        if row:
            upsert_market([row])
            _LAST_INTRADAY_TS = _time.time()
            if codes:
                srows = []
                for c in codes:
                    srows.extend(_stock_from_snapshot(c, 1))
                if srows:
                    upsert_stock(srows)
            return {
                "ok": True,
                "trade_date": row.get("trade_date"),
                "direction": row.get("direction"),
                "net_yi": row.get("net_yi"),
                "net_pct": row.get("net_pct"),
                "elapsed": round(_time.time() - t0, 2),
            }
        return {"ok": False, "trade_date": day, "error": "no snapshot today"}
    except Exception as e:
        logger.warning("[fund_flow_api] 盘中资金流刷新失败: %s", e)
        return {"ok": False, "error": str(e)}


def finalize_fund_flow_day(codes: Optional[List[str]] = None,
                           board_types: Optional[List[str]] = None) -> Dict[str, Any]:
    """收盘后定稿: 今日行重算 + 板块快照入库 + 5~30 日裁剪 + 可选远端补历史。"""
    ensure_fund_flow_tables()
    r1 = update_intraday_fund_flow(codes=codes)
    n_sec = 0
    for bt in (board_types or []):
        try:
            n_sec += upsert_sector(sector_fund_flow_realtime(board_type=bt, indicator="今日"))
        except Exception as e:
            logger.warning("[fund_flow_api] 板块定稿失败(%s): %s", bt, e)
    # 可选: 远端日线补历史 (失败忽略, snapshot 已够近几日)
    n_mkt = 0
    try:
        mrows = _fetch_market_daily(KEEP_DAYS_DEFAULT)
        if mrows:
            n_mkt = upsert_market(mrows)
    except Exception as e:
        logger.warning("[fund_flow_api] 远端大盘日线补写失败: %s", e)
    return {"intraday": r1, "sector_rows": n_sec, "market_rows": n_mkt}



def _f(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except Exception:
        return None


def _pct(net, amt) -> Optional[float]:
    """净额占成交额百分比（%）。amt 缺失或为 0 → None（缺数据不回落 0）。"""
    if net is None or not amt:
        return None
    return round(float(net) / float(amt) * 100.0, 2)


# ================================================================
# CLI
# ================================================================
if __name__ == "__main__":
    import json
    import sys

    def _load_env():
        try:
            from dotenv import load_dotenv
            import os as _os
            for _p in (_os.path.join(_os.getcwd(), ".env"),
                       _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(
                           _os.path.abspath(__file__)))), ".env")):
                if _os.path.isfile(_p):
                    load_dotenv(_p, override=False)
                    break
        except Exception:
            pass

    _load_env()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    if cmd == "market":
        days = int(sys.argv[2]) if len(sys.argv) > 2 else 10
        print(json.dumps(market_fund_flow_history(days=days), ensure_ascii=False, indent=2, default=str))
    elif cmd == "stock":
        code = sys.argv[2] if len(sys.argv) > 2 else "600519"
        days = int(sys.argv[3]) if len(sys.argv) > 3 else 10
        print(json.dumps(stock_fund_flow_history(code, days=days), ensure_ascii=False, indent=2, default=str))
    elif cmd == "sector":
        bt = sys.argv[2] if len(sys.argv) > 2 else "industry"
        rows = sector_fund_flow_realtime(board_type=bt, indicator="今日")
        print(json.dumps(rows[:15], ensure_ascii=False, indent=2, default=str))
    elif cmd == "sector_1m":
        days = int(sys.argv[2]) if len(sys.argv) > 2 else 7
        bts = (sys.argv[3].split(",") if len(sys.argv) > 3 and sys.argv[3]
               else ["industry", "concept"])
        print(json.dumps(backfill_sector_from_1m(days=days, board_types=bts),
                         ensure_ascii=False, indent=2))
    elif cmd == "rt":
        print(json.dumps({"market": market_fund_flow_realtime()}, ensure_ascii=False, indent=2, default=str))
    elif cmd == "sync":
        days = int(sys.argv[2]) if len(sys.argv) > 2 else 30
        codes = sys.argv[3].split(",") if len(sys.argv) > 3 and sys.argv[3] else []
        bts = (sys.argv[4].split(",") if len(sys.argv) > 4 and sys.argv[4]
               else ["industry", "concept"])
        print(json.dumps(sync_fund_flow_history(days=days, codes=codes, board_types=bts),
                         ensure_ascii=False, indent=2))
    else:
        print("usage: python -m app.market_cn.fund_flow_api "
              "[market N|stock CODE N|sector industry|sector_1m N bt1,bt2|rt|"
              "sync DAYS codes bt1,bt2]")
