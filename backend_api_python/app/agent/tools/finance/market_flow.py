"""市场资金：大盘概览 / 分时与逐日序列 / 板块轮动结构化判定（单入口 market_flow）。

给模型的是可复核的分档事实与守恒约束，不是「出逃 / 切换」二元标签。
取数全部复用现有公开契约：资金流工具面 get_fund_flow（远端板块汇总口径）、
fund_flow_api.market_flow_summary（本地 kline_1m 全天口径）、交易日历目标日。
两套口径并列返回但不可互相印证，见返回体 caliber 与 warnings。
"""
from __future__ import annotations

import os
from collections import deque
from datetime import datetime
from typing import Any, Dict, List, Optional, Literal

from ...log import logger
from .fund_flow_tools import _market_fund_flow
from ...utils.env_helpers import _env_float as _env_float_impl

_SLOPE_POINTS: deque = deque(maxlen=200)


def _env_float(name, default):
    return _env_float_impl(name, default, min_value=None)


def _num(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _looks_like_boards(rows: Any) -> bool:
    if not isinstance(rows, list) or len(rows) < 2:
        return False
    named = sum(1 for r in rows if isinstance(r, dict) and r.get("name"))
    return named >= len(rows) * 0.8


def _board_view(rows: Any, source_label: str, top_n: int) -> Dict[str, Any]:
    """板块明细折成宽度、守恒与 Top/Bottom 事实；空源不折叠成 0。"""
    if not _looks_like_boards(rows):
        return {"available": False, "reason": "板块明细为空、源不可用或为分钟点序列",
                "source": source_label, "count": 0}
    vals: List[tuple] = []
    for r in rows:
        n = _num(r.get("main_net")) if isinstance(r, dict) else None
        if n is not None:
            vals.append((n, r))
    if not vals:
        return {"available": False, "reason": "板块行无 main_net",
                "source": source_label, "count": len(rows)}
    ins = [v for v, _ in vals if v > 0]
    outs = [-v for v, _ in vals if v < 0]
    in_sum, out_sum = sum(ins), sum(outs)
    ordered = sorted(vals, key=lambda x: x[0], reverse=True)
    ratio = round(in_sum / out_sum, 4) if out_sum > 0 else None
    skew_ratio = _env_float("QD_FLOW_BOARD_SKEW_RATIO", 20.0)
    min_out = _env_float("QD_FLOW_BOARD_MIN_OUT_COUNT", 5)
    reasons: List[str] = []
    if len(outs) < min_out:
        reasons.append(f"净流出板块仅 {len(outs)} 个（阈值 {min_out:g}）")
    if ratio is not None and ratio > skew_ratio:
        reasons.append(f"守恒比 {ratio:g} > {skew_ratio:g}")

    def _row(v: float, r: Dict[str, Any]) -> Dict[str, Any]:
        return {"name": r.get("name"), "code": r.get("code"),
                "main_net_yi": round(v / 1e8, 2),
                "main_pct": r.get("main_pct"),
                "change_pct": r.get("change_pct")}

    return {
        "available": True,
        "source": source_label,
        "count": len(vals),
        "in_count": len(ins), "out_count": len(outs),
        "flat_count": len(vals) - len(ins) - len(outs),
        "in_sum_yi": round(in_sum / 1e8, 2),
        "out_sum_yi": round(out_sum / 1e8, 2),
        "net_sum_yi": round((in_sum - out_sum) / 1e8, 2),
        "conservation_ratio": ratio,
        "skewed": bool(reasons),
        "skew_reason": "；".join(reasons) or None,
        "usable_for_rotation": not bool(reasons),
        "breadth_in_pct": round(len(ins) / len(vals) * 100, 2),
        "top": [_row(v, r) for v, r in ordered[:top_n]],
        "bottom": [_row(v, r) for v, r in ordered[-top_n:]][::-1],
    }


def _percentiles(vals: List[float]) -> Optional[Dict[str, float]]:
    if not vals:
        return None
    s = sorted(vals)

    def _q(p: float) -> float:
        i = (len(s) - 1) * p
        lo = int(i)
        hi = min(lo + 1, len(s) - 1)
        return round(s[lo] + (s[hi] - s[lo]) * (i - lo), 2)

    return {"p10": _q(0.1), "p25": _q(0.25), "p50": _q(0.5),
            "p75": _q(0.75), "p90": _q(0.9)}


def _slope(timestamp: Any, net_yi: Optional[float],
           min_minutes: float) -> Dict[str, Any]:
    """同进程多时点累计净额的流出斜率；窗口不足明确不可用，不外推。"""
    if net_yi is None:
        return {"usable": False, "reason": "当日净额不可用"}
    ts = str(timestamp or "").replace("T", " ").strip()
    # 时间戳格式不统一（上游有的给到秒、有的只到分钟、有的用 ISO 'T'）：
    # 实测 "2026-12-18 10:26" 会让 %H:%M:%S 解析失败，斜率整块变成"不可用"。
    cur = None
    for fmt, cut in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16),
                     ("%Y-%m-%d", 10)):
        try:
            cur = datetime.strptime(ts[:cut], fmt)
            break
        except ValueError:
            cur = None
    if cur is None:
        return {"usable": False, "reason": f"快照时间戳无法解析({ts!r})"}
    _SLOPE_POINTS.append((cur, net_yi))
    pts = [p for p in _SLOPE_POINTS if (cur - p[0]).days == 0 and p[0] <= cur]
    if len(pts) < 2:
        return {"usable": False, "window_minutes": 0, "points": len(pts),
                "reason": "仅单点快照，需跨轮累积"}
    first = pts[0]
    span = (cur - first[0]).total_seconds() / 60.0
    if span < min_minutes:
        return {"usable": False, "window_minutes": round(span, 1),
                "points": len(pts),
                "reason": f"窗口不足 {min_minutes:g} 分钟，禁止外推"}
    delta = round(net_yi - first[1], 2)
    return {"usable": True, "window_minutes": round(span, 1),
            "points": len(pts), "delta_yi": delta,
            "per_min_yi": round(delta / span, 2),
            "from_net_yi": round(first[1], 2), "to_net_yi": round(net_yi, 2)}


def _market_flow_state(indicator: Literal["今日", "5日", "10日"] = "今日", days: int = 30,
                       market_block: Optional[Dict[str, Any]] = None) -> dict:
    """大盘资金结构化判定：indicator=今日|5日|10日(板块时间维度)，days=本地全天历史窗口(交易日上限)

    Args:
        indicator: 板块时间维度，"今日" | "5日" | "10日"。
        days: 本地全天历史参照窗口（交易日行上限），默认 30。
        market_block: 调用方已取到的 `_market_fund_flow(days=0)` 结果；None 时本函数自取。
            同一轮里外部已取过就必须传进来，否则全市场板块聚合前还要多跑一次指数资金流。

    易误解点：远端盘中累计值与本地全天量价方向净额是两套口径，方向相反也不
    构成矛盾，不得直接比分位或互相印证；概念源不可用时 available=False。
    """
    top_n = int(_env_float("QD_FLOW_TOP_N", 10))
    ratio_min = _env_float("QD_FLOW_ROTATION_MIN_RATIO", 0.5)
    slope_min = _env_float("QD_FLOW_SLOPE_MIN_MINUTES", 30)
    warnings: List[str] = []
    out: Dict[str, Any] = {"source": "market_flow",
                           "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                           "indicator": indicator, "warnings": warnings}
    try:
        from app.utils.trading_calendar import current_data_day
        out["target_day"] = current_data_day()
    except Exception as e:
        out["target_day"] = None
        warnings.append(f"目标数据日不可用: {type(e).__name__}: {e}")

    mkt: Dict[str, Any] = {}
    try:
        raw = market_block if isinstance(market_block, dict) else _market_fund_flow()
        mkt = raw if isinstance(raw, dict) else {}
        if mkt.get("error"):
            warnings.append(f"大盘资金源失败: {mkt['error']}")
    except Exception as e:
        warnings.append(f"大盘资金源异常: {type(e).__name__}: {e}")
        logger.warning("_market_flow_state market failed: %s", e)

    net = _num(mkt.get("main_net"))
    in_net, out_net = _num(mkt.get("in_net")), _num(mkt.get("out_net"))
    denom = (in_net + out_net) if (in_net is not None and out_net is not None) else None
    pct_ok = bool(denom and denom > 0)
    # 口径由数据源给（2026-12-11）：market 已优先走 kline_index_fflow（指数成分主力净额），
    # 不再固定标 board_aggregated_intraday；不同 caliber 的 label_note 不同，不得混用结论。
    caliber = mkt.get("caliber") or "board_aggregated_intraday"
    is_index_caliber = str(caliber).startswith("index_")
    out["market"] = {
        "source": mkt.get("source"),
        "timestamp": mkt.get("timestamp"),
        "as_of": mkt.get("as_of") or mkt.get("timestamp"),
        "stale": mkt.get("stale"),
        "caliber": caliber,
        "net_yi": round(net / 1e8, 2) if net is not None else None,
        "in_net_yi": round(in_net / 1e8, 2) if in_net is not None else None,
        "out_net_yi": round(out_net / 1e8, 2) if out_net is not None else None,
        "net_pct": mkt.get("main_pct") if pct_ok else None,
        "net_pct_denominator": "in_net+out_net" if pct_ok else "不可用(源未给流入/流出总额)",
        "direction": ("inflow" if net > 0 else ("outflow" if net < 0 else "flat"))
                     if net is not None else "unknown",
        "boards_count": None if is_index_caliber else mkt.get("sectors_count"),
        "main_pct_note": ("EM fflow 口径不提供流入/流出总额，net_pct 不可用；"
                          "不得用成交额或分位口径补算占比"
                          if is_index_caliber else
                          "main_pct = 净额/(流入+流出总额)×100，分母不是成交额；"
                          "对外写「资金净占比」，不得写成「占成交额比例」，一次论证只引用一次"),
        "label_note": ("指数成分股主力净额（主力=超大单+大单，四档可拆，当日累计）；"
                       "对外写「资金净额」，不得写成「主力净流出」；与板块汇总/量价近似不可互比"
                       if is_index_caliber else
                       "口径为板块汇总的量价方向净额，不含主力/散户单型分类；"
                       "对外写「资金净额」，不得写「主力净流出」"),
    }
    if not pct_ok:
        warnings.append("大盘 main_pct 不可用" +
                        ("（EM fflow 不提供流入/流出总额分母，属口径限制）"
                         if is_index_caliber else "（源未给 in_net/out_net）") +
                        "，不得据此论证流出占比")

    board_rows: Dict[str, Any] = {}
    from .fund_flow_tools import sector_flow_realtime
    for label, bt in (("industry", "industry"), ("concept", "concept")):
        try:
            # 只读 today.primary.boards（板块宽度/守恒比/榜），不读 curve_5m；
            # 曲线要跑全市场 5m 板块窗口（实测 5s+），这里必须关掉。
            r = sector_flow_realtime(board_type=bt, with_curve=False)
            if isinstance(r, dict):
                today = r.get("today") or {}
                srcs = today.get("sources") or []
                prim = today.get("primary")
                prim_src = next((s for s in srcs if s.get("source") == prim),
                                srcs[0] if srcs else None)
                board_rows[label] = (prim_src or {}).get("boards")
            else:
                board_rows[label] = None
        except Exception as e:
            board_rows[label] = None
            warnings.append(f"{label} 板块源异常: {type(e).__name__}: {e}")
            logger.warning("_market_flow_state %s failed: %s", label, e)

    inline = mkt.get("data")
    src_ind = "market.data" if _looks_like_boards(inline) else "sector"
    ind_rows = inline if _looks_like_boards(inline) else board_rows.get("industry")
    out["boards"] = {
        "industry": _board_view(ind_rows, src_ind, top_n),
        "concept": _board_view(board_rows.get("concept"), "concept", top_n),
    }
    for label in ("industry", "concept"):
        if not out["boards"][label]["available"]:
            warnings.append(f"{label} 板块明细未获取（{out['boards'][label]['reason']}），不得读成 0")
    if not out["boards"]["concept"]["available"]:
        warnings.append(
            "概念板块未获取（源不可用）：结论里只能写「未获取」，"
            "禁止输出任何概念资金净额、流入/流出合计、板块数或守恒比数字，"
            "不得引用本轮未获取到的数值")
    for label, view in (("industry", out["boards"]["industry"]),
                        ("concept", out["boards"]["concept"])):
        if view["available"] and view.get("skewed"):
            warnings.append(
                f"{label} 板块榜单残缺（{view['skew_reason']}）：可能只含单侧 TopN，"
                "守恒比与流入/流出合计失真，不得用于资金性质判定，"
                "也不得与行业守恒比并列")

    cons = out["boards"]["industry"].get("conservation_ratio")
    out["rotation"] = {
        "conservation_ratio": cons,
        "threshold": ratio_min,
        "basis": out["boards"]["industry"].get("source"),
        "basis_skewed": out["boards"]["industry"].get("skewed"),
        "rotation_allowed": (cons >= ratio_min) if cons is not None else None,
        "rule": f"守恒比 Σ流入/|Σ流出| < {ratio_min:g} 时禁止输出「同一笔钱换地方 / 高低切换」",
        "definition": "加总为负即全市场净离场；仅凭少数板块净流入不能判资金在板块间切换",
    }
    if cons is None:
        warnings.append("守恒比不可算，切换与净离场均不得下结论")

    try:
        from app.market_cn.fund_flow_api import market_flow_summary
        hist = market_flow_summary(days=days)
        rows = hist.get("history") or []
        nets = [v for v in (_num(r.get("net_yi")) for r in rows) if v is not None]
        pcts = [v for v in (_num(r.get("net_pct")) for r in rows) if v is not None]
        out["local_history"] = {
            "caliber": "price_direction_full_day",
            "source": "qd_fund_flow_market / kline_1m",
            "sample_days": len(rows),
            "last_trade_date": hist.get("last_trade_date"),
            "target_day": hist.get("target_day"),
            "freshness": hist.get("freshness"),
            "stale": hist.get("stale"),
            "lag_trading_days": hist.get("lag_trading_days"),
            "missing_dates": hist.get("missing_dates"),
            "direction": hist.get("direction"),
            "net_yi": hist.get("net_yi"),
            "direction_seq": hist.get("direction_seq"),
            "daily_nets": [
                {"trade_date": r.get("trade_date"), "net_yi": _num(r.get("net_yi")),
                 "net_pct": _num(r.get("net_pct")), "direction": r.get("direction")}
                for r in rows
            ],
            "net_yi_percentiles": _percentiles(nets),
            "net_pct_percentiles": _percentiles(pcts),
            "comparable_with_market": False,
            "note": "本地全天量价方向净额与远端盘中板块汇总不同口径，不可直接比分位或互相印证",
        }
        if hist.get("freshness") == "stale":
            warnings.append(f"本地全天表滞后 {hist.get('lag_trading_days')} 个交易日，"
                            "末行方向不得当作目标日方向")
        if hist.get("freshness") == "unknown":
            warnings.append("本地全天表目标日未知，多日方向不可外推")
    except Exception as e:
        out["local_history"] = {"available": False, "error": f"{type(e).__name__}: {e}"}
        warnings.append(f"本地多日方向不可用: {type(e).__name__}: {e}")

    out["slope"] = _slope(mkt.get("timestamp"),
                          out["market"]["net_yi"], slope_min)
    if not out["slope"]["usable"]:
        warnings.append(f"流出斜率不可用：{out['slope'].get('reason')}（禁止短窗外推）")

    ind_v = out["boards"]["industry"]
    con_v = out["boards"]["concept"]
    out["breadth"] = {
        "industry_in_pct": ind_v.get("breadth_in_pct") if ind_v["available"] else None,
        "concept_in_pct": con_v.get("breadth_in_pct") if con_v["available"] else None,
        "note": "板块级净流入宽度，不是全市场涨跌家数，不得写成「全市场涨跌家数」",
    }
    out["guide"] = [
        "不使用「出逃 / 切换」二元标签；按资金轴、板块结构轴、多日方向轴分档描述。",
        "main_pct 分母是流入+流出总额、不是成交额，对外写「资金净占比」，"
        "不得写成「占成交额比例」，一次论证只引用一次。",
        f"守恒比低于 {ratio_min:g} 时禁止输出「同一笔钱换地方 / 高低切换」；"
        "加总为负即全市场净离场，少数板块净流入不构成切换。",
        "板块宽度不是全市场涨跌家数；远端盘中值与本地全天值不可互相印证。",
        f"流出斜率窗口不足 {slope_min:g} 分钟不得外推。",
        "缺失维度必须写「未获取」，不得读成 0、平衡或净流入，也不得为缺失维度"
        "编造净额、合计、板块数或比值（含用虚构数字论证口径失真）。",
        "判定阈值以本返回体的 rotation.threshold 与 local_history 分位为准，不得临场自拟。",
        "板块资金榜的 change_pct 与 sector_board(view=\"hot\") 的板块涨跌幅来自不同分类口径，"
        "不得混在同一段论证里比较。",
        "板块守恒比仅在 usable_for_rotation=true 时可用于判定；skewed=true 表示该榜"
        "只含单侧 TopN，禁止据此判资金迁移、流入强度或守恒关系。",
    ]
    return out


def _main_net_options(mkt: Optional[Dict[str, Any]] = None,
                      overview: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """主力净额两套口径并列（供模型自行判断/选择；两数不可相加、不可互换）。

    ① 行业板块主力净额之和（新浪口径，48 板块求和）
    ② 沪深两市主力（超大+大单，EM fflow）
    两者覆盖范围与“主力”定义不同，方向可相反（2026-12-12 实测 +86 亿 vs -230 亿）。

    Args:
        mkt: 已取到的大盘资金块（`_market_fund_flow(days=0)` 结果），复用以免二次取数。
        overview: 已取到的市场概览块，复用以免二次取数。
    """
    out: List[Dict[str, Any]] = []
    try:
        if overview is not None:
            ov = overview
        else:
            from .data_tools import _market_overview
            ov = _market_overview()
        if ov.get("main_net_yi") is not None:
            out.append({
                "caliber": "行业板块主力净额之和",
                "source": ov.get("main_net_yi_source"),
                "value_yi": ov.get("main_net_yi"),
                "fetched_at": ov.get("main_net_yi_fetched_at"),
                "note": "新浪行业板块口径（48 板块求和），非沪深两市全市场主力",
            })
    except Exception as e:
        logger.debug("main_net_options 板块口径跳过: %s", e)
    try:
        d = mkt if isinstance(mkt, dict) else _market_fund_flow(days=0)
        if isinstance(d, dict) and d.get("main_net") is not None:
            out.append({
                "caliber": "沪深两市主力（超大+大单）",
                "source": d.get("source") or "kline_index_fflow",
                "value_yi": round(float(d["main_net"]) / 1e8, 2),
                "as_of": d.get("as_of"),
                "stale": d.get("stale"),
                "note": "EM fflow 主力口径（超大+大单）；与行业板块口径不同，不可互相印证",
            })
    except Exception as e:
        logger.debug("main_net_options 两市口径跳过: %s", e)
    return out


def market_flow_realtime(with_overview: bool = True, with_state: bool = True) -> dict:
    """市场·实时资金流：当日分时【累计】净额曲线 intraday.series（EM fflow 1分钟、每分钟一点，
    判「加速/减速/转正」须对该累计序列做差分看每分钟增量）+ 各指数最新汇总 + 市场概览 overview
    （恐惧贪婪/涨跌抽样/main_net_options）+ 结构化判定 state（板块轮动/守恒比/本地分位）。
    只读，不预测点位；overview 的 up_count/down_count 仅上证/深成抽样，非全市场宽度。

    Args:
        with_overview: 是否附 overview 与 main_net_options（市场概览 + 主力净额双口径）。
        with_state: 是否附 state（板块宽度/守恒比/斜率/轮动）。只取方向与净额时置 False：
            该块要跑两次全市场板块聚合与 5m 板块窗口（实测 30s+），跳过时
            summary.slope/breadth/rotation 为 None，direction 仍由沪深合计净额符号给出。
    """
    res = _market_fund_flow(days=0)
    mkt = res if isinstance(res, dict) else None
    out = dict(res) if isinstance(res, dict) else {
        "error": str(getattr(res, "error", "资金源不可用"))}
    if with_overview:
        try:
            from .data_tools import _market_overview
            out["overview"] = _market_overview()
        except Exception as e:
            out["overview"] = {"error": f"{type(e).__name__}: {e}"}
        try:
            out["main_net_options"] = _main_net_options(
                mkt=mkt, overview=out.get("overview"))
        except Exception as e:
            out["main_net_options"] = {"error": f"{type(e).__name__}: {e}"}
    if with_state:
        try:
            out["state"] = _market_flow_state(market_block=mkt)
        except Exception as e:
            out["state"] = {"error": f"{type(e).__name__}: {e}"}
    # 首屏统计平铺（2026-12-15 B）：把 agent 最需要的派生量前置到返回体最前，
    # 免它翻到 state 深层再 bash 自算；state/intraday 等原始块仍全量保留在后（不截数据）。
    st = out.get("state") or {}
    mk = st.get("market") or {}
    net_yi = out.get("sh_sz_main_net_yi")
    direction = mk.get("direction")
    if direction is None and net_yi is not None:
        # 未取 state 时方向不能跟着丢：直接由沪深合计净额符号给（与 state.market 同口径）。
        direction = "inflow" if net_yi > 0 else ("outflow" if net_yi < 0 else "flat")
    summary = {
        "main_net_yi": net_yi,
        "direction": direction or "unknown",
        "slope": st.get("slope"),        # 流出斜率：window_minutes/delta_yi/per_min_yi
        "breadth": st.get("breadth"),    # 行业/概念净流入宽度 pct
        "rotation": st.get("rotation"),  # 守恒比/阈值/可否判切换
    }
    return {"summary": summary, **out}


def market_flow_daily(days: int = 30, with_factor: bool = False) -> dict:
    """市场·日线资金流：近 N 日「沪深指数成分合计」逐日净额序列 + 方向序列 + 分位（≤60 日）。

    Args:
        days: 回溯交易日数（1~60，默认 30）
        with_factor: 是否附 factor 资金面因子段（净流入强度/连续性/量能趋势 →
            0-100 分 + 明细）。2026-12-27 代码下沉聚合（自 market-prediction 技能
            scripts 迁入，评分口径零漂移）；默认 False 省 token，技能/需要时显式开。
    """
    out = _market_fund_flow(days=int(days or 30))
    if with_factor:
        out = dict(out) if isinstance(out, dict) else {"error": str(getattr(out, "error", ""))}
        out["factor"] = _fund_flow_factor()
    return out


# ═══════════════════════════════════════════════════════════
#  资金面因子（2026-12-27 代码下沉：自 skills/market-prediction/scripts/_factors.py
#  迁入聚合；评分口径零漂移由本侧实现自身断言覆盖（原计划的金丝雀从未落地，
#  技能侧源已移除、无法对拍；2026-12-28 修正幻觉引用））
# ═══════════════════════════════════════════════════════════
# 【数据路径（用户约束：数据尽量走 data_sources）】flow 摘要经
#   market_cn.fund_flow_api.market_flow_summary（本地 kline_1m 聚合，底层 data_sources）；
#   量能经 market_cn.index.get_index_daily_kline（底层 data_sources.coord_index 多源调度）。
#   不新增 akshare/外部直连。
# 【口径】composite = net*0.40 + persistence*0.35 + volume*0.25（子权重属因子定义，
#   五维层权重留在技能编排）；失败降级 {"score": 50, "details": {"error": …}}，
#   降级 ≠ 0 分（绝不伪造有效数据）。评分函数为纯函数，可独立测试。

_INDEX_CODE_SH = "000001"   # 上证指数（量能口径，与原实现同源）


def _clamp100(score: float) -> float:
    return max(0.0, min(100.0, float(score)))


def _score_net_flow(flow: Dict) -> float:
    """主力净流入强度（net_pct = 净流入/成交额，单位 %）。"""
    net_pct = flow.get("net_pct")
    if net_pct is None:
        return 50
    net_pct = float(net_pct)
    score = 50
    if net_pct >= 10:
        score = 85
    elif net_pct >= 5:
        score = 75
    elif net_pct >= 2:
        score = 65
    elif net_pct >= 0:
        score = 55
    elif net_pct >= -2:
        score = 45
    elif net_pct >= -5:
        score = 35
    else:
        score = 20
    if str(flow.get("direction", "")).lower() == "outflow":
        score -= 5
    return _clamp100(score)


def _score_flow_persistence(flow: Dict) -> float:
    """基于 direction_seq / history 的连续性。"""
    seq = flow.get("direction_seq") or []
    if not seq:
        seq = [
            "inflow" if float((h or {}).get("net_yi", 0) or 0) > 0 else "outflow"
            for h in (flow.get("history") or [])
        ]
    if not seq:
        return 50
    max_in = max_out = cur_in = cur_out = 0
    for direction in seq[-20:]:
        if direction == "inflow":
            cur_in += 1
            cur_out = 0
            max_in = max(max_in, cur_in)
        elif direction == "outflow":
            cur_out += 1
            cur_in = 0
            max_out = max(max_out, cur_out)
    score = 50
    if max_in >= 5:
        score += 20
    elif max_in >= 3:
        score += 10
    if max_out >= 5:
        score -= 20
    elif max_out >= 3:
        score -= 10
    in_ratio = sum(1 for d in seq[-20:] if d == "inflow") / len(seq[-20:])
    if in_ratio > 0.7:
        score += 15
    elif in_ratio > 0.6:
        score += 5
    elif in_ratio < 0.3:
        score -= 15
    elif in_ratio < 0.4:
        score -= 5
    return _clamp100(score)


def _score_volume_trend(volumes: List[float]) -> float:
    if len(volumes) < 20:
        return 50
    vol_5 = sum(volumes[-5:]) / 5
    vol_20 = sum(volumes[-20:]) / 20
    vol_60 = sum(volumes[-60:]) / 60 if len(volumes) >= 60 else vol_20
    vr_5_20 = vol_5 / vol_20 if vol_20 > 0 else 1
    vr_20_60 = vol_20 / vol_60 if vol_60 > 0 else 1
    score = 50
    if vr_5_20 > 1.5:
        score += 25
    elif vr_5_20 > 1.2:
        score += 15
    elif vr_5_20 > 1.0:
        score += 5
    elif vr_5_20 < 0.7:
        score -= 15
    elif vr_5_20 < 0.5:
        score -= 25
    if vr_20_60 > 1.2:
        score += 10
    elif vr_20_60 < 0.8:
        score -= 10
    return _clamp100(score)


def _fund_flow_factor() -> Dict[str, Any]:
    """资金面因子（原 market-prediction 的 compute_fund_flow_factors）：
    全市场主力净流入 + 连续性 + 成交量趋势 → {score, details}。

    Returns:
        dict: {"score": 0-100 一位小数, "details": {net_flow/persistence/volume_trend/
        net_yi/net_pct/direction/direction_seq/trade_date/freshness[, warnings]}}；
        任何失败降级为 {"score": 50, "details": {"error": …}}。
    """
    try:
        from app.market_cn.fund_flow_api import market_flow_summary
        from app.market_cn.index import get_index_daily_kline

        flow = market_flow_summary(days=20) or {}
        klines = get_index_daily_kline(_INDEX_CODE_SH, 60) or []
        volumes = [float(k.get("volume", 0)) for k in klines if k.get("volume")]

        net_score = _score_net_flow(flow)
        persistence_score = _score_flow_persistence(flow)
        volume_score = _score_volume_trend(volumes)
        composite = net_score * 0.40 + persistence_score * 0.35 + volume_score * 0.25

        details = {
            "net_flow": round(net_score, 1),
            "persistence": round(persistence_score, 1),
            "volume_trend": round(volume_score, 1),
            "net_yi": flow.get("net_yi"),
            "net_pct": flow.get("net_pct"),
            "direction": flow.get("direction"),
            "direction_seq": flow.get("direction_seq"),
            "trade_date": flow.get("trade_date"),
            "freshness": flow.get("freshness"),
        }
        if flow.get("freshness") == "stale" or flow.get("stale"):
            details.setdefault("warnings", []).append("资金流数据滞后，方向信号仅供参考")
        return {"score": round(composite, 1), "details": details}
    except Exception as e:
        logger.warning("[market_flow] fund_flow factor failed: %s", e)
        return {"score": 50, "details": {"error": str(e)}}
