# -*- coding: utf-8 -*-
"""Phase 1 第三步 + 第四步：板块/概念龙头判定、历史池落库、三道丢弃闸。

龙头判定口径（用户裁定）：
  · 连板高度优先于涨停时间；高度越高越可能是龙头；
  · 同一高度内按首板时间 zt_time 排序龙1...龙n；
  · 「同板块同 1 分钟内发力无法区分」⇒ 允许并列龙头；
  · 涨停时间比同板块龙头晚 > 1 分钟 ⇒ 跟风股；
  · 用跟风股数量辅助判断板块强弱。

历史池（3.1）：落本 skill 的 data/history/（JSON/Parquet），读写统一走
_history。粒度 = 日×股×板块（同一票多板块各自一行）。

第四步丢弃闸（阈值走 env，按股票维度聚合）：
  4.1 今日涨停 && seal_amount < QD_SCR_GATE_SEAL_MIN ⇒ 丢弃（按板块行判，龙头/跟风同判）
  4.2 高开 > QD_SCR_GATE_GAP_MIN 且收盘涨幅 < QD_SCR_GAP_CLOSE_TH（高开低走）⇒ 丢弃；
      量能条件 QD_SCR_GATE_GAP_VOL_MODE 三态：shrink=须缩量(当日量<=昨日量，默认)/
      expand=须放量/off=不判量；价格数据缺失 ⇒ 不判（放行）
  4.3 收盘价 < MA10 或 < MA20*(1+QD_SCR_GATE_MA20_BUF%)（破线/贴线）⇒ 丢弃；
      或 近5日涨幅 < QD_SCR_GATE_RET5_TH%（动量衰竭，QD_SCR_GATE_RET5_MODE=off 可整腿停用）；
      ret5 = 今收/5个交易日前收盘−1（含今日涨幅 ⇒ 涨停票天然不命中）；
      ma10/ma20 取 filter 步算好的均线（rows 自带），价格/均线/前第5日 K 线缺失 ⇒ 该判定不判（放行）
"""

from __future__ import annotations

import os
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from app.utils.logger import get_logger
from ...utils.env_helpers import _env_int as _env_int_impl, _env_float as _env_float_impl

def _env_int(name, default):
    return _env_int_impl(name, default, min_value=None, log=True)

def _env_float(name, default):
    return _env_float_impl(name, default, min_value=None, log=True)

logger = get_logger(__name__)


def _env_bool(name: str, default: bool) -> bool:
    raw = (os.getenv(name, "") or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "off", "no")


def _env_str(name: str, default: str, allowed: Tuple[str, ...]) -> str:
    raw = (os.getenv(name, "") or "").strip().lower()
    if not raw:
        return default
    if raw not in allowed:
        logger.warning("[SCR] %s=%r 不在允许值 %s，用默认 %r", name, raw, allowed, default)
        return default
    return raw


def _hhmm(s: Any) -> Optional[int]:
    """'HH:MM' / 'HH:MM:SS' → 分钟数；无法解析返回 None。"""
    t = str(s or "").strip()
    if not t:
        return None
    parts = t.split(":")
    try:
        h, m = int(parts[0]), int(parts[1])
        return h * 60 + m
    except (ValueError, IndexError):
        return None


def _time_key(s: Any) -> int:
    """排序用：无时间排最后（大数）。"""
    v = _hhmm(s)
    return v if v is not None else 24 * 60 + 59


def _bar_f(b: Any, key: str) -> float:
    try:
        return float((b or {}).get(key) or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0


def _role_of_board(members: List[Dict[str, Any]]) -> None:
    """就一个板块内的成员定 role/leader_rank/follower_count（原地写回）。

    成员须已按「连板高度 DESC, zt_time ASC」排好序。
    规则：
      · 最高高度组为候选龙头组；同高度首板时间差 <= QD_SCR_LEAD_WINDOW 分钟
        的并入并列龙头（龙1..龙n）；
      · 时间差 > 窗口 或 高度低于最高组 ⇒ 跟风。
      · 若最高高度组全是「无涨停时间」的票（历史池票），退化为按代码序取龙头。
    """
    window = _env_int("QD_SCR_LEAD_WINDOW", 1)
    if not members:
        return
    top_h = max(int(m.get("continuous_zt_days") or 0) for m in members)
    leaders = [m for m in members if int(m.get("continuous_zt_days") or 0) == top_h]
    leaders.sort(key=lambda m: _time_key(m.get("zt_time")))
    base = _time_key(leaders[0].get("zt_time")) if leaders else 0

    lead_codes = set()
    for rank, m in enumerate(leaders, start=1):
        t = _time_key(m.get("zt_time"))
        if rank == 1 or (t - base) <= window:
            m["role"] = "leader"
            m["leader_rank"] = rank
            lead_codes.add(m["code"])
        else:
            m["role"] = "follower"

    follower_count = len(members) - len(lead_codes)
    for m in members:
        if int(m.get("continuous_zt_days") or 0) < top_h:
            m["role"] = "follower"
        m["follower_count"] = follower_count


def _price_flags(codes: List[str], day: str) -> Dict[str, Dict[str, Any]]:
    """4.2/4.3 判定字段：高开 = (今开-昨收)/昨收；收盘 = (今收-昨收)/昨收；
    vol_up = 当日量 > 前一日量；close_px = 当日收盘价（4.3 破线判定用）；
    ret5 = 今收/5个交易日前收盘−1（×100，4.3 动量腿用；前第5日缺失 ⇒ None，该腿不判）。

    盘中当日 bar 未落库时（2026-12-15 方案 B）：kline_batch(fill_intraday=True) 用
    realtime_snapshot 末拍补一根**未收盘** bar（open/high/low=None、close=末价、
    volume=当日累计、partial=True）。据此：
      · 4.3 破线/动量腿 **可判**（盘中末价 vs 昨收 MA 与 5 日前收，属盘中近似）；
      · 4.2 高开腿 **不判**（快照无开盘价 ⇒ gap_pct=None，gates 视作不触发、放行）。
    历史回放（day≠今天）不补，维持「当日 bar 缺失 ⇒ price_judge=False 全放行」。

    Returns: {code: {gap_pct, close_pct, vol_up, close_px, ret5, price_judge, price_partial}}
    """
    from datetime import datetime as _dt
    from app.data_sources.screen_query import kline_batch

    out: Dict[str, Dict[str, Any]] = {}
    if not codes:
        return out
    _fill = (str(day)[:10] == _dt.now().strftime("%Y-%m-%d"))
    try:
        kd = kline_batch(sorted(codes), days=_env_int("QD_SCR_GATE_PRICE_BARS", 10),
                         as_of=day, fill_intraday=_fill)
        bars_map = kd["codes"]
    except Exception as e:
        logger.warning("[SCR] 4.2 价格参照取数失败 day=%s: %s", day, e)
        return {c: {"price_judge": False} for c in codes}

    for code in codes:
        flags = {"price_judge": False, "ret5": None}
        out[code] = flags
        bars = sorted(bars_map.get(code) or [], key=lambda b: str(b.get("time") or ""))
        m = {str(b.get("time") or "")[:10]: b for b in bars}
        ds = sorted(m)
        if day not in m:
            continue
        i = ds.index(day)
        if i < 1:
            continue
        pc = _bar_f(m[ds[i - 1]], "close")
        cl = _bar_f(m[day], "close")
        op = _bar_f(m[day], "open")
        if pc <= 0 or cl <= 0:
            continue
        vt = _bar_f(m[day], "volume")
        vp = _bar_f(m[ds[i - 1]], "volume")
        flags.update({
            # open 缺失（snapshot 补的未收盘 bar）⇒ 4.2 高开腿不判；close 有即可判 4.3
            "gap_pct": ((op - pc) / pc * 100.0) if op > 0 else None,
            "close_pct": (cl - pc) / pc * 100.0,
            "vol_up": vt > vp > 0, "close_px": cl,
            "price_judge": True,
            "price_partial": bool((m[day] or {}).get("partial")),
        })
        if i >= 5:
            c5 = _bar_f(m[ds[i - 5]], "close")
            if c5 > 0:
                flags["ret5"] = (cl - c5) / c5 * 100.0
    return out


def classify(kept: Dict[str, Dict[str, Any]], day: str) -> Dict[str, Any]:
    """第三步：按板块/概念分组判定龙头/跟风，产出可落库的行。

    同时为全部票补 4.2/4.3 判定字段（gap_pct/close_pct/vol_up/close_px/ret5/price_judge）。
    Returns: {rows: [{...落库字段...}], boards: {board: {leader, followers, strength}}, meta}
    """
    from app.data_sources.screen_query import board_members

    codes = sorted(kept)
    if not codes:
        return {"rows": [], "boards": {}, "meta": {"day": day, "count": 0}}

    price_flags = _price_flags(codes, day)

    tags = board_members(codes, kind="both")
    code_to_boards: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    for kind, m in tags.items():
        for code, bs in m.items():
            for b in bs:
                code_to_boards[code].append((kind, b))

    board_to_codes: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    for code, pairs in code_to_boards.items():
        for kind, b in pairs:
            board_to_codes[(kind, b)].append(code)

    rows: List[Dict[str, Any]] = []
    boards_meta: Dict[str, Dict[str, Any]] = {}
    for (kind, board), members in board_to_codes.items():
        if len(members) < 2:
            continue
        group = [dict(kept[c], code=c) for c in members]
        group.sort(key=lambda m: (-int(m.get("continuous_zt_days") or 0),
                                  _time_key(m.get("zt_time")), m["code"]))
        _role_of_board(group)
        leaders = [m for m in group if m.get("role") == "leader"]
        followers = [m for m in group if m.get("role") == "follower"]
        boards_meta[f"{kind}:{board}"] = {
            "leader": [m["code"] for m in leaders],
            "followers": [m["code"] for m in followers],
            "follower_count": len(followers),
            "strength": len(followers),
        }
        for m in group:
            pf = price_flags.get(m["code"]) or {}
            # 龙虎榜净买入（亿）：席位普遍一日游特性 ⇒ 仅作当日资金关注度参考，
            # 交付层须随行披露，不构成持续流入证据（guide LHB 条）
            lhb_on = "lhb" in (m.get("pools") or [])
            lhb_net = (round((float(m.get("buy_amount") or 0)
                              - float(m.get("sell_amount") or 0)) / 1e8, 2)
                       if lhb_on else None)
            rows.append({
                "trade_date": day,
                "stock_code": m["code"],
                "stock_name": m.get("stock_name", ""),
                "board_name": board,
                "board_type": kind,
                "pool_flags": ",".join(sorted(m.get("pools") or [])),
                "pool_count": int(m.get("pool_count") or 0),
                "role": m.get("role", ""),
                "leader_rank": int(m.get("leader_rank") or 0),
                "follower_count": int(m.get("follower_count") or 0),
                "continuous_zt_days": int(m.get("continuous_zt_days") or 0),
                # 波次口径（低位首板起 N天M板）：高度判定用它，continuous_zt_days 只表达"连续"
                "wave_start": m.get("wave_start"),
                "wave_days": m.get("wave_days"),
                "wave_zt": m.get("wave_zt"),
                "wave_density": m.get("wave_density"),
                "wave_valid": m.get("wave_valid"),
                "wave_low_price": m.get("wave_low_price"),
                "zt_time": str(m.get("zt_time") or ""),
                "seal_amount": float(m.get("seal_amount") or 0),
                "open_count": int(m.get("open_count") or 0),
                "turnover_rate": float(m.get("turnover_rate") or 0),
                "ma10": float(m.get("ma_fast") or 0),
                "ma20": float(m.get("ma_slow") or 0),
                "gap_pct": float(pf.get("gap_pct") or 0),
                "close_pct": float(pf.get("close_pct") or 0),
                "vol_up": bool(pf.get("vol_up")),
                "close_px": float(pf.get("close_px") or 0),
                "ret5": pf.get("ret5"),
                "price_judge": bool(pf.get("price_judge")),
                "lhb_net_yi": lhb_net,
                "is_selected": True,
            })

    # 孤立板块披露（2026-12-15）：下面按板块分组时 `len(members) < 2` 的板块不做龙头
    # 对比、其成员票被跳过；若某票所属所有板块都不足 2 只，它会完全进不了 rows。
    # 这里把「一票都没进任何合格板块」的数量显式统计出来供交付层披露（不静默缩池）。
    qualified_codes: set = set()
    for (_k, _b), _members in board_to_codes.items():
        if len(_members) >= 2:
            qualified_codes.update(_members)
    solo_dropped = len(set(codes) - qualified_codes)

    return {"rows": rows, "boards": boards_meta,
            "meta": {"day": day, "groups": len(board_to_codes), "rows": len(rows),
                     "solo_board_dropped": solo_dropped}}


def gates(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """第四步丢弃闸：按股票维度聚合，返回最终入选代码集。

    4.1 今日涨停 && 封单 < QD_SCR_GATE_SEAL_MIN ⇒ 丢弃（按板块行判，龙头/跟风同判）
    4.2 高开 > QD_SCR_GATE_GAP_MIN && 收盘 < QD_SCR_GAP_CLOSE_TH（高开低走）⇒ 丢弃
        QD_SCR_GATE_GAP_VOL_MODE：shrink=须缩量（默认）/expand=须放量/off=不判量；
        price_judge=False ⇒ 不判，放行
    4.3 收盘价 < MA10 或 < MA20*(1+QD_SCR_GATE_MA20_BUF%)（破线/贴线）⇒ 丢弃；
        或 近5日涨幅 < QD_SCR_GATE_RET5_TH%（动量衰竭；QD_SCR_GATE_RET5_MODE=off 整腿停用）；
        ma10/ma20 用 rows 自带的 filter 均线，ret5 用 classify 落库字段；
        均线缺失或 <=0、价格缺失、ret5 缺失 ⇒ 对应判定不判，放行
    """
    seal_min = _env_float("QD_SCR_GATE_SEAL_MIN", 5000 * 10000)
    gap_min = _env_float("QD_SCR_GATE_GAP_MIN", 1.0)
    gap_close_th = _env_float("QD_SCR_GAP_CLOSE_TH", -3.0)
    vol_mode = _env_str("QD_SCR_GATE_GAP_VOL_MODE", "shrink", ("off", "shrink", "expand"))
    ma20_buf = _env_float("QD_SCR_GATE_MA20_BUF", 3.0)
    ret5_th = _env_float("QD_SCR_GATE_RET5_TH", 2.0)
    ret5_mode = _env_str("QD_SCR_GATE_RET5_MODE", "on", ("on", "off"))

    by_code: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_code[r["stock_code"]].append(r)

    kept: List[Dict[str, Any]] = []
    rejected: Dict[str, str] = {}
    for code, group in by_code.items():
        drop = ""
        for r in group:
            if ("zt" in (r.get("pool_flags") or "").split(",")
                    and float(r.get("seal_amount") or 0) < seal_min):
                drop = "4.1封单不足"
                break
        if not drop:
            pf = next((r for r in group if r.get("price_judge") is True), None)
            if pf and float(pf.get("gap_pct") or 0) > gap_min \
                    and float(pf.get("close_pct") or 0) < gap_close_th \
                    and (vol_mode == "off"
                         or (vol_mode == "shrink" and not bool(pf.get("vol_up")))
                         or (vol_mode == "expand" and bool(pf.get("vol_up")))):
                drop = "4.2高开低走"
            if not drop and pf:
                cl_px = float(pf.get("close_px") or 0)
                m10 = max(float(r.get("ma10") or 0) for r in group)
                m20 = max(float(r.get("ma20") or 0) for r in group)
                ret5 = pf.get("ret5")
                if cl_px > 0 and m10 > 0 and m20 > 0 \
                        and (cl_px < m10
                             or cl_px < m20 * (1 + ma20_buf / 100.0)
                             or (ret5_mode == "on" and ret5 is not None
                                 and float(ret5) < ret5_th)):
                    drop = "4.3破线"
        if drop:
            rejected[code] = drop
        else:
            kept.extend(group)

    # 价格闸披露（2026-12-15）：4.2/4.3 依赖「当日bar」的 price_judge；盘中当日 K 线
    # 未落库时 _price_flags 用 snapshot 末拍补一根未收盘 bar（方案 B）：4.3 用末价可判、
    # 4.2 因无开盘价(gap_pct=None)不判。这里分别统计 4.3 与 4.2 是否真的判过。
    price_judged_n = sum(1 for group in by_code.values()
                         if any(r.get("price_judge") is True for r in group))
    gap_judged_n = sum(1 for group in by_code.values()
                       if any(r.get("price_judge") is True and r.get("gap_pct") is not None
                              for r in group))

    return {
        "kept_rows": kept,
        "kept_codes": sorted({r["stock_code"] for r in kept}),
        "rejected": rejected,
        "meta": {"seal_min": seal_min, "gap_min": gap_min,
                 "gap_close_th": gap_close_th, "vol_mode": vol_mode,
                 "ma20_buf": ma20_buf, "ret5_th": ret5_th, "ret5_mode": ret5_mode,
                 "input_codes": len(by_code),
                 "price_gate_judged": price_judged_n > 0,
                 "price_gate_skipped_n": len(by_code) - price_judged_n,
                 "gap_gate_judged": gap_judged_n > 0,
                 "gap_gate_skipped_n": price_judged_n - gap_judged_n},
    }


def persist(rows: List[Dict[str, Any]], day: str, *, replace: bool = True) -> int:
    """3.1 历史池落盘：写本 skill 的 _history（JSON/Parquet，按日原子覆盖）。"""
    import importlib
    history = importlib.import_module("app.agent.skills.market-screener._history")
    payload = [dict(r, is_selected=True) for r in rows]
    return history.save(payload, day, replace=replace)
