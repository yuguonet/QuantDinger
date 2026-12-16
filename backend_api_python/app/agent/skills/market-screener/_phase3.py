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
    """竞价标签：① kline_1m 代理因子（可回测口径，盘后/历史日可用）+
    ② 当日 auction_0925 真竞价结构化因子（开盘竞价落库后可用，**盘中当日
    1m 未落库 ⇒ 代理恒空，真竞价是盘中唯一竞价证据**）+ 隔夜承接比
    （今开竞价金额 ÷ 昨日收盘竞价金额，昨日行取 prev 日 auction_0925）。
    两个口径的因子键无冲突，合并进同一 factors；全部 decision=False。
    """
    tail_th = _cfg("QD_SCR_P3_TAIL_TH", 0.14, float)
    gap_th = _cfg("QD_SCR_P3_GAP_TH", 3.0, float)
    op5_th = _cfg("QD_SCR_P3_OP5_TH", 1.40, float)
    vr_cap = _cfg("QD_SCR_P3_VR_CAP", 10.0, float)
    ratio_hi = _cfg("QD_AUCTION_OVERNIGHT_RATIO_HI", 5.0, float)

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

    # ── ② 当日真竞价结构化（auction_0925 落库后；盘中当日唯一竞价证据） ──
    auction_ok = False
    if raw_ok:
        prev_close_amt: Dict[str, float] = {}
        try:
            from app.utils.trading_calendar import prev_trading_day
            prev_day = str(prev_trading_day(day))[:10]
            if prev_day:
                prev_raw = sq.auction_day(prev_day, codes=codes)
                prev_close_amt = {c: float(r.get("close_amount") or 0)
                                  for c, r in (prev_raw.get("rows") or {}).items()}
        except Exception as e:
            missing.append({"code": "*",
                            "reason": f"昨日收盘竞价读取失败: {type(e).__name__}: {e}"})
        for code, r in (raw.get("rows") or {}).items():
            try:
                gap = float(r.get("open_change_pct")) if r.get("open_change_pct") is not None else None
                amt = float(r.get("open_amount") or 0)
                yc = prev_close_amt.get(code) or 0.0
                ratio = round(amt / yc, 1) if yc > 0 else None
                mv = float(r.get("match_volume") or 0)
            except (TypeError, ValueError):
                continue
            auc_fac = {"gap_pct": gap,
                       "amount_yi": round(amt / 1e8, 3) if amt else None,
                       "match_volume_wan": round(mv / 1e4, 1) if mv else None,
                       "order_count": r.get("order_count"),
                       "yc_amount_yi": round(yc / 1e8, 3) if yc > 0 else None,
                       "overnight_ratio": ratio}
            auc_labels = []
            if gap is not None and gap >= gap_th:
                auc_labels.append({"name": "gap_overheat", "action": "veto_hint",
                                   "decision": False})
            if ratio is not None and ratio >= ratio_hi and (gap is None or gap > 0):
                auc_labels.append({"name": "overnight_strong", "action": "confirm_hint",
                                   "decision": False})
            if code in rows:
                rows[code]["factors"].update(
                    {k: v for k, v in auc_fac.items() if v is not None})
                rows[code]["labels"].extend(auc_labels)
                rows[code]["source"] = "kline_1m_proxy+auction_0925"
            else:
                rows[code] = {"band": "top1-5", "source": "auction_0925",
                              "factors": {k: v for k, v in auc_fac.items()
                                           if v is not None},
                              "labels": auc_labels}
            auction_ok = True

    cal = "auction_0925" if auction_ok and not (proxy.get("rows") or {}) else \
          ("kline_1m_proxy+auction_0925" if auction_ok else "kline_1m_auction_proxy")
    return {"rows": rows,
            "meta": {"caliber": cal, "as_of": day,
                     "auction_raw_available": raw_ok,
                     "thresholds": {"tail_th": tail_th, "gap_th": gap_th,
                                    "op5_th": op5_th, "vr_cap": vr_cap,
                                    "overnight_ratio_hi": ratio_hi},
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


def early_scan(day: str, ranked: Dict[str, Any],
               as_of: str = "09:50") -> Dict[str, Any]:
    """早盘 09:25~09:50 结构化扫描（用户三条关注框架的落地，全部 decision=False）：

    ① 高位票健康度（市场信号）：ret5 前 1/3 且 ret5>=30% 的高位票，用
       realtime_snapshot 上午快照看三态——缩量回撤/放量上涨/破 MA5 减速带。
       高位票集体破线 ⇒ 早盘环境转弱信号（读法，不砍池）。
    ② 1进2 / 2进3：昨涨停（连续 zt 天数 1/2）今盘面涨幅 >= 起步阈（默认 3%）
       ⇒ 当日晋级候选；竞价承接比 >= 阈 ⇒ 抢筹型候选。
    ③ 前期涨幅回踩：ret5>=20% 且现价回撤在 (0, 回踩带]（默认 8%）⇒ 回踩观察，
       站稳动态 MA5 上方为健康回踩、跌破为破位回踩。

    数据口径：当日实时价/量取 realtime_snapshot（盘中权威源）；动态 MA5 =
    昨 4 收 + 现价；竞价因子取 auction_0925（昨承接行为空则如实缺省）。
    回测场景（历史日）snapshot 无当日数据 ⇒ 行进 missing，不伪造。
    """
    lb_start_th = _cfg("QD_SCR_EARLY_PROMO_PCT", 3.0, float)
    pull_band = _cfg("QD_SCR_EARLY_PULLBACK_BAND", 8.0, float)
    hi_ret5_min = _cfg("QD_SCR_EARLY_HI_RET5", 30.0, float)
    shrink_vol = _cfg("QD_SCR_EARLY_SHRINK_VOL", 0.7, float)
    ratio_hi = _cfg("QD_AUCTION_OVERNIGHT_RATIO_HI", 5.0, float)

    rows = (ranked or {}).get("ranked") or []
    if not rows:
        return {"ok": False, "error": "ranked 为空", "decision": False}

    # 昨收/昨量/ret5/lianban/ma5(昨) 从 ranked 行取（12-02 收盘口径）
    by_code: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        by_code[str(r.get("code"))] = r
    codes = sorted(by_code)

    # 当日实时快照：最新拍（realtime_snapshot 盘中权威源）。
    # as_of=None ⇒ resolve_as_of 取当前时刻（盘中=now、盘后=15:00 全日量）；
    # 传固定 "09:50" 只用于显式复现早盘窗口（此后时刻会截掉当日数据 ⇒ 空）。
    snap: Dict[str, Dict[str, Any]] = {}
    try:
        from app.data_sources.screen_query import snap_panel
        panel = snap_panel(as_of=None, codes=codes, days=1, with_last=True)
        rows_p = panel.get("rows") or {}
        today_key = max((d for m in rows_p.values() for d in m), default="")
        for c, m in rows_p.items():
            rec = m.get(today_key) or {}
            if rec and rec.get("last"):
                snap[str(c)] = {"last": float(rec["last"]),
                                "vol": float(rec.get("vol") or 0),
                                "day": today_key}
    except Exception as e:
        return {"ok": False, "error": f"snapshot 不可用: {type(e).__name__}: {e}",
                "decision": False}

    # 竞价快照（auction_0925）：今开竞价金额 + 昨收竞价金额（承接比）
    auc: Dict[str, Dict[str, Any]] = {}
    try:
        from app.data_sources.screen_query import auction_day
        auc = {str(c): r for c, r in (auction_day(day, codes=codes).get("rows") or {}).items()}
    except Exception:
        auc = {}

    # 批量取昨日量与近4收（一次 kline_batch，避免逐票往返）；
    # bars 最后一根即 day 前一交易日收盘（kline ≤as_of 且不回落语义）⇒ 昨收/昨量同源
    missing: List[Dict[str, Any]] = []   # 先定义——except 处理器引用它（原先用后定义=kline 失败时处理器自己崩）
    yv_map: Dict[str, float] = {}
    cl4_map: Dict[str, List[float]] = {}
    pc_map: Dict[str, float] = {}
    try:
        from app.data_sources.screen_query import kline_batch
        kd = kline_batch(codes, days=6, as_of=day)["codes"]
        for c in codes:
            bars = kd.get(c) or []
            if bars:
                yv_map[c] = float(bars[-1].get("volume") or 0)
                pc_map[c] = float(bars[-1].get("close") or 0)
                cl4_map[c] = [float(b.get("close") or 0) for b in bars
                              if float(b.get("close") or 0) > 0][-4:]
    except Exception as e:
        missing.append({"code": "*", "reason": f"K线批量取数失败: {type(e).__name__}: {e}"})

    high_health: List[Dict[str, Any]] = []
    promo: List[Dict[str, Any]] = []
    pullback: List[Dict[str, Any]] = []
    for c in codes:
        r = by_code[c]
        s = snap.get(c)
        if not s:
            missing.append({"code": c, "reason": "当日快照缺失（回测/未落库）"})
            continue
        last, vol = s["last"], s["vol"]
        pc = pc_map.get(c)
        if not pc:
            missing.append({"code": c, "reason": "昨收缺失"})
            continue
        chg = (last / pc - 1) * 100.0
        ret5 = float(r.get("ret5") or 0) or None
        lb = int(r.get("lianban") or 0)

        row = {"code": c, "name": r.get("name"), "ret5": ret5, "lianban": lb,
               "chg_pct": round(chg, 2), "last": last}

        # ① 高位健康：ret5 前1/3 且 >= 阈，量比 = 当日累计量/昨日全天量
        if ret5 is not None and ret5 >= hi_ret5_min:
            yv = yv_map.get(c)
            vr = round(vol / yv, 2) if yv else None
            st = "未知"
            if vr is not None:
                st = ("放量上涨" if chg >= 0 and vr >= 1.0 else
                      ("缩量回撤" if chg < 0 and vr <= shrink_vol else
                       ("放量下跌" if chg < 0 else "缩量横盘")))
            row_h = dict(row)
            row_h.update({"vol_ratio_day": vr, "state": st})
            high_health.append(row_h)

        # ② 1进2/2进3：昨 1/2 连板，今涨幅>=起步阈 或 竞价承接比>=阈
        # 高位排除（2026-12-11 用户裁定）：10天7板（wave_zt=7）等高位票不是
        # 新晋「1进2」——它已经是高位连板架构，标签进晋级候选是误导（用户实测
        # 发现）。高位判定与输出规制③同口径：wave_zt>=3 或 ret5>=30%。
        _wz = row.get("wave_zt")
        if (lb in (1, 2)
                and not ((_wz is not None and int(_wz) >= 3)
                        or (ret5 is not None and ret5 >= 30.0))):
            a = auc.get(c) or {}
            a_amt = float(a.get("open_amount") or 0)
            yc_amt = float(a.get("close_amount") or 0)
            ratio = round(a_amt / yc_amt, 1) if (a_amt and yc_amt > 0) else None
            mode = None
            if chg >= lb_start_th:
                mode = "promo_run"
            elif ratio is not None and ratio >= ratio_hi:
                mode = "promo_auction"
            if mode:
                row2 = dict(row)
                row2["from"] = f"{lb}板"
                row2["mode"] = mode
                if ratio is not None:
                    row2["overnight_ratio"] = ratio
                promo.append(row2)

        # ③ 回踩：ret5>=20% 且当日回撤在回踩带内，动态 MA5 判健康/破位
        if ret5 is not None and ret5 >= 20.0 and 0 < -chg <= pull_band:
            cl4 = cl4_map.get(c) or []
            ma5_dyn = round((sum(cl4) + last) / 5.0, 2) if len(cl4) >= 4 and last > 0 else None
            row3 = dict(row)
            row3["ma5_dyn"] = ma5_dyn
            row3["healthy"] = (ma5_dyn is not None and last >= ma5_dyn)
            pullback.append(row3)

    out = {
        "ok": True, "day": day, "as_of": as_of, "decision": False,
        "high_health": high_health, "promo": promo, "pullback": pullback,
        "meta": {"caliber": "realtime_snapshot+auction_0925",
                 "n_pool": len(codes), "n_snap": len(snap),
                 "thresholds": {"promo_pct": lb_start_th, "pull_band": pull_band,
                                "hi_ret5": hi_ret5_min,
                                "shrink_vol": shrink_vol, "ratio_hi": ratio_hi},
                 "missing": missing},
    }
    return out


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
    # 早盘 09:25~09:50 三框架扫描（用户关注框架：高位健康/晋级/回踩），
    # 仅盘中/当日数据可得时产出，失败不拖垮 Phase 3 主体
    early = None
    try:
        early = early_scan(day, ranked)
    except Exception as e:
        early = {"ok": False, "error": f"{type(e).__name__}: {e}", "decision": False}
    return {"ok": True, "day": day, "ranked": ranked,
            "signals": {"auction": auc, "boards": brd, "early": early},
            "meta": {"caliber": "phase3_descriptive", "as_of": day,
                     "window": [beg, end_t], "top_n": len(codes),
                     "decision": False,
                     "missing": auc["meta"]["missing"] + brd["meta"]["missing"]}}
