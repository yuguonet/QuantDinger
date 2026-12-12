# -*- coding: utf-8 -*-
"""Phase 2 第二步：入选票的板块/概念统计 + 板块封板资金 + 流入流出资金 + 板块强弱预测。

口径（输出按**日线 / 实时**两个口径分块，下游不得混用）：
  · 入选票的板块归属直接聚合 phase1 kept rows（classify 已按 board_members 展开为
    日×股×板块粒度，industry 与 concept 各自成行），不再重复查成员表。
  · realtime 块（盘中实时滚动，收盘后=当日最终值）：板块今日涨停/炸板家数（当日
    **全部涨停/炸板池**，不只入选票）、封板资金 = 池内 seal_amount 之和、今日板块
    资金流（get_sector_fund_flow indicator=今日）、入选票数/连板高度/龙头。
  · daily 块（日线/多日历史口径）：板块 5 日资金流（indicator=5日），并入 score
    公式作为日线因子（flow5），缺失按中性 0.5。
  · 强弱预测 = 透明加权公式：各因子在**同 kind 板块内做百分位归一**（[0,1]，并列取
    中位），score = 100 × Σ(w_i × rank_i) / Σ|w|；broken 为负向因子（用 1−rank）。
    权重/标签阈值全部走 QD_SCR_BOARD_* env。输出为**描述性预测**，非入场规则。
  · 板块资金流名与成员表名可能对不齐（em 口径 vs 库表口径），对不齐的板块
    flow_today/flow_5d=None 且对应因子按中性 0.5 计，不伪造 0（宁可漏掉不能错）。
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


def _env_str_list(name: str, default: str) -> List[str]:
    raw = (os.getenv(name, "") or "").strip()
    return [x.strip() for x in (raw or default).split(",") if x.strip()]


def _ranks(vals: Dict[str, float]) -> Dict[str, float]:
    """百分位归一：rank ∈ [0,1]，并列名次取平均（0=最小，1=最大）。n=1 时取 0.5。"""
    keys = sorted(vals)
    n = len(keys)
    if n <= 1:
        return {k: 0.5 for k in keys}
    ordered = sorted(keys, key=lambda k: vals[k])
    out: Dict[str, float] = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and vals[ordered[j + 1]] == vals[ordered[i]]:
            j += 1
        mid = (i + j) / 2.0
        for t in range(i, j + 1):
            out[ordered[t]] = mid / (n - 1)
        i = j + 1
    return out


def board_stats(rows: List[Dict[str, Any]], day: str,
                 board_stats_in: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """第二步入口：kept rows + 当日涨停/炸板池 + 板块资金流 → 板块/概念强弱预测。

    Args:
        rows: phase1 的 kept_rows（第三步龙头判定后的落库行，含 board_name/board_type）
        day: 目标交易日 YYYY-MM-DD

    Returns:
        {"industry": [板块行...], "concept": [板块行...], "missing": [...]}
        板块行: {name,
                realtime: {kept_count, kept_codes, zt_count, broken_count, seal_yi,
                           max_lianban, leaders, flow_today, flow_missing?},
                daily: {flow_5d, flow5_missing?},
                score, predict}
    """
    from app.data_sources.screen_query import board_members

    missing: List[str] = []

    # ── 入选票聚合（rows 自带板块行；同票多板块各自计） ──
    kept_by_board: Dict[Tuple[str, str], List[Dict]] = defaultdict(list)
    for r in rows:
        kept_by_board[(str(r.get("board_type") or ""), str(r.get("board_name") or ""))].append(r)

    # ── 当日涨停/炸板池 → 板块归集封板资金/家数 ──
    zt_map: Dict[str, Dict[str, Any]] = {}
    broken_map: Dict[str, Dict[str, Any]] = {}
    try:
        import importlib
        _pools = importlib.import_module("app.agent.tools.finance.screen_pool")
        zt_map = _pools._load_zt(day)
        broken_map = _pools._load_broken(day)
    except Exception as e:
        missing.append(f"涨停/炸板池取数失败: {type(e).__name__}: {e}")
        logger.warning("[SCR] 板块封板资金: 涨停/炸板池取数失败: %s", e)

    pool_codes = sorted(set(zt_map) | set(broken_map))
    pool_to_boards: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    if pool_codes:
        try:
            tags = board_members(pool_codes, kind="both")
            for kind, m in tags.items():
                for code, bs in m.items():
                    for b in bs:
                        pool_to_boards[(kind, b)].append(code)
        except Exception as e:
            missing.append(f"池成员映射失败: {type(e).__name__}: {e}")
            logger.warning("[SCR] 板块封板资金: board_members 失败: %s", e)

    # 管道前移统计（2026-12-11）：screen_pool 已算好 zt_count/broken_count/
    # seal_sum（key 同口径 (pool, board)，工具内以 "pool|board" 扁平键返回）——
    # 直接消费，缺省 None 时自算（其他调用面兼容）。
    zt_count: Dict[Tuple[str, str], int] = defaultdict(int)
    broken_count: Dict[Tuple[str, str], int] = defaultdict(int)
    seal_sum: Dict[Tuple[str, str], float] = defaultdict(float)
    if isinstance(board_stats_in, dict) and board_stats_in.get("zt_count"):
        for k, v in board_stats_in["zt_count"].items():
            if "|" in str(k):
                a, b = str(k).split("|", 1)
                zt_count[(a, b)] = int(v)
                seal_sum[(a, b)] = float(board_stats_in.get("seal_sum_yi", {})
                                       .get(k) or 0) * 1e8
        for k, v in board_stats_in["broken_count"].items():
            if "|" in str(k):
                a, b = str(k).split("|", 1)
                broken_count[(a, b)] = int(v)
    else:
        for key, codes in pool_to_boards.items():
            for c in codes:
                if c in zt_map:
                    zt_count[key] += 1
                    seal_sum[key] += float(zt_map[c].get("seal_amount") or 0)
                if c in broken_map:
                    broken_count[key] += 1

    # ── 板块资金流：今日（realtime 块）+ 5日（daily 块），industry/concept 各取 ──
    # 4 路并发（2026-12-03）：东财源无响应时串行会各等一遍超时（实测 4×~7s ⇒
    # 整轮 30s+ 墙钟），并发后墙钟 ≈ 单次超时；单路失败源内已留痕并返回空列表，
    # 对应板块按 flow_missing 处理，不炸整块。
    flow_by_name: Dict[Tuple[str, str], Dict[str, Any]] = {}
    flow5_by_name: Dict[Tuple[str, str], Dict[str, Any]] = {}
    try:
        from app.market_cn.index import get_sector_fund_flow
        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _flow_row(s: Dict[str, Any]) -> Dict[str, Any]:
            return {
                "main_net_yi": round(float(s.get("main_net") or 0) / 1e8, 2),
                "main_pct": s.get("main_pct"),
                "in_yi": round(float(s.get("in_net") or 0) / 1e8, 2),
                "out_yi": round(float(s.get("out_net") or 0) / 1e8, 2),
                "change_pct": s.get("change_pct"),
                "lead_stock": s.get("lead_stock"),
            }

        fetched: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(get_sector_fund_flow, ind, board_type=bt): (bt, ind)
                    for bt in ("industry", "concept") for ind in ("今日", "5日")}
            for fut in as_completed(futs):
                bt, ind = futs[fut]
                try:
                    fetched[(bt, ind)] = fut.result() or []
                except Exception as e:
                    fetched[(bt, ind)] = []
                    missing.append(f"板块资金流取数失败({bt}/{ind}): "
                                   f"{type(e).__name__}: {e}")
        for (bt, ind), rows in fetched.items():
            target = flow_by_name if ind == "今日" else flow5_by_name
            for s in rows:
                nm = str(s.get("name") or "")
                if nm:
                    target[(bt, nm)] = _flow_row(s)
    except Exception as e:
        missing.append(f"板块资金流取数失败: {type(e).__name__}: {e}")
        logger.warning("[SCR] 板块资金流取数失败: %s", e)

    # ── 组装同 kind 的板块全集（kept ∪ 有池成员的板块），realtime/daily 分块 ──
    # 非题材概念（融资融券/沪深股通/昨日涨停等口径性板块）默认剔除，env 可覆盖（空串=不剔除）
    excluded = set(_env_str_list("QD_SCR_BOARD_EXCLUDE",
                                 "融资融券,沪股通,深股通,昨日涨停,昨日连板,昨日触板,"
                                 "MSCI中国,标普道琼斯A股,富时罗素,证金持股,汇金持股,"
                                 "机构重仓,基金重仓,社保重仓,QFII重仓,预盈预增,预亏预减,"
                                 "ST板块,次新股,高送转,低价股,微盘股,百元股,破净股"))
    out: Dict[str, List[Dict[str, Any]]] = {"industry": [], "concept": []}
    all_keys = set(kept_by_board) | set(zt_count) | set(broken_count)
    for kind in ("industry", "concept"):
        names = sorted({b for (k, b) in all_keys if k == kind} - excluded)
        for nm in names:
            key = (kind, nm)
            grp = kept_by_board.get(key) or []
            kept_codes = sorted({str(r.get("stock_code")) for r in grp})
            leaders = sorted({str(r.get("stock_code")) for r in grp
                              if r.get("role") == "leader"})
            max_lb = max((int(r.get("continuous_zt_days") or 0) for r in grp), default=0)
            seal_yi = round(seal_sum.get(key, 0.0) / 1e8, 2)
            flow = flow_by_name.get(key)
            item = {
                "name": nm,
                # realtime 块：盘中实时滚动口径，收盘后=当日最终值
                "realtime": {
                    "kept_count": len(grp),
                    "kept_codes": kept_codes,
                    "zt_count": zt_count.get(key, 0),
                    "broken_count": broken_count.get(key, 0),
                    "seal_yi": seal_yi,
                    "max_lianban": max_lb,
                    "leaders": leaders,
                    "flow_today": flow,
                },
                # daily 块：日线/多日历史口径（flow5 因子并入 score）
                "daily": {
                    "flow_5d": flow5_by_name.get(key),
                },
            }
            if flow is None:
                item["realtime"]["flow_missing"] = True
            if flow5_by_name.get(key) is None:
                item["daily"]["flow5_missing"] = True
            out[kind].append(item)

    # ── 强弱预测：百分位归一 + env 加权（flow 缺失按中性 0.5） ──
    w_zt = _env_float("QD_SCR_BOARD_W_ZT", 0.30)
    w_seal = _env_float("QD_SCR_BOARD_W_SEAL", 0.25)
    w_flow = _env_float("QD_SCR_BOARD_W_FLOW", 0.25)
    w_chg = _env_float("QD_SCR_BOARD_W_CHG", 0.10)
    w_lb = _env_float("QD_SCR_BOARD_W_LB", 0.10)
    w_broken = _env_float("QD_SCR_BOARD_W_BROKEN", 0.10)
    w_flow5 = _env_float("QD_SCR_BOARD_W_FLOW5", 0.15)
    th_hi = _env_float("QD_SCR_BOARD_PRED_HI", 70.0)
    th_mid = _env_float("QD_SCR_BOARD_PRED_MID", 55.0)
    th_lo = _env_float("QD_SCR_BOARD_PRED_LO", 35.0)
    th_weak = _env_float("QD_SCR_BOARD_PRED_WEAK", 20.0)

    for kind, items in out.items():
        if not items:
            continue
        w_sum = (abs(w_zt) + abs(w_seal) + abs(w_flow) + abs(w_chg) + abs(w_lb)
                 + abs(w_broken) + abs(w_flow5))
        facs = {
            "zt": _ranks({x["name"]: float(x["realtime"]["zt_count"]) for x in items}),
            "seal": _ranks({x["name"]: float(x["realtime"]["seal_yi"]) for x in items}),
            "flow": _ranks({x["name"]: float((x["realtime"].get("flow_today") or {}).get("main_net_yi") or 0.0)
                            for x in items}),
            "chg": _ranks({x["name"]: float((x["realtime"].get("flow_today") or {}).get("change_pct") or 0.0)
                           for x in items}),
            "lb": _ranks({x["name"]: float(x["realtime"]["max_lianban"]) for x in items}),
            "broken": _ranks({x["name"]: float(x["realtime"]["broken_count"]) for x in items}),
            "flow5": _ranks({x["name"]: float((x["daily"].get("flow_5d") or {}).get("main_net_yi") or 0.0)
                             for x in items}),
        }
        for x in items:
            nm = x["name"]
            no_flow = x["realtime"].get("flow_missing") is True
            no_flow5 = x["daily"].get("flow5_missing") is True
            score = 100.0 * (
                w_zt * facs["zt"][nm]
                + w_seal * facs["seal"][nm]
                + w_flow * (0.5 if no_flow else facs["flow"][nm])
                + w_chg * (0.5 if no_flow else facs["chg"][nm])
                + w_lb * facs["lb"][nm]
                + w_broken * (1.0 - facs["broken"][nm])
                + w_flow5 * (0.5 if no_flow5 else facs["flow5"][nm])
            ) / (w_sum or 1.0)
            x["score"] = round(score, 1)
            x["predict"] = ("强" if score >= th_hi else
                            ("偏强" if score >= th_mid else
                             ("中性" if score >= th_lo else
                              ("偏弱" if score >= th_weak else "弱"))))
        out[kind] = sorted(items, key=lambda x: -x["score"])

    return {"industry": out["industry"], "concept": out["concept"], "missing": missing}


def _bar_close(b: Dict[str, Any]) -> float:
    try:
        return float((b or {}).get("close") or 0)
    except (TypeError, ValueError):
        return 0.0


def _bar_f(b: Dict[str, Any], key: str) -> float:
    try:
        return float((b or {}).get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _chip_stats(bars: List[Dict[str, Any]], close: float) -> tuple:
    """筹码近似（只读描述性，不进评分）：近 N 日每日成交量**均匀分布**在该日 [low, high]，
    累计成价格直方图 → 获利盘比例 / 平均成本。

    口径申明：均匀分布是粗近似（非逐笔/精确 CYQ），涨跌停一字板会低估真实密集区；
    仅供 agent 作「高位密集/套牢盘重」定性参考，禁当精确仓位用。N=QD_SCR_CHIP_BARS。
    """
    n = max(2, _env_int("QD_SCR_CHIP_BARS", 20))
    win = bars[-n:]
    if not win or close <= 0:
        return None, None
    bins: Dict[float, float] = defaultdict(float)
    total = 0.0
    for b in win:
        lo, hi, v = _bar_f(b, "low"), _bar_f(b, "high"), _bar_f(b, "volume")
        if hi <= 0 or hi < lo or v <= 0:
            continue
        steps = 8
        for k in range(steps):
            p = round(lo + (hi - lo) * (k + 0.5) / steps, 2)
            w = v / steps
            bins[p] += w
            total += w
    if total <= 0:
        return None, None
    profit = sum(w for p, w in bins.items() if p <= close)
    avg = sum(p * w for p, w in bins.items()) / total
    return round(profit / total * 100.0, 1), round(avg, 2)


def rank_stocks(rows: List[Dict[str, Any]], boards_out: Dict[str, List[Dict[str, Any]]],
                market_out: Optional[Dict[str, Any]] = None,
                day: Optional[str] = None) -> Dict[str, Any]:
    """第三步：日线主导排序（T0 收盘后即可得因子），对 phase1 选出的股票从高到低。

    因子（透明加权，权重走 env；K 线统一从 screen_query.kline_batch 复算，
    与回放同源，不依赖 parquet 落库字段——历史回填的价格字段可能缺失）：
      · ret5   近5日涨幅（今收/5个交易日前收−1），同批百分位归一
      · lb     min(连板高度, cap)/cap，cap=QD_SCR_RANK_LB_CAP（默认 5，取自 rows）
      · align  多头排列 close>MA10>MA20（0/1；均线或收盘缺失 ⇒ 中性 0.5）
      · slope  MA10 三日斜率（ma10[t]/ma10[t−3]−1），同批百分位归一
    K 线缺失/取数失败 ⇒ ret5/align/slope 全部中性 0.5，仅剩 lb 可分（meta 标降级）。
    实时信息（role/seal/board score/市场 mood）不进公式，保留在输出行与 meta 作
    描述性参考；score = 100 × Σ(w_i × f_i) / Σ|w|；predict 复用 QD_SCR_BOARD_PRED_*。

    Returns:
        {"ranked": [行...], "meta": {...}}
        行: {rank, code, name, score, predict, ret5, slope, align, lianban,
             seal_yi, role, boards, board_best, board_missing?}
        meta.kline_as_of=K线最后一根bar日期（应=目标日；kline_stale=True 即当日bar未落库，
        因子按旧bar收盘计算，交付层须披露）
    """
    w_ret5 = _env_float("QD_SCR_RANK_W_RET5", 0.35)
    w_lb = _env_float("QD_SCR_RANK_W_LB", 0.25)
    w_align = _env_float("QD_SCR_RANK_W_ALIGN", 0.20)
    w_slope = _env_float("QD_SCR_RANK_W_SLOPE", 0.20)
    lb_cap = max(1, _env_int("QD_SCR_RANK_LB_CAP", 5))
    bars_n = max(20, _env_int("QD_SCR_RANK_PRICE_BARS", 20))
    th_hi = _env_float("QD_SCR_BOARD_PRED_HI", 70.0)
    th_mid = _env_float("QD_SCR_BOARD_PRED_MID", 55.0)
    th_lo = _env_float("QD_SCR_BOARD_PRED_LO", 35.0)
    th_weak = _env_float("QD_SCR_BOARD_PRED_WEAK", 20.0)

    # ── 个股聚合（rows 为 日×股×板块 粒度，同票多板块多行） ──
    board_by_name: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for kind in ("industry", "concept"):
        for b in (boards_out.get(kind) or []):
            board_by_name[(kind, str(b.get("name") or ""))] = b
    by_code: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        code = str(r.get("stock_code") or "")
        if not code:
            continue
        t = by_code.setdefault(code, {
            "name": "", "role": "follower", "lianban": 0, "seal": 0.0, "boards": []})
        if not t["name"]:
            t["name"] = str(r.get("stock_name") or "")
        if r.get("role") == "leader":
            t["role"] = "leader"
        t["lianban"] = max(t["lianban"], int(r.get("continuous_zt_days") or 0))
        # 波次口径（低位首板起 N天M板）：同一票多板块行取值相同，取首个非空即可
        for k in ("wave_start", "wave_days", "wave_zt", "wave_density",
                  "wave_valid", "wave_low_price"):
            v = r.get(k)
            if v is not None and t.get(k) is None:
                t[k] = v
        t["seal"] = max(t["seal"], float(r.get("seal_amount") or 0))
        lhb_v = r.get("lhb_net_yi")
        if lhb_v is not None:
            t["lhb_net_yi"] = lhb_v
        bt, bn = str(r.get("board_type") or ""), str(r.get("board_name") or "")
        if bt and bn and (bt, bn) not in t["boards"]:
            t["boards"].append((bt, bn))

    # ── K 线复算日线因子（ret5/align/slope），失败整体降级中性 ──
    # kline_last_day：全池 K 线最后一根 bar 的日期——kline_batch 是「≤as_of 且不回落」语义，
    # 当日 bar 未落库时会静默用旧 bar 算因子；此处显式留年月日供下游自披露。
    # 富集字段（不进评分）：ma5/dist_ma5_pct（近锄5乖离）、pos_in_day（收盘位置）、
    # profit_pct/avg_cost（筹码近似）、lhb_net_yi（龙虎榜净买入，从 rows 透传）。
    kline_ok = False
    kline_last_day = ""
    ret5_raw: Dict[str, float] = {}
    slope_raw: Dict[str, float] = {}
    align_f: Dict[str, float] = {}
    ma5_map: Dict[str, float] = {}
    dist_ma5_map: Dict[str, float] = {}
    pos_in_day_map: Dict[str, float] = {}
    profit_map: Dict[str, float] = {}
    avg_cost_map: Dict[str, float] = {}
    as_of = str(day or "")[:10]
    try:
        from app.data_sources.screen_query import kline_batch
        if not as_of:
            from app.utils.trading_calendar import current_data_day
            as_of = str(current_data_day())[:10]
        kd = kline_batch(sorted(by_code), days=bars_n, as_of=as_of)["codes"]
        for c in by_code:
            bars = sorted((b for b in (kd.get(c) or []) if _bar_close(b) > 0),
                          key=lambda b: str(b.get("time") or ""))
            if bars:
                bd = str(bars[-1].get("time") or "")[:10]
                if bd > kline_last_day:
                    kline_last_day = bd
            cl = [_bar_close(b) for b in bars]
            if len(cl) >= 6 and cl[-6] > 0:
                ret5_raw[c] = (cl[-1] / cl[-6] - 1) * 100.0
            if len(cl) >= 20:
                ma10 = sum(cl[-10:]) / 10.0
                ma20 = sum(cl[-20:]) / 20.0
                if cl[-1] > 0 and ma10 > 0 and ma20 > 0:
                    align_f[c] = 1.0 if cl[-1] > ma10 > ma20 else 0.0
            if len(cl) >= 13:
                m4 = sum(cl[-13:-3]) / 10.0
                if cl[-1] > 0 and m4 > 0:
                    slope_raw[c] = (sum(cl[-10:]) / 10.0 / m4 - 1) * 100.0
            if len(cl) >= 5:
                ma5 = sum(cl[-5:]) / 5.0
                if cl[-1] > 0 and ma5 > 0:
                    ma5_map[c] = round(ma5, 2)
                    dist_ma5_map[c] = (cl[-1] / ma5 - 1) * 100.0
            if bars:
                hi_l, lo_l = _bar_f(bars[-1], "high"), _bar_f(bars[-1], "low")
                if hi_l > lo_l > 0 and cl and cl[-1] > 0:
                    pos_in_day_map[c] = round((cl[-1] - lo_l) / (hi_l - lo_l), 2)
            pp, ac = _chip_stats(bars, cl[-1] if cl else 0.0)
            if pp is not None:
                profit_map[c] = pp
            if ac is not None:
                avg_cost_map[c] = ac
        kline_ok = True
    except Exception as e:
        logger.warning("[SCR] 日线排序 K 线取数失败（因子降级中性）: %s", e)

    ret5_rank = _ranks(ret5_raw)
    slope_rank = _ranks(slope_raw)
    ranked: List[Dict[str, Any]] = []
    w_sum = abs(w_ret5) + abs(w_lb) + abs(w_align) + abs(w_slope)
    for c, t in by_code.items():
        best_row = None
        board_rows = []
        for (bt, bn) in t["boards"]:
            b = board_by_name.get((bt, bn))
            if b is None:
                board_rows.append({"kind": bt, "name": bn, "score": None, "predict": None})
                continue
            row = {"kind": bt, "name": bn, "score": b.get("score"), "predict": b.get("predict")}
            board_rows.append(row)
            if best_row is None or float(b.get("score") or 0) > float(best_row["score"] or 0):
                best_row = row
        score = 100.0 * (
            w_ret5 * ret5_rank.get(c, 0.5)
            + w_lb * min(t["lianban"], lb_cap) / float(lb_cap)
            + w_align * align_f.get(c, 0.5)
            + w_slope * slope_rank.get(c, 0.5)
        ) / (w_sum or 1.0)
        item = {
            "code": c,
            "name": t["name"],
            "score": round(score, 1),
            "predict": ("强" if score >= th_hi else
                        ("偏强" if score >= th_mid else
                         ("中性" if score >= th_lo else
                          ("偏弱" if score >= th_weak else "弱")))),
            "ret5": None if c not in ret5_raw else round(ret5_raw[c], 2),
            "slope": None if c not in slope_raw else round(slope_raw[c], 2),
            "align": align_f.get(c),
            "lianban": t["lianban"],
            # 高度判定口径（2026-12-04 v2）：低位首板起 N天M板（wave），优先于 lianban
            "wave_start": t.get("wave_start"),
            "wave_days": t.get("wave_days"),
            "wave_zt": t.get("wave_zt"),
            "wave_density": t.get("wave_density"),
            "wave_valid": t.get("wave_valid"),
            "wave_low_price": t.get("wave_low_price"),
            "seal_yi": round(t["seal"] / 1e8, 2),
            "role": t["role"],
            "lhb_net_yi": t.get("lhb_net_yi"),
            "ma5": ma5_map.get(c),
            "dist_ma5_pct": None if c not in dist_ma5_map else round(dist_ma5_map[c], 2),
            "pos_in_day": pos_in_day_map.get(c),
            "profit_pct": profit_map.get(c),
            "avg_cost": avg_cost_map.get(c),
            "boards": board_rows,
            "board_best": best_row,
        }
        if best_row is None:
            item["board_missing"] = True
        ranked.append(item)

    ranked.sort(key=lambda x: (-x["score"], -x["lianban"], -x["seal_yi"], x["code"]))
    for i, x in enumerate(ranked, 1):
        x["rank"] = i

    mk = (market_out or {})
    mrt = mk.get("realtime") or {}
    meta = {
        "mode": "daily",
        "weights": {"ret5": w_ret5, "lb": w_lb, "align": w_align, "slope": w_slope},
        "lb_cap": lb_cap,
        "kline_ok": kline_ok,
        "kline_as_of": kline_last_day or None,
        "kline_stale": bool(kline_last_day and as_of and kline_last_day < as_of),
        "market_context": {
            "mood": mrt.get("mood"), "mood_score": mrt.get("mood_score"),
            "intraday_bias": mrt.get("intraday_bias"), "cautious": mrt.get("cautious"),
            "note": "市场层因子当日同值，不进个股相对排序公式，仅作解读背景",
        },
    }
    return {"ranked": ranked, "meta": meta}
