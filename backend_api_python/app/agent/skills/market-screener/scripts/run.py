# -*- coding: utf-8 -*-
"""market-screener/scripts/run.py — 全市场短中线选股（执行型技能入口，v3.1）。

【v3.1 锁定口径（2026-12-20 用户裁定，按序落地）】
  ① 波次：连续 QD_SCR_WAVE_BREAK_DAYS(默认3) 个无涨停日断波；窗口涨停占比**严格
     >** QD_SCR_WAVE_MIN_DENSITY(默认0.5)；波首=断波后首个涨停。实现唯一在
     `tools/finance/screen_pool._zt_wave_stats`，本文件只消费 `wave_zt`。
  ② 龙头：**盘后**=同板块/概念内**最先涨停**者（整个板块成员中选，封板池∪炸板池，
     时间取分时首次涨停）；排序**先比封住/没封住、再比时间**（炸板严格说没涨停，只能算
     触及，须让位于封板票），组内**前 3 名**记龙一/二/三（不再用"2 分钟内"截断）；
     **盘中**=只在该板块**已识别的龙头/跟风梯队内**按「谁先领涨」重排（领涨=量价齐升：
     涨幅与资金流入同时靠前，单边大不算）。
     板块=细分行业优先（成员≥2）→ 概念（去噪后≥2）；行业与题材冲突以行业为准；
     组内最高板（≥2 且高于最早、且必须是封板票）=空间高度；同一只=双料。
  ③ 排序：龙头档 → |2−连板| → 封单↓ → 代码，取前 10；「<3板 且 强封单+开板0」
     追加在前 10 之后。
  ④ 三段合成（仅盘中）：段1 [T−5min,T] 0.2 / 段2 09:30~T−5min 0.3 / 段3 日线 0.5；
     这个合成只产出**复测分**（把握度/跨轮对比），**档位不看分数**：档位由分层判据给
     （结构主档→位置否决→资金否决→量价/筹码仅标注），算术归代码、判断归模型。
     盘后只用段3、归一 1.0。
  ⑤ 竞价：**取消开盘竞价分支**（无隔夜比/竞价承接/09:25~09:35 清单），封板票不进
     候选表；盘后新增「收盘竞价异动」(14:57~15:00，观察级，不下结论)。
  ⑥ 两道资金闸：stock_flow_daily(20日/5日) + stock_flow_realtime(分钟序列→段1/段2)。
  ⑦ 缓存：定稿类按 day；龙虎榜按 (day, lhb_ready) 且 17:00 前不写正式缓存；
     盘中类 TTL 60s；收盘竞价 15:00 门控。
  ⑧ 报告结构：市场资金 → 板块资金聚焦 → 可买候选（过两道闸）→ 收盘竞价异动。
  ⑨ 盘中加强：盘中**不重筛池**，而是在 `screen_pool` 已落盘的七池全量（实测 232 只）
     上用实时 `fund_circ_ratio`（净额÷流通市值）排序，输出 `live_watch`「资金为王」
     前列（`QD_SCR_LIVE_TOPN`，默认 30）——只作观察面，`tradeable=false`（昨日未过
     MA10>MA20+换手≥4%）不给买点；买点判据单源仍在 `kept`。

【数据源（全部复用既有工具/数据源，不另建取数链）】
  · screen_pool          七池 + MA/换手过滤（候选宇宙；全量在返回的 path 文件里）。
                         盘后额外给 close_auction（kline_1m 尾盘 14:55~15:00 代理量）
  · stock_rank(limit)    涨停/跌停/炸板计数 + 炸板率（工具已算好，不重算）
  · market_flow_realtime 大盘当日资金方向（state 只在盘中取，其余模式取它=白跑 30s+）
  · market_flow_daily    大盘多日净额序列（5 日方向/分位）
  · stock_flow_daily     个股 20日/5日资金（闸1；kline_1m 定稿口径）
  · stock_flow_realtime  个股分钟级净额序列（闸2 + 段1/段2）
  · sector_flow_daily    板块 3/5/10/20 日累计净额（盘后「板块资金聚焦」，DB 读，便宜）
  · get_kline            候选日线（summary 已给 ma5/10/20、vol_ratio、high/low_20d）

【易错点】
  · 封板票不列（规则⑤）：任何「涨停/连板/可接力」都不许写成可买，也不进候选表；
  · 段1/段2 只在盘中有意义；盘后强行给权重属造假，一律把段3 归一成 1.0；
  · 盘中数据日仍是**上一交易日**（当日池/日线未定稿），段3 一律止于数据日收盘；
  · 收盘竞价 15:00 前不可能有 15:00 那根 bar：早于 15:00 一律不取、不缓存；
  · 任何数据源失败 → source_errors + unknowns，绝不回落 0、绝不编；
  · 缓存写失败不阻断业务（tmp 可写性不属业务约束），但绝不改变结论口径。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

#: run_skill 默认入口（skill_run.py 的 SKILL_DEFAULT_ENTRY 语义）
SKILL_DEFAULT_ENTRY = "run"


# ── 小工具 ──────────────────────────────────────────────────────────────

def _envf(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except (TypeError, ValueError):
        return default


def _envi(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except (TypeError, ValueError):
        return default


def _num(v: Any) -> Optional[float]:
    """宽松取数：None/空串/坏值 → None（不回落 0）。"""
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _yi(v: Any) -> Optional[float]:
    f = _num(v)
    return round(f / 1e8, 2) if f is not None else None


def _safe(label: str, fn, *args, **kwargs) -> Tuple[Optional[dict], Optional[str]]:
    """调用数据源：成功返回 (dict, None)，失败返回 (None, "label: 原因")。"""
    try:
        r = fn(*args, **kwargs)
    except Exception as e:  # 数据源失败绝不拖垮整轮：显式记录，交给 unknowns
        return None, f"{label}: {type(e).__name__}: {e}"
    if not isinstance(r, dict):
        err = getattr(r, "error", "") or type(r).__name__
        return None, f"{label}: {err}"
    if r.get("error") and not r.get("data"):
        return None, f"{label}: {r.get('error')}"
    return r, None


def _resolve_day(day: str) -> str:
    """数据日 = **已完结**交易日（盘中不锚"正在形成的今天"）。

    09:15 后 `current_data_day()` 会翻到"今天"，但当日涨停/炸板池与日线要到收盘
    才落库；按今天去要，本地必空 → 回落远端 akshare → 超时 → 整轮失败
    （2026-12-18 09:30 实测候选池全空）。锚点归一与 `screen_pool` 工具同一份实现。
    """
    d = (day or "").strip()[:10]
    try:
        from ....tools.finance.screen_pool import _settled_day
        return _settled_day(d)
    except Exception:
        if d:
            return d
        try:
            from .....utils.trading_calendar import current_data_day
            return str(current_data_day())[:10]
        except Exception:
            return ""


def _next_day(day: str) -> str:
    """数据日的下一交易日（只用于报告里标「可执行窗口」，不做相对日期表述）。"""
    try:
        from .....utils.trading_calendar import next_trading_day
        return str(next_trading_day(day))[:10]
    except Exception:
        return ""


def _session(day: str) -> Dict[str, Any]:
    """执行时点判定：只有 intraday 才走三段权重与实时资金闸（规则④⑥）。

    按**墙钟**判，不按数据日：盘中数据日仍是上一交易日，两者必须分开看。
    非交易日一律 postmarket（周末 10:00 也拿不到当日实时快照）。
    """
    now = datetime.now()
    hhmm = now.strftime("%H:%M")
    try:
        from .....utils.trading_calendar import is_trading_day_today
        trading = bool(is_trading_day_today())
    except Exception:
        trading = now.weekday() < 5
    if not trading:
        mode = "postmarket"
    elif hhmm < "09:15":
        mode = "premarket"
    elif hhmm < "09:30":
        mode = "auction"
    elif hhmm < "15:00":
        mode = "intraday"
    else:
        mode = "postmarket"
    note = {
        "premarket": "开盘前：段1/段2 无数据，按盘后口径给段3",
        "auction": "集合竞价中：分钟净额未成形，按盘后口径给段3",
        "intraday": "盘中：段1(最近5分钟)/段2(09:30→T−5min)/段3(日线) 按 0.2/0.3/0.5 加权",
        "postmarket": "收盘后：只用段3（日线），权重归一 1.0",
    }.get(mode, "")
    return {"mode": mode, "is_intraday": mode == "intraday",
            "now": now.strftime("%Y-%m-%d %H:%M"), "hhmm": hhmm,
            "data_day": day, "note": note}


def _lhb_ready(day: str, hhmm: str, today: str) -> bool:
    """龙虎榜是否已发布：D 日榜 17:00-17:30 才出（规则⑦）。"""
    if day < today:
        return True
    return hhmm >= "17:00"


# ── 缓存（规则⑦）────────────────────────────────────────────────────────

_CACHE_TTL_INTRADAY = 60


def _root_dir() -> str:
    """定位 backend_api_python（cwd 无关）：向上找含 app/agent/tools 的祖先。"""
    f = os.path.abspath(__file__)
    for _ in range(8):
        f = os.path.dirname(f)
        if os.path.isdir(os.path.join(f, "app", "agent", "tools")):
            return f
    return os.getcwd()


def _cache_dir() -> str:
    d = os.path.join(_root_dir(), "tmp", "market_screener")
    os.makedirs(d, exist_ok=True)
    return d


def _cget(name: str, ttl: Optional[int] = None) -> Optional[Any]:
    """读缓存：ttl 秒内才有效（盘中类 60s）；文件缺失/损坏 → None（重新取数）。"""
    p = os.path.join(_cache_dir(), name)
    try:
        if ttl is not None and (time.time() - os.path.getmtime(p)) > ttl:
            return None
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _cput(name: str, obj: Any) -> None:
    """写缓存。失败只影响下次是否命中，不影响本轮结论，故不抛出。"""
    try:
        with open(os.path.join(_cache_dir(), name), "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False)
    except Exception:
        pass


def _ckey(codes: List[str]) -> str:
    raw = ",".join(sorted({str(c) for c in codes}))
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:12]


# ── 取数 ────────────────────────────────────────────────────────────────

def _fetch_screen(day: str, with_lhb: bool, with_close_auction: bool
                  ) -> Tuple[Optional[dict], Optional[str], bool]:
    """七池 + 过滤（+ 盘后收盘竞价）。返回 (payload, err, from_cache)。

    缓存键显式带 lhb/close_auction 两个口径位：lhb 未发布与已发布是两份数据，
    收盘竞价有无也是两份，混用会让"17:00 前的缓存"污染 17:00 后的正式结果。
    """
    name = f"screen_{day}_lhb{int(with_lhb)}_cau{int(with_close_auction)}.json"
    hit = _cget(name)
    if isinstance(hit, dict) and hit.get("kept") is not None:
        return hit, None, True
    from ....tools.finance.screen_pool import screen_pool
    res, err = _safe("screen_pool", screen_pool, day, with_lhb=with_lhb,
                     with_close_auction=with_close_auction)
    if res is None:
        return None, err, False
    kept: Dict[str, Any] = {}
    pools: Dict[str, Any] = {}
    cau: Dict[str, Any] = {}
    p = str(res.get("path") or "")
    if p and os.path.isfile(p):
        try:
            with open(p, encoding="utf-8") as fh:
                data = json.load(fh)
            kept = ((data.get("filtered") or {}).get("kept")) or {}
            pools = data.get("pools") or {}
            cau = data.get("close_auction") or {}
        except Exception as e:
            return None, f"screen_pool 落盘文件读取失败: {type(e).__name__}: {e}", False
    out = {"kept": kept, "pools": pools, "close_auction": cau or (res.get("close_auction") or {}),
           "counts": res.get("counts") or {}, "meta": res.get("filtered_meta") or {},
           "missing": res.get("missing") or []}
    # 收盘竞价空表不落缓存：15:00 刚过时 15:00 那根 bar 可能还没写进 kline_1m，
    # 缓存空表会把后续同日的正确结果永久挡住。
    if (not with_close_auction) or (out["close_auction"] or {}).get("n"):
        _cput(name, out)
    return out, None, False


def _fetch_limit(day: str) -> Tuple[Optional[dict], Optional[str], bool]:
    name = f"limit_{day}.json"
    hit = _cget(name)
    if isinstance(hit, dict):
        return hit, None, True
    from ....tools.finance.stock_rank_tools import stock_rank
    res, err = _safe("stock_rank", stock_rank, view="limit", date=day)
    if res is not None:
        _cput(name, res)
    return res, err, False


def _fetch_flow_rt(detail: bool, day: str, intraday: bool
                   ) -> Tuple[Optional[dict], Optional[str], bool]:
    """大盘实时资金：detail（state 块）只在盘中取。

    state 要跑两次全市场板块聚合（实测 30s+），盘后取它是纯浪费；盘后需要的
    「板块资金聚焦」改用 sector_flow_daily（DB 读，便宜）。
    """
    name = f"market_rt_{day}_{int(detail)}.json"
    hit = _cget(name, ttl=_CACHE_TTL_INTRADAY if intraday else None)
    if isinstance(hit, dict):
        return hit, None, True
    from ....tools.finance.market_flow import market_flow_realtime
    res, err = _safe("market_flow_realtime", market_flow_realtime,
                     with_overview=False, with_state=detail)
    if res is not None:
        _cput(name, res)
    return res, err, False


def _fetch_flow_daily(days: int, day: str) -> Tuple[Optional[dict], Optional[str], bool]:
    name = f"market_daily_{day}_{days}.json"
    hit = _cget(name)
    if isinstance(hit, dict):
        return hit, None, True
    from ....tools.finance.market_flow import market_flow_daily
    res, err = _safe("market_flow_daily", market_flow_daily, days=days)
    if res is not None:
        _cput(name, res)
    return res, err, False


def _fetch_sector_daily(day: str, days: int) -> Tuple[Dict[str, dict], Dict[str, str]]:
    """板块日线资金（行业+概念）：盘后「板块资金聚焦」的唯一来源，按 day 定稿。"""
    out: Dict[str, dict] = {}
    errs: Dict[str, str] = {}
    for kind in ("industry", "concept"):
        name = f"sector_{kind}_{day}_{days}.json"
        hit = _cget(name)
        if isinstance(hit, dict):
            out[kind] = hit
            continue
        from ....tools.finance.fund_flow_tools import sector_flow_daily
        res, err = _safe(f"sector_flow_daily[{kind}]", sector_flow_daily,
                         board_type=kind, days=days)
        if res is None:
            errs[kind] = err or "未获取"
            continue
        out[kind] = res
        _cput(name, res)
    return out, errs


def _fetch_stock_flow_daily(codes: List[str], day: str
                            ) -> Tuple[Dict[str, dict], Optional[str], int]:
    """个股 20日/5日资金（闸1）：按 code+day 单票缓存，只批量取未命中的。

    一次调用**按 20 只分块**：`stock_flow_daily` 的入参上限是 20，超出会被静默截断，
    调用方传全量候选也不会漏票（旧版 `miss[:20]` 在全量闸1 下会漏掉大半）。
    """
    got: Dict[str, dict] = {}
    miss: List[str] = []
    for c in codes:
        hit = _cget(f"flowd_{day}_{c}.json")
        if isinstance(hit, dict):
            got[c] = hit
        else:
            miss.append(c)
    err: Optional[str] = None
    for i in range(0, len(miss), 20):
        from ....tools.finance.fund_flow_tools import stock_flow_daily
        res, e = _safe("stock_flow_daily", stock_flow_daily,
                       codes=",".join(miss[i:i + 20]), days=30)
        if e and not err:
            err = e
        for c, rec in ((res or {}).get("data") or {}).items():
            if isinstance(rec, dict):
                got[str(c)] = rec
                if not rec.get("error"):
                    _cput(f"flowd_{day}_{c}.json", rec)
    return got, err, len(codes) - len(miss)


def _live_watch(pools: Dict[str, Any], kept: Dict[str, Any]
                ) -> Tuple[List[dict], Optional[str]]:
    """盘中"资金为王"前列：在**七池全量大池**上按实时资金排序，不死守昨天过关的十几只。

    【为什么不另建大池缓存】七池（lhb/hot/broken/zt/lianban/prev_zt/prev_broken）
    已由 `screen_pool` 落盘缓存（实测 232 只），盘中直接在这份缓存上排序即可；
    再叠一层 `kline_batch` + 232 只日线资金的自建缓存纯属重复取数（且盘中日线
    未定稿，算出来的均线也不该和盘后那份混用）。

    【明确放弃只按当下就能判定的两条】无涨幅（停牌/无 tick）、无资金流通比
    （无流通股本或当日无净额）——不在盘中补算日线指标，避免为了"全"而多等十几秒。

    【不改判据】`tradeable=False` = 昨日未过 MA10>MA20 + 换手≥4% 过滤：只作盘中
    异动提示，**不给买点**；买点仍只给通过日线过滤的票（判据单源在 `kept`）。
    `limit_up=True` 用**实时涨幅**判当日封板（`nominal_up_pct` 按板块幅 −0.2% 容差）——
    不能用 `pools["zt"]`：盘中数据日是上一交易日，那份池子是**昨天**的封板名单
    （实测把昨天封过、今天开板走人的票标成"已封板"，会误导）。
    """
    name_of: Dict[str, str] = {}
    src_of: Dict[str, List[str]] = {}
    for pname, p in (pools or {}).items():
        for c, rec in (p or {}).items():
            c = str(c)
            src_of.setdefault(c, []).append(pname)
            if isinstance(rec, dict) and rec.get("stock_name"):
                name_of.setdefault(c, str(rec["stock_name"]))
    codes = sorted(src_of)
    if not codes:
        return [], "七池为空（当日池未定稿）"
    from app.data_sources.screen_query import cross_section
    from ....tools.finance.screen_pool import _limit_frac
    try:
        cs = cross_section(features=["change_pct", "fund_circ_ratio"], codes=codes) or {}
    except Exception as e:
        return [], f"cross_section: {type(e).__name__}: {e}"
    rows: List[dict] = []
    for r in cs.get("rows") or []:
        c = str(r.get("code"))
        fr, chg = _num(r.get("fund_circ_ratio")), _num(r.get("change_pct"))
        if fr is None or chg is None:
            continue  # 明确放弃：无资金比 / 无价格
        try:
            sealed = chg >= _limit_frac(c) * 100 - 0.2
        except Exception:
            sealed = False
        rows.append({"code": c, "name": name_of.get(c) or "",
                     "change_pct": chg, "fund_ratio": fr,
                     "tradeable": c in kept, "limit_up": bool(sealed),
                     "pools": src_of.get(c) or []})
    rows.sort(key=lambda x: (-(x["fund_ratio"] or 0), -(x["change_pct"] or 0), x["code"]))
    return rows, None


def _fetch_stock_flow_rt(codes: List[str], day: str, intraday: bool
                         ) -> Tuple[Dict[str, dict], Optional[str], bool]:
    """个股分钟级净额（闸2 + 段1/段2）。盘中 TTL 60s，盘后按 day 定稿。"""
    name = f"flowrt_{day}_{_ckey(codes)}.json"
    hit = _cget(name, ttl=_CACHE_TTL_INTRADAY if intraday else None)
    if isinstance(hit, dict) and hit.get("data"):
        return hit["data"], None, True
    from ....tools.finance.fund_flow_tools import stock_flow_realtime
    res, err = _safe("stock_flow_realtime", stock_flow_realtime,
                     codes=",".join(codes[:20]), include_minutes=True)
    if res is None:
        return {}, err, False
    data = {str(c): r for c, r in (res.get("data") or {}).items() if isinstance(r, dict)}
    _cput(name, {"data": data})
    return data, err, False


def _trim_kline_to_day(res: dict, day: str) -> dict:
    """把 get_kline 结果裁到**数据日**，重算 summary（同 `_kline_summary` 口径）。

    【为什么必须裁】`get_kline` 盘中会给当日补一根 snapshot 合成根（open/high/low=None，
    close=最新价）。数据日取上一交易日时，这根"今天"的半截日线会被算进 ma10/ma20/
    pos20 → 同一数据日两次运行给出不同乖离（实测 09:07 与 09:43 的 603232：25.01%
    vs 24.48%），报告却写着"截至 12-17 收盘"。裁掉后指标严格止于数据日收盘。
    """
    if not day or not isinstance(res, dict):
        return res
    from ....tools.finance._analysis_utils import _kline_summary
    data = res.get("data") or {}
    kept: Dict[str, list] = {}
    changed = False
    for code, rows in data.items():
        lst = list(rows or [])
        keep = [r for r in lst if str(r.get("t") or "")[:10] <= day]
        if len(keep) != len(lst):
            changed = True
        kept[code] = keep
    if not changed:
        return res
    out = dict(res)
    out["data"] = kept
    summ: Dict[str, Any] = {}
    for code, rows in kept.items():
        try:
            summ[code] = _kline_summary(rows, timeframe="1D")
        except Exception:
            summ[code] = ((res.get("summary") or {}).get(code) or {})
    out["summary"] = summ
    out["as_of"] = day
    return out


def _fetch_kline(codes: List[str], day: str
                 ) -> Tuple[Optional[dict], Optional[str], bool]:
    if not codes:
        return None, "get_kline: 无候选代码", False
    name = f"kline_{day}_{_ckey(codes)}.json"
    hit = _cget(name)
    if isinstance(hit, dict):
        return hit, None, True
    from ....tools.finance.kline_tools import get_kline
    res, err = _safe("get_kline", get_kline, codes=",".join(codes[:20]),
                     timeframe="1D", days=_envi("QD_SCR_KLINE_DAYS", 30))
    if res is not None:
        res = _trim_kline_to_day(res, day)
        _cput(name, res)
    return res, err, False


def _ema(vals: List[float], n: int) -> List[float]:
    """指数移动平均（首值即首根收盘，之后按 2/(n+1) 迭代）。"""
    k = 2.0 / (n + 1)
    out: List[float] = []
    e: Optional[float] = None
    for v in vals:
        e = v if e is None else v * k + e * (1 - k)
        out.append(e)
    return out


def _ta_forms(bars: List[dict]) -> Dict[str, Any]:
    """均线 / MACD **形态标签**（确定性、离散），只给写作层参考，不参与定档。

    这些量代码算出来是唯一解（同一份收盘序列必得同一组标签），正是"该由代码算、
    交给模型判断"的那一类；参数用行业标准（MACD 12/26/9，MA 5/10/20），EMA 从窗口
    首根起算（75 根已足够收敛，不做额外的预热丢弃）。
    """
    closes = [float(b["close"]) for b in bars if _num(b.get("close")) is not None]
    if len(closes) < 26:
        return {}
    out: Dict[str, Any] = {}
    ema12, ema26 = _ema(closes, 12), _ema(closes, 26)
    dif = [a - b for a, b in zip(ema12, ema26)]
    dea = _ema(dif, 9)
    hist = [(d - e) * 2 for d, e in zip(dif, dea)]
    out["macd_dif"] = round(dif[-1], 3)
    out["macd_dea"] = round(dea[-1], 3)
    out["macd_pos"] = "零轴上" if dif[-1] > 0 else "零轴下"
    cross = "多头排列" if dif[-1] >= dea[-1] else "空头排列"
    for i in range(max(1, len(dif) - 3), len(dif)):
        if dif[i] > dea[i] and dif[i - 1] <= dea[i - 1]:
            cross = "近3日金叉"
            break
        if dif[i] < dea[i] and dif[i - 1] >= dea[i - 1]:
            cross = "近3日死叉"
            break
    out["macd_cross"] = cross
    if len(hist) >= 2:
        h0, h1 = hist[-2], hist[-1]
        if h1 > 0:
            out["macd_hist"] = "红柱放大" if h1 > h0 else "红柱缩短"
        else:
            out["macd_hist"] = "绿柱放大" if h1 < h0 else "绿柱缩短"
    ma = {n: sum(closes[-n:]) / n for n in (5, 10, 20)}
    out["ma_align"] = ("多头排列" if ma[5] > ma[10] > ma[20]
                       else "空头排列" if ma[5] < ma[10] < ma[20] else "均线纠缠")
    if len(closes) >= 25:
        ma20_prev = sum(closes[-25:-5]) / 20
        chg = (ma[20] / ma20_prev - 1) * 100 if ma20_prev else 0.0
        out["ma20_slope_pct"] = round(chg, 2)
        out["ma20_slope"] = "上翘" if chg > 0.3 else ("下弯" if chg < -0.3 else "走平")
    out["ma_spread_pct"] = (round((ma[5] - ma[20]) / ma[20] * 100, 2)
                            if ma[20] else None)
    px = closes[-1]
    out["above_ma_n"] = sum(1 for n in (5, 10, 20) if px > ma[n])
    if len(closes) >= 26:
        prev5, prev20 = sum(closes[-10:-5]) / 5, sum(closes[-25:-5]) / 20
        now5, now20 = sum(closes[-5:]) / 5, sum(closes[-20:]) / 20
        if prev5 <= prev20 and now5 > now20:
            out["ma_cross"] = "近5日MA5上穿MA20"
        elif prev5 >= prev20 and now5 < now20:
            out["ma_cross"] = "近5日MA5下穿MA20"
        else:
            out["ma_cross"] = "无交叉"
    return out


def _vwap_intraday(codes: List[str], hhmm: str,
                   end_day: Optional[str] = None
                   ) -> Tuple[Dict[str, dict], Optional[str]]:
    """盘中 VWAP（成交量加权均价）：现价在均价上方/下方 + 偏离幅度。

    【为什么只在盘中】VWAP 的语义是"**今天**这条多空成本线"，收盘后它已经定格在
    日线上、对次日决策不再有实时含义；而盘中它是判断"高位派发/回踩承接"最直接的
    一条线（现价长期压在均价下方 = 今天进场的人整体亏钱，反弹就有抛压）。

    数据 = realtime_snapshot 分钟快照（`snap_panel` 同刻面板，与盘中资金同源）：
    `amt = Σ(Δvol × last)`、`vol = 当日累计量` ⇒ `VWAP = amt / vol`。
    日线表没有成交额字段，所以盘后算不出真 VWAP，这里不做日线近似。
    """
    if not codes:
        return {}, None
    try:
        from app.data_sources.screen_query import snap_panel
        snap = snap_panel(as_of=hhmm or None, codes=list(codes), days=1,
                          with_net=True, net_days=1, with_last=True,
                          end_day=end_day) or {}
    except Exception as e:
        return {}, f"snap_panel: {type(e).__name__}: {e}"
    out: Dict[str, dict] = {}
    for code, by_day in ((snap.get("rows") or {})).items():
        for d, r in (by_day or {}).items():
            if not isinstance(r, dict):
                continue
            vol, amt = _num(r.get("vol")), _num(r.get("amt"))
            if not vol or not amt or vol <= 0 or amt <= 0:
                continue
            vwap = amt / vol
            px = _num(r.get("last")) or vwap
            dist = round((px / vwap - 1) * 100, 2)
            out[str(code)] = {
                "vwap": round(vwap, 2), "last": round(px, 2),
                "dist_vwap_pct": dist, "as_of": str(d)[:10],
                "px_vs_vwap": ("均价上方" if dist > 0.15 else
                               ("均价下方" if dist < -0.15 else "均价附近")),
            }
    return out, None


def _prev_n(day: str, n: int) -> str:
    """数据日往前 n 个交易日的日期串（取不到返回空串，调用方跳过演化）。"""
    try:
        from .....utils.trading_calendar import prev_trading_day
        return str(prev_trading_day(day, n) or "")[:10]
    except Exception:
        return ""


def _chip_evolution(prev: dict, cur: dict) -> Dict[str, Any]:
    """筹码演化（5 个交易日前 → 数据日）：成本上移/集中度收敛=吸筹，发散=派发/换手。

    全部是同一内核两次计算（同一 60 日窗口、两个截止日）的差，不含新算法；
    阈值 ±2pp 是统计经验值，只做**形态标注**，不参与定档。
    """
    def _width(r: dict) -> Optional[float]:
        try:
            return float(str(r.get("concentration_90_width_pct") or "").rstrip("%"))
        except ValueError:
            return None

    w0, w1 = _width(prev), _width(cur)
    c0, c1 = _num(prev.get("avg_cost")), _num(cur.get("avg_cost"))
    p0, p1 = _num(prev.get("profit_ratio")), _num(cur.get("profit_ratio"))
    out: Dict[str, Any] = {}
    if c0 and c1:
        out["cost_change_pct"] = round((c1 / c0 - 1) * 100, 2)
    if w0 is not None and w1 is not None:
        out["width_change_pp"] = round(w1 - w0, 2)
    if p0 is not None and p1 is not None:
        out["profit_change_pp"] = round((p1 - p0) * 100, 1)
    wc, cc = out.get("width_change_pp"), out.get("cost_change_pct")
    if wc is None:
        out["trend"] = None
    elif wc <= -2 and (cc or 0) > 0:
        out["trend"] = "筹码收敛·成本上移（吸筹）"
    elif wc >= 2:
        out["trend"] = "筹码发散（派发/换手）"
    else:
        out["trend"] = "筹码平稳"
    return out


def _fetch_chip(codes: List[str], day: str
                ) -> Tuple[Dict[str, dict], Optional[str], int]:
    """筹码分布 + 5 交易日演化（按 code+day 缓存）。

    复用 `chip_distribution._calc_chip_distribution`（数学内核
    `services.chip_service.compute_chip_core`），**K 线自己供**：一次 `kline_batch`
    取回全部候选，比逐票取数快，还能在同一份 K 线上截断到 5 个交易日前，算出
    筹码演化（见 `_chip_evolution`）。筹码是日频定稿数据，缓存按 day。
    """
    if not codes:
        return {}, None, 0
    got: Dict[str, dict] = {}
    miss: List[str] = []
    for c in codes:
        hit = _cget(f"chip3_{day}_{c}.json")
        if isinstance(hit, dict):
            got[c] = hit
        else:
            miss.append(c)
    err = None
    if miss:
        from app.data_sources.screen_query import kline_batch
        from ....tools.finance.chip_distribution import _calc_chip_distribution
        lookback = _envi("QD_SCR_CHIP_DAYS", 60)
        try:
            bars_map = ((kline_batch(miss, days=lookback + 15, as_of=day) or {})
                        .get("codes") or {})
        except Exception as e:
            return got, f"kline_batch: {type(e).__name__}: {e}", len(got)
        prev_day = _prev_n(day, 5)
        for code in miss:
            bars = [b for b in (bars_map.get(code) or []) if isinstance(b, dict)]
            if len(bars) < 30:
                continue
            cur = _calc_chip_distribution(bars, stock_code=code, lookback_days=lookback)
            if not isinstance(cur, dict):
                continue
            # 均线/MACD 形态与筹码共用同一份 K 线，零额外取数
            cur["ta"] = _ta_forms(bars)
            prev_bars = ([b for b in bars if str(b.get("time") or "")[:10] <= prev_day]
                         if prev_day else [])
            if len(prev_bars) >= 30:
                prev = _calc_chip_distribution(prev_bars, stock_code=code,
                                               lookback_days=lookback)
                if isinstance(prev, dict):
                    cur["evolution"] = _chip_evolution(prev, cur)
            got[code] = cur
            _cput(f"chip3_{day}_{code}.json", cur)
    return got, err, len(codes) - len(miss)


# ── 候选与事实 ──────────────────────────────────────────────────────────

def _height(rec: Dict[str, Any]) -> int:
    """连板高度：优先 wave_zt（断波口径），退连续/昨日首板/连板天数。"""
    for k in ("wave_zt", "continuous_zt_days", "y1_zt_days", "lianban_days"):
        v = _num(rec.get(k))
        if v:
            return int(v)
    return 0


def _kept_rows(kept: Dict[str, Any], zt_map: Dict[str, Any],
               broken_map: Dict[str, Any], include_zt: bool = False) -> List[dict]:
    """候选池：kept（均线多头+换手）∪ 炸板未回封；`include_zt` 时并入当日封板票。

    【规则⑤】"涨停≠可买"只约束**盘中**（已封住买不到）；盘前/盘后是 T+1 买入，
    封板票同样有买入机会，所以只在盘中剔除。
    """
    rows: List[dict] = []
    seen = set()
    for src in (kept, broken_map) + ((zt_map,) if include_zt else ()):
        for code, rec in (src or {}).items():
            if not isinstance(rec, dict) or code in seen:
                continue
            seen.add(code)
            rows.append({"_code": str(code), **rec})
    out: List[dict] = []
    broken_map = broken_map or {}
    for rec in rows:
        code = str(rec.get("stock_code") or rec.get("_code") or "")[:6]
        if not code or (code in zt_map and not include_zt):
            continue
        # 炸板票当日**触及过涨停**，高度要 +1（未封住也算这一板）；它同时是昨日
        # 首板时 y1_zt_days=1、合计 2 板。昨日 2 板以上的真实高度取不到（炸板池
        # 不带 continuous_zt_days），此处不猜：宁可低估，不虚报高度。
        streak = _height(rec) + (1 if code in broken_map else 0)
        pools = [str(x) for x in (rec.get("pools") or [])][:4]
        # 炸板票可能只存在于炸板池（universe 没记录 ⇒ pools 为空），补回来源，
        # 否则表格里显示"池 —"，看不出它其实是炸板未回封
        if code in broken_map and "broken" not in pools:
            pools = (["broken"] + pools)[:4]
        if code in zt_map and "zt" not in pools:
            pools = (["zt"] + pools)[:4]
        out.append({
            "code": code,
            "name": str(rec.get("stock_name") or ""),
            "pools": pools,
            "pool_count": int(_num(rec.get("pool_count")) or 0),
            "turnover": _num(rec.get("turnover_rate")),
            "seal_yi": _yi(rec.get("seal_amount") or rec.get("y1_seal_amount")),
            "zt_streak": streak,
            "open_count": int(_num(rec.get("open_count")) or 0),
            "close_auction": rec.get("close_auction"),
            "limit_up": code in zt_map,
        })
    return out


#: 非题材标签（属性/指数/地域/财报类）：它们成分动辄上千，不能当"板块效应"。
#: 可用 `QD_SCR_TAG_NOISE`（逗号分隔）整体覆盖；后缀规则见 `_is_noise_tag`。
_TAG_NOISE_DEFAULT = (
    "融资融券,沪股通,深股通,专精特新,次新股,证金持股,机构重仓,基金重仓,社保重仓,"
    "预盈预增,转债标的,ST板块,标普道琼斯A股,MSCI中国,富时罗素,HS300_,上证50_,中证500_"
)


def _tag_noise() -> set:
    raw = os.getenv("QD_SCR_TAG_NOISE") or _TAG_NOISE_DEFAULT
    return {t.strip() for t in raw.split(",") if t.strip()}


def _is_noise_tag(tag: str, noise: set) -> bool:
    """属性/地域/财报类标签：不构成"题材板块"。"""
    return (tag in noise or tag.endswith("板块") or tag.endswith("自贸区")
            or "新区" in tag or tag.endswith("预增") or tag.endswith("重仓"))


def _hhmmss(t: str) -> Optional[int]:
    """'09:30:24' → 当天秒数；非法返回 None（不猜）。"""
    s = str(t or "").strip()
    if len(s) < 5:
        return None
    try:
        hh, mm = int(s[:2]), int(s[3:5])
        ss = int(s[6:8]) if len(s) >= 8 else 0
    except ValueError:
        return None
    return hh * 3600 + mm * 60 + ss


def _within(t: str, t0: str, minutes: int) -> bool:
    """是否落在「同批启动」时间窗内：**按整分钟计**，且允许略早于基准。

    【为什么按整分钟】用户口径（2026-12-22）：09:25 竞价撮合到 09:30 开盘之间没有
    连续竞价，时间差应按有效交易分钟看 —— 09:32:04 与 09:30:02 视为「相差 2 分钟」。
    若按秒比（122 秒 > 120 秒）会被判出局，实测 600650 就认不上龙二。
    【为什么允许早于基准】炸板票的竞价时刻归一到 09:30:00 后，可能比一字板的
    首笔成交（09:30:02）早几秒，但它仍属同一批启动（603069 就是这样）。
    """
    a, b = _hhmmss(t), _hhmmss(t0)
    if a is None or b is None:
        return False
    return abs(a - b) // 60 <= minutes


def _norm_zt_time(t: str) -> str:
    """把**集合竞价撮合时刻**归一到开盘，避免与首笔成交时刻混排。

    炸板池记的是竞价撮合（实测 603069=09:25:01、002682=09:25:00），封板池记的是
    首笔成交（600611 一字板=09:30:02）。两者不在同一根时间轴上：直接比会把
    「竞价即触板」的炸板票排到「开盘即封」的一字板前面（2026-12-22 用户实测：
    603069 抢了龙一）。竞价区间内的时刻统一视为开盘 09:30:00，再由
    `_order` 用**收盘封板状态**决定谁在前。
    """
    if _within(t, "09:25", _envi("QD_SCR_AUCTION_WINDOW_MIN", 6)):
        return "09:30:00"
    return t


def _touch_map(zt_map: Dict[str, Any], broken_map: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """当日「触及涨停」全表：封板池 ∪ 炸板池（龙头认定的唯一输入）。

    【为什么必须并入炸板票】龙头 = 同板块内**当日涨停最早**者，而"涨停"看的是
    分时里第一次摸到涨停价的时刻：炸板票同样有这个时刻（炸板池 `zt_time`），
    只是收盘没封住。只在封板票之间认定，会把当天最早启动的那只（很可能就是
    炸板的那只）判成不存在，候选于是全落"跟风"（2026-12-20 用户实测指出）。
    盘后用的就是这份历史分时时间；盘中不另立口径，只随新增涨停刷新顺序。

    `kind` 区分封板/炸板：炸板票可认龙一/龙二/龙三（**仅当组内没有更早的封板票**——
    盘后排序先比封住/没封住，再比时间），但不参与空间高度
    （没封住的板不能作为高度标尺，也没有封单可比）。
    """
    out: Dict[str, Dict[str, Any]] = {}
    for src, kind in ((zt_map, "封板"), (broken_map or {}, "炸板")):
        for c, rec in (src or {}).items():
            code = str(c)
            if code in out or not isinstance(rec, dict):
                continue
            out[code] = {
                "zt_time": str(rec.get("zt_time") or ""),
                "seal_amount": float(_num(rec.get("seal_amount")) or 0),
                "kind": kind,
                "height": _height(rec) if kind == "封板" else None,
            }
    return out


def _live_quotes(codes: List[str]) -> Tuple[Dict[str, Dict[str, float]], Optional[str]]:
    """盘中「量价」快照：当日涨幅 + 资金流入强度（只给龙头/跟风梯队那批票）。

    资金用 `fund_circ_ratio`（净额 ÷ 流通市值 ×100），已按盘子归一，可跨票直接比；
    绝不拿 `net` 的绝对金额比大小（大票天然占优）。
    只在 intraday 调用：盘后用分时涨停时间定龙头，取实时量价是白跑。
    无当日报价（非交易日/快照断档）返回空表，调用方退回盘后口径并如实标注。
    """
    if not codes:
        return {}, None
    try:
        from app.data_sources.screen_query import cross_section
        cs = cross_section(features=["change_pct", "fund_circ_ratio"],
                           codes=list(codes)) or {}
        out: Dict[str, Dict[str, float]] = {}
        for r in cs.get("rows") or []:
            code = str(r.get("code"))
            cp, fr = _num(r.get("change_pct")), _num(r.get("fund_circ_ratio"))
            if cp is None and fr is None:
                continue
            out[code] = {"change_pct": cp, "fund_circ_ratio": fr}
        return out, None
    except Exception as e:
        return {}, f"cross_section: {type(e).__name__}: {e}"


def _theme_map(codes: List[str], touch_map: Dict[str, Any], *,
               live: Optional[Dict[str, Dict[str, float]]] = None,
               intraday: bool = False) -> Dict[str, Dict[str, Any]]:
    """板块归属 + 龙头档（规则②，确定性）。

    【分组】细分行业优先（成员≥2）；行业里只有自己（或没有行业标签）才退回概念
    （去噪后成员≥2）；两者都没有 ⇒ 孤票。一票多组时**行业 > 题材硬优先**：只要
    存在成员≥2 的行业组，就只用行业组定向（哪怕在里面是跟风），概念组不再翻案。

    【龙头的两套口径（2026-12-20 用户裁定）】
      · **盘后**：同板块/概念内**最先涨停**者 = 龙一（在 `touch_map`=当日封板∪炸板
        的全市场成员里选，等价于"整个板块/概念中选"）；排序**先比封住/没封住、再比时间**，
        组内前 3 名记龙二/龙三（2026-12-22 实测：一字板 600611 09:30:02 是龙一，
        竞价触及的炸板 603069 09:25:01 只能是龙三 —— 竞价时刻与首笔成交不在同一根
        时间轴上，不能直接混排）；组内最高板（≥2、高于最早、且是封板票）=空间高度；
        同一只=双料。
      · **盘中**：只在**该板块已识别的龙头/跟风梯队内**（即 touch 成员，不重新把整个
        板块扫一遍）按「谁先领涨」重排。领涨 = **量价齐升**：当日涨幅与资金流入强度
        （`fund_circ_ratio`，已按流通市值归一）两条轴各自排名，取较差名次排序——
        两条都靠前才算领涨，单边大不算；涨幅/资金同时为正的排最前；同分比历史涨停时间。
        涨幅前三记龙一/龙二/龙三。领涨是相对概念：没有梯队的孤票不参与。
      · 盘中拿不到实时量价时退回盘后口径，并在 `unknowns` 里注明（不静默换口径）。

    【为什么行业优先】概念会把不同炒作线并成一组：实测 002045 国光电器与 300608
    思特奇同挂"华为概念 10 家"，前者炒消费电子、后者炒信创；按概念比时间，002045
    差 3 秒被判跟风；行业口径下它是消费电子板块内最早封板的（09:30:24）。

    取数失败返回空表 → 候选不带 lead_type（排序落"孤票"档），报告不编龙头。
    """
    uniq = [c for c in dict.fromkeys(str(x) for x in codes) if c]
    if not uniq:
        return {}
    try:
        from app.data_sources.screen_query import _tag_map  # 私有只为读标签，与板块聚合同源
        ind_map = _tag_map("industry", uniq) or {}
        con_map = _tag_map("concepts", uniq) or {}
    except Exception:
        return {}
    noise = _tag_noise()
    con_src = {c: [t for t in con_map.get(c, []) if not _is_noise_tag(t, noise)]
               for c in uniq}
    live = live or {}
    use_live = bool(intraday and live)

    def _rec(c: str) -> Dict[str, Any]:
        return touch_map.get(c) or {}

    def _t(c: str) -> str:
        return str(_rec(c).get("zt_time") or "")

    def _h(c: str) -> int:
        return int(_num(_rec(c).get("height")) or 0)

    def _seal(c: str) -> float:
        return float(_num(_rec(c).get("seal_amount")) or 0)

    def _sealed(c: str) -> bool:
        return _rec(c).get("kind") == "封板"

    def _cp(c: str) -> Optional[float]:
        return _num((live.get(c) or {}).get("change_pct"))

    def _fr(c: str) -> Optional[float]:
        return _num((live.get(c) or {}).get("fund_circ_ratio"))

    def _order(mem: List[str]) -> List[str]:
        """盘后=最先涨停；盘中=**量价齐升**（涨幅与资金流入同时靠前，不是单看涨幅）。

        盘中取两条轴各自的名次，用较差名次（max）排：两条都在前面才是领涨。
        涨幅/资金同时为正的排在最前（量价齐升），单边强的不算领涨。
        """
        if not use_live:
            # 盘后口径 = **最先涨停**，两件事分开做：
            #   ① 时间归一：竞价撮合时刻（09:25）→ 开盘 09:30:00（`_norm_zt_time`），
            #      否则"竞价即触板"的炸板票会排到"开盘即封"的一字板前面；
            #   ② 身份判定：**收盘是否封板**（`_sealed`，来自封板池/炸板池归属）——
            #      收盘还封着的才是"涨停"，炸板只是"触及"，故封板票优先；
            #      组内若一只封板票都没有，炸板票按时间补位（可认龙一）。
            # 【坑】原写法 `_t(c)` 空串会排在所有时间之前（"" < "09:30"），
            #   无时间的票会直接当龙一；统一按 "99:99:99" 沉底。
            return sorted(mem, key=lambda c: (0 if _sealed(c) else 1,
                                              _norm_zt_time(_t(c)) or "99:99:99",
                                              -_h(c), -_seal(c), c))
        cp_rank = {c: i for i, c in enumerate(
            sorted([c for c in mem if _cp(c) is not None],
                   key=lambda c: (-_cp(c), _t(c) or "99:99:99", c)), 1)}
        fr_rank = {c: i for i, c in enumerate(
            sorted([c for c in mem if _fr(c) is not None],
                   key=lambda c: (-_fr(c), _t(c) or "99:99:99", c)), 1)}
        n = len(mem)

        def _key(c: str) -> tuple:
            both = 0 if ((_cp(c) or 0) > 0 and (_fr(c) or 0) > 0) else 1
            worst = max(cp_rank.get(c) or n + 1, fr_rank.get(c) or n + 1)
            return (both, worst, -(_cp(c) or 0), _t(c) or "99:99:99", c)

        return sorted(mem, key=_key)

    groups: List[Tuple[str, str, List[str]]] = []
    for kind, src in (("industry", ind_map), ("concept", con_src)):
        acc: Dict[str, List[str]] = {}
        for c in uniq:
            for tag in src.get(c, []):
                acc.setdefault(tag, []).append(c)
        for name, mem in acc.items():
            if len(mem) >= 2:
                groups.append((kind, name, mem))

    roles: Dict[str, Dict[str, Any]] = {}
    ranks: Dict[str, Dict[str, int]] = {}
    for kind, name, mem in groups:
        key = f"{kind}|{name}"
        zt_mem = [c for c in mem if c in touch_map]
        if not zt_mem:
            continue
        ordered = _order(zt_mem)
        for i, c in enumerate(ordered, 1):
            ranks.setdefault(c, {})[key] = i
        lead = ordered[0]
        basis = "盘中量价齐升" if use_live else "封板优先+分时涨停时间"
        # 龙一/二/三 = 该板块内**同批启动**的前 3 只。盘后：与龙一（归一后时间）相差
        # ≤ `QD_SCR_LEAD_WINDOW_MIN`(2) 整分钟 —— 09:25 竞价到 09:32 视为 2 分钟（`_within`），
        # 否则 600650(09:32:04) 因差 122 秒被截断、连龙二都认不上（2026-12-22 实测）。
        # 盘中：领涨序前 3。
        if use_live:
            bucket = ordered[:3]
        else:
            t_lead = _norm_zt_time(_t(lead))
            bucket = [c for c in ordered
                      if _within(_norm_zt_time(_t(c)), t_lead,
                                 _envi("QD_SCR_LEAD_WINDOW_MIN", 2))][:3]
        for i, c in enumerate(bucket, 1):
            roles.setdefault(c, {})[key] = {"lead_seq": i, "role": f"龙{'一二三'[i - 1]}",
                                            "basis": basis}
        # 空间高度：组内最高板（≥2、严格高于最早那只、且是封板票）
        sealed_mem = [c for c in ordered if _sealed(c)]
        top = (max(sealed_mem, key=lambda c: (_h(c), -_seal(c), _t(c)))
               if sealed_mem else None)
        if top and top != lead and _h(top) >= 2 and _h(top) > _h(lead):
            roles.setdefault(top, {})[key] = {"lead_seq": None, "role": "空间高度",
                                             "basis": "板高"}
        elif top == lead and _sealed(lead) and len(ordered) > 1 and _h(lead) >= 2:
            slot = roles.setdefault(lead, {}).setdefault(
                key, {"lead_seq": 1, "role": "龙一", "basis": basis})
            if slot.get("role") == "龙一":
                slot["role"] = "双料"

    owner: Dict[str, List[str]] = {}
    for kind, name, mem in groups:
        for c in mem:
            owner.setdefault(c, []).append(f"{kind}|{name}")
    size = {f"{k}|{n}": len(m) for k, n, m in groups}

    def _pick(c: str, keys: List[str]) -> str:
        # 成员多者 → 组内名次靠前 → key 字典序（确定性）
        return sorted(keys, key=lambda k: (-size.get(k, 0),
                                           (ranks.get(c) or {}).get(k, 99), k))[0]

    out: Dict[str, Dict[str, Any]] = {}
    for c in uniq:
        keys = owner.get(c) or []
        ind_keys = [k for k in keys if k.startswith("industry|")]
        key = _pick(c, ind_keys or keys) if keys else ""
        if not key:
            out[c] = {"lead_type": "孤票", "lead_role": None, "lead_seq": None,
                      "lead_kind": None, "leader_basis": None, "theme": None,
                      "theme_kind": None, "theme_zt_count": 0, "lead_rank": None,
                      "live_change_pct": _cp(c), "live_fund_ratio": _fr(c)}
            continue
        kind, name = key.split("|", 1)
        slot = (roles.get(c) or {}).get(key) or {}
        out[c] = {
            "lead_type": "龙头" if slot.get("role") else "跟风",
            "lead_role": slot.get("role"),
            "lead_seq": slot.get("lead_seq"),
            # 龙头是"封板龙头"还是"炸板龙头"：炸板票可认龙一，但没封住
            "lead_kind": (_rec(c).get("kind") if slot.get("role") else None),
            # 认定依据：盘后=分时涨停时间；盘中=量价齐升；空间高度=板高
            "leader_basis": slot.get("basis"),
            # 盘中量价（涨幅 / 资金流入强度按流通市值归一），盘后为 None
            "live_change_pct": _cp(c), "live_fund_ratio": _fr(c),
            "theme": name, "theme_kind": kind, "theme_zt_count": size.get(key, 0),
            "lead_rank": (ranks.get(c) or {}).get(key),
        }
    return out


_TIER = {"龙头": 0, "跟风": 1, "孤票": 2}


def _rank_key(r: Dict[str, Any]) -> tuple:
    """规则③：龙头档 → |2−连板| → 封单↓ → 代码。"""
    return (_TIER.get(r.get("lead_type"), 2),
            abs(2 - int(r.get("zt_streak") or 0)),
            -(r.get("seal_yi") or 0.0),
            r["code"])


def _append_ok(r: Dict[str, Any], seal_min: float) -> bool:
    """规则③后段：「<3板 且 强封单 + 开板0」。"""
    return (int(r.get("zt_streak") or 0) < 3
            and (r.get("seal_yi") or 0) >= seal_min
            and int(r.get("open_count") or 0) == 0)


def _facts(code: str, kline: Optional[dict]) -> Dict[str, Any]:
    """单票事实：只读 get_kline 的 summary/明细尾根，不重算指标。"""
    rows = ((kline or {}).get("data") or {}).get(code) or []
    summ = ((kline or {}).get("summary") or {}).get(code) or {}
    closes = [float(x.get("c") or 0) for x in rows if float(x.get("c") or 0) > 0]
    close = closes[-1] if closes else None
    ma5, ma10, ma20 = summ.get("ma5"), summ.get("ma10"), summ.get("ma20")
    high20, low20 = summ.get("high_20d"), summ.get("low_20d")
    vol_ratio = summ.get("vol_ratio")
    ret5 = (round((close / closes[-6] - 1) * 100, 2)
            if close and len(closes) >= 6 else None)
    pos20 = (round((close - low20) / (high20 - low20) * 100, 1)
             if None not in (close, high20, low20) and high20 != low20 else None)
    dist_ma20 = round((close / ma20 - 1) * 100, 2) if close and ma20 else None
    if None in (close, ma5, ma10):
        structure = "未知"
    elif close > ma5 > ma10:
        structure = "多头"
    elif close < ma10 and (ma20 is None or close < ma20):
        structure = "空头"
    else:
        structure = "震荡"
    return {
        "close": round(close, 2) if close else None,
        "ma5": ma5, "ma10": ma10, "ma20": ma20,
        "ret5_pct": ret5, "pos20": pos20, "dist_ma20_pct": dist_ma20,
        "vol_ratio": vol_ratio, "structure": structure,
        "high_20d": high20, "low_20d": low20,
    }


# ── 资金闸与三段评分（规则④⑥）──────────────────────────────────────────

def _gate_daily(rec: Optional[dict]) -> Dict[str, Any]:
    """闸1：**只拦真差的** —— 20日/5日双负 **且** 数据日仍在净流出（资金正在撤）。

    【定位】闸=否决，不是筛选：它只回答"这只票的资金方向能不能要"，通过的票还要过
    规则③排序与分层判据。所以通过数天然应该很多（实测 12-18：113 只里挡 7 只）。

    【为什么不用上限（旧「透支」条）】12-18 的 24 只被挡票里，被判"透支"的 15 只中有
    14 只**数据日单日净占比是大正数**（+7%~+83%）—— 那是钱在猛进，不是缺点；把它们
    挡掉等于惩罚资金最强的票。资金"累计流入偏大"只作为**标注**（`flow_heavy`）交给模型
    结合位置/乖离判断兑现风险，不在此处否决。

    【为什么双负还要看末日】`r20/r5` 是 5/20 日累计，滞后。12-18 实测：双负的 9 只里
    有 2 只末日已转净流入（西安饮食 +49.0%、盛邦安全 +12.0%），次日分别 +0.8%/+15.9%
    —— 只看累计会把"正在回流"的票一起否掉。逐日在 `rec["data"]`（30 日序列，已缓存），
    零额外取数成本。

    【口径】双负 = `r5 < QD_SCR_GATE_D5(0)` 且 `r20 < QD_SCR_GATE_D20(0)`；
    `flow_heavy` 标注阈值 `QD_SCR_FLOW_HEAVY_R5(20)` / `QD_SCR_FLOW_HEAVY_R20(10)`。
    单日样本得出的口径，需靠 `qd_agent_traces.factors.gate_daily` 积累 T+N 后复核。
    """
    d20, d5 = _envf("QD_SCR_GATE_D20", 0.0), _envf("QD_SCR_GATE_D5", 0.0)
    h20, h5 = _envf("QD_SCR_FLOW_HEAVY_R20", 10.0), _envf("QD_SCR_FLOW_HEAVY_R5", 20.0)
    if not rec or rec.get("error"):
        return {"pass": None, "r20": None, "r5": None, "r1": None, "block": None,
                "reasons": ["个股日线资金未获取（kline_1m 未覆盖）"]}
    r20 = _num(rec.get("recent_20d_net_ratio"))
    r5 = _num(rec.get("recent_5d_net_ratio"))
    if r20 is None or r5 is None:
        return {"pass": None, "r20": r20, "r5": r5, "r1": None, "block": None,
                "reasons": ["20日/5日净占比缺失（定稿日不足 20 日）"]}
    days = [x for x in (rec.get("data") or []) if isinstance(x, dict)]
    r1 = _num(days[-1].get("net_ratio")) if days else None
    base = [f"20日资金净占比 {r20}%（下限>{d20:g}）",
            f"5日资金净占比 {r5}%（下限>{d5:g}）"]
    if r1 is not None:
        base.append(f"数据日单日净占比 {r1}%")
    heavy = (r5 > h5 or r20 > h20)
    if r5 < d5 and r20 < d20:
        if r1 is None or r1 < 0:
            return {"pass": False, "r20": r20, "r5": r5, "r1": r1,
                    "block": "双负·仍在流出", "flow_heavy": heavy,
                    "reasons": base + ["20日与5日双负且数据日仍净流出：资金正在撤"]}
        return {"pass": True, "r20": r20, "r5": r5, "r1": r1, "block": None,
                "flow_heavy": heavy,
                "reasons": base + ["双负但数据日已转净流入：正在回流，不否决"]}
    return {"pass": True, "r20": r20, "r5": r5, "r1": r1, "block": None,
            "flow_heavy": heavy,
            "reasons": base + (["累计流入偏大（仅标注，不否决）"] if heavy else [])}


def _segments(rt_rec: Optional[dict], seg_min: int) -> Dict[str, Any]:
    """段1/段2：分钟净额序列切两段（段1 = 最近 seg_min 分钟，段2 = 09:30→切点）。

    T 取**序列最后一根**的时间（数据驱动，不拿墙钟硬切）：盘中快照可能滞后，
    用墙钟切会把"还没来得及出的分钟"算成 0，段1 被系统性低估。
    """
    pairs = [(str(r.get("time") or "")[11:16], _num(r.get("main_net")))
             for r in ((rt_rec or {}).get("data") or [])]
    pairs = [(t, v) for t, v in pairs if len(t) == 5 and v is not None]
    if not pairs:
        return {"available": False}
    t_end = max(t for t, _ in pairs)
    hh, mm = int(t_end[:2]), int(t_end[3:5])
    cut = "%02d:%02d" % (((hh * 60 + mm - seg_min) // 60) % 24,
                         (hh * 60 + mm - seg_min) % 60)
    seg1 = sum(v for t, v in pairs if t >= cut)
    seg2 = sum(v for t, v in pairs if t < cut and t >= "09:30")
    return {"available": True, "as_of": t_end, "cut": cut,
            "seg1_yi": round(seg1 / 1e8, 2), "seg2_yi": round(seg2 / 1e8, 2),
            "points": len(pairs), "source": (rt_rec or {}).get("source"),
            "stale": bool((rt_rec or {}).get("stale"))}


def _gate_rt(seg: Dict[str, Any]) -> Dict[str, Any]:
    """闸2：当日分钟级净额合计（段1+段2）必须 > 阈值（默认 0，即净流入）。"""
    thr = _envf("QD_SCR_GATE_RT_YI", 0.0)
    if not seg.get("available"):
        return {"pass": None, "total_yi": None, "reasons": ["分钟级资金未获取"]}
    total = round(float(seg.get("seg1_yi") or 0) + float(seg.get("seg2_yi") or 0), 2)
    return {"pass": total > thr, "total_yi": total, "as_of": seg.get("as_of"),
            "reasons": [f"当日分钟净额 {total} 亿（阈值>{thr:g}）"]}


def _tanh_score(x: Optional[float], scale: float) -> Optional[float]:
    """把净额/占比映射到 0~100：0 → 50，+scale → 88，-scale → 12（有界、可比）。"""
    if x is None or scale <= 0:
        return None
    return 50.0 + 50.0 * math.tanh(float(x) / scale)


def _chip_score(rec: Optional[dict], close: Optional[float]) -> Dict[str, Any]:
    """筹码项（段3 内 0.20）：集中度=**主力仓位代理**，平均成本=**主力价位代理**。

    三项（都是分布代理，不是真实持仓）：
      · 集中度（90% 成本区间宽度）：高 85 / 中 65 / 低 45——越集中，控盘越强
      · 获利盘：理想 20%~80%；>80% 浮盈兑现压力递增，<20% 套牢重、上方阻力大
      · 现价 vs 平均成本：刚站上成本（0~10%）最优；>10% 属追高，<0 已跌破主力成本
    `close` 用数据日收盘（与筹码口径同日），不能用盘中最新价。
    """
    if not isinstance(rec, dict) or not rec:
        return {"score": None, "parts": {}, "reasons": []}
    conc = {"高": 85.0, "中": 65.0, "低": 45.0}.get(str(rec.get("concentration_90")))
    pr = _num(rec.get("profit_ratio"))
    avg = _num(rec.get("avg_cost"))
    pr_s = (max(0.0, min(100.0, 100.0 - max(0.0, pr * 100 - 80) * 4.0
                        - max(0.0, 20 - pr * 100) * 2.0))
            if pr is not None else None)
    cost_s = None
    dist_pct = None
    if avg and close:
        dist_pct = round((float(close) / avg - 1) * 100, 2)
        cost_s = max(0.0, min(100.0, 100.0 - max(0.0, dist_pct - 10) * 3.0
                             - max(0.0, -dist_pct) * 3.0))
    parts = {"concentration": conc, "profit": pr_s, "cost": cost_s}
    w = {"concentration": 0.4, "profit": 0.35, "cost": 0.25}
    num = sum(w[k] * v for k, v in parts.items() if v is not None)
    den = sum(w[k] for k, v in parts.items() if v is not None)
    reasons: List[str] = []
    if conc is not None:
        reasons.append(f"筹码集中度{rec.get('concentration_90')}")
    if pr is not None:
        reasons.append(f"获利盘{pr * 100:.0f}%")
    if dist_pct is not None:
        reasons.append(f"现价较筹码成本{dist_pct:+.1f}%")
    return {"score": round(num / den, 1) if den else None,
            "parts": {k: (round(v, 1) if v is not None else None)
                      for k, v in parts.items()},
            "reasons": reasons}


def _chip_block(rec: Optional[dict], close: Optional[float]) -> Optional[dict]:
    """筹码输出块：主力价位（平均成本/支撑压力）与仓位代理（集中度/获利盘）。"""
    if not isinstance(rec, dict) or not rec:
        return None
    avg = _num(rec.get("avg_cost"))
    pr = _num(rec.get("profit_ratio"))
    return {
        "avg_cost": avg,
        "profit_pct": round(pr * 100, 1) if pr is not None else None,
        "dist_avg_cost_pct": (round((float(close) / avg - 1) * 100, 2)
                              if avg and close else None),
        "concentration_90": rec.get("concentration_90"),
        "range_90": [rec.get("concentration_90_lower"),
                     rec.get("concentration_90_upper")],
        "support": rec.get("support_prices") or [],
        "resistance": rec.get("resistance_prices") or [],
        "peaks": rec.get("chip_peaks") or [],
        "analyzed_days": rec.get("analyzed_days"),
        "evolution": rec.get("evolution"),
        "caliber": "筹码分布代理（三角分布+时间衰减），非真实持仓",
    }


def _score3(f: Dict[str, Any], flowd: Optional[dict],
            chip: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """段3 的**复测分**（不是档位依据）：结构 0.35 + 位置 0.20 + 5/20日资金 0.25 +
    量价 0.10 + 筹码 0.10。

    档位改由 `_judge` 的分层判据给（结构→位置→资金），本函数只把同一批事实压成一个
    可跨轮比较的数字，供 T+1 把握度与回测对账；写作层拿不到分项、也不该复述它。
    筹码只占 0.10（参考项）：不设门槛、不翻符号、不参与排序键。
    """
    fd = flowd or {}
    parts: Dict[str, Optional[float]] = {}
    parts["structure"] = {"多头": 100.0, "震荡": 50.0, "空头": 0.0}.get(f.get("structure"))
    pos = f.get("pos20")
    parts["position"] = (max(0.0, 100.0 - abs(float(pos) - 45.0) * 2.0)
                         if pos is not None else None)
    fs = []
    for key, scale in (("recent_20d_net_ratio", 3.0), ("recent_5d_net_ratio", 5.0)):
        s = _tanh_score(_num(fd.get(key)), scale)
        if s is not None:
            fs.append(s)
    parts["flow"] = (sum(fs) / len(fs)) if fs else None
    vr = f.get("vol_ratio")
    if vr is None:
        parts["volume"] = None
    elif vr >= 1.5:
        parts["volume"] = 80.0 if (pos is None or pos >= 60) else 30.0
    elif vr < 1:
        parts["volume"] = 40.0
    else:
        parts["volume"] = 60.0
    parts["chip"] = _num((chip or {}).get("score"))
    w = {"structure": 0.35, "position": 0.20, "flow": 0.25, "volume": 0.10,
         "chip": 0.10}
    num = sum(w[k] * v for k, v in parts.items() if v is not None)
    den = sum(w[k] for k, v in parts.items() if v is not None)
    return {"score": round(num / den, 1) if den else None,
            "parts": {k: (round(v, 1) if v is not None else None)
                      for k, v in parts.items()}}


def _weighted(s1: Optional[float], s2: Optional[float], s3: Optional[float],
              intraday: bool) -> Dict[str, Any]:
    """规则④：盘中 0.2/0.3/0.5；盘后只用段3、归一 1.0。缺段则按可用权重再归一。"""
    if not intraday:
        return {"score": s3, "weights": {"seg3": 1.0} if s3 is not None else {},
                "segments": ["seg3"] if s3 is not None else []}
    parts = [("seg1", 0.2, s1), ("seg2", 0.3, s2), ("seg3", 0.5, s3)]
    use = [(n, w, v) for n, w, v in parts if v is not None]
    if not use:
        return {"score": None, "weights": {}, "segments": []}
    tot = sum(w for _, w, _ in use)
    return {"score": round(sum(w * v for _, w, v in use) / tot, 1),
            "weights": {n: round(w / tot, 2) for n, w, _ in use},
            "segments": [n for n, _, _ in use]}


# ── 判读（确定性） ──────────────────────────────────────────────────────

def _market_view(limit_res: Optional[dict], flow_rt: Optional[dict],
                 flow_daily: Optional[dict]) -> Dict[str, Any]:
    """市场资金：涨停/跌停/炸板计数 + 炸板率 + 当日方向 + 5 日序列。"""
    counts = (limit_res or {}).get("counts") or {}
    broken_rate = (limit_res or {}).get("broken_rate")
    summary = (flow_rt or {}).get("summary") or {}
    series = [x for x in ((flow_daily or {}).get("series") or []) if isinstance(x, dict)]
    # direction 是 flow_daily 的**并列序列**（series 元素只有净额），不能从 series 里取
    seq = [str(x) for x in ((flow_daily or {}).get("direction_seq") or []) if x][-5:]
    nets = [_num(x.get("main_net_yi")) for x in series[-5:]]
    nets = [x for x in nets if x is not None]
    frt = flow_rt or {}
    st = frt.get("state") or {}
    mk = st.get("market") or {}
    net_as_of = (mk.get("as_of") or mk.get("timestamp")
                 or frt.get("as_of") or frt.get("timestamp"))
    return {
        "zt": counts.get("zt"), "dt": counts.get("dt"),
        "broken": counts.get("broken"), "broken_rate": broken_rate,
        "main_net_yi": summary.get("main_net_yi"),
        "intraday_direction": summary.get("direction"),
        # 主力净额来自**当日盘中快照**（与数据日不是同一天）：必须写明时点
        "main_net_as_of": net_as_of,
        "main_net_caliber": "当日盘中累计快照（非数据日收盘）",
        "direction_seq_5d": seq,
        "net5_sum_yi": round(sum(nets), 2) if nets else None,
        "last_net_yi": nets[-1] if nets else None,
        "cautious": bool(broken_rate is not None
                         and broken_rate > _envf("QD_SCR_BROKEN_RATE_CAUTION", 25.0)),
    }


def _names(rows: Optional[List[dict]], n: int = 5) -> List[dict]:
    """板块榜行归一：盘中源给 `main_net_yi`（亿），盘后给 `net_yi`（亿），两套都接。

    【易错】盘中 boards 用的是 `main_net_yi`，旧版只读 `net_yi` → 全为 null，
    写作层只能拿 `change_pct` 顶替，于是"资金前三"被写成"涨幅前三"（12-21 实测）。
    """
    out = []
    for r in (rows or []):
        if not (isinstance(r, dict) and r.get("name")):
            continue
        net = _num(r.get("net_yi"))
        if net is None:
            net = _num(r.get("main_net_yi"))
        if net is None:
            mn = _num(r.get("main_net"))
            net = round(mn / 1e8, 2) if mn is not None else None
        out.append({"name": r.get("name"), "net_yi": net,
                    "change_pct": _num(r.get("change_pct", r.get("pct")))})
        if len(out) >= n:
            break
    return out


def _sector_focus(flow_rt: Optional[dict], sector: Dict[str, dict],
                  market: Dict[str, Any], intraday: bool) -> Dict[str, Any]:
    """板块资金聚焦（规则⑧）：只有资金**集中快速流入少数板块**才是短线机会。

    盘中读 market_flow_realtime.state.boards（已取，零额外成本）；盘后读
    sector_flow_daily 的 3/5/20 日累计（DB，便宜）。两套口径不混比数值。
    """
    out: Dict[str, Any] = {"caliber": ("盘中=当日板块资金榜（state.boards，双源并列）"
                                       if intraday else
                                       "盘后=板块日线定稿（qd_fund_flow_sector，3/5/20日累计）"),
                           "industry": {}, "concept": {}, "concentration": None,
                           "signals": []}
    if intraday:
        boards = ((flow_rt or {}).get("state") or {}).get("boards") or {}
        noise = _tag_noise()
        for kind in ("industry", "concept"):
            v = boards.get(kind) or {}
            rows = [x for x in (_names(v.get("inflow_top") or v.get("top"), n=20) or [])
                    if not _is_noise_tag(str(x.get("name") or ""), noise)]
            out[kind] = {
                "available": bool(v.get("available")),
                "top": rows[:5],
                "breadth_in_pct": _num(v.get("breadth_in_pct")),
                "conservation_ratio": _num(v.get("conservation_ratio")),
                "skewed": bool(v.get("skewed")),
                "source": v.get("source"),
            }
        out["concentration"] = None  # 盘中榜只有 top，不给"集中度"数值（不编）
    else:
        for kind in ("industry", "concept"):
            rec = sector.get(kind) or {}
            periods = [p for p in (rec.get("periods") or []) if isinstance(p, dict)]
            pos = [p for p in periods if (_num(p.get("net_5d_yi")) or 0) > 0]
            pos.sort(key=lambda p: -(_num(p.get("net_5d_yi")) or 0))
            tot = sum((_num(p.get("net_5d_yi")) or 0) for p in pos)
            top3 = sum((_num(p.get("net_5d_yi")) or 0) for p in pos[:3])
            out[kind] = {
                "available": bool(periods),
                "top": [{"name": p.get("name"), "net_5d_yi": _num(p.get("net_5d_yi")),
                         "net_20d_yi": _num(p.get("net_20d_yi")),
                         "streak_days": p.get("streak_days"),
                         "streak_dir": p.get("streak_dir")} for p in pos[:5]],
                "outflow": [{"name": p.get("name"), "net_5d_yi": _num(p.get("net_5d_yi"))}
                            for p in sorted(periods,
                                            key=lambda p: (_num(p.get("net_5d_yi")) or 0)
                                            )[:3]
                            if (_num(p.get("net_5d_yi")) or 0) < 0],
                "inflow_boards": len(pos),
                "as_of": rec.get("as_of"),
            }
            out["concentration"] = (round(top3 / tot, 2) if tot else None)
    # 「涨指数但资金不进」：指数净额为正、板块净流入宽度却不到一半 → 权重护盘
    if (str(market.get("intraday_direction") or "") == "inflow"
            and (_num((out.get("industry") or {}).get("breadth_in_pct")) or 100) < 50):
        out["signals"].append("指数资金为正但板块净流入宽度<50%：疑似权重护盘，中小盘更弱")
    if out.get("concentration") is not None:
        out["signals"].append(
            f"行业资金集中度 {out['concentration']}（前3/全部净流入）："
            + ("资金集中在少数板块" if out["concentration"] >= 0.5
               else "资金分散，无明确主线"))
    return out


def _intraday_regime(snap: dict, focus: Dict[str, Any]) -> Dict[str, Any]:
    """盘中三层事实：大盘（market_breadth）→ 板块强度 → 选股范围提示。

    【为什么不硬砍候选】2026-12-21 用户口径：强弱是**参考**不是闸 ——
    "大盘强放开范围和板块，大盘弱缩小范围只选强板块对应个股；大盘撕裂就按撕裂选
    （大小盘对应龙头流通值、创业板涨对应创业板个股）…以上不是强制要求，给 AI 参考"。
    所以这里只产出事实与建议文字，**不改 verdict、不删候选**；封板/大小盘匹配由
    AI 结合 `states` 判断。

    【板块强度三张证据】① 资金榜名次与净额（`focus`，盘中=当日板块资金榜）
    ② 板块内涨跌家数（同一份全市场快照 + 本地板块标签，避免再取一次数）
    ③ 成员等权涨幅 vs 上证涨幅（正=板块强于大盘）。
    """
    from .....data_sources.screen_query import board_members
    from ....tools.finance.market_breadth import market_breadth

    mb = market_breadth(snapshot=snap)
    pct: Dict[str, float] = {}
    for code, row in (snap.get("rows") or {}).items():
        p = _num(row.get("change_pct"))
        if p is not None:
            pct[str(code)[:6]] = p

    # 只算资金榜上出现的板块（行业+概念各 ≤5），成员来自本地标签，零额外取数
    want: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for kind in ("industry", "concept"):
        for i, t in enumerate(((focus.get(kind) or {}).get("top") or []), 1):
            nm = str(t.get("name") or "")
            if nm:
                want[(kind, nm)] = {"rank": i, "net_yi": _num(t.get("net_yi"))}
    strength: Dict[str, Dict[str, Any]] = {}
    if want:
        try:
            tags = board_members(kind="both")
            inv: Dict[Tuple[str, str], List[str]] = {}
            for kind in ("industry", "concept"):
                for code, boards in (tags.get(kind) or {}).items():
                    for b in boards or []:
                        if (kind, b) in want:
                            inv.setdefault((kind, b), []).append(str(code))
            sh = _num((mb.get("index") or {}).get("sh"))
            for key, meta in want.items():
                codes = [c for c in inv.get(key) or [] if c in pct]
                if not codes:
                    continue
                vals = [pct[c] for c in codes]
                up = sum(1 for v in vals if v > 0)
                dn = sum(1 for v in vals if v < 0)
                avg = round(sum(vals) / len(vals), 2)
                rec = {"rank": meta["rank"], "net_yi": meta["net_yi"],
                       "members": len(codes), "up": up, "down": dn,
                       "up_ratio": round(up / float(len(codes)), 3),
                       "avg_change_pct": avg,
                       "vs_index_pp": (round(avg - sh, 2) if sh is not None else None)}
                rec["grade"] = ("强" if (up / float(len(codes)) >= 0.6
                                        and (rec["vs_index_pp"] or 0) > 0)
                                else ("弱" if up / float(len(codes)) < 0.4 else "中"))
                strength[f"{key[0]}|{key[1]}"] = rec
        except Exception as e:
            strength = {"error": f"板块强度计算失败: {type(e).__name__}: {e}"}

    # 范围提示（事实型建议，非强制）
    g = mb.get("grades") or {}
    split = mb.get("split") or {}
    hints: List[str] = []
    strong = [g.get("width"), g.get("sentiment")] 
    if split.get("level") == "撕裂":
        hints.append("大盘撕裂（" + str(split.get("detail")) + "）：按撕裂选 —— "
                     "指数弱而宽度强时优先强势板块内**资金靠前**的票，不追高位补跌权重")
    elif all(x in ("强", "偏强") for x in strong):
        hints.append("大盘偏强：可放开候选与板块范围，龙头+跟风都可考虑")
    elif any(x in ("弱", "偏弱") for x in strong) or g.get("index") in ("弱", "偏弱"):
        hints.append("大盘偏弱：缩小范围，只看资金榜前列板块的**龙头**，跟风慎选")
    div = str(mb.get("size_divergence") or "")
    if "小盘活跃" in div:
        hints.append("小盘活跃、权重滞涨：优先创业板/科创等成长小盘的对应龙头")
    elif "权重护盘" in div:
        hints.append("权重护盘、小盘走弱：优先主板大流通市值龙头，慎选小盘跟风")
    rate = _num((mb.get("sentiment") or {}).get("broken_rate"))
    if rate is not None and rate >= _envf("QD_SCR_BRK_HINT", 30.0):
        hints.append(f"炸板率 {rate}% 偏高：资金意志不坚定，跟风要打折")
    return {"market": mb, "board_strength": strength, "scope_hints": hints,
            "caliber": "盘中三层事实：大盘(market_breadth) + 板块(资金榜名次/成员涨跌/"
                       "涨幅vs上证) + 范围提示；均只作参考，不改 verdict、不删候选"}


def _sector_index(focus: Dict[str, Any]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """板块资金榜前 5 索引：{(kind, name): {rank, net_5d_yi}}。"""
    idx: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for kind in ("industry", "concept"):
        for i, t in enumerate(((focus.get(kind) or {}).get("top") or []), 1):
            nm = str(t.get("name") or "")
            if nm:
                idx[(kind, nm)] = {"rank": i,
                                   "net_5d_yi": t.get("net_5d_yi", t.get("net_yi"))}
    return idx


def _stamp_sector(st: Dict[str, Any], r: Dict[str, Any],
                  idx: Dict[Tuple[str, str], Dict[str, Any]]) -> None:
    """把「本板块资金榜名次」写回 states（**板块级**强弱，不是个股级）。

    进榜 → `sector_rank=名次` + `sector_top5=True`；不在榜 → `sector_rank=None`
    （含义是"板块资金不靠前"，**不是**"板块资金流出"，写作层别改写）。
    必须在 `_judge` 之前调用：2026-12-22 起 `sector_top5=false` 参与降档。
    """
    kind = str(r.get("theme_kind") or "")
    nm = str(r.get("theme") or "")
    hit = idx.get((kind, nm)) if kind in ("industry", "concept") and nm else None
    st["sector_rank"] = hit["rank"] if hit else None
    st["sector_net_5d_yi"] = hit["net_5d_yi"] if hit else None
    st["sector_top5"] = bool(hit)


def _sector_checked(r: Dict[str, Any], focus: Dict[str, Any]) -> bool:
    """该票的板块资金榜数据是否可用（不可用时不因 sector_top5=false 降档）。"""
    kind = str(r.get("theme_kind") or "")
    nm = str(r.get("theme") or "")
    if kind not in ("industry", "concept") or not nm:
        return False
    return bool((focus.get(kind) or {}).get("available"))


def _flow_pattern(fd: dict) -> Tuple[Optional[str], Optional[int]]:
    """资金**形态**（逐日序列派生，纯标注：不进闸门、不进定档、不进排序键）。

    与 `_gate_daily` 的分工：闸门只回答"能不能要"（双负+仍在流出→挡），本函数回答
    "资金在怎么走"，把形态交给模型复核 —— 代码不做加减、不给权重。

    证据（2026-12-21 回测：955 只全市场随机、2026-04-28~12-18、事件级冷却 20 日）：
      · 先撤后回（20日<-10 且 5日>5）：48 次，T+5 超额 **+1.01pp**、中位 +0.18%
        （基准中位 −1.04%）、胜率 42%→**53%**；事件分布跨 7 个月，非单月行情。
        但 t=0.80 不显著，且口径很脆：5 日放宽到 >0 效果消失（超额 −0.12pp）、
        收紧到 >10 反而转负（中位 −1.90%）⇒ **只标注、不设阈值闸**。
      · 持续流入（20日>5 且 5日>5）：1743 次，T+5 超额 −0.63pp、**t=−2.83**（显著跑输）
        ⇒ 一直在进的票反而要防兑现。
      · 持续流出（20日<-10 且 5日<-5）：309 次，全市场下跌市里超额 +0.93pp（超跌反弹），
        但七池强票池里 T+3 −0.80%（趋势破位）⇒ 池/市场状态敏感，只标注不下结论。
      · 最大流出日位置（`flow_worst_pos`，1=5日内最早 … 5=数据日）：落在近 2 日(4-5)
        比落在前段(1-2) 的 T+3/T+5 差 **0.86pp**（20403 样本，两种口径一致）。

    Returns: (pattern 标签 或 None, 最大流出日位置 或 None)
    """
    days = [x for x in (fd.get("data") or []) if isinstance(x, dict)]
    r5 = _num(fd.get("recent_5d_net_ratio"))
    r20 = _num(fd.get("recent_20d_net_ratio"))
    worst_pos = None
    tails = days[-5:]
    nets = [_num(x.get("main_net")) for x in tails]
    if len(nets) == 5 and all(n is not None for n in nets) and min(nets) < 0:
        worst_pos = 5 - (4 - nets.index(min(nets)))
    if r5 is None or r20 is None:
        return None, worst_pos
    if r20 < -10 and r5 > 5:
        return "先撤后回", worst_pos
    if r20 > 5 and r5 > 5:
        return "持续流入", worst_pos
    if r20 < -10 and r5 < -5:
        return "持续流出", worst_pos
    return None, worst_pos


def _states(f: Dict[str, Any], flowd: Optional[dict],
            chip_rec: Optional[dict] = None,
            close: Optional[float] = None) -> Dict[str, Any]:
    """结构性状态标签：只给**离散事实**，不给分数、不给权重、不给加总过程。

    【为什么要这层】把 5 项加权后的 78.5 丢给写作模型，等于让它去复述算术；而人的
    判断顺序是"结构对不对 → 位置赔不赔 → 资金跟不跟 → 量价/筹码印证什么"。这里就
    按这个顺序输出标签，模型做组合与因果表述，不必也不许再折算成数字。
    """
    fd = flowd or {}
    pos, dist, vr = f.get("pos20"), f.get("dist_ma20_pct"), f.get("vol_ratio")
    r5 = _num(fd.get("recent_5d_net_ratio"))
    r20 = _num(fd.get("recent_20d_net_ratio"))
    if r5 is None and r20 is None:
        flow = "资金缺失"
    elif (r5 or 0) > 0 and (r20 or 0) > 0:
        flow = "5/20日双流入"
    elif (r5 or 0) > 0:
        flow = "仅5日流入"
    elif (r20 or 0) > 0:
        flow = "仅20日流入"
    else:
        flow = "5/20日双流出"
    out: Dict[str, Any] = {
        "structure": f.get("structure"),
        "position": (None if pos is None else
                     ("高位" if pos > 85 else ("偏高位" if pos > 70 else
                                              ("低位" if pos < 30 else "中位")))),
        "position_pct": pos,
        "bias": (None if dist is None else
                 ("乖离过大" if dist > 15 else
                  ("贴近均线" if abs(dist) <= 5 else "偏离均线"))),
        "bias_pct": dist,
        "volume": (None if vr is None else
                   ("放量" if vr >= 1.5 else ("缩量" if vr < 1 else "平量"))),
        "vol_ratio": vr,
        "flow": flow,
    }
    out["flow_pattern"], out["flow_worst_pos"] = _flow_pattern(fd)
    rec = chip_rec if isinstance(chip_rec, dict) else {}
    avg, pr = _num(rec.get("avg_cost")), _num(rec.get("profit_ratio"))
    if avg and close:
        d = round((float(close) / avg - 1) * 100, 2)
        out["chip_cost"] = ("成本上方" if d > 5 else
                            ("成本下方" if d < -5 else "成本附近"))
        out["chip_cost_pct"] = d
    else:
        out["chip_cost"], out["chip_cost_pct"] = None, None
    out["chip_profit"] = (None if pr is None else
                          ("浮盈重" if pr > 0.8 else
                           ("套牢重" if pr < 0.2 else "适中")))
    out["chip_conc"] = rec.get("concentration_90")
    evo = rec.get("evolution") if isinstance(rec.get("evolution"), dict) else {}
    out["chip_trend"] = evo.get("trend")
    out["chip_cost_change_pct"] = evo.get("cost_change_pct")
    out["chip_width_change_pp"] = evo.get("width_change_pp")
    # 均线 / MACD 形态（同一份 K 线算出，仅作参考标签）
    ta = rec.get("ta") if isinstance(rec.get("ta"), dict) else {}
    for k in ("macd_pos", "macd_cross", "macd_hist", "ma_align", "ma20_slope",
              "ma20_slope_pct", "ma_spread_pct", "above_ma_n", "ma_cross"):
        if ta.get(k) is not None:
            out[k] = ta[k]
    return out


def _judge(f: Dict[str, Any], w: Dict[str, Any], c: Dict[str, Any],
           states: Optional[Dict[str, Any]] = None,
           sector_checked: bool = False) -> Dict[str, Any]:
    """确定性结论 = **分层判据**（非补偿），不是 5 项加权求和。

    顺序（前一条命中即定档，后续不再翻）：
      ① 数据不足（无结构/无分）→ 证据不足
      ② 位置硬否决：乖离MA20>15% 且 20日位置>95 → 深亏高发区
      ③ 结构主档：均线空头 → 偏空区（资金/筹码再好也不改）
      ④ 高位不判机会：20日位置>85 或 乖离>15% → 最多观察区
      ⑤ 均线多头 + 非高位 + 资金非双流出 → 机会区；但以下先降为观察区：
        · 炸板龙头（lead_type=龙头 且 lead_kind=炸板）不判机会区
        · 所属板块未进资金榜前5（sector_top5=false，仅板块数据可用时判）
      ⑥ 其余（震荡/高位/资金缺失）→ 观察区
    量价、筹码只在 reasons 里做状态标注，**不参与加减**（参考项）。
    `score` 只用于 T+1 把握度与跨轮复测，**不参与定档**。
    """
    st = states or {}
    dist, pos = f.get("dist_ma20_pct"), f.get("pos20")
    struct = f.get("structure")
    score = w.get("score")
    reasons: List[str] = []
    if struct == "多头":
        reasons.append("均线多头")
    elif struct == "空头":
        reasons.append("均线空头")
    elif struct == "未知":
        reasons.append("均线缺失")
    if pos is not None:
        reasons.append(f"20日位置{st.get('position') or pos}")
    if dist is not None:
        reasons.append(f"乖离MA20={dist}%")
    if st.get("volume"):
        reasons.append(str(st["volume"]))
    if c.get("lead_type"):
        reasons.append(f"{c['lead_type']}"
                       + (f"·{c['lead_role']}" if c.get("lead_role") else "")
                       + ("(炸板)" if c.get("lead_kind") == "炸板" else ""))
    gd, gr = c.get("gate_daily") or {}, c.get("gate_rt") or {}
    if gd.get("r20") is not None:
        reasons.append(f"20日资金净占比{gd['r20']}%")
    if gr.get("total_yi") is not None:
        reasons.append(f"当日分钟净额{gr['total_yi']}亿")
    if st.get("chip_cost_pct") is not None:
        reasons.append(f"筹码成本{st['chip_cost']}{st['chip_cost_pct']:+.1f}%")

    # ① 数据不足
    if score is None or struct == "未知":
        return {"verdict": "证据不足", "reasons": reasons[:5] or ["K线/资金均缺失"]}
    # ② 位置硬否决
    if dist is not None and pos is not None and dist > 15 and pos > 95:
        return {"verdict": "深亏高发区",
                "reasons": [f"乖离MA20={dist}%>15", f"20日位置={pos}>95"]}
    # ③ 结构主档
    if struct == "空头":
        return {"verdict": "偏空区", "reasons": reasons[:5]}
    # ④ 高位不判机会
    high = ((pos is not None and pos > 85) or (dist is not None and dist > 15))
    flow_bad = st.get("flow") == "5/20日双流出"
    # ⑤/⑥
    verdict = ("机会区" if (struct == "多头" and not high and not flow_bad)
               else "观察区")
    if verdict == "机会区":
        flags: List[str] = []
        # 2026-12-22 用户裁定：炸板龙头、板块未进资金榜前5 均不判机会区（降为观察区）
        if c.get("lead_type") == "龙头" and c.get("lead_kind") == "炸板":
            flags.append("炸板龙头不判机会区")
        if sector_checked and st.get("sector_top5") is False:
            flags.append("所属板块未进资金榜前5")
        if flags:
            verdict = "观察区"
            reasons = flags + reasons
    return {"verdict": verdict, "reasons": reasons[:5]}


def _horizons(f: Dict[str, Any], w: Dict[str, Any], verdict: str,
              st: Optional[Dict[str, Any]] = None,
              cautious: bool = False,
              sector_top5: Optional[bool] = None) -> Dict[str, Any]:
    """三档方向：T+1 由分档决定，T+3/T+5 **条件推导**（不再复制分档）。

    为什么不让三档同向：复制出来的 T+3 恒等于 T+1、T+5 恒中性，等于把一句话说三遍，
    复盘时也没法区分"短线对但中线错"。所以：
      · T+3 = 趋势+资金是否还在：结构多头、20日位置≤95、资金未双流出、筹码非派发
      · T+5 = 环境+主线是否支持：市场不谨慎、板块进资金榜前5、筹码非派发
    只有 T+1 给把握度（复测分整数化，不代表概率）。
    """
    score = w.get("score")
    ma5, ma10 = f.get("ma5"), f.get("ma10")
    st = st or {}
    stop = round((ma5 or 0) * 0.985, 2) if ma5 else None
    if verdict in ("深亏高发区", "证据不足") or score is None:
        return {"T+1": {"direction": "证据不足", "reason": "位置/数据否决"}}
    t1 = {"机会区": "看多", "偏空区": "看空"}.get(verdict, "中性")
    pos = _num(st.get("position_pct"))
    flow = str(st.get("flow") or "")
    trend = str(st.get("chip_trend") or "")
    structure = str(st.get("structure") or "")
    if verdict == "偏空区":
        t3 = "看空"
        t5 = "看空" if cautious else "中性"
    elif verdict == "机会区":
        # T+3：趋势与资金是否还在（位置已很高或筹码在派发就不指望延续）
        t3 = ("看多" if (structure == "多头" and (pos is None or pos <= 95)
                        and "流出" not in flow and "派发" not in trend) else "中性")
        # T+5：环境与主线（市场谨慎/板块不在资金榜前5/筹码派发 → 不给多头预期）
        t5 = "看多" if (not cautious and sector_top5 and "派发" not in trend) else "中性"
    else:
        # 观察区不参与交易，就不造方向（否则复盘会多出"看多但没让买"的矛盾样本）
        t3 = t5 = "中性"
    return {
        "T+1": {"direction": t1,
                "confidence": (max(55, min(85, int(round(score)))) if t1 == "看多" else None),
                "trigger": f"站稳MA5({ma5})" if ma5 else None,
                "invalidate": f"跌破MA5({stop})" if stop else None},
        "T+3": {"direction": t3,
                "basis": ("结构/资金/筹码延续" if t3 == "看多" else "趋势或资金不支持"),
                "trigger": f"站稳MA10({ma10})" if ma10 else None,
                "invalidate": f"跌破MA10({ma10})" if ma10 else None},
        "T+5": {"direction": t5,
                "basis": ("环境与主线支持" if t5 == "看多" else
                          ("市场谨慎" if cautious else "板块未进资金榜前5/筹码派发"))},
    }


def _valid_to_map(day: str) -> Dict[str, str]:
    """T+1/T+3/T+5 的有效截止日（**交易日历**，不是自然日加天数）。"""
    out: Dict[str, str] = {}
    try:
        from .....utils.trading_calendar import next_trading_day
        for tf, n in (("T+1", 1), ("T+3", 3), ("T+5", 5)):
            out[tf] = str(next_trading_day(day, n))[:10]
    except Exception:
        pass
    return out


def _buy_plan(f: Dict[str, Any], hz: Dict[str, Any],
              valid_to: Dict[str, str]) -> Dict[str, Any]:
    """用户视角的买点：**买什么价位、到哪天有效**（确定性，不含预测）。

    区间 = 回踩到 MA5 附近（上沿 MA5×1.01），下沿取 MA10 与 MA5×0.97 的较高者
    （MA10 在下方时就是"跌到这里算趋势未破"的下界）；若已远离 MA5（现价 >
    MA5×1.03），区间整体上移为等回踩 MA5，避免给出当天接不到的价。
    止损 = **区间下沿 × 0.985**，不能再用 MA5×0.985：MA10 明显低于 MA5 时（急涨票）
    MA5 止损会落在买入区间内部 —— 在下沿买入即已破止损，属自相矛盾（12-18 实测
    002881 止损 39.33 落在区间 38.73~40.33 内）。
    """
    ma5, ma10 = _num(f.get("ma5")), _num(f.get("ma10"))
    close = _num(f.get("close"))
    if not ma5 or not close:
        return {}
    hi = round(ma5 * 1.01, 2)
    lo = round(max([x for x in (ma10, ma5 * 0.97) if x] or [ma5 * 0.97]), 2)
    if close > ma5 * 1.03 or hi < lo:
        lo, hi = round(ma5 * 0.99, 2), round(ma5 * 1.015, 2)
    last_bull = None
    for tf in ("T+5", "T+3", "T+1"):
        if (hz.get(tf) or {}).get("direction") == "看多":
            last_bull = valid_to.get(tf)
            break
    return {"zone": [lo, hi], "stop": round(lo * 0.985, 2),
            "valid_to": valid_to, "hold_until": last_bull or valid_to.get("T+1")}


def _live_state(c: Dict[str, Any], vw: Dict[str, Any]) -> Dict[str, Any]:
    """盘中「实时位置」：现价相对**买点区间/止损**的关系（买不买得到，而不是好不好）。

    盘后报告里买点只是一张价目表；盘中必须回答"现在能不能买"：
      · 已进入区间 → 可以按计划接；
      · 高于上沿   → 等回踩，别追；
      · 跌破止损   → 今天这单作废（形态没坏、价位已废）。
    只做**相对买点**的判定，不改 verdict（定档归日线判据，避免实时抖动改判）。
    """
    st = c.get("states") or {}
    plan = c.get("buy_plan") or {}
    zone = plan.get("zone") or []
    px = _num(vw.get("last"))
    out: Dict[str, Any] = {
        "last": px,
        "change_pct": c.get("live_change_pct"),
        "fund_ratio": c.get("live_fund_ratio"),
        "vwap": st.get("vwap"), "px_vs_vwap": st.get("px_vs_vwap"),
        "zone": zone, "stop": plan.get("stop"),
        "zone_state": None, "in_zone": None, "above_zone_pct": None,
        "below_stop": None,
    }
    seg1, seg2 = _num(c.get("seg1_yi")), _num(c.get("seg2_yi"))
    if seg1 is not None or seg2 is not None:
        out["min_net_yi"] = round((seg1 or 0) + (seg2 or 0), 2)
    if out["change_pct"] is None and px is not None:
        # 盘中数据日 = 上一交易日，其收盘价就是今日前收 ⇒ 现价/数据日收盘−1 = 当日涨幅
        prev_close = _num(c.get("close"))
        if prev_close:
            out["change_pct"] = round((px / prev_close - 1) * 100, 2)
    if px is None or len(zone) != 2:
        return out
    lo, hi = float(zone[0]), float(zone[1])
    stop = _num(plan.get("stop"))
    out["above_zone_pct"] = round((px / hi - 1) * 100, 2)
    out["in_zone"] = bool(lo <= px <= hi)
    out["below_stop"] = bool(stop is not None and px < stop)
    out["zone_state"] = ("已进入买点区间" if out["in_zone"] else
                         "已跌破止损，今日不买" if out["below_stop"] else
                         "高于区间上沿，等回踩" if px > hi else "低于区间，观察能否收回")
    return out


def _close_auction_view(cands: List[dict], kept: Dict[str, Any],
                        session: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """收盘竞价异动（规则⑤，盘后观察级，不下结论）。

    量 = kline_1m 尾盘窗口：`tail3_ret`（14:57→15:00）、`cl5_ret`、`cl5_vr`（量比）。
    异动 = |cl5_ret| ≥ QD_SCR_CAU_RET(1.0%) 或 尾盘量比 ≥ QD_SCR_CAU_VR(2.0) 且
    |tail3_ret| ≥ 0.3%。只做"观察/标注"，不给方向、不给买点。
    """
    if session.get("mode") != "postmarket":
        return None
    ret_thr = _envf("QD_SCR_CAU_RET", 1.0)
    vr_thr = _envf("QD_SCR_CAU_VR", 2.0)
    rows, miss = [], 0
    for c in cands:
        rec = (kept.get(c["code"]) or {}).get("close_auction") or c.get("close_auction")
        if not isinstance(rec, dict) or not rec:
            miss += 1
            continue
        r = _num(rec.get("cl5_ret"))
        t3 = _num(rec.get("tail3_ret"))
        vr = _num(rec.get("cl5_vr"))
        flag = None
        if r is not None and abs(r) >= ret_thr:
            flag = "抢筹" if r > 0 else "抛压"
        elif vr is not None and vr >= vr_thr and t3 is not None and abs(t3) >= 0.3:
            flag = "抢筹" if t3 > 0 else "抛压"
        rows.append({"code": c["code"], "name": c.get("name"),
                     "cl5_ret": r, "tail3_ret": t3, "cl5_vr": vr, "flag": flag})
    anom = [x for x in rows if x["flag"]]
    return {
        "caliber": "kline_1m 尾盘 14:55~15:00（14:58/14:59 集合竞价无连续成交，常态 4 根 bar）",
        "level": "观察级：只标异动，不给方向/买点",
        "rows": rows,
        "anomalies": anom,
        "counts": {"samples": len(rows), "anomalies": len(anom), "missing": miss},
    }


def _summarize(cands: List[dict], blocked: List[dict], market: Dict[str, Any],
               focus: Dict[str, Any], cau: Optional[Dict[str, Any]],
               session: Dict[str, Any], day: str) -> Dict[str, Any]:
    """首行结论（确定性生成，写作层原样复制，不改口径）。

    标题/首行一律**日期锚定**（不写"明日/今天"）：凌晨/盘前跑时数据日是上一交易日，
    相对日期会与用户墙钟打架（实测 002045：数据日 12-17 的"明日"就是 12-18 开盘）。
    """
    buy = [c for c in cands if c.get("verdict") == "机会区"]
    avoid = [c for c in cands if c.get("verdict") in ("偏空区", "深亏高发区")]
    watch = [c for c in cands if c.get("verdict") == "观察区"]
    top_ind = [x.get("name") for x in ((focus.get("industry") or {}).get("top") or [])][:3]

    def _fmt(rows: List[dict], n: int = 8) -> str:
        return "、".join(f"{r.get('code')} {r.get('name')}".strip() for r in rows[:n])

    parts = []
    mn = market.get("main_net_yi")
    if mn is not None:
        asof = str(market.get("main_net_as_of") or "")
        parts.append(f"大盘资金 {mn:+.2f} 亿"
                     + (f"（{asof[11:16]} 快照）" if asof else ""))
    if market.get("zt") is not None:
        parts.append(f"涨停 {market.get('zt')}／炸板 {market.get('broken')}"
                     f"（炸板率 {market.get('broken_rate')}%）")
    if top_ind:
        parts.append("行业资金前三：" + "、".join(str(x) for x in top_ind if x))
    parts.append(f"可买 {len(buy)} 只" + (f"：{_fmt(buy)}" if buy else ""))
    if watch:
        parts.append(f"观察 {len(watch)} 只")
    if avoid:
        parts.append(f"回避 {len(avoid)} 只：{_fmt(avoid, 5)}")
    if blocked:
        parts.append(f"资金闸挡下 {len(blocked)} 只")
    if cau:
        n = cau.get("counts", {}).get("anomalies") or 0
        parts.append(f"收盘竞价异动 {n} 只")
    head = "；".join(parts)
    title = (f"{day} 收盘复盘（数据截至 {day} 收盘）" if not session.get("is_intraday")
             else f"{day} 数据 + {session.get('hhmm')} 盘中实时")
    return {
        "title": title,
        "headline": head,
        "session_mode": session.get("mode"),
        "buyable": [c.get("code") for c in buy],
        # 可买票的**执行字段**必须住在 summary（2026-12-22）：
        # run_skill 的预览按"整条目从尾部丢"裁剪（scripts/skill_run.py::_build_preview），
        # `candidates` 全量明细被裁掉时，买点/止损/把握度会一起消失，模型只能写
        # "待补"（实测 002439 交付被证据自审判降级）。summary 是小结构、恒不被裁，
        # 故把"买什么价、止损多少、三视界方向"复述在这里；明细仍以 candidates 为准。
        "buyable_detail": [
            {
                "code": c.get("code"), "name": c.get("name"),
                "zone": (c.get("buy_plan") or {}).get("zone"),
                "stop": (c.get("buy_plan") or {}).get("stop"),
                "verdict": c.get("verdict"),
                "confidence": ((c.get("horizons") or {}).get("T+1") or {}).get("confidence"),
                "hz_dir": {tf: ((c.get("horizons") or {}).get(tf) or {}).get("direction")
                           for tf in ("T+1", "T+3", "T+5")},
            }
            for c in buy
        ],
        "watch": [c.get("code") for c in watch],
        "avoid": [c.get("code") for c in avoid],
        "blocked": [c.get("code") for c in blocked],
        "close_auction_anomalies": [x.get("code") for x in (cau or {}).get("anomalies") or []],
    }


# ── 入口 ────────────────────────────────────────────────────────────────

_ACTION_BY_DIR = {"看多": "buy", "看空": "sell", "中性": "hold", "证据不足": "skip"}

# 判定语义 → 盘后「期望方向」（2026-12-21，TraeCode：命中率信号断点修复）
#
# 【断在哪】`_judge` 的产出是**分层档位**（机会区/观察区/偏空区/深亏高发区/证据不足），
#   而 evaluator 只按 `action` 的三态方向（buy/sell/hold/skip）判对错。
#   实测 117 行逐票 trace 里 `correct` 只有 1 行非空：因为 `_horizons` 的 direction
#   绝大多数是「中性/证据不足」⇒ action=hold/skip ⇒ evaluator 判 neutral ⇒
#   `correct=NULL`。**T+N 的 pnl 全有值（17 条，含 +10.01%），判定规则把它们丢了**。
#
# 【怎么修】把档位的**期望方向**显式落进 factors.expect，由 evaluator 通用读取
#   （evaluator 不出现任何技能名/领域词，只认 up/down/either 三个值）。
#   语义口径 = **pnl 的符号**（不套 `DIRECTION_THRESHOLD=0.3%`）：
#   命中率要回答的是「选的票赚没赚钱」，不是「方向有没有超过成本线」。
#
# 【为什么观察区也记 up】观察区 = 「有结构但不能追」的观察名单，期望仍是不跌；
#   与机会区分开记不是靠 expect（两者同为 up），而是靠 factors.verdict ——
#   盘后按 verdict 分档统计，才能回答「机会区是否真的比观察区准」这个判据有效性问题。
_EXPECT_BY_VERDICT = {
    "机会区": "up",
    "观察区": "up",
    "偏空区": "down",
    "深亏高发区": "down",
    "证据不足": "either",
}


def _expect_of(verdict: str) -> str:
    """档位 → 期望方向（up/down/either）。未登记档位按 either（不纳入命中率，不猜）。"""
    return _EXPECT_BY_VERDICT.get(str(verdict or "").strip(), "either")


def _frame_ctx(day: str) -> Dict[str, Any]:
    """当天**情境帧**里的 regime / vol_bucket（条件化胜率的分格键）。

    【为什么读归档而不是现算】`chain/context_frame` 是情境口径的**唯一真源**
    （阈值走 `QD_CF_*`、当日帧由盘后任务 15:31 落地、同 as_of 幂等覆盖）。
    在技能里另算一遍等于造第二套口径，下次必然分叉。这里只读当天那一条。

    【取不到就留空】帧未生成/该日缺失 ⇒ 返回空 dict，factors 里不写这两个键。
    下游（卡片/统计）按「未知」处理，绝不猜 —— 猜错的条件键比没有更糟。
    """
    try:
        from app.agent.chain.context_frame import load_frames
        want = str(day or "")[:10]
        if not want:
            return {}
        for fr in reversed(load_frames() or []):
            if str(fr.get("as_of") or "")[:10] == want:
                out = {}
                if fr.get("regime"):
                    out["regime"] = fr["regime"]
                if fr.get("vol_bucket"):
                    out["vol_bucket"] = fr["vol_bucket"]
                return out
    except Exception:
        pass
    return {}


def _persist_judgments(cands: List[dict], day: str,
                       session: Dict[str, Any]) -> Dict[str, Any]:
    """把每只候选的 T+1/T+3/T+5 判断写进 `qd_agent_traces`，进入盘后 T+N 复盘。

    【为什么这么写】复盘链路 `evaluator.auto_evaluate → evaluate_pending` 只扫
    `parent_id IS NULL AND exit_date IS NULL AND status='ok' AND stock_code<>''` 的
    **根节点**，按 `timeframe`（`label_spec.resolve_hold_days`）用交易日历算成熟日，
    再把 pnl/correct 写回同一行。所以必须：根节点 + **每个视界一行**。
    方向经 `action` 映射（buy/sell/hold/skip）；**对错判定不走 action**，而走
    `factors.expect`（见 `_EXPECT_BY_VERDICT`）——否则中性/证据不足档永远判不出对错。

    【只在盘后写】盘中的候选顺序与判定随分钟变化，写进去是噪声样本；盘后定稿才落库。
    【委托内核】落库行为（根节点 + 每视界一行 + 幂等 + 写 `factors.expect`）统一在
    `chain/judgment.record_judgments` —— 本函数只把候选整理成通用判定项。
    这样"判定落库"不再由技能私有实现，删掉/换掉技能不影响主链路的回评入口。
    """
    if session.get("is_intraday"):
        return {"written": 0, "skipped": "盘中不落库（判定未定稿）"}
    if str(os.getenv("QD_SCR_TRACE", "1")).lower() in ("0", "false", "off"):
        return {"written": 0, "skipped": "QD_SCR_TRACE 已关闭"}
    if not cands:
        return {"written": 0, "skipped": "无候选"}
    # 记账名：框架在派发时按档位写好 `QD_SKILL_TRACE_NAME`（`market-screener@strict`
    # 这类分账名，见 `exec/skill_params.trace_name`）；复盘回放仍可用
    # `QD_SCR_TRACE_NAME` 强制换名（优先级更高，技能自身的老接口）。
    trace_name = (os.getenv("QD_SCR_TRACE_NAME", "") or
                  os.getenv("QD_SKILL_TRACE_NAME", "") or "market-screener")
    items: List[dict] = []
    for c in cands:
        code = str(c.get("code") or "")
        if not code:
            continue
        hz = c.get("horizons") or {}
        t1 = hz.get("T+1") or {}
        items.append({
            "code": code,
            "name": c.get("name"),
            # 对错判定的唯一依据（技能领域知识：档位 → 期望方向）
            "expect": _expect_of(c.get("verdict")),
            "verdict": c.get("verdict"),
            "direction": str(t1.get("direction") or "证据不足"),
            "score": c.get("score"),
            "confidence": t1.get("confidence"),
            "analysis": f"{c.get('verdict')}｜" + "；".join(
                [str(x) for x in (c.get("reasons") or [])][:3]),
            "factors": {
                **{k: c.get(k) for k in
                   ("rank", "theme", "theme_kind", "lead_type", "lead_role",
                    "lead_kind", "states", "chip", "gate_daily", "buy_plan")
                   if c.get(k) is not None},
                # 各视界方向（人工复盘用；对错判定统一走 expect）
                "hz_dir": {tf: (hz.get(tf) or {}).get("direction")
                           for tf in ("T+1", "T+3", "T+5")},
            },
        })
    try:
        from app.agent.chain.judgment import record_judgments
        return record_judgments(items, day, trace_name, "market-screener",
                                ctx=_frame_ctx(day))
    except Exception as e:
        return {"written": 0, "error": f"{type(e).__name__}: {e}"}


def run(day: str = "", max_candidates: int = 10) -> Dict[str, Any]:
    """全市场短中线选股（一次取数 + 确定性判读 + 两道资金闸）。

    Args:
        day: 目标交易日 YYYY-MM-DD；空 = 当前数据日（盘前/盘中取上一交易日）
        max_candidates: 可买候选上限（默认 10，≤10；档位可在框架层再夹紧）

    Returns:
        {"ok", "day", "session", "market", "sector_focus", "summary",
         "candidates", "gate_blocked", "live_watch", "close_auction", "counts",
         "unknowns", "source_errors", "cache_hits", "caliber", "report_guide"}
        `caliber` 内含 profile 与各阈值实际值（参数审计面）。

    Note:
        档位/覆盖由**框架层**处理（`exec/skill_params.prepare`）：它在调用本函数前
        把 `params.yaml` 声明的覆盖写进子进程 env，本函数只用 `_envf/_envi` 现读，
        因此这里**不含任何参数解析逻辑**——换技能不需要重写这一套。
    """
    day = _resolve_day(day)
    session = _session(day)
    intraday = bool(session.get("is_intraday"))
    max_n = max(1, min(int(max_candidates or 10), 10))
    unknowns: List[str] = []
    source_errors: Dict[str, str] = {}
    cache_hits: List[str] = []
    today = datetime.now().strftime("%Y-%m-%d")

    # ── 1. 市场源（串行：并发会互抢连接池，把单段耗时搅成不可复现的噪声）
    lhb_ready = _lhb_ready(day, session["hhmm"], today)
    if not lhb_ready:
        unknowns.append(f"龙虎榜未发布（{day} 17:00 后才出）：lhb 池本轮不纳入")
    # 收盘竞价 15:00 门控（规则⑦）：当日 15:00 前 kline_1m 还没有 15:00 那根 bar；
    # 历史日（day < today）尾盘早已定稿，直接可取——这里不能只看墙钟。
    cau_ready = (day < today) or (day == today and session["hhmm"] >= "15:00")
    with_cau = (session["mode"] == "postmarket") and cau_ready
    screen, e_sp, hit = _fetch_screen(day, lhb_ready, with_cau)
    if hit:
        cache_hits.append("screen_pool")
    limit_res, e_lim, hit = _fetch_limit(day)
    if hit:
        cache_hits.append("stock_rank")
    flow_rt, e_rt, hit = _fetch_flow_rt(intraday, day, intraday)
    if hit:
        cache_hits.append("market_flow_realtime")
    flow_daily, e_dl, hit = _fetch_flow_daily(_envi("QD_SCR_FLOW_DAYS", 5), day)
    if hit:
        cache_hits.append("market_flow_daily")
    sector: Dict[str, dict] = {}
    if not intraday:
        sector, e_sec = _fetch_sector_daily(day, _envi("QD_SCR_SECTOR_DAYS", 20))
        for k, v in (e_sec or {}).items():
            source_errors[f"sector_flow_daily[{k}]"] = v
    for key, err in (("screen_pool", e_sp), ("stock_rank", e_lim),
                     ("market_flow_realtime", e_rt), ("market_flow_daily", e_dl)):
        if err:
            source_errors[key] = err
    if e_sp:
        unknowns.append("候选宇宙未获取（screen_pool 失败）")
    if e_lim:
        unknowns.append("涨停/炸板计数未获取")
    if e_rt or e_dl:
        unknowns.append("大盘资金方向未获取")

    # 市场/板块聚焦提前算：_judge 的 sector_top5 降档依赖它（后续 regime/写作复用同一份）
    market = _market_view(limit_res, flow_rt, flow_daily)
    focus = _sector_focus(flow_rt, sector, market, intraday)
    sec_idx = _sector_index(focus)

    pools = (screen or {}).get("pools") or {}
    kept = (screen or {}).get("kept") or {}
    zt_map = pools.get("zt") or {}
    broken_map = pools.get("broken") or {}
    cau_meta = (screen or {}).get("close_auction") or {}
    # 盘中"资金为王"：在七池全量大池（已随 screen_pool 落盘缓存）上按实时资金排序，
    # 不再从零重筛，也不再死守昨天过关的那十几只。
    live_watch: List[dict] = []
    watch_scored = 0      # 七池里"可评估"（有价、有资金比）的只数 = 参与资金排序的只数
    watch_ranked = 0      # 实际返回的只数，**恒等于 len(live_watch)**（口径与 live_watch 统一）
    ranked: List[dict] = []
    if intraday:
        ranked, e_watch = _live_watch(pools, kept)
        if e_watch:
            unknowns.append(f"盘中资金前列未获取：{e_watch}")
        live_watch = ranked[:_envi("QD_SCR_LIVE_TOPN", 30)]
        watch_scored = len(ranked)
        watch_ranked = len(live_watch)

    # ── 2. 候选池（非封板）+ 龙头档 + 规则③排序
    # 龙头输入 = 当日「触及涨停」全表（封板 ∪ 炸板，时间取分时首次涨停）：
    # 盘后也用这份历史分时辨认，盘中不另立口径，只随新增涨停刷新顺序。
    touch = _touch_map(zt_map, broken_map)
    # 盘中"谁先领涨"只在**已有龙头/跟风梯队**内重排（不重扫整个板块）：
    # 领涨 = 量价齐升（涨幅 + 资金流入同时靠前）；盘后不需要实时量价，走分时涨停时间。
    live: Dict[str, Dict[str, float]] = {}
    if intraday and touch:
        live, e_live = _live_quotes(list(touch))
        if e_live:
            source_errors["cross_section"] = e_live
            unknowns.append("盘中实时量价未获取：龙头退回按分时涨停时间认定")
        elif not live:
            unknowns.append("盘中实时量价为空（快照断档）：龙头退回按分时涨停时间认定")
    # 盘中也在**全部过闸候选**里选（含当日封板票）：封板票是「板块强度 + 龙头地位」的
    # 唯一证据（2026-12-21 用户口径："在 106 只股里选"）。盘中买不进 ⇒ 标
    # `tradable=False`、买点置空，规则⑤从"删票"改为"标记"。
    rows = _kept_rows(kept, zt_map, broken_map, include_zt=True)
    if intraday:
        for _r in rows:
            _r["tradable"] = not bool(_r.get("limit_up"))
    themes = _theme_map([r["code"] for r in rows] + list(touch), touch,
                        live=live, intraday=intraday)
    for r in rows:
        r.update(themes.get(r["code"]) or {})
    # 盘中「看谁」交给实时资金：预排序按 `fund_ratio` 降序（同额再按规则③兜底），
    # 规则③（龙头档→|2−连板|→封单↓→代码）退为**盘后专用**。
    # 只换次序、不换判据：`verdict`/分层判据/买点仍由同一套函数算，闸1 名额机制不变。
    if intraday and ranked:
        fund_of = {x["code"]: x["fund_ratio"] for x in ranked}
        ordered = sorted(rows, key=lambda r: (r["code"] not in fund_of,
                                              -(fund_of.get(r["code"]) or 0.0),
                                              _rank_key(r)))
    else:
        ordered = sorted(rows, key=_rank_key)
    if not ordered:
        unknowns.append("候选为空：七池未产出或过滤后无票（空也是结论）")

    # ── 3. 闸1（个股日线资金）：**全部候选**都过闸（原来只查预排序前 20 只，
    # 等于用排序先替资金做了一次否决）；取数按 20 只分块，不漏票。
    short = ordered
    flow1, e_f1, hit1 = _fetch_stock_flow_daily([r["code"] for r in short], day)
    if hit1:
        cache_hits.append(f"stock_flow_daily({hit1})")
    if e_f1:
        source_errors["stock_flow_daily"] = e_f1
    blocked: List[dict] = []
    passed1: List[dict] = []
    for r in short:
        g = _gate_daily(flow1.get(r["code"]))
        r["gate_daily"] = g
        if g["pass"] is False:
            # 被挡原因取**决定性那一句**（前两条只是 20日/5日 数值本身）
            blocked.append({"code": r["code"], "name": r.get("name"),
                            "gate": "日线资金", "block": g.get("block"),
                            "reasons": g["reasons"][2:] or g["reasons"][:2]})
        else:
            passed1.append(r)
    if any(r["gate_daily"].get("pass") is None for r in short):
        unknowns.append("部分候选的 20日/5日资金未获取（该票资金闸按「未获取」处理）")

    # ── 4. 规则③截断：前 max_n + 「<3板 且 强封单+开板0」追加
    seal_min = _envf("QD_SCR_SEAL_MIN_YI", 0.5)
    final = passed1[:max_n]
    extra = [r for r in passed1[max_n:] if _append_ok(r, seal_min)]
    final += extra[:_envi("QD_SCR_APPEND_MAX", 5)]

    # ── 5. K线（≤20）+ 闸2（盘中分钟资金）
    codes = [r["code"] for r in final]
    kline, e_kl, hit = _fetch_kline(codes, day)
    if hit:
        cache_hits.append("get_kline")
    if e_kl:
        source_errors["get_kline"] = e_kl
        unknowns.append("候选 K 线未获取（结构/位置/触发位不可算）")
    seg_map: Dict[str, dict] = {}
    if intraday and codes:
        rt_map, e_rt2, hit = _fetch_stock_flow_rt(codes, day, intraday)
        if hit:
            cache_hits.append("stock_flow_realtime")
        if e_rt2:
            source_errors["stock_flow_realtime"] = e_rt2
        for c in codes:
            seg_map[c] = _segments(rt_map.get(c), _envi("QD_SCR_SEG_MIN", 5))
        if not any(v.get("available") for v in seg_map.values()):
            unknowns.append("分钟级资金序列未获取（段1/段2 缺失，权重按段3 归一）")

    # ── 6. 逐票判读
    scale = _envf("QD_SCR_SEG_SCALE_YI", 0.3)
    # 筹码（段3 一项）：日频定稿，按 code+day 缓存；只对最终候选算，控速度
    chip_map, e_chip, _chip_hit = _fetch_chip([r["code"] for r in final], day)
    if e_chip:
        source_errors["chip_distribution"] = e_chip
    if not chip_map:
        unknowns.append("筹码分布未获取（段3 的筹码项不计权，成本/集中度缺失）")
    # 盘中 VWAP：只对最终候选取（快照分钟口径，盘后无此概念）
    vwap_map: Dict[str, dict] = {}
    if intraday:
        vwap_map, e_vw = _vwap_intraday([r["code"] for r in final],
                                        str(session.get("hhmm") or ""))
        if e_vw:
            source_errors["snap_panel"] = e_vw
        elif not vwap_map:
            unknowns.append("盘中 VWAP 未获取（快照断档）：现价与均价关系缺失")
    cands: List[dict] = []
    for r in final:
        f = _facts(r["code"], kline)
        flowd = flow1.get(r["code"]) or {}
        rec_c = chip_map.get(r["code"])
        cs = _chip_score(rec_c, f.get("close"))
        s3 = _score3(f, flowd, cs)
        st = _states(f, flowd, rec_c, f.get("close"))
        if r.get("lead_rank") and r.get("theme_zt_count"):
            # 板块内涨停时间名次（当日梯队内，越小越早）
            st["theme_rank"] = f"{r['lead_rank']}/{r['theme_zt_count']}"
        vw = vwap_map.get(r["code"])
        if vw:
            st["vwap"] = vw["vwap"]
            st["dist_vwap_pct"] = vw["dist_vwap_pct"]
            st["px_vs_vwap"] = vw["px_vs_vwap"]
        seg = seg_map.get(r["code"]) or {}
        s1 = _tanh_score(seg.get("seg1_yi"), scale) if seg.get("available") else None
        s2 = _tanh_score(seg.get("seg2_yi"), scale) if seg.get("available") else None
        w = _weighted(s1, s2, s3["score"], intraday)
        gr = _gate_rt(seg) if intraday else {"pass": None, "total_yi": None,
                                             "reasons": ["盘后无盘中资金闸"]}
        r["gate_rt"] = gr
        if gr.get("pass") is False:
            blocked.append({"code": r["code"], "name": r.get("name"),
                            "gate": "盘中资金", "reasons": gr["reasons"]})
            continue
        _stamp_sector(st, r, sec_idx)
        judged = _judge(f, w, r, st,
                        sector_checked=_sector_checked(r, focus))
        cands.append({
            **r, **f,
            # score 只用于 T+1 把握度与跨轮复测；**不再外露 weights/分项**，
            # 免得写作模型顺着权重做二次加权（算术归代码，判断归模型）
            "score": w.get("score"),
            "segments_used": w.get("segments"),
            "states": st,
            "chip": _chip_block(rec_c, f.get("close")),
            "seg1_yi": seg.get("seg1_yi"), "seg2_yi": seg.get("seg2_yi"),
            "rt_as_of": seg.get("as_of"),
            "verdict": judged["verdict"],
            "reasons": judged["reasons"] + cs.get("reasons", []),
        })

    # 规则③的排序结果就是最终顺序：给显式 rank，写作层按它输出（禁止按 score 重排）
    for i, c in enumerate(cands, 1):
        c["rank"] = i

    # ── 7. 收盘竞价（market/focus 已在前面算好，供 verdict 降档用）
    # 盘中三层事实（大盘 → 板块 → 范围提示）：只作参考，不改 verdict、不删候选
    regime: Dict[str, Any] = {}
    if intraday:
        from .....data_sources.screen_query import snapshot_latest
        _snap, e_snap = _safe("snapshot_latest", snapshot_latest)
        if e_snap:
            unknowns.append(f"盘中大盘/板块强度未获取：{e_snap}")
        elif _snap:
            regime = _intraday_regime(_snap, focus)
    # 三视界方向 + 买点要等板块名次落定后再算（T+5 依赖「板块是否进资金榜前5」）
    valid_to = _valid_to_map(day)
    for c in cands:
        st_c = c.get("states") or {}
        c["horizons"] = _horizons(c, {"score": c.get("score")}, c["verdict"], st_c,
                                 bool(market.get("cautious")), st_c.get("sector_top5"))
        c["buy_plan"] = _buy_plan(c, c["horizons"], valid_to)
        if intraday and c.get("limit_up"):
            _bp = c["buy_plan"] or {}
            c["tradable"] = False
            c["buy_plan"] = {"zone": None, "stop": None,
                             "valid_to": _bp.get("valid_to"),
                             "hold_until": _bp.get("hold_until"),
                             "reason": "当日封板，盘中买不进；次日回踩区间才有效"}
        if intraday:
            c["live"] = _live_state(c, vwap_map.get(c["code"]) or {})
    if not intraday and not sector:
        unknowns.append("板块日线资金未获取（板块资金聚焦为空）")
    cau = _close_auction_view(cands, kept, session)
    if cau is not None:
        if cau["counts"]["samples"] == 0:
            unknowns.append("收盘竞价样本为空（15:00 那根 bar 或 14:57 前收缺失）")
        if (cau_meta or {}).get("missing"):
            unknowns.append(f"收盘竞价缺失 {len(cau_meta['missing'])} 只（尾盘 bar 不足/前收缺失）")

    # 盘后落库 → 进入 T+N 复盘（evaluator.auto_evaluate 每日扫 pending 根节点）
    trace = _persist_judgments(cands, day, session)
    return {
        "ok": True,
        "day": day,
        "next_trade_day": _next_day(day),
        "session": session,
        "trace": trace,
        "caliber": {
            # 生效档位由框架层写入 env（`exec/skill_params`）；阈值实际值在下方
            # 各条里由 _envf 现读 —— 「回执写的」与「判据用的」必然同一套。
            "profile": os.getenv("QD_SKILL_PROFILE", "standard"),
            "max_candidates": max_n,
            "universe": ("七池聚合 → MA10/MA20 多头 + 换手≥4% 过滤；"
                         "封板票**只在盘中剔除**（已封住买不到），盘前/盘后并入候选"),
            "wave": (f"波次=连续 {_envi('QD_SCR_WAVE_BREAK_DAYS', 3)} 个无涨停日断波，"
                     f"窗口涨停占比严格>{_envf('QD_SCR_WAVE_MIN_DENSITY', 0.5)}；"
                     "波首=断波后首个涨停"),
            "leader": ("**盘后**：同板块/概念内（细分行业优先，成员≥2；行业单只才用去噪概念）"
                       "**当日最先涨停**者=龙一，在整个板块/概念成员中选（封板 ∪ 炸板，"
                       "时间取分时首次涨停）；**排序先比封住/没封住、再比时间**"
                       "（炸板只能算「触及涨停」，须让位于封板票；竞价时刻 09:25 与"
                       "首笔成交 09:30 不在同一根时间轴上，不能直接混排），"
                       "组内前 3 名记龙一/二/三。"
                       "**盘中**：只在**该板块已识别的龙头/跟风梯队内**按「谁先领涨」"
                       "重排——领涨=**量价齐升**（当日涨幅与资金流入强度同时靠前，"
                       "两条轴取较差名次；单边大不算），涨幅前三记龙一/二/三。"
                       "组内最高板（≥2 且高于最早、且是封板票）=空间高度；同一只=双料；"
                       "行业与题材冲突以行业为准"),
            "leader_scope": ("龙头认定一律以当日「触及涨停」全表（封板池 ∪ 炸板池）为"
                             "板块内的候选集：盘后用分时涨停时间，盘中用**量价齐升**（涨幅+资金流入，"
                             "按流通市值归一）但**不**"
                             "把未涨停的板块成员拉进来；炸板票可认龙一/龙二/龙三但标"
                             " `lead_kind=炸板`（**组内有更早封板票时只能排在其后**），"
                             "且不参与「空间高度」（没封住不算高度）；"
                             "`leader_basis` 标明该档是按分时涨停时间、实时涨幅还是板高认定的"),
            "rank": ("**盘后**：龙头档 → |2−连板| → 封单↓ → 代码；**盘中**："
                     "实时资金流通比(fund_ratio)降序优先，同额再按前述规则③兜底"
                     "（判据不变，只换「先看谁」）；前10 + 「<3板且强封单+开板0」追加"),
            "weights": ("**分层判据（非补偿）**：盘中是段1(最近5分钟)0.2/段2(09:30→T−5min)0.3/"
                        "段3(日线)0.5 的三段合成；盘后只用段3。段3 内部不再是加权求和，"
                        "而是——结构主档（空头→偏空区，否决）→ 位置（20日位置>85 或乖离>15%"
                        "不判机会）→ 资金（5/20日双流出不判机会；闸1已挡）→ "
                        "**炸板龙头（lead_kind=炸板）不判机会区 → 观察区** → "
                        "**所属板块未进资金榜前5（sector_top5=false，板块数据可用时）"
                        "不判机会区 → 观察区**；量价/筹码只做状态标注。"
                        "`score` 只用于 T+1 把握度与跨轮复测，**不参与定档**；"
                        "weights/分项不外露，写作层不得复述或二次加权"),
            "gates": (f"闸1（日线资金）**只拦真差的**：20日<{_envf('QD_SCR_GATE_D20', 0.0):g}% "
                      f"且 5日<{_envf('QD_SCR_GATE_D5', 0.0):g}% 双负 **且** 数据日单日仍在"
                      "净流出 → 否决；双负但数据日已转净流入只标注（正在回流）；单腿负不否决。"
                      f"累计流入偏大（5日>{_envf('QD_SCR_FLOW_HEAVY_R5', 20.0):g}% 或 "
                      f"20日>{_envf('QD_SCR_FLOW_HEAVY_R20', 10.0):g}%）只标 `flow_heavy`"
                      "交给模型判断兑现风险，**不否决**；"
                      f"闸2=当日分钟净额>{_envf('QD_SCR_GATE_RT_YI', 0.0):g} 亿（仅盘中）"),
            "close_auction": "14:55~15:00 尾盘窗口代理量，观察级不下结论（15:00 后才取）",
            "chip": ("筹码=**分布代理**（三角分布+时间衰减，取 "
                     f"{_envi('QD_SCR_CHIP_DAYS', 60)} 日 K 线）：平均成本≈主力价位，"
                     "90% 集中度≈主力仓位代理，获利盘=浮盈兑现/套牢压力；"
                     "集中度高=控盘强、低=筹码发散。**只是参考项**：不设门槛、不参与加减分、"
                     "不参与排序键、不得单独推翻结构/资金给出的方向。**禁止**写成"
                     "「主力持仓 xx%」这种真实持仓口径，一律写「筹码平均成本 / 筹码集中度」"),
        },
        "market": market,
        "regime": regime,
        "sector_focus": focus,
        "summary": _summarize(cands, blocked, market, focus, cau, session, day),
        "candidates": cands,
        "gate_blocked": blocked,
        "live_watch": live_watch,
        "close_auction": cau,
        "counts": {
            "universe": ((screen or {}).get("counts") or {}).get("universe"),
            "kept": ((screen or {}).get("counts") or {}).get("kept"),
            "pools": ((screen or {}).get("counts") or {}).get("pools") or {},
            "gate1_checked": len(short),
            "gate1_passed": len(passed1),
            "final": len(final),
            "watch_scored": watch_scored,
            "watch_ranked": watch_ranked,
        },
        "unknowns": unknowns,
        "source_errors": source_errors,
        "cache_hits": cache_hits,
        "report_guide": {
            "TITLE": ("标题**原样复制** summary.title（已带日期锚定）；全文禁止"
                      "「明日/今天/次日」这类相对日期词，一律写具体日期。"),
            "HEADLINE": "首行**原样复制** summary.headline，不得改写桶别与只数。",
            "STRUCTURE": ("**面向用户只回答三件事：买哪个、什么价位、到哪天有效。** 报告分两段："
                          "①【可买清单】最前、最简，只列 verdict=机会区，表格列 = 代码｜名称｜"
                          "龙头档(lead_type + lead_kind，如「龙头·龙一(炸板)」/「跟风」)｜"
                          "买点区间(buy_plan.zone 低~高)｜止损(buy_plan.stop)｜"
                          "三视界方向(T+1/T+3/T+5)，**一行一票**；"
                          "**盘中（mode=intraday）必须再加一列「实时」**："
                          "`live.zone_state` + 现价/涨幅 + `px_vs_vwap`（如"
                          "「已进入买点区间 10.60(+1.2%) 均价上方」/「高于上沿 6.8%，等回踩」/"
                          "「已跌破止损，今日不买」），这是盘中与盘后报告的**唯一实质差别**，"
                          "不得省略；盘后无 live 块，该列不出现。"
                          "**不单列「有效期到」**（方向列已隐含：最后一个看多视界就是有效期）；"
                          "表下用 ≤2 条「为什么」概括依据即可；**若逐票展开就必须覆盖全表**"
                          "（不许只写其中 2 只留 3 只无依据），**且共性句必须与个票 states 一致**"
                          "（出现例外要写「除 X 外」，例：000710 MA20 下弯，不能写「5 只均 MA20 上翘」）。"
                          "**资金形态 `states.flow_pattern` 必须点名**（命中就要写，不许略过）："
                          "「先撤后回」=20日大幅流出后 5日大幅回流，回测 T+5 中位超额 +1.22pp、"
                          "胜率 42%→53%，属**有利形态，须写进依据**但不得据此上调档位（口径脆、"
                          "t 不显著）；「持续流入」=一直在吸，回测 T+5 显著跑输（t=−2.83），"
                          "属**兑现风险提示**；「持续流出」只陈述不下结论（下跌市超跌反弹与强票池"
                          "破位方向相反）。`states.flow_worst_pos` 为 4~5（5 日内最大流出日落在"
                          "近两日）时须标「近两日大额流出」，其 T+3/T+5 比落在前段差 0.86pp；"
                          "该两项只作表述依据，**不参与定档、不改 verdict**。"
                          "②【依据与背景】市场资金一句（净额+涨停/炸板+方向）、板块聚焦一句"
                          "（前3行业+集中度；盘中写「净额(亿)+涨幅%」，**net_yi 为 null 就写「净额未获取」，"
                          "禁止拿 change_pct 当资金**）、观察区与被资金闸挡下的票各一句话列名字，不展开。"
                          "③ 收盘竞价异动（仅盘后、观察级）。"
                          "④【盘中资金前列】（仅 intraday，见 WATCH）：七池大池按实时资金排序的前几只，"
                          "**观察面**，与①可买清单是两件事，不得混排成一张表。"
                          "**全篇只允许一张买点表**：禁止再列一张「候选池」把同一批票写第二遍"
                          "（用户不需要两份清单，观察区/被挡各一句话列名字即可）。"
                          "标题必须用**具体日期**锚定（如「2026-12-21 参考」），**禁止写「明日/今天/明天」**。"
                          "写 MACD 时必须带**零轴位置**（「零轴下多头排列」是反弹、「零轴上多头排列」才是趋势），"
                          "只写「MACD 多头排列」会误导。"
                          "states/筹码/均线/MACD 是**回溯用证据**，不要铺成主表列，全文控制在一眼看完。"
                          "⚠ 板块行里的 `streak_dir` 是**最近连续净流入/流出方向**，"
                          "不得写成「当日方向」；`inflow_boards` 是净流入板块**个数**，"
                          "不是宽度百分比；盘后没有「当日板块方向」这一字段，缺失就不写。"),
            "CANDIDATES": ("candidates 已排好序并带 `rank`（1 起）：**盘后**按规则③"
                           "（龙头档→|2−连板|→封单↓→代码），**盘中**按实时资金流通比"
                           "（fund_ratio）降序优先、同额才用规则③兜底。"
                           "**主表只出机会区、按 rank 升序**，禁止按 score 重排、禁止"
                           "把跟风排到龙头前面。主表列见 STRUCTURE（代码/名称/龙头档/买点/止损/方向）；"
                           "`states` 是**回溯用证据**，不要逐项铺成列，只在「为什么」里挑 ≤2 条。"
                           "各字段含义（写作时对照，不要照抄罗列）："
                           "（结构=多头/震荡/空头；位置=高位(>85)/偏高位(70~85)/中位/低位(<30)；乖离=贴近/偏离/过大；"
                           "量价=放量/平量/缩量；资金=5/20日双流入…；筹码成本=上方/附近/下方；"
                           "筹码获利=浮盈重/适中/套牢重；集中度=高/中/低；"
                           "筹码趋势=收敛·成本上移(吸筹)/发散(派发)/平稳（近5日演化）；"
                           "theme_rank=板块内涨停名次/板块梯队只数；sector_rank=板块在资金榜"
                           "名次（null=不在前5，即板块资金不靠前，**不得**写成流出）；"
                           "ma_align=多头排列/空头排列/均线纠缠；ma20_slope=上翘/走平/下弯；"
                           "ma_cross=近5日MA5上穿/下穿MA20；ma_spread_pct=MA5与MA20距离%；"
                           "above_ma_n=站上几条均线(0-3)；macd_pos=零轴上/下；"
                           "macd_cross=近3日金叉/死叉/多头排列/空头排列；"
                           "macd_hist=红柱放大/缩短·绿柱放大/缩短；"
                           "**盘中另有 vwap=当日成交量加权均价、dist_vwap_pct=现价偏离%、"
                           "px_vs_vwap=均价上/下/附近**（仅盘中，盘后为 null）），"
                           "按这个把人话判断写出来，不要把 states 折算成分数或加权。"
                           "**结构状态列必须带均线形态与 MACD**（ma_align·ma20_slope·"
                           "macd_pos·macd_cross），不能只写结构/位置/乖离；"
                           "**表格一行一票**，禁止把两只票挤进同一行或漏掉行首竖线。"
                           "lead_kind=炸板 的龙头必须写成「炸板龙头（当日涨停最早但收盘未封住）」（且**不判机会区**，verdict 已降为观察区）；"
                           "leader_basis 只需在表下一句注明（盘后=分时涨停时间｜盘中=盘中量价齐升｜"
                           "空间高度=板高），不必逐行重复。"
                           "盘中龙头的 live_change_pct / live_fund_ratio（涨幅%、资金流入占流通市值%）"
                           "是「量价齐升」的两条证据，照抄不解释成主力净额。"
                           "`chip` 块写「筹码平均成本(=主力价位代理) / 现价较成本 x% / "
                           "集中度(高·中·低) / 获利盘 x% / 90%区间 / 支撑压力」，"
                           "chip_parts 是段3 内部拆项（集中度·获利·成本），不是总分。"
                           "筹码只是**参考项**（段3 内 0.10）：写进依据可以，但不得单独"
                           "改变 verdict（比如因为「获利盘高」把机会区改写成回避）。"
                           "verdict=机会区 才算可买；观察区单列；偏空区/深亏高发区写回避。"),
            "GATES": ("gate_blocked 是**被资金闸挡下**的票：闸1 只否决「20日/5日双负 **且** 数据日"
                      "仍净流出」这一种（`block=双负·仍在流出`，即资金正在撤）。"
                      "`flow_heavy=true` **不是被挡**，是「累计流入偏大」的标注（5日>20% 或 "
                      "20日>10%）—— 可以写进依据提示兑现风险，**不得**写成资金流出、"
                      "也不得据此否决。"
                      "闸1 是**全量候选**都过，被挡通常只有个位数；若有十几只，"
                      "只写**只数 + 前 3 只名字**，禁止逐只列。"
                      "unknowns 含「资金未获取」时，"
                      "写成「资金闸未获取」，不得当作通过或否决。"),
            "REGIME": ("`regime` **只有盘中才有**（盘后为 {}），是「大盘 → 板块 → 个股」三层事实，"
                       "**只作参考、不是强制**："
                       "① `regime.market` = market_breadth（宽度/情绪/指数**分维度**档位 + "
                       "`split.level` 撕裂识别 + `size_divergence` 大小盘分化 + 炸板率）；"
                       "② `regime.board_strength` = 资金榜板块的强度三证据（资金名次与净额、"
                       "成员涨跌家数 `up_ratio`、成员等权涨幅 `vs_index_pp`）；"
                       "③ `regime.scope_hints` = 范围提示（大盘强→放开范围、弱→只留强板块龙头、"
                       "撕裂→按撕裂选、小盘活跃→优先创业板/科创对应龙头）。"
                       "**写法要求**：开盘先写一句大盘（分维度，撕裂时必须显式说撕裂，"
                       "禁止把撕裂说成中性）；再写板块强弱（用上面三证据，不得只写涨幅）；"
                       "最后逐个票说明它属于强/中/弱板块、与大盘大小盘风格是否匹配。"
                       "**禁止**把 scope_hints 写成硬规则，也禁止据此删票或改 verdict。"),
            "WATCH": ("live_watch **只有盘中才有**（盘后为 []），它是**七池全量大池**"
                      "（lhb/hot/broken/zt/lianban/prev_zt/prev_broken，实测 200+ 只）"
                      "按**实时资金流通比**（fund_ratio = 当日净额 ÷ 流通市值 × 100，"
                      "已按盘子归一，可跨票比大小）降序的前 N 只 —— 口径就是「资金为王」，"
                      "**不是涨幅榜**（涨幅只作第二参照）。"
                      "表格列 = 代码｜名称｜涨幅%｜资金流通比%｜状态，"
                      "`tradeable=true` 写「可买池内」，`false` 写「仅观察(日线未过关)」，"
                      "`limit_up=true`（按**实时涨幅**判的当日封板）写「已封板(盘中买不进)」。"
                      "`pools` 是**昨日七池**归属（lhb/hot/broken/zt/lianban/prev_zt/prev_broken），"
                      "写「昨日涨停池/昨日炸板池/龙虎榜」这类即可，**不得**当成今日状态。"
                      "**只列前若干只、一行一票，明确标注「观察级，不给买点」**："
                      "这一段的票除 tradeable=true 且已在①出现者外，一律不得写买点/止损/方向；"
                      "`counts.watch_scored` 是七池里**可评估**（有价、有资金比）进而参与资金排序的只数，"
                      "`counts.watch_ranked` 是**实际返回**的只数（恒等于 `len(live_watch)`，"
                      "上限 `QD_SCR_LIVE_TOPN`）；两者差 = 被排序但未进前 N。"
                      "写一句「七池 N 只 → 可评估 M 只 → 前列 K 只」即可，不要逐只解释谁被放弃。"
                      "⚠ 别和 `summary.watch` 混：`summary.watch` 是**候选里**的观察区只数，"
                      "`live_watch` 是**盘中大池**的资金前列，两者口径与票池都不同。"),
            "WEIGHTS": ("candidates 的 score 是加权的确定性分数（weights 给出实际段权重）；"
                        "盘后只有段3。禁止自己重算或改判，禁止给 auction/封板票编方向。"),
            "CLOSE_AUCTION": ("close_auction 只有盘后有；只写 `flag` 为 抢筹/抛压 的票和"
                              "计数，明确标注「观察级，不构成买卖依据」；"
                              "15:00 前该块为 null 属正常，不得编尾盘数据。"),
            "HORIZONS": "horizons 三视界**条件推导**（T+1 由分档；T+3=趋势/资金是否延续；"
            "T+5=市场与板块主线是否支持），只 T+1 带把握度。核心表里压成一行写完："
            "`T+1 看多(78)｜T+3 看多｜T+5 中性`，不要拆成三行、不要给 T+3/T+5 编概率。"
            "`buy_plan` 已算好 zone(买点区间)/stop(止损)/valid_to(各视界截止交易日)/"
            "hold_until(最后一个看多视界的日期)——价位照抄，不要自己算价、不要改日期；"
            "**「有效期到」不进主表**（方向列已隐含），hold_until 只在正文需要时用一次。",
            "NUMBERS": ("数字只用本返回体；unknowns 里列的维度写「未获取」；"
                        "炸板率直接写 market.broken_rate（分母是涨停+炸板），不要自拼比例。"),
            "MARKET_CALIBER": ("market.main_net_yi 是**当日盘中累计快照**（时点见"
                               " market.main_net_as_of），与数据日不是同一天，写市场环境"
                               "时必须标出时点；net5_sum_yi / direction_seq_5d 才是日线口径。"),
            "NO_TOOLS": ("本技能已一次取全：不要再 read/grep/bash/调其他工具；"
                         "同参重跑会被去重短路，别当验证。"),
        },
    }