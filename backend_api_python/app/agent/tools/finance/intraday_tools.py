# -*- coding: utf-8 -*-
"""盘中结构三件套 — VWAP / 开盘区间 / 分时均线（日内 1m，单日取数）。

## 解决什么

`_technical_analysis` / `_analyze_trend` 等主分析链全部锁死在**日线**，
盘中「方向」没有结构量可依。本模块补的是**日内几何结构**，不是又一套评分：

  1. **vwap**        — 量加权均价（黄线/机构参考价），价在 VWAP 上/下
  2. **opening_range** — 开盘区间（默认前 15 分钟高低），突破状态
  3. **intraday_ma** — 分时均线（1m 收盘 MA5/20/60）与排列

## 数据口径（用户裁定 2026-10-23）

· **只做日内**：一次调用只吃**一个交易日**的 1m bar。跨日/多日历史会把
  取数放大一个量级，分析变慢，且方向语义也从「盘中」漂成「波段」。
· **盘后/历史**：`kline_1m_YYYY` 直读（准确，mootdx 回填，不复权原始价）。
· **盘中当日**：`kline_1m` 尚未回填（ETL ~15:30）时回落 `realtime_snapshot`
  合成 1m（与 `CNStockDataSource._snapshot_ticks_to_1m` 同口径）。
  判据同 minute_composite：**1m 有就用 1m，没有才用 snapshot**。
· **VWAP 无成交额字段**：`kline_1m` / `realtime_snapshot` 均只有 OHLCV，
  标准公式 Σ(amount)/Σ(volume) 不可用 ⇒ 用典型价近似
  `Σ((H+L+C)/3 × V) / Σ(V)`，输出 `method="hlc3"` + `approx=true`。
  与真值差通常 <0.1%，够判「价在均价上/下」；**不要**把数值当精确成交均价引用。

## 易错处

· bar 时间标签是**区间结束点**（首根 09:31 = 09:30–09:31 那一分钟）。
  开盘区间取「标签 ≤ 09:30+or_minutes」的 bar，不是「前 N 根」——
  午后停牌/缺拍时前 N 根会把下午混进开盘区间。
· `is_forming_bar=True` 时当日 bar **未走完**，VWAP/OR/MA 都是动态值，
  不得当已确认形态（同 auto-stock-analyze「今日合成 bar」纪律）。
· 单日区间查询 start==end 会被 DB 层按 00:00 截空（hub.minute_1m 已踩过），
  本模块起止窗都带时分秒，且不走 start==end 等值路径。
"""
from __future__ import annotations
from typing import Union
from .._provider import ToolResult

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from ...log import logger

# 开盘区间默认长度（分钟）；允许 5/10/15/30
_DEFAULT_OR_MINUTES = 15
_VALID_OR_MINUTES = {5, 10, 15, 30}
# 分时均线默认窗口（1m 收盘 MA）
_DEFAULT_MA_WINDOWS = (5, 20, 60)

#  取数：单日 1m（kline_1m 优先，snapshot 兜底当日）


def _to_float(v, default: float = 0.0) -> float:
    """安全转 float：'-'/None/空串/非法值回落 default，NaN 视非法。"""
    try:
        x = float(v)
        if x == x:
            return x
        return default
    except (TypeError, ValueError):
        return default


# 代码规整（ 补实现：本函数原先只有引用没有定义——
# multiframe_tools `from .intraday_tools import _normalize_codes` 直接 ImportError，
# 整个 multiframe_tools 模块注册失败；_get_intraday_structure 运行到也炸 NameError）。
# 语义（两使用方同构）：输入逗号分隔的股票串（600519 / sh600519 / sh.600519 /
# 600519.SH / 000001 等混合形态均可），返回等长对齐的两列表——
#   raw_codes  用户原始写法（做结果 dict 的 key，保留输入形态可回溯）
#   bare_codes 规整出的 6 位裸码（与 kline_1m/snapshot 库内 symbol 同口径）
# 非法段（剥掉非数字后非 6 位）剔除，两列表同步剔除保持 zip 对齐；全空 ⇒ 两列表空。
def _normalize_codes(codes) -> "tuple":
    import re as _re

    raws: "List[str]" = []
    bares: "List[str]" = []
    if not codes or not isinstance(codes, str):
        return raws, bares
    for seg in _re.split(r"[,，、;\s]+", codes.strip()):
        seg = seg.strip()
        if not seg:
            continue
        digits = _re.sub(r"\D", "", seg)
        if len(digits) == 6 and digits.isdigit():
            raws.append(seg)
            bares.append(digits)
    return raws, bares



def _fetch_kline_1m_day(code: str, date_str: str) -> List[Dict[str, Any]]:
    """从 kline_1m_YYYY 取指定交易日 1m bar（升序，OHLCV）。

    失败/无数据返回 []（不抛）。单日窗起止都带时分秒，避免 start==end 截空。
    """
    out: List[Dict[str, Any]] = []
    try:
        from app.utils.db_market import get_market_kline_writer
        writer = get_market_kline_writer()
        rows = writer.query(
            "CNStock", code, "1m",
            start_time=f"{date_str} 00:00:00",
            end_time=f"{date_str} 23:59:59",
            limit=0,
        )
        for r in rows or []:
            ts = r.get("time") or 0
            if isinstance(ts, datetime):
                t = ts.strftime("%Y-%m-%d %H:%M:%S")
            else:
                try:
                    t = datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
                except (TypeError, ValueError):
                    t = str(ts)
            d = {
                "time": t,
                "open": _to_float(r.get("open")),
                "high": _to_float(r.get("high")),
                "low": _to_float(r.get("low")),
                "close": _to_float(r.get("close")),
                "volume": _to_float(r.get("volume")),
            }
            out.append(d)
    except Exception as e:
        logger.debug("[intraday] %s %s kline_1m 读失败: %s", code, date_str, e)
        return []  # 内部 helper：失败返回空列表（不抛），调用方按无数据处理
    out.sort(key=lambda b: b["time"])
    return out


def _fetch_snapshot_1m_day(code: str, date_str: str) -> List[Dict[str, Any]]:
    """realtime_snapshot 合成当日 1m（仅当日有效；**仅个股**；其它日期返回 []）。

    ⚠ 指数绝不走这里：realtime_snapshot 是个股表，000001 会被读成平安银行
    （12 元）当作上证指数（3600 点）序列 —— 这比返回空更危险（2026-12-11 实测）。
    """
    if _index_kind(code, "auto") == "index":
        logger.warning("[intraday] %s 为指数代码，禁止用个股快照合成 1m（同码歧义）", code)
        return []
    try:
        from app.data_sources.cn_stock import CNStockDataSource
        ds = CNStockDataSource()
        rows = ds._read_snapshot_series(code, date_str)
        return ds._snapshot_ticks_to_1m(rows) if rows else []
    except Exception as e:
        logger.debug("[intraday] %s %s snapshot 合成失败: %s", code, date_str, e)
        return []  # 内部 helper：失败返回空列表（不抛），调用方按无数据处理


def _index_kind(code: str, kind: str = "auto") -> str:
    """判定本次取数走「指数」还是「个股」通道（同码歧义唯一消解点）。

    000001=上证指数/平安银行、000688=科创50/个别个股：裸码**不猜**，按个股
    （与 get_realtime_quote 的前缀优先消歧口径一致）；只有显式 kind="index"、
    或带 .SH/.SZ 后缀/ sh|sz 前缀且属于指数集合时才走指数。
    """
    k = (kind or "auto").strip().lower()
    if k in ("index", "stock"):
        return k
    raw = str(code or "").strip()
    explicit = ("." in raw) or raw[:2].lower() in ("sh", "sz")
    if not explicit:
        return "stock"
    try:
        from app.data_sources.normalizer import is_index_or_etf
        return "index" if is_index_or_etf(raw) else "stock"
    except Exception:
        return "stock"


def _fetch_day_1m(code: str, date_str: str) -> Dict[str, Any]:
    """单日 1m 序列（**个股专用内部取数**，不注册为工具）。

    指数没有 1m 落库，且同码（000001=上证指数/平安银行）绝不能用个股快照顶替；
    指数分时统一走 `get_kline(kind="index", timeframe="5m")`（指数工具）。
    """
    bars = _fetch_kline_1m_day(code, date_str)
    if bars:
        return {"bars": bars, "source": "kline_1m", "date": date_str}
    # 仅当日才回落 snapshot（历史日 snapshot 已清理，且语义上就是「当日实时」）
    today = datetime.now().strftime("%Y-%m-%d")
    if date_str == today:
        bars = _fetch_snapshot_1m_day(code, date_str)
        if bars:
            return {"bars": bars, "source": "realtime_snapshot", "date": date_str}
    return {"bars": [], "source": "", "date": date_str}


#  纯计算（无 IO，可单测）

def _fmt_bar_time(t) -> str:
    """bar 的 time 统一成 'YYYY-MM-DD HH:MM:SS'（兼容 unix ts / datetime / 字符串）。"""
    if isinstance(t, datetime):
        return t.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(t, (int, float)):
        try:
            return datetime.fromtimestamp(int(t)).strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError, OSError):
            return str(t)
    return str(t)


def _bars_table(bars: List[Dict[str, Any]], source: str = "",
                granularity: str = "1m") -> Dict[str, Any]:
    """OHLCV 序列 → tushare 同构列式（fields + items + units + granularity）。

    ★ 样板（2026-12-11）：所有大数据量序列统一走这个形态。
    items 与 fields 严格一一对齐；units 逐列声明；模型对 tushare 结构有稳定先验。
    """
    return {
        "fields": ["time", "open", "high", "low", "close", "volume"],
        "items": [[_fmt_bar_time(b.get("time")), b.get("open"), b.get("high"),
                   b.get("low"), b.get("close"), b.get("volume")] for b in bars],
        "units": {"time": "YYYY-MM-DD HH:MM:SS", "open": "元", "high": "元",
                  "low": "元", "close": "元", "volume": "股"},
        "granularity": granularity,
        "source": source,
    }


def _compute_vwap(bars: List[Dict[str, Any]],
                  with_series: bool = False) -> Union[Dict[str, Any], ToolResult]:
    """量加权均价（典型价近似）+ 现价相对位置 + 可选逐分钟累计曲线。

    method="hlc3"：Σ((H+L+C)/3 × V) / Σ(V)。无成交额字段，故非精确 amount/volume。
    with_series=True 时附 `series`（fields/items，[时间, 累计VWAP]），供画分时 VWAP 线；
    注意曲线是**当日累计**（含截止当点），不是逐分钟独立均价。
    """
    if not bars:
        return ToolResult(success=False, error="无 1m 数据")
    cum_pv = 0.0
    cum_v = 0.0
    series_items: List[List[Any]] = []
    for b in bars:
        h, l, c, v = (_to_float(b.get("high")), _to_float(b.get("low")),
                      _to_float(b.get("close")), _to_float(b.get("volume")))
        if v <= 0:
            continue
        typ = (h + l + c) / 3.0 if (h or l or c) else c
        cum_pv += typ * v
        cum_v += v
        if with_series and cum_v > 0:
            series_items.append([_bar_time_hm(b), round(cum_pv / cum_v, 4)])
    if cum_v <= 0:
        return ToolResult(success=False, error="成交量全 0，无法计算 VWAP")
    vwap = cum_pv / cum_v
    last = _to_float(bars[-1].get("close"))
    pct = round((last - vwap) / vwap * 100, 3) if vwap else None
    out: Dict[str, Any] = {
        "value": round(vwap, 4),
        "method": "hlc3",
        "approx": True,
        "price": round(last, 4),
        "price_vs_vwap_pct": pct,
        "above": (last > vwap) if last else None,
    }
    if with_series:
        out["series"] = {
            "fields": ["time", "vwap"],
            "items": series_items,
            "unit": "元",
            "note": "当日累计 VWAP（含截止当点），method=hlc3 近似",
        }
    return out


def _or_cutoff_hm(or_minutes: int) -> str:
    """开盘区间截止标签 'HH:MM'：09:30 + or_minutes（bar 标签=区间结束点）。"""
    base = 9 * 60 + 30 + int(or_minutes)
    return "%02d:%02d" % (base // 60, base % 60)


def _bar_time_hm(bar: Dict[str, Any]) -> str:
    """bar → 'HH:MM'。三种形态：unix ts（int/数字串）、'YYYY-MM-DD HH:MM:SS'、裸 'HH:MM'。

    2026-12-04 补定义：此前 _compute_opening_range 引用本名但全库无定义，
    开盘区间路径 NameError。取不到时回 ''（'' >= '09:30' 恒 False，时段
    过滤会剔除该 bar，不炸主链路）。
    """
    t = (bar or {}).get("time")
    if t is None:
        return ""
    # unix 时间戳（int 或纯数字串）：本地时区转 HH:MM
    try:
        return datetime.fromtimestamp(int(t)).strftime("%H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    s = str(t)
    if len(s) >= 16 and s[10] == " ":
        return s[11:16]
    if len(s) == 5 and s[2] == ":":
        return s
    return ""


def _compute_opening_range(bars: List[Dict[str, Any]],
                          or_minutes: int = _DEFAULT_OR_MINUTES) -> Union[Dict[str, Any], ToolResult]:
    """开盘区间：09:30 起 or_minutes 内的高低 + 现价相对位置/突破状态。

    只取上午（标签 ≤ 09:30+or_minutes），不把午后混进来。
    """
    if not bars:
        return ToolResult(success=False, error="无 1m 数据")
    try:
        or_minutes = int(or_minutes)
    except (TypeError, ValueError):
        or_minutes = _DEFAULT_OR_MINUTES
    if or_minutes not in _VALID_OR_MINUTES:
        or_minutes = _DEFAULT_OR_MINUTES
    cutoff = _or_cutoff_hm(or_minutes)

    seg = [b for b in bars if _bar_time_hm(b) <= cutoff and _bar_time_hm(b) >= "09:30"]
    if not seg:
        # 兼容首根标签就是 09:31 的口径：上面已含；仍空则用当日最早 or_minutes 根上午 bar
        morning = [b for b in bars if _bar_time_hm(b) <= "11:30"]
        seg = morning[:or_minutes]
    if not seg:
        return ToolResult(success=False, error="开盘区间时段无 bar", metadata={"minutes": or_minutes})

    hi = max(_to_float(b.get("high")) for b in seg)
    lo = min(_to_float(b.get("low")) for b in seg)
    hi_bar = next((b for b in seg if _to_float(b.get("high")) == hi), seg[-1])
    lo_bar = next((b for b in seg if _to_float(b.get("low")) == lo), seg[-1])
    last = _to_float(bars[-1].get("close"))
    rng = hi - lo
    range_pct = round(rng / lo * 100, 3) if lo > 0 else None

    if last > hi:
        pos = "above"
    elif last < lo:
        pos = "below"
    else:
        pos = "inside"

    return {
        "minutes": or_minutes,
        "cutoff": cutoff,
        "high": round(hi, 4),
        "low": round(lo, 4),
        "range_pct": range_pct,
        "high_at": _bar_time_hm(hi_bar),
        "low_at": _bar_time_hm(lo_bar),
        "price": round(last, 4),
        "pos": pos,
        "breakout_up": bool(last > hi),
        "breakout_down": bool(last < lo),
    }


def _rolling_mean(closes: List[float], w: int) -> List[Any]:
    """滚动均值序列（前 w-1 个为 None，与 closes 等长对齐）。"""
    n = len(closes)
    out: List[Any] = [None] * n
    s = 0.0
    for i in range(n):
        s += closes[i]
        if i >= w:
            s -= closes[i - w]
        if i >= w - 1:
            out[i] = round(s / w, 4)
    return out


def _compute_intraday_ma(bars: List[Dict[str, Any]],
                         windows: Tuple[int, ...] = _DEFAULT_MA_WINDOWS,
                         with_series: bool = False) -> Union[Dict[str, Any], ToolResult]:
    """分时均线：1m 收盘 MA + 价相对位置 + 排列。

    这里的「分时均线」= 分钟图上的 MA（不是均价线；均价线即 vwap 字段）。
    """
    if not bars:
        return ToolResult(success=False, error="无 1m 数据")
    closes = [_to_float(b.get("close")) for b in bars]
    n = len(closes)
    last = closes[-1]
    out: Dict[str, Any] = {}
    mas: List[Tuple[int, float]] = []
    for w in windows:
        try:
            w = int(w)
        except (TypeError, ValueError):
            continue
        if w <= 0 or n < w:
            continue
        m = sum(closes[-w:]) / w
        out["ma%d" % w] = round(m, 4)
        mas.append((w, m))
        out["price_vs_ma%d_pct" % w] = round((last - m) / m * 100, 3) if m else None

    if len(mas) >= 2:
        vals = [m for _, m in mas]
        if all(vals[i] >= vals[i + 1] for i in range(len(vals) - 1)):
            # windows 默认升序 (5,20,60) ⇒ 短期在前；短≥长 = 多头
            out["align"] = "多头" if vals[0] > vals[-1] else "缠绕"
        elif all(vals[i] <= vals[i + 1] for i in range(len(vals) - 1)):
            out["align"] = "空头" if vals[0] < vals[-1] else "缠绕"
        else:
            out["align"] = "缠绕"
    # MA5 斜率（近 5 根 MA5 的变化 %）
    if n >= 10 and 5 in dict(mas):
        closes_prev = closes[:-5]
        if len(closes_prev) >= 5:
            ma5_prev = sum(closes_prev[-5:]) / 5
            ma5_now = dict(mas)[5]
            if ma5_prev:
                out["ma5_slope_pct"] = round((ma5_now - ma5_prev) / ma5_prev * 100, 3)

    out["price"] = round(last, 4)
    out["bars"] = n
    if with_series and n > 0:
        cols: List[str] = []
        seqs: List[List[Any]] = []
        for w in windows:
            try:
                w = int(w)
            except (TypeError, ValueError):
                continue
            if w <= 0 or n < w:
                continue
            cols.append("ma%d" % w)
            seqs.append(_rolling_mean(closes, w))
        if cols:
            times = [_bar_time_hm(b) for b in bars]
            out["series"] = {
                "fields": ["time"] + cols,
                "items": [[times[i]] + [seqs[j][i] for j in range(len(seqs))]
                          for i in range(n)],
                "unit": "元",
                "note": "逐分钟 MA（不足窗口处为 null），与 bars 时间对齐",
            }
    return out


def _day_context(bars: List[Dict[str, Any]], date_str: str) -> Dict[str, Any]:
    """当日开高低收 + 现价在日内区间的位置（close_pos_in_day）。"""
    if not bars:
        return {}
    o = _to_float(bars[0].get("open"))
    h = max(_to_float(b.get("high")) for b in bars)
    lo = min(_to_float(b.get("low")) for b in bars)
    last = _to_float(bars[-1].get("close"))
    # 涨跌幅需昨收；本工具钉死「只看当日」，不拉昨日，故不给 change_pct（不猜）
    rng = h - lo
    pos = round((last - lo) / rng, 3) if rng > 0 else None
    return {
        "open": round(o, 4),
        "high": round(h, 4),
        "low": round(lo, 4),
        "last": round(last, 4),
        "close_pos_in_day": pos,
    }


#  工具入口

def _is_forming(date_str: str, source: str) -> bool:
    """当日 bar 是否未走完（盘中 / 仍靠 snapshot 合成）。"""
    today = datetime.now().strftime("%Y-%m-%d")
    if date_str != today:
        return False
    now = datetime.now()
    if now.hour * 60 + now.minute < 15 * 60:
        return True
    return source == "realtime_snapshot"


def _parse_ma_windows(s: str) -> Tuple[int, ...]:
    if not s:
        return _DEFAULT_MA_WINDOWS
    out = []
    for p in str(s).split(","):
        p = p.strip()
        if not p:
            continue
        try:
            w = int(p)
        except ValueError:
            continue
        if 1 <= w <= 240:
            out.append(w)
    return tuple(out) if out else _DEFAULT_MA_WINDOWS


# tushare 名: stk_mins（分钟需权限，粒度不同）
def _get_intraday_structure(codes: str, date: str = "",
                           or_minutes: int = 15,
                           ma_windows: str = "5,20,60") -> Union[Dict[str, Any], ToolResult]:
    """个股单日盘中结构：VWAP + 开盘区间 + 分时均线（**单日**，日内分析用）。
    个股专用：盘后取 kline_1m，盘中当日未回填时用 realtime_snapshot 合成（source 标明）。
    指数不在本工具（同码 000001 是平安银行），指数分时请用 get_kline(kind="index", timeframe="5m")。
    bars 为 tushare 同构列式序列（fields+items，见 bars.units / bars.granularity）；
    VWAP 为 HLC3 典型价近似（approx=true），非精确成交均价。

    Args:
        codes: 股票代码（个股），多股逗号分隔
        date: 交易日 YYYY-MM-DD，默认今天
        or_minutes: 开盘区间长度（分钟），可选 5/10/15/30，默认 15
        ma_windows: 分时均线窗口，逗号分隔，默认 "5,20,60"
    """
    raw_codes, bare_codes = _normalize_codes(codes)
    if not bare_codes:
        return ToolResult(success=False, error="codes 不能为空", metadata={"retriable": False})

    from ._analysis_utils import default_data_day
    date_str = (date or "").strip()[:10] or default_data_day()
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return ToolResult(success=False, error=f"date 无效: {date}，应为 YYYY-MM-DD", metadata={"retriable": False})

    try:
        or_minutes = int(or_minutes)
    except (TypeError, ValueError):
        or_minutes = _DEFAULT_OR_MINUTES
    if or_minutes not in _VALID_OR_MINUTES:
        or_minutes = _DEFAULT_OR_MINUTES
    windows = _parse_ma_windows(ma_windows)

    results: Dict[str, Any] = {}
    for raw, code in zip(raw_codes, bare_codes):
        # 个股专用：指数同码（000001=上证指数/平安银行）不得用个股快照冒充，直接指路
        if _index_kind(raw or code, "auto") == "index":
            results[raw] = {
                "error": "指数分时请用 get_kline(kind=\"index\", timeframe=\"5m\")"
                         "（本工具只做个股，避免 000001 同码混淆）",
                "date": date_str,
            }
            continue
        fetched = _fetch_day_1m(code, date_str)
        bars = fetched.get("bars") or []
        if not bars:
            results[raw] = {"error": f"{date_str} 无 1m 数据（source 空）", "date": date_str}
            continue
        source = fetched.get("source") or ""
        results[raw] = {
            "date": date_str,
            "bars_count": len(bars),
            # tushare 同构的列式序列（2026-12-11 样板）：
            # fields 与 items 一一对齐，模型对这套结构有稳定先验；
            # 比对象数组省约 60% 体积，且不会因为字段名重复而读错列。
            "bars": _bars_table(bars, source=source, granularity="1m"),
            # 旧键保留一个版本（下游切换后删）：对象数组，deprecated
            "bars_series": bars,
            "source": source,
            "granularity": "1m",
            "is_forming_bar": _is_forming(date_str, source),
            "vwap": _compute_vwap(bars, with_series=True),
            "opening_range": _compute_opening_range(bars, or_minutes),
            "intraday_ma": _compute_intraday_ma(bars, windows, with_series=True),
            "day": _day_context(bars, date_str),
        }

    return {
        "count": len(results),
        "data": results,
        "error": None,
        # 落盘回读溯源（2026-12-11 样板）：文件里没有调用参数与抓取时刻，
        # 回读时必须能回答"这份数据是用什么参数、什么时候拉的"。
        "meta": {
            "api_name": "stk_mins",           # tushare 对应接口（新增工具命名对齐）
            "params": {"codes": codes, "date": date_str,
                       "or_minutes": or_minutes, "ma_windows": str(ma_windows)},
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
    }
