# -*- coding: utf-8 -*-
"""Phase 3 盘中实时分析：对 3.1 排序结果附加描述性事实与标签。

输出只进 signals 块，ranked 原样透传，不改 rank/score/票数/权重。
3A 竞价信号以 kline_1m 代理为唯一可复测口径，竞价逐拍事实仅作附加描述；
3B 5 分钟板块资金异动为描述性输出，不进任何决策链。
阈值全部走 QD_SCR_P3_* env；缺失数据显式进 missing，不伪造 0。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from app.utils.logger import get_logger

logger = get_logger(__name__)


def _cfg(name: str, default: Any, cast: Any = str,
         allowed: Optional[tuple] = None) -> Any:
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        val = cast(raw)
    except (TypeError, ValueError):
        logger.warning("[SCR] %s 非法值 %r，用默认 %r", name, raw, default)
        return default
    if allowed is not None and val not in allowed:
        logger.warning("[SCR] %s=%r 不在 %s，用默认 %r", name, val, allowed, default)
        return default
    return val


def _window_spec(t1: Optional[str], t2: Optional[str]) -> tuple:
    if t1 and t2:
        return str(t1)[:5], str(t2)[:5]
    if t1 and not t2:
        beg = str(t1)[:5]
        hh, mm = (int(x) for x in beg.split(":"))
        end_m = hh * 60 + mm + 5
        return beg, "%02d:%02d" % (end_m // 60, end_m % 60)
    spec = str(_cfg("QD_SCR_P3_WINDOW", "14:30-14:35")).split("-")
    return spec[0][:5], spec[-1][:5]


def _prev_windows(beg: str, end_t: str, n: int) -> List[tuple]:
    span = (int(end_t[:2]) * 60 + int(end_t[3:5])
            - int(beg[:2]) * 60 - int(beg[3:5])) or 5
    out = []
    for k in range(1, max(1, int(n))):
        e = int(beg[:2]) * 60 + int(beg[3:5]) - span * k
        s = e - span
        if s < 9 * 60 + 30:
            break
        out.append(("%02d:%02d" % (s // 60, s % 60),
                    "%02d:%02d" % (e // 60, e % 60)))
    return out


def auction_signals(day: str, codes: List[str]) -> Dict[str, Any]:
    tail_th = _cfg("QD_SCR_P3_TAIL_TH", 0.14, float)
    gap_th = _cfg("QD_SCR_P3_GAP_TH", 3.0, float)
    op5_th = _cfg("QD_SCR_P3_OP5_TH", 1.40, float)
    vr_cap = _cfg("QD_SCR_P3_VR_CAP", 10.0, float)

    from app.data_sources import screen_query as sq
    proxy = sq.auction_proxy_1m(day, codes=codes,
                                lookback=_cfg("QD_SCR_P3_LOOKBACK", 5, int))
    raw = sq.auction_day(day, codes=codes)
    raw_ok = bool(raw.get("rows"))
    missing = list(proxy["meta"]["missing"]) + [
        {"code": "*", "reason": "竞价逐拍不可用，标签口径锁定 1m 代理"}
    ] if not raw_ok else list(proxy["meta"]["missing"])

    rows = {}
    for code, f in (proxy.get("rows") or {}).items():
        fac = dict(f)
        capped = {}
        for k in ("op5_vr", "cl5_vr"):
            v = fac.get(k)
            if v is not None and v > vr_cap:
                fac[k] = vr_cap
                capped[k] = True
        labels = []
        if f.get("cl5_ret") is not None and f["cl5_ret"] >= tail_th:
            labels.append({"name": "tail_overheat", "action": "veto_hint", "decision": False})
        if f.get("open_gap") is not None and f["open_gap"] >= gap_th:
            labels.append({"name": "gap_overheat", "action": "veto_hint", "decision": False})
        if f.get("op5_ret") is not None and f["op5_ret"] >= op5_th:
            labels.append({"name": "op5_strong", "action": "confirm_hint", "decision": False})
        rows[code] = {"band": "top1-5", "source": "kline_1m_proxy",
                      "factors": fac, "vr_capped": capped, "labels": labels,
                      "auction_raw": raw["rows"].get(code) if raw_ok else None}
    return {"rows": rows,
            "meta": {"caliber": "kline_1m_auction_proxy", "as_of": day,
                     "auction_raw_available": raw_ok,
                     "thresholds": {"tail_th": tail_th, "gap_th": gap_th,
                                    "op5_th": op5_th, "vr_cap": vr_cap},
                     "missing": missing}}


def board_signals(day: str, t1: str, t2: str) -> Dict[str, Any]:
    from app.data_sources import screen_query as sq
    persist_n = _cfg("QD_SCR_P3_BOARD_PERSIST", 3, int)
    support_mode = _cfg("QD_SCR_P3_SUPPORT_MODE", "min",
                        lambda s: s.lower(), ("min", "resist"))
    min_members = _cfg("QD_SCR_P3_BOARD_MIN_MEMBERS", 8, int)
    max_members = _cfg("QD_SCR_P3_BOARD_MAX_MEMBERS", 300, int)

    bw = sq.board_window(day, t1=t1, t2=t2, min_members=min_members,
                         max_members=max_members)
    panel = sq.window_panel(as_of=t2, t1=t1, t2=t2, lookback=0,
                            with_fund_ratio=True, end_day=day)
    today = panel.get("today") or {}
    missing = list(bw["meta"]["missing"]) + list(panel.get("missing") or [])
    if panel.get("meta", {}).get("today_day") != day:
        missing.append({"code": "*", "reason": "window_panel 目标日与请求日不一致，结果不可用"})
        return {"boards": {}, "candidates": {}, "meta":
                {"caliber": bw["meta"]["caliber"], "as_of": t2, "missing": missing,
                 "decision": False}}

    boards = bw["boards"]
    prev = []
    for b1, b2 in _prev_windows(t1, t2, persist_n):
        prev.append(sq.board_window(day, t1=b1, t2=b2, min_members=min_members,
                                    max_members=max_members))
    top_in = boards[:3] if boards else []
    top_out = list(reversed(boards[-3:])) if boards else []

    def persistence(tag: str, sign: int) -> Dict[str, Any]:
        hits = 0
        for p in prev:
            for b in p["boards"]:
                if b["tag"] == tag and b["net_pct"] is not None and sign * b["net_pct"] > 0:
                    hits += 1
                    break
        return {"windows_checked": len(prev), "same_sign_windows": hits,
                "persistent": hits >= max(0, len(prev))}

    def ranked_members(brd: Dict[str, Any], reverse: bool) -> List[tuple]:
        vals = []
        for code in brd["codes"]:
            r = today.get(code)
            if not r or r.get("fund_circ_ratio") is None:
                continue
            if not r.get("amt") or r["amt"] < (bw["meta"]["min_amt"] or 0):
                continue
            vals.append((r["fund_circ_ratio"], code))
        vals.sort(key=lambda x: -x[0] if reverse else x[0])
        return vals

    def winsor(vals: List[tuple]) -> tuple:
        if not vals:
            return None, 0.0
        xs = sorted(v for v, _ in vals)
        cap = xs[min(len(xs) - 1, max(0, int(len(xs) * 0.99)))]
        return vals, cap

    out_boards = {}
    for lab, brd, sign in (("board_inflow_top", top_in[0] if top_in else None, 1),
                           ("board_outflow_top", top_out[0] if top_out else None, -1)):
        if not brd:
            continue
        out_boards[lab] = {**{k: brd[k] for k in ("tag", "n", "amt", "net", "net_pct")},
                           "persistence": persistence(brd["tag"], sign),
                           "decision": False}

    candidates = {}
    if top_in:
        vals, cap = winsor(ranked_members(top_in[0], True))
        if vals:
            v, code = vals[0]
            candidates["pull_candidate"] = {
                "code": code, "fund_circ_ratio": min(v, cap),
                "winsorized": v > cap, "board": top_in[0]["tag"], "decision": False}
    if top_out:
        vals, cap = winsor(ranked_members(top_out[0], support_mode == "resist"))
        if vals:
            v, code = vals[0]
            candidates["support_candidate"] = {
                "code": code, "fund_circ_ratio": min(v, cap),
                "winsorized": v > cap, "board": top_out[0]["tag"],
                "mode": support_mode, "decision": False}
    no_share = sum(1 for r in today.values() if r.get("fund_circ_ratio") is None)
    if no_share:
        missing.append({"code": "*",
                        "reason": "circ_shares 缺失 %d/%d 只，未参与极值评选" % (
                            no_share, len(today))})
    return {"boards": out_boards, "candidates": candidates,
            "meta": {"caliber": bw["meta"]["caliber"], "as_of": t2,
                     "t1": t1, "t2": t2, "min_amt": bw["meta"]["min_amt"],
                     "n_boards": len(boards), "support_mode": support_mode,
                     "decision": False, "missing": missing}}


def phase3(day: str, ranked: Dict[str, Any], t1: Optional[str] = None,
           t2: Optional[str] = None, top_n: Optional[int] = None) -> Dict[str, Any]:
    """竞价标签覆盖排名前 top_n 只（QD_SCR_P3_TOP_N，默认 5）。

    早晚竞价是短线重点证据：默认 run() 不跑本 Phase；用户问当日操作/竞价时
    由 agent 再派一次 run_skill(with_intraday=true) 触发（≤1 轮补取口径）。
    """
    if top_n is None:
        top_n = _cfg("QD_SCR_P3_TOP_N", 5, int)
    beg, end_t = _window_spec(t1, t2)
    rows = (ranked or {}).get("ranked") or []
    codes = [str(x["code"]) for x in rows[:max(1, int(top_n))]]
    auc = auction_signals(day, codes)
    brd = board_signals(day, beg, end_t)
    return {"ok": True, "day": day, "ranked": ranked,
            "signals": {"auction": auc, "boards": brd},
            "meta": {"caliber": "phase3_descriptive", "as_of": day,
                     "window": [beg, end_t], "top_n": len(codes),
                     "decision": False,
                     "missing": auc["meta"]["missing"] + brd["meta"]["missing"]}}
