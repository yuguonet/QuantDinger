# -*- coding: utf-8 -*-
"""market-screener Phase 1 + Phase 2 + Phase 3 + Phase 4：选股流水线编排。

Phase 1（六池→过滤→龙头→闸门→历史池）对外入口 phase1() 返回标准化 dict；
backfill() 是一次性历史初始化工具（非生产链路），仅在初始化时手动执行一次，
日常由 phase1() 的 persist 逐日滚动积累历史池。
Phase 2（市场事实 + 板块/概念统计预测）入口 phase2()，可传已有 phase1 结果复用。
Phase 3 入口 phase3() 对 Phase 2 排序结果附加盘中描述性事实与标签，ranked 原样透传。
Phase 4 入口 phase4() 为 top N 候选装配事实快照并交 LLM 做定性评估，
产出为并列新维度，ranked 仍原样透传；LLM 不产出数值指标、不参与任何权重。
取数经 data_sources 层；历史池落本 skill 目录 data/history（JSON/Parquet），无外部表。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from app.utils.logger import get_logger

logger = get_logger(__name__)


def phase1(day: Optional[str] = None, *, with_lhb: bool = True,
           persist: bool = True) -> Dict[str, Any]:
    """Phase 1 全流程：第一步六池 → 第二步均线换手 → 第三步龙头 → 第四步闸门。

    Args:
        day: 目标交易日 YYYY-MM-DD；None=current_data_day()
        with_lhb: False 跳过龙虎榜（盘中当日榜未发布时用）
        persist: True 把第三步结果落本 skill 历史池文件

    Returns:
        {"ok", "day", "count", "codes", "rows", "stages", "error"}
    """
    import importlib
    from app.utils.trading_calendar import current_data_day
    _pools = importlib.import_module("app.agent.skills.market-screener._pools")
    _filter = importlib.import_module("app.agent.skills.market-screener._filter")
    _leader = importlib.import_module("app.agent.skills.market-screener._leader")

    d = str(day or current_data_day())[:10]
    stages: Dict[str, Any] = {}
    try:
        collected = _pools.collect(d, with_lhb=with_lhb)
        stages["pools"] = {
            "universe": len(collected["universe"]),
            "by_pool": {k: len(v) for k, v in collected["pools"].items()},
        }

        filtered = _filter.apply(collected["universe"], d)
        stages["filter"] = filtered["meta"]

        classified = _leader.classify(filtered["kept"], d)
        stages["leader"] = classified["meta"]

        gated = _leader.gates(classified["rows"])
        stages["gates"] = gated["meta"]

        if persist and classified["rows"]:
            n = _leader.persist(classified["rows"], d)
            stages["persist"] = {"rows": n}

        return {
            "ok": True,
            "day": d,
            "count": len(gated["kept_codes"]),
            "codes": gated["kept_codes"],
            "rows": gated["kept_rows"],
            "stages": stages,
            "boards": classified["boards"],
            "rejected": gated["rejected"],
        }
    except Exception as e:
        logger.exception("[SCR] phase1 失败 day=%s", d)
        return {"ok": False, "day": d, "count": 0, "codes": [], "rows": [],
                "stages": stages, "error": f"{type(e).__name__}: {e}"}


def phase2(day: Optional[str] = None, p1: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Phase 2：第一步市场事实快照 + 第二步入选票板块/概念统计预测 + 第三步个股排序。

    Args:
        day: 目标交易日 YYYY-MM-DD；None=current_data_day()
        p1: 已有 phase1() 结果；None 时自动跑一次 phase1(day, persist=True)

    Returns:
        {"ok", "day", "count", "codes", "market", "boards", "ranked", "missing", "error"}
        market = _market.market_state()（realtime/daily 两口径分块 + source_errors）
        boards = _boards.board_stats()（industry/concept 板块行，realtime/daily
        分块 + score/predict）
        ranked = _boards.rank_stocks()（第三步：日线主导排序，ret5/连板/多头排列/
        MA10斜率 透明加权；实时信息保留为描述性参考不进公式）
    """
    import importlib
    from app.utils.trading_calendar import current_data_day

    d = str(day or current_data_day())[:10]
    try:
        r1 = p1 if p1 is not None and p1.get("ok") else phase1(d, persist=True)
        if not r1.get("ok"):
            return {"ok": False, "day": d, "count": 0, "codes": [],
                    "market": {}, "boards": {}, "ranked": {}, "missing": [],
                    "error": f"phase1 失败: {r1.get('error', '')}"}

        _market = importlib.import_module("app.agent.skills.market-screener._market")
        _boards = importlib.import_module("app.agent.skills.market-screener._boards")

        market = _market.market_state(d)
        boards = _boards.board_stats(r1["rows"], d)
        ranked = _boards.rank_stocks(r1["rows"],
                                     {"industry": boards["industry"],
                                      "concept": boards["concept"]},
                                     market, day=d)

        missing = list(market.get("source_errors") or []) + list(boards.get("missing") or [])
        return {
            "ok": True,
            "day": d,
            "count": r1.get("count", 0),
            "codes": r1.get("codes", []),
            "market": market,
            "boards": {"industry": boards["industry"], "concept": boards["concept"]},
            "ranked": ranked,
            "missing": missing,
        }
    except Exception as e:
        logger.exception("[SCR] phase2 失败 day=%s", d)
        return {"ok": False, "day": d, "count": 0, "codes": [], "market": {},
                "boards": {}, "ranked": {}, "missing": [], "error": f"{type(e).__name__}: {e}"}


def backfill(day: Optional[str] = None, days: int = 5) -> Dict[str, Any]:
    """回填 day 之前至少 5 个交易日的历史池（首次运行或历史池不足时先跑）。

    一次性初始化工具（非生产链路）：仅在初始化时手动执行一次；日常由 phase1()
    的 persist 逐日滚动积累历史池，不把回填嵌入 phase1() 隐式执行。

    从早到晚逐日 phase1(persist=True)。历史池定义是「不含当天的历史」，
    每日 f 池只读该日之前的文件（_history.read 排除 end_day），回填不会自我强化。
    回填完成后再跑当天 phase1，f 池即可引用这批历史。

    Args:
        day: 目标交易日 YYYY-MM-DD；None=current_data_day()
        days: 回填交易日（工作日）数，下限 5（5 天 = 5 个工作日，按交易日历）

    Returns:
        {ok, day, days:[...], results:[{day,ok,count,rows,error}]}
    """
    from app.utils.trading_calendar import (
        current_data_day, prev_trading_day, trade_date_range,
    )

    target = str(day or current_data_day())[:10]
    n = max(5, int(days or 5))
    trade_days = trade_date_range(prev_trading_day(target, n),
                                  prev_trading_day(target, 1))[-n:]
    results: List[Dict[str, Any]] = []
    for td in trade_days:
        r = phase1(td, persist=True)
        results.append({
            "day": td, "ok": r["ok"], "count": r["count"],
            "rows": r["stages"].get("persist", {}).get("rows", 0),
            "error": r.get("error", ""),
        })
    return {
        "ok": bool(trade_days) and all(x["ok"] for x in results),
        "day": target, "days": trade_days, "results": results,
    }


def phase3(day: Optional[str] = None, p2: Optional[Dict[str, Any]] = None,
           t1: Optional[str] = None, t2: Optional[str] = None) -> Dict[str, Any]:
    """Phase 3：盘中描述性事实与标签，不改 Phase 2 的排序、票数与权重。

    Args:
        day: 目标交易日 YYYY-MM-DD；None=current_data_day()
        p2: 已有 phase2() 结果；None 时用 phase1(day, persist=False) 组装，
            避免重复调用触发历史池覆盖
        t1/t2: 5 分钟窗口起止 HH:MM；None 取 QD_SCR_P3_WINDOW

    Returns:
        {"ok", "day", "count", "codes", "market", "boards", "ranked",
         "signals", "missing", "error"}
        ranked 与 phase2() 返回对象逐键一致；signals 含 auction / boards 两块的
        描述性事实与标签，全部 decision=False。
    """
    import importlib
    from app.utils.trading_calendar import current_data_day

    d = str(day or current_data_day())[:10]
    try:
        r2 = p2 if p2 is not None and p2.get("ok") else \
            phase2(d, p1=phase1(d, persist=False))
        if not r2.get("ok"):
            return {"ok": False, "day": d, "count": 0, "codes": [], "market": {},
                    "boards": {}, "ranked": {}, "signals": {},
                    "missing": [], "error": f"phase2 失败: {r2.get('error', '')}"}
        _p3 = importlib.import_module("app.agent.skills.market-screener._phase3")
        out = _p3.phase3(d, r2["ranked"], t1=t1, t2=t2)
        return {"ok": True, "day": d, "count": r2.get("count", 0),
                "codes": r2.get("codes", []), "market": r2.get("market", {}),
                "boards": r2.get("boards", {}), "ranked": r2["ranked"],
                "signals": out["signals"], "meta": out["meta"],
                "missing": list(r2.get("missing") or []) + list(out["meta"]["missing"]),
                "error": ""}
    except Exception as e:
        logger.exception("[SCR] phase3 失败 day=%s", d)
        return {"ok": False, "day": d, "count": 0, "codes": [], "market": {},
                "boards": {}, "ranked": {}, "signals": {}, "missing": [],
                "error": f"{type(e).__name__}: {e}"}


def phase4(day: Optional[str] = None, p3: Optional[Dict[str, Any]] = None,
           top_n: Optional[int] = None,
           p2: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Phase 4：LLM 深度分析评估，不改 Phase 1/2 的任何数值、排序与票数。

    Args:
        day: 目标交易日 YYYY-MM-DD；None=current_data_day()
        p3: 已有 phase3() 结果；提供时其 signals 原样带回
        p2: 已有 phase2() 结果；p3 缺省时用其 ranked/market 等组装 r3，
            不重跑 phase3（signals 为空，需标签者走 phase3 或 with_intraday）
        top_n: 评估只数；None 取 QD_SCR_P4_TOP_N

    Returns:
        {"ok", "day", "count", "codes", "market", "boards", "ranked",
         "signals", "facts", "assessments", "meta", "missing", "error"}
        facts=逐票事实快照（LLM 唯一输入源）；assessments=逐票定性评估，
        LLM 失败按票标 llm_ok=False，不阻塞其余票。
        signals 仅在 p3 提供时非空；p2 组装路径为空（phase2 不产 signals）。
    """
    import importlib
    from app.utils.trading_calendar import current_data_day

    d = str(day or current_data_day())[:10]
    try:
        if p3 is not None and p3.get("ok"):
            r3 = p3
        else:
            r2 = p2 if p2 is not None and p2.get("ok") else \
                phase2(d, p1=phase1(d, persist=False))
            if not r2.get("ok"):
                return {"ok": False, "day": d, "count": 0, "codes": [], "market": {},
                        "boards": {}, "ranked": {}, "signals": {}, "facts": {},
                        "assessments": [], "missing": [],
                        "error": f"phase2 失败: {r2.get('error', '')}"}
            r3 = {"ok": True, "day": d, "count": r2.get("count", 0),
                  "codes": r2.get("codes", []), "market": r2.get("market", {}),
                  "boards": r2.get("boards", {}), "ranked": r2.get("ranked", {}),
                  "signals": {}, "missing": list(r2.get("missing") or []),
                  "error": ""}
        if not r3.get("ok"):
            return {"ok": False, "day": d, "count": 0, "codes": [], "market": {},
                    "boards": {}, "ranked": {}, "signals": {}, "facts": {},
                    "assessments": [], "missing": [],
                    "error": f"phase3 失败: {r3.get('error', '')}"}
        _p4 = importlib.import_module("app.agent.skills.market-screener._phase4")
        rows = (r3.get("ranked") or {}).get("ranked") or []
        out = _p4.phase4(d, rows, r3.get("market") or {},
                         _p4._session(), top_n=top_n)
        return {"ok": True, "day": d, "count": r3.get("count", 0),
                "codes": r3.get("codes", []), "market": r3.get("market", {}),
                "boards": r3.get("boards", {}), "ranked": r3["ranked"],
                "signals": r3.get("signals", {}),
                "facts": out["facts"], "assessments": out["assessments"],
                "meta": out["meta"],
                "missing": list(r3.get("missing") or []) + list(out["meta"]["missing"]),
                "error": ""}
    except Exception as e:
        logger.exception("[SCR] phase4 失败 day=%s", d)
        return {"ok": False, "day": d, "count": 0, "codes": [], "market": {},
                "boards": {}, "ranked": {}, "signals": {}, "facts": {},
                "assessments": [], "missing": [],
                "error": f"{type(e).__name__}: {e}"}


def run(codes: str = "", day: Optional[str] = None,
        top_n: Optional[int] = None, with_intraday: bool = False,
        with_assess: bool = True) -> Dict[str, Any]:
    """run_skill 的交付入口：Phase 1→2→4 跑完，回一份 **Agent 可直接写结论** 的紧凑结果。

    为什么不直接返回 phase1()/phase2() 原样（2026-12-03 实测）：
    phase1 rows 是「日×股×板块」粒度（80 票 688 行 ≈ 366KB），phase2 boards 是全市场
    板块（300+ 行 ≈ 102KB），都超过 run_skill 47KB 预览上限；按整条目裁尾后模型只能
    看到第一组板块的 4~5 只票，于是反复重派、上下文 4 轮涨到 19 万字符。

    本入口只压缩**展示视图**（top N 完整 + 其余票 rank/score 清单 + 板块前 N +
    市场摘要），评分/排序/票数一律沿用 Phase 1/2，不做任何二次加权。

    with_assess=True（默认）：自动跑 phase4()，交付包含 top N 的逐票 verdict
    （机会区/观察区/偏空区/买不进/证据不足）。Agent 拿到 verdict 即写结论，不再叙事。

    Args:
        codes: 逗号分隔代码；非空时只交付这些票（追问/聚焦用；仍跑一次 Phase 1→2）
        day: 目标交易日 YYYY-MM-DD；None=current_data_day()（最近交易日）
        top_n: 完整字段的 top 行数；None 取 QD_SCR_DELIVER_TOP_N（默认 15）
        with_intraday: True 附加 Phase 3 竞价/板块标签摘要（description only）
        with_assess: True 自动跑 phase4() 并交付 verdict（默认 True）

    Returns:
        {report_guide, ok, day, caliber, count, market, boards, top, rest,
         rejected, stages, meta, missing, note[, signals][, assessments, facts]}
    """
    import importlib
    from app.utils.trading_calendar import current_data_day

    d = str(day or current_data_day())[:10]
    today = str(current_data_day())[:10]
    p1 = phase1(d, persist=(d == today))
    if not p1.get("ok"):
        return {"ok": False, "day": d, "error": f"phase1 失败: {p1.get('error', '')}"}

    p2 = phase2(d, p1=p1)
    if not p2.get("ok"):
        return {"ok": False, "day": d, "error": f"phase2 失败: {p2.get('error', '')}"}

    _deliver = importlib.import_module("app.agent.skills.market-screener._deliver")
    out = _deliver.build(p1, p2, codes=codes, top_n=top_n)
    if with_intraday:
        try:
            _p3 = phase3(d, p2=p2)
            if _p3.get("ok"):
                out["signals"] = _deliver.signals_view(_p3.get("signals") or {})
            else:
                out["signals"] = {"decision": False,
                                  "error": f"phase3 失败: {_p3.get('error', '')}"}
        except Exception as e:
            out["signals"] = {"decision": False,
                              "error": f"phase3 失败: {type(e).__name__}: {e}"}

    # Phase 4：LLM 深度评估 → verdict。默认自动跑，交付包含逐票定性结论。
    if with_assess:
        try:
            _p4 = phase4(day=d, p2=p2, top_n=None)
            if _p4.get("ok"):
                out["assessments"] = _p4.get("assessments", [])
                out["facts"] = _p4.get("facts", {})
                out["p4_meta"] = _p4.get("meta", {})
            else:
                out["assessments"] = []
                out["p4_error"] = _p4.get("error", "phase4 失败")
        except Exception as e:
            out["assessments"] = []
            out["p4_error"] = f"phase4 异常: {type(e).__name__}: {e}"

    return {"report_guide": out.pop("report_guide"), "ok": True, **out}


#: 执行注册表默认入口（skills_adapter 读取；缺省回落 "run"）
SKILL_DEFAULT_ENTRY = "run"
