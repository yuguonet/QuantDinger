# -*- coding: utf-8 -*-
"""finance 域预测工具面 —— 尾部概率预测（2026-12-28 新增）。

【为什么有这组工具】项目使命是「历史分析 + 未来预测 + 指导决策」。此前工具面
100% 是后视镜（K线/资金流/筛选），模型想给前瞻判断只能口算概率 —— 而编造的概率
恰好落在溯源门的概率豁免盲区里，三道门都拦不住。本工具把**已训练模型**的概率
变成工具观测（天然可溯源），概率从工具来、不从模型来。

【概率语义（必须原样传递给用户）】
    prob = P(次日 close/close-1 > 7% 或 ≥ 该股涨停幅度)
即「尾部大涨事件的概率」，**不是**上涨概率、不是期望收益、不是置信度。

【口径】盘后调用：模型训练标签用 shift(-1)，盘中调用等于用半截日线（口径不成立）。
数据源 = `screen_query.kline_batch_qfq`（前复权，volume 口径与训练侧一致）。

【耗时】全市场约 5000 票 × 120 交易日因子计算是重活（数十秒级）；只关心少数标的
时请传 codes。同一交易日多次调用可复用同一批候选（先 select_tail_topk 再逐票追问）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Union

from ...chain.probability_semantics import ProbabilityKind
from ...log import logger

ProbabilityNote = ("prob = P(次日涨幅>7% 或达涨停板) 的尾部事件概率；"
                   "不是上涨概率，也不是期望收益")


def _as_codes(codes: Union[str, List[str], None]) -> List[str]:
    if not codes:
        return []
    if isinstance(codes, str):
        return [c.strip() for c in codes.replace("，", ",").split(",") if c.strip()]
    return [str(c).strip() for c in codes if str(c).strip()]


def _rows(df, limit: int = 0) -> List[Dict[str, Any]]:
    n = len(df) if not limit else min(len(df), int(limit))
    out = []
    for i in range(n):
        r = df.iloc[i]
        _p = round(float(r["prob"]), 6)
        out.append({"code": str(r["instrument"]),
                    "prob": _p,
                    "prob_pct": round(_p * 100.0, 1),
                    "close": round(float(r["close"]), 3)})
    return out


def _tail_format_example(items: List[Dict[str, Any]]) -> str:
    """给模型一个可直接照抄的契约格式示例（含 0.647 → 64.7% 转换）。"""
    if items:
        p = float(items[0].get("prob") or 0.0)
        return "P(次日涨幅>7%%或涨停)=%.3f（=%.1f%%）" % (p, p * 100.0)
    return "P(次日涨幅>7%或涨停)=0.647（=64.7%）"


def predict_tail_prob(codes: str = "", as_of: str = "",
                      top_n: int = 0) -> Dict[str, Any]:
    """对给定标的给出「次日尾部大涨」概率（盘后调用）。prob = P(次日涨幅>7% 或达涨停板)，是尾部事件概率，不是上涨概率、也不是期望收益。

    Args:
        codes: 标的代码，逗号分隔字符串（裸 6 位码，如 "600519,000001"）。
        as_of: 目标交易日 YYYY-MM-DD；空 = 数据里最新一天。
        top_n: >0 时只返回概率最高的前 N 只（默认全返回）。

    Returns:
        {as_of, as_of_requested, degraded, probability_meaning, items:[{code,prob,close}],
         model, model_data_last, label_rule, kline_caliber, factor_sig, universe, scored, note}

    Raises:
        ValueError: 代码为空 / 请求日早于库内最早日 / 请求日早于模型 data_last（前视）。

    注：请求日未入库（盘中传今天、节假日）不报错，自动改用最近已收盘日，
    返回的 as_of 是**实际使用日**，degraded 字段说明回落原因。
    """
    from ...domain_packs.finance import tail_model

    code_list = _as_codes(codes)
    if not code_list:
        raise ValueError("codes 为空：请传至少一个 6 位股票代码")
    df, meta = tail_model.predict_probs(codes=code_list, as_of=as_of or None)
    logger.info("[predict] tail prob codes=%d as_of=%s", len(code_list), meta.get("as_of"))
    return {
        "as_of": meta.get("as_of"),
        "as_of_requested": meta.get("as_of_requested"),
        "degraded": meta.get("degraded"),
        "probability_meaning": ProbabilityNote,
        "probability_kind": ProbabilityKind.TAIL_EVENT.value,
        "probability_format_example": _tail_format_example(_rows(df, top_n)),
        "probability_format_rule": (
            "引用时按 probability_format_example 写（prob=0.647 即 64.7%）；"),
        "items": _rows(df, top_n),
        "universe": meta.get("universe"),
        "scored": meta.get("scored"),
        "model": meta.get("model"),
        "model_tag": meta.get("model_tag"),
        "model_data_last": meta.get("model_data_last"),
        "label_rule": meta.get("label_rule"),
        "kline_caliber": meta.get("kline_caliber"),
        "factor_sig": meta.get("factor_sig"),
        "no_factor_n": meta.get("no_factor_n"),
        "note": meta.get("note"),
    }


def select_tail_topk(as_of: str = "", top_k: int = 200) -> Dict[str, Any]:
    """全市场按「次日尾部大涨」概率选 Top-K（盘后调用，全市场耗时约 1~2 分钟）。prob = P(次日涨幅>7% 或达涨停板)，是尾部事件概率，不是上涨概率。

    Args:
        as_of: 目标交易日 YYYY-MM-DD；空 = 数据里最新一天。
        top_k: 返回条数（默认 200，与原离线粗筛口径一致）。

    Returns:
        {as_of, probability_meaning, top_k, returned, items:[{rank,code,prob,close}],
         universe, model, model_data_last, label_rule, kline_caliber, factor_sig, note}

    Raises:
        ValueError: 全市场池不可用 / 目标日无数据 / 目标日早于模型 data_last。
    """
    from ...domain_packs.finance import tail_model

    df, meta = tail_model.select_topk(as_of=as_of or None, top_k=top_k)
    logger.info("[predict] tail topk=%s as_of=%s", top_k, meta.get("as_of"))
    items = []
    for i in range(len(df)):
        r = df.iloc[i]
        items.append({"rank": int(r["rank"]), "code": str(r["instrument"]),
                      "prob": round(float(r["prob"]), 6),
                      "close": round(float(r["close"]), 3)})
    return {
        "as_of": meta.get("as_of"),
        "as_of_requested": meta.get("as_of_requested"),
        "degraded": meta.get("degraded"),
        "probability_meaning": ProbabilityNote,
        "probability_kind": ProbabilityKind.TAIL_EVENT.value,
        "probability_format_example": _tail_format_example(items),
        "probability_format_rule": (
            "引用时按 probability_format_example 写（prob=0.647 即 64.7%）；"),
        "top_k": meta.get("top_k"),
        "returned": meta.get("returned"),
        "items": items,
        "universe": meta.get("universe"),
        "scored": meta.get("scored"),
        "model": meta.get("model"),
        "model_tag": meta.get("model_tag"),
        "model_data_last": meta.get("model_data_last"),
        "label_rule": meta.get("label_rule"),
        "kline_caliber": meta.get("kline_caliber"),
        "factor_sig": meta.get("factor_sig"),
        "note": meta.get("note"),
    }


def predict_direction_prob(codes: str = "", horizon: str = "T+1",
                           _context: Any = None) -> Dict[str, Any]:
    """对给定个股给出冻结基线的方向概率 P(T+N涨)（标定分，只读；数据不足返回 null，不兜底 0.5）。

    概率源 = 冻结基线模型（C3P `p_base_of`；calibrated）；p_up 是「上涨概率」，不是期望收益。
    只支持个股代码（指数/板块不适用该个股模型）；数据不足/取数失败逐条返回 ok=false。

    【旁路概率暴露（2027-01-01 工作流2·病D根因修复）】执行后把 ok 的标定概率结构化写入
    `_context["agent"]._qd_pred_probs`（key=(code, horizon_label)，value={p, source}），
    供 chain/intake 在 claim 落库前注入 —— 不再依赖 LLM 把 `P(T+N涨)=` 回显进回答文本
    （旧口径覆盖率仅 ~10%）。主框架只认通用 dict `_qd_pred_probs`，不认领域名；
    领域工具负责填充（约束2：主框架零领域硬编码）。`_context` 由 _fn_adapter 自动注入，
    下划线前缀不进工具 schema（模型看不到也传不了）。

    Args:
        codes: 个股代码，逗号/空格分隔（如 "600519,000001"）。
        horizon: 视界标签 T+1 / T+3 / T+5 / T+10 / T+20（默认 T+1）。
        _context: 执行上下文（_fn_adapter 注入；含 agent）。外部直接调用可省略。

    Returns:
        {as_of, horizon, horizon_days, probability_meaning, items:[{code,p_up,ok,reason}],
         count, note}
    """
    from ...chain import c3p as _c3p
    from ...chain import label_spec as _ls

    code_list = _as_codes(codes)
    if not code_list:
        raise ValueError("codes 为空：请传至少一个股票代码")
    hz = str(horizon or "T+1").strip().upper().replace(" ", "")
    days = _ls.hold_days(hz)
    if not days or days <= 0:
        raise ValueError("horizon 不合法：支持 %s" % "/".join(
            [h for h in _ls.HORIZON_OK if h != "n/a"]))
    try:
        from app.utils.trading_calendar import current_data_day as _cdd
        as_of = str(_cdd() or "")
    except Exception:
        as_of = ""
    items: List[Dict[str, Any]] = []
    for code in code_list:
        err = ""
        try:
            p = _c3p.p_base_of(code, horizon=int(days))
        except Exception as e:  # noqa: BLE001 —— 单票 fail-open
            p, err = None, f"{type(e).__name__}: {e}"
        ok = isinstance(p, (int, float)) and 0.0 <= float(p) <= 1.0
        items.append({
            "code": code,
            "p_up": round(float(p), 4) if ok else None,
            "ok": ok,
            "reason": "" if ok else (err or "数据不足（日线不足或取数失败）"),
        })
    logger.info("[predict] direction prob codes=%d horizon=%s ok=%d/%d",
                len(code_list), hz, sum(1 for x in items if x["ok"]), len(items))
    # 旁路：结构化暴露标定概率给 claim 注入（病D根因修复，详见 docstring）。
    # 只记 ok 的；失败/None 不写（与 c3p 不兜底 0.5 同口径）。
    try:
        _agent = (_context or {}).get("agent") if isinstance(_context, dict) else None
        _probs = getattr(_agent, "_qd_pred_probs", None)
        if isinstance(_probs, dict):
            for _it in items:
                if _it.get("ok") and isinstance(_it.get("p_up"), (int, float)):
                    _probs[(str(_it.get("code") or ""), hz)] = {
                        "p": round(float(_it["p_up"]), 4),
                        "source": ProbabilityKind.CALIBRATED.value,
                    }
    except Exception:  # noqa: BLE001 —— 旁路绝不阻断工具返回
        pass
    return {
        "as_of": as_of,
        "horizon": hz,
        "horizon_days": int(days),
        "probability_meaning": ("p_up = P(%s 上涨)（冻结基线标定概率，calibrated；"
                                "不是期望收益）" % hz),
        "items": items,
        "count": len(items),
        "note": "数据不足返回 null 不兜底成 0.5；指数/板块不适用个股模型",
    }


def market_context_frame(limit: int = 3) -> Dict[str, Any]:
    """读取最近 N 个交易日的「情境帧」（v5 盘后采集：市场宽度/情绪/板块热度/regime 等历史事实，只读）。

    用途：给前瞻判断提供当前所处市场环境的客观上下文（历史条件概率的输入之一）。
    数据为盘后采集落盘（`data/context_frames/context_frames_YYYY-MM.jsonl`），
    不含未来信息；取不到返回空列表（不猜测）。

    Args:
        limit: 返回最近多少个交易日的帧（默认 3，>=1）。

    Returns:
        {count, total, frames:[{as_of, ...}], note}
    """
    n = max(1, int(limit or 3))
    try:
        from ...chain.context_frame import load_frames
        frames = [f for f in (load_frames() or []) if isinstance(f, dict)]
    except Exception as e:  # noqa: BLE001 —— 只读工具 fail-open
        logger.debug("[predict] context_frame 读取失败: %s: %s", type(e).__name__, e)
        frames = []
    frames.sort(key=lambda r: str(r.get("as_of") or ""))
    tail = frames[-n:]
    return {
        "count": len(tail),
        "total": len(frames),
        "frames": tail,
        "note": ("情境帧为盘后采集的历史事实（市场/板块/情绪），非未来数据；"
                 "字段缺失=当日未采到，不要补 0 猜测"),
    }


def domain_calibration() -> Dict[str, Any]:
    """读取各域的预测校准可靠度（qd_agent_weights layer='domain_calib'，盘后慢调写入）。

    用途：判断某个域的预测概率历史校准质量（weight = 可靠度 = max(0, 1 − Brier)；
    越低表示该域历史预测校准偏差越大）。只读，DB 不可用时返回空 items（fail-open）。

    Returns:
        {count, items:[{domain, reliability, mean_y, sample_count, last_updated}], note}
    """
    out: Dict[str, Any] = {"count": 0, "items": [],
                           "note": "reliability = max(0, 1 - Brier)；样本不足的域不写入"}
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT name, weight, win_rate, sample_count, last_updated "
                "FROM qd_agent_weights WHERE layer = 'domain_calib' ORDER BY name")
            rows = cur.fetchall()
            cur.close()
    except Exception as e:  # noqa: BLE001 —— 只读工具 fail-open
        logger.debug("[predict] domain_calib 读取失败(fail-open): %s: %s",
                     type(e).__name__, e)
        out["reason"] = f"读取失败: {type(e).__name__}: {e}"
        return out
    items = []
    for r in rows or []:
        items.append({
            "domain": r["name"],
            "reliability": float(r["weight"]) if r.get("weight") is not None else None,
            "mean_y": float(r["win_rate"]) if r.get("win_rate") is not None else None,
            "sample_count": int(r["sample_count"]) if r.get("sample_count") is not None else 0,
            "last_updated": str(r.get("last_updated") or ""),
        })
    out["items"] = items
    out["count"] = len(items)
    return out


def stat_mining_slices(horizon: str = "T+1", run_date: str = "") -> Dict[str, Any]:
    """读取统计层条件切片证据（历史 T+N 命中率 / lift / Wilson CI；只读）。

    用途：回答「某类条件下历史胜率如何」——这是历史条件概率的合法来源（可溯源）。
    数据源为盘后回评结果；数据不足时返回 status=insufficient + 原因（不编造）。
    首次调用会现算并落盘 `tmp/statmining/`（只读 SELECT，不写库）。

    Args:
        horizon: 视界 T+1 / T+3 / T+5（须在实验配置 horizons_active 内）。
        run_date: 窗口截止日 YYYY-MM-DD；空 = 今天。

    Returns:
        {ok, status, horizon, run_date, baseline_rate, total_counted, slices:[...], notes, reason}
    """
    try:
        from ...chain.stat_mining import run as _run
        rep = _run(run_date=(run_date or None), horizon=str(horizon or "T+1"))
    except Exception as e:  # noqa: BLE001 —— 只读工具 fail-open
        return {"ok": False, "status": "error",
                "reason": f"{type(e).__name__}: {e}"}
    out = dict(rep or {})
    out["ok"] = str(out.get("status") or "") == "ok"
    # 第四类概率（CONDITIONAL）：让产出方声明 kind，消费方据语义表校验「必须带条件」
    out["probability_kind"] = ProbabilityKind.CONDITIONAL.value
    out["probability_meaning"] = (
        "条件概率：给定某条件下的历史胜率/lift；引用必须说明「在 X 条件下」，"
        "不得裸用数值（见 chain/probability_semantics）")
    return out