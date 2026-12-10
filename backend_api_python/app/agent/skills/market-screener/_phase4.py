# -*- coding: utf-8 -*-
"""Phase 4 深度分析评估层：为 Phase 1-3 的候选装配事实快照，交 LLM 做定性评估。

定位：只读消费者。产出为并列的新维度，不改 Phase 1/2/3 的任何数值、排序与票数。
LLM 不产出数值指标、不参与任何权重，只按 references/ 的六维框架对事实做交叉验证解读。
事实快照是唯一事实源；缺失显式进 unknowns，不让 LLM 补。
阈值全部走 QD_SCR_P4_* env；LLM 失败按票隔离，不阻塞整池。
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, Tuple

from app.utils.logger import get_logger

logger = get_logger(__name__)

VERDICTS = ("机会区", "观察区", "偏空区", "深亏高发区", "买不进", "证据不足")

_VERDICT_GUIDE = """【verdict 判据（按优先级取第一个满足者）】
- 买不进：exec.limit_up=true（当日封涨停买不进），或 exec.buyable=false。
  注意这只说明本轮不可执行，不等于看空；可作次日竞价候选。
- 深亏高发区：位置维度三项同时高（dist_ma20_pct>15 且 pos20>95），
  或 position 维度明确判为赔率差且资金维度同向为负（高位且资金流出）。
- 偏空区：证据以看空为主（多空差值≥2 且看空占优），但未达深亏高发区。
- 机会区：证据以看多为主（多空差值≥2 且看多占优），且位置维度未判赔率差
  （dist_ma20_pct 不高，或 pos20 在 40~85），且 exec 维度可买。
- 观察区：多空证据相抵（差值<2）、或存在未解冲突、方向不明但部分维度有信号。
  ★ 这不是"安全"也不是"危险"，只是不下结论。
- 证据不足：有效维度不足、或关键数据缺失到无法判断方向。
★ verdict 必须在五档里有区分：不要把「偏空」与「偏多」都写成观察区。
  证据相抵才写观察区；明显偏空就写偏空区。
"""

_SYSTEM_TEMPLATE = """你是 A 股短线交易的分析复核员。给你一只票的事实快照，请按六维框架做交叉验证评估。

【铁律】
1. 结论只能来自快照里的事实字段，不得自己取数或推算派生量；快照没有的就是没有。
2. 缺数就在 unknowns 里写明缺什么，并据此降低 confidence 或判「证据不足」/「未知」。
   证据不足 ≠ 看空，未知 ≠ 利空，两者都是不下结论。
3. 方向词只用五选一：看多 / 看空 / 中性 / 证据不足 / 未知。
4. verdict 只能是：机会区 / 观察区 / 偏空区 / 深亏高发区 / 买不进 / 证据不足。
5. 不给买卖指令式的具体价格指令；支撑位是粗口径（仅 MA5/MA10/MA20 与 20 日位置）。
6. 涨跌停幅度先归一再比较；资金两个口径分母不同，禁止混用。
7. 多空差值 = 同向证据数 − 反向证据数。≥2 且多空占优才给方向；
   差值 <2 或有未解冲突 ⇒ 观察区（不下结论），不是看空。

""" + _VERDICT_GUIDE + """
【六维判读要点】
维度0 支撑优先：盘中涨跌不决定安全，有没有支撑才决定安全。禁止只看涨跌幅。
  close_pos_in_day 是收盘价在当日已实现高低中的位置，尾盘读 >=85% 才算承接强。
  支撑只有 MA5/MA10/MA20 三条均线，属粗口径，不是精确买卖点。
维度1 题材与主线：板块 predict 为强/偏强属顺势；同题材池内多只则边际递减；
  role=leader 只表示板内连板最高，与板块强弱是两件事。
维度2 量价结构：放量突破(vol_ratio>1.5 且创新高)正面；放量但收盘位置低=冲高回落负面；
  缩量新高弹性弱；振幅>15% 单日方向可信度下降；换手<2% 流动性不足。
维度3 资金：先看多日总体再看当日；净额占成交额>1% 才算有效流入；
  单日大额流入不等于趋势（ratio_net<0 而当日为正 = 单日脉冲）；
  daily_seq 缺失时不得用当日净额替代多日趋势下结论。
维度4 位置与空间：dist_ma20_pct>15 赔率变差；pos20 在 40~85 是性价比区、>95 是追高区；
  ret5 是历史涨幅不是结构质量，禁止用于排序；zt_streak>=3 截断周期上限（只写 T+1）。
维度5 市场状态：10:00 前涨停/炸板计数未成熟，以 intraday_bias 与 fund_flow_days 为主；
  cautious=True 时提高门槛；炸板率高说明接力资金不足，封板反而是风险信号。
维度6 可执行性：limit_up=true 表示当日买不进，只能作次日竞价候选；
  距跌停价很近=流动性稀薄，不是有支撑的下跌；stale_bar 时禁用 bar 口径字段。

【周期】主窗口 T+1/T+3/T+5；证据不足可少给档，不许凑满五档。

【输出】严格输出一个 JSON 对象，不要任何额外文字或代码块围栏：
{"code":"股票代码","verdict":"枚举值","dims":{"support":"维度0结论","theme":"维度1结论",
"volume_price":"维度2结论","capital":"维度3结论","position":"维度4结论",
"market":"维度5结论","exec":"维度6结论"},
"conflicts":["证据互相矛盾之处，无则空数组"],
"pseudo_signals":["被误读的伪信号，无则空数组"],
"actionable":{"buyable":true或false,"reason":"理由","watch":["需要盯的信号"]},
"horizons":[{"h":"T+1","dir":"方向词","confidence":0.0,"trigger":"触发条件","invalidate":"证伪条件"}],
"confidence":0.0,"unknowns":["缺失项，无则空数组"]}
"""


def _cfg(name: str, default: Any, cast: Any = str,
         allowed: Optional[tuple] = None) -> Any:
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        val = cast(raw)
    except (TypeError, ValueError):
        logger.warning("[SCR-P4] %s 非法值 %r，用默认 %r", name, raw, default)
        return default
    if allowed is not None and val not in allowed:
        logger.warning("[SCR-P4] %s=%r 不在 %s，用默认 %r", name, val, allowed, default)
        return default
    return val


def _num(v: Any) -> Optional[float]:
    try:
        if v is None:
            return None
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


def _round(v: Optional[float], n: int = 4) -> Optional[float]:
    return None if v is None else round(v, n)


def _limit_pct(code: str) -> Optional[float]:
    try:
        from app.market_cn.auto.core.market import default_market, get_board_type
        m = default_market()
        pct = m.nominal_up_pct(get_board_type(code, m))
        return round(pct * 100.0, 2) if pct else None
    except Exception as exc:
        logger.warning("[SCR-P4] 涨跌停幅度判定失败 %s: %s", code, exc)
        return None


def _session(now: Optional[Any] = None) -> str:
    """交易时段口径：pre / intraday / post / closed / unknown。

    先判交易日再判时刻；午休仍算 intraday（今日还有剩余交易时间）。
    日历不可用时返回 unknown，不按时刻猜。
    """
    from datetime import datetime

    from zoneinfo import ZoneInfo

    from app.utils.trading_calendar import is_trading_day

    dt = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    try:
        if not is_trading_day(dt.strftime("%Y-%m-%d")):
            return "closed"
    except Exception as exc:
        logger.warning("[SCR-P4] session 交易日历判定失败，降级 unknown: %s: %s",
                       type(exc).__name__, exc)
        return "unknown"
    hm = dt.strftime("%H:%M")
    if hm < "09:30":
        return "pre"
    if hm <= "15:00":
        return "intraday"
    return "post"


def _price_block(bars: List[Dict[str, Any]]) -> Dict[str, Any]:
    cl = [_num(b.get("close")) or 0.0 for b in bars]
    hi = [_num(b.get("high")) or 0.0 for b in bars]
    lo = [_num(b.get("low")) or 0.0 for b in bars]
    vo = [_num(b.get("volume")) or 0.0 for b in bars]
    out: Dict[str, Any] = {"close": None, "ma5": None, "ma10": None, "ma20": None,
                            "dist_ma20_pct": None, "pos20": None,
                            "is_20d_high": None, "close_pos_in_day": None,
                            "amplitude_pct": None, "vol_ratio_daily": None}
    if not cl or cl[-1] <= 0:
        return out
    out["close"] = round(cl[-1], 3)
    if len(cl) >= 5:
        out["ma5"] = round(sum(cl[-5:]) / 5.0, 3)
    if len(cl) >= 10:
        out["ma10"] = round(sum(cl[-10:]) / 10.0, 3)
    if len(cl) >= 20:
        out["ma20"] = round(sum(cl[-20:]) / 20.0, 3)
        if out["ma20"] > 0:
            out["dist_ma20_pct"] = round((cl[-1] / out["ma20"] - 1) * 100.0, 2)
        h20, l20 = max(hi[-20:]), min(lo[-20:])
        if h20 > l20:
            out["pos20"] = round((cl[-1] - l20) / (h20 - l20) * 100.0, 1)
        out["is_20d_high"] = bool(cl[-1] >= h20 - 1e-9)
    if hi[-1] > lo[-1]:
        out["close_pos_in_day"] = round((cl[-1] - lo[-1]) / (hi[-1] - lo[-1]) * 100.0, 1)
    if len(cl) >= 2 and cl[-2] > 0:
        out["amplitude_pct"] = round((hi[-1] - lo[-1]) / cl[-2] * 100.0, 2)
    if len(vo) >= 11 and vo[-1] > 0:
        base = [v for v in vo[-11:-1] if v > 0]
        if base:
            out["vol_ratio_daily"] = round(vo[-1] / (sum(base) / len(base)), 3)
    return out


def _capital_block(today: Dict[str, Any], prev: Dict[str, Any],
                   ratio: Dict[str, Any], seq: Optional[List[float]]) -> Dict[str, Any]:
    net = _num(today.get("net"))
    amt = _num(today.get("amt"))
    out: Dict[str, Any] = {
        "today_net": None, "today_amt": None, "net_pct_of_amt": None,
        "fund_circ_ratio": None, "prev_avg_net": None, "ratio_net": None,
        "daily_seq": seq if seq else None,
        "daily_seq_available": bool(seq),
    }
    if net is not None:
        out["today_net"] = round(net, 2)
    if amt:
        out["today_amt"] = round(amt, 2)
    if net is not None and amt:
        out["net_pct_of_amt"] = round(net / amt * 100.0, 4)
    fcr = _num(today.get("fund_circ_ratio"))
    if fcr is not None:
        out["fund_circ_ratio"] = round(fcr, 4)
    pnet = _num(prev.get("net"))
    if pnet is not None:
        out["prev_avg_net"] = round(pnet, 2)
    rnet = _num(ratio.get("net"))
    if rnet is not None:
        out["ratio_net"] = round(rnet, 4)
    return out


def _daily_net_seq(panel: Dict[str, Any], code: str) -> List[float]:
    rows = (panel.get("rows") or {}).get(code) or {}
    out = []
    for day in (panel.get("days") or []):
        rec = rows.get(day) or {}
        v = _num(rec.get("net"))
        if v is not None:
            out.append(round(v, 2))
    return out


def _theme_counts(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    cnt: Dict[str, int] = {}
    for r in rows:
        for b in (r.get("boards") or []):
            nm = b.get("name")
            if nm:
                cnt[nm] = cnt.get(nm, 0) + 1
    return cnt


def build_facts(day: str, rows: List[Dict[str, Any]], market: Dict[str, Any],
                session: str, top_n: int) -> Dict[str, Any]:
    """装配 top_n 只票的事实快照（LLM 的唯一输入源）。

    快照只含确定性事实与已算出的派生量；不写任何主观判断。
    """
    from app.data_sources import screen_query as sq

    codes = [str(r["code"]) for r in rows[:max(1, int(top_n))]]
    lookback = _cfg("QD_SCR_P4_FUND_LOOKBACK", 20, int)
    bars_days = _cfg("QD_SCR_P4_BARS_DAYS", 60, int)

    kd = sq.kline_batch(codes, days=bars_days, as_of=day).get("codes") or {}
    wp = sq.window_panel(as_of="15:00", t1="09:30", t2="15:00", codes=codes,
                          lookback=lookback, with_fund_ratio=True, end_day=day)
    today_all = wp.get("today") or {}
    prev_all = wp.get("prev") or {}
    ratio_all = wp.get("ratio") or {}
    panel = sq.snap_panel(as_of="15:00", codes=codes, days=lookback,
                          net_days=lookback, end_day=day, with_last=False)

    mk_realtime = (market or {}).get("realtime") or {}
    mk_daily = (market or {}).get("daily") or {}
    mood = mk_realtime.get("mood")
    cautious = bool(mk_realtime.get("cautious"))
    theme_cnt = _theme_counts(rows)
    top_themes = sorted(theme_cnt.items(), key=lambda kv: (-kv[1], kv[0]))[:10]

    facts: Dict[str, Any] = {}
    for row in rows[:max(1, int(top_n))]:
        code = str(row["code"])
        bars = sorted([b for b in (kd.get(code) or [])
                       if str(b.get("time") or "")[:10] <= day],
                      key=lambda b: str(b.get("time") or ""))
        price = _price_block(bars)
        today = today_all.get(code) or {}
        capital = _capital_block(today, prev_all.get(code) or {},
                                 ratio_all.get(code) or {},
                                 _daily_net_seq(panel, code))
        lp = _limit_pct(code)
        close = price.get("close")
        limit_up = None
        lup = None
        ldp = None
        if lp is not None and close:
            lup = round(close * (1 + lp / 100.0), 3)
            ldp = round(close * (1 - lp / 100.0), 3)
            limit_up = bool(close >= lup - 0.005)

        boards = row.get("boards") or []
        best = row.get("board_best") or {}
        facts[code] = {
            "code": code,
            "name": row.get("name"),
            "rank": row.get("rank"),
            "rank_score": row.get("score"),
            "pool_size": len(rows),
            "price": price,
            "capital": capital,
            "position": {
                "ret5_pct": row.get("ret5"),
                "ma10_slope_pct": row.get("slope"),
                "bull_alignment": bool(row.get("align")),
                "zt_streak": row.get("lianban"),
                # 波次口径（低位首板起 N天M板）：高度判定优先用它
                "wave_start": row.get("wave_start"),
                "wave_days": row.get("wave_days"),
                "wave_zt": row.get("wave_zt"),
                "wave_density": row.get("wave_density"),
                "wave_valid": row.get("wave_valid"),
                "wave_low_price": row.get("wave_low_price"),
                "role": row.get("role"),
                "seal_yi": row.get("seal_yi"),
            },
            "theme": {
                "boards": [b.get("name") for b in boards if b.get("name")],
                "board_best": best.get("name"),
                "board_score": best.get("score"),
                "board_predict": best.get("predict"),
                "same_theme_count": theme_cnt.get(best.get("name"), 0) if best.get("name") else None,
                "pool_theme_counts": [{"name": k, "n": v} for k, v in top_themes],
            },
            "exec": {
                "price": close,
                "limit_pct": lp,
                "limit_up": limit_up,
                "limit_up_price": lup,
                "limit_down_price": ldp,
                "stale_bar": False,
                "buyable": (not limit_up) if limit_up is not None else None,
                "turnover_pct": _round(_num(today.get("turnover_pct")), 4),
            },
            "market": {
                "mood": mood,
                "mood_score": mk_realtime.get("mood_score"),
                "zt_count": mk_realtime.get("zt_count"),
                "dt_count": mk_realtime.get("dt_count"),
                "broken_rate": mk_realtime.get("broken_rate"),
                "intraday_bias": mk_realtime.get("intraday_bias"),
                "cautious": cautious,
                "fund_flow_days": mk_daily.get("fund_flow_days"),
                "session": session,
            },
        }
    return {"day": day, "facts": facts, "codes": codes,
            "meta": {"caliber": "phase4_facts", "as_of": day,
                     "bars_days": bars_days, "fund_lookback": lookback,
                     "top_n": len(codes),
                     "missing": list(wp.get("missing") or [])}}


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        parts = raw.split("```")
        for p in parts:
            body = p.strip()
            if body.startswith("json"):
                body = body[4:].strip()
            if body.startswith("{"):
                raw = body
                break
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _normalize(out: Dict[str, Any], code: str) -> Dict[str, Any]:
    verdict = str(out.get("verdict") or "").strip()
    if verdict not in VERDICTS:
        verdict = "证据不足"
    dims = out.get("dims") if isinstance(out.get("dims"), dict) else {}
    act = out.get("actionable") if isinstance(out.get("actionable"), dict) else {}
    hs = out.get("horizons") if isinstance(out.get("horizons"), list) else []
    clean_hs = []
    for h in hs[:5]:
        if not isinstance(h, dict):
            continue
        clean_hs.append({
            "h": str(h.get("h") or ""),
            "dir": str(h.get("dir") or "未知"),
            "confidence": _round(_num(h.get("confidence")), 3),
            "trigger": str(h.get("trigger") or ""),
            "invalidate": str(h.get("invalidate") or ""),
        })
    return {
        "code": code,
        "verdict": verdict,
        "dims": {k: str(dims.get(k) or "") for k in
                 ("support", "theme", "volume_price", "capital",
                  "position", "market", "exec")},
        "conflicts": [str(x) for x in (out.get("conflicts") or []) if str(x).strip()][:5],
        "pseudo_signals": [str(x) for x in (out.get("pseudo_signals") or [])
                           if str(x).strip()][:5],
        "actionable": {"buyable": bool(act.get("buyable")),
                       "reason": str(act.get("reason") or ""),
                       "watch": [str(x) for x in (act.get("watch") or [])
                                 if str(x).strip()][:5]},
        "horizons": clean_hs,
        "confidence": _round(_num(out.get("confidence")), 3),
        "unknowns": [str(x) for x in (out.get("unknowns") or []) if str(x).strip()][:8],
    }


def _system_prompt() -> str:
    return _SYSTEM_TEMPLATE


def evaluate_one(code: str, fact: Dict[str, Any], timeout_s: float,
                 retries: int = 1) -> Dict[str, Any]:
    """对单票调用 LLM 做定性评估；失败按票隔离，不抛出。"""
    from app.agent.llm import complete

    model = os.getenv("QD_SCR_P4_MODEL") or None
    provider = os.getenv("QD_SCR_P4_PROVIDER") or None
    max_tokens = _cfg("QD_SCR_P4_MAX_TOKENS", 1200, int)
    payload = json.dumps(fact, ensure_ascii=False, sort_keys=True)
    messages = [{"role": "system", "content": _system_prompt()},
                {"role": "user", "content": payload}]
    kwargs: Dict[str, Any] = {"temperature": 0.0, "max_tokens": max_tokens,
                              "timeout": timeout_s}
    if model:
        kwargs["model"] = model
    if provider:
        kwargs["provider"] = provider

    last_err = ""
    for attempt in range(max(1, int(retries)) + 1):
        try:
            resp = complete(messages, **kwargs)
            text = getattr(resp, "content", "") or ""
            data = _extract_json(text)
            if data is not None:
                out = _normalize(data, code)
                out["llm_ok"] = True
                out["attempts"] = attempt + 1
                return out
            last_err = "输出不可解析为 JSON"
        except Exception as exc:
            last_err = "%s: %s" % (type(exc).__name__, exc)
            logger.warning("[SCR-P4] %s 第%d次调用失败: %s", code, attempt + 1, last_err)
    return {"code": code, "llm_ok": False, "verdict": "证据不足",
            "dims": {}, "conflicts": [], "pseudo_signals": [],
            "actionable": {"buyable": False, "reason": "", "watch": []},
            "horizons": [], "confidence": 0.0,
            "unknowns": ["LLM 评估失败：%s" % last_err],
            "error": last_err}


def phase4(day: str, rows: List[Dict[str, Any]], market: Dict[str, Any],
           session: str, top_n: Optional[int] = None) -> Dict[str, Any]:
    """对 top_n 只候选做 LLM 深度分析评估。

    Args:
        day: 目标交易日 YYYY-MM-DD
        rows: Phase 2 的 ranked 列表
        market: Phase 2 的 market 块
        session: 当前时段（盘前/盘中/盘后/休市）
        top_n: 评估只数；None 取 QD_SCR_P4_TOP_N

    Returns:
        {"ok", "day", "facts", "assessments", "meta"}
        assessments 逐票一条；LLM 失败标 llm_ok=False，其余票不受影响。
    """
    n = int(top_n if top_n is not None else _cfg("QD_SCR_P4_TOP_N", 5, int))
    timeout_s = float(_cfg("QD_SCR_P4_TIMEOUT_S", 120.0, float))
    retries = _cfg("QD_SCR_P4_RETRIES", 1, int)

    snap = build_facts(day, rows, market, session, n)
    # 并行 LLM 评估（2026-12-07）：原串行 for 循环 5 只 × ~50s = 250s 占总量 80%。
    # 每只 evaluate_one 独立无依赖（不同票、不同 fact payload），ThreadPoolExecutor
    # 并行后墙钟 ≈ 单只耗时（~50s）而非 5×50s。complete() 是线程安全的（openai SDK
    # 客户端连接池共享，调用间无共享状态）。
    from concurrent.futures import ThreadPoolExecutor, as_completed
    tasks = []
    for code in snap["codes"]:
        fact = snap["facts"].get(code)
        if not fact:
            continue
        tasks.append((code, fact))
    if not tasks:
        return {"ok": True, "day": day, "facts": snap["facts"],
                "assessments": [],
                "meta": {"caliber": "phase4_llm_assessment", "as_of": day,
                         "top_n": snap["meta"]["top_n"], "n_assessed": 0,
                         "n_ok": 0, "n_failed": 0, "session": session,
                         "decision": False, "missing": snap["meta"]["missing"]}}
    assessments = [None] * len(tasks)
    with ThreadPoolExecutor(max_workers=min(len(tasks), 5)) as pool:
        futures = {pool.submit(evaluate_one, code, fact, timeout_s, retries): i
                   for i, (code, fact) in enumerate(tasks)}
        for fut in as_completed(futures):
            try:
                assessments[futures[fut]] = fut.result()
            except Exception as exc:  # noqa: BLE001
                code = tasks[futures[fut]][0]
                logger.warning("[SCR-P4] %s 并行评估异常: %s: %s",
                               code, type(exc).__name__, exc)
                assessments[futures[fut]] = {
                    "code": code, "llm_ok": False, "verdict": "证据不足",
                    "dims": {}, "conflicts": [], "pseudo_signals": [],
                    "actionable": {"buyable": False, "reason": "", "watch": []},
                    "horizons": [], "confidence": 0.0,
                    "unknowns": ["LLM 评估异常：%s: %s" % (type(exc).__name__, exc)],
                }
    assessments = [a for a in assessments if a]
    ok_count = sum(1 for a in assessments if a.get("llm_ok"))
    return {"ok": True, "day": day, "facts": snap["facts"],
            "assessments": assessments,
            "meta": {"caliber": "phase4_llm_assessment", "as_of": day,
                     "top_n": snap["meta"]["top_n"], "n_assessed": len(assessments),
                     "n_ok": ok_count, "n_failed": len(assessments) - ok_count,
                     "session": session, "decision": False,
                     "missing": snap["meta"]["missing"]}}
