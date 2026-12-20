# -*- coding: utf-8 -*-
"""finance 域「大结果结论摘要投影器」（方案 A，2026-12-20）。

【它是什么】观测层把全量结果落盘后只给「结构摘要 + 512B 预览」，模型看不到结论级
数值，只能逐片回读 artifact —— 实测单轮 16 次 `code_call` 全在读文件（daily_analysis
被同一文件打开 7 次）。本模块为高频金融工具提供**结论摘要投影**：从同一 payload 里
挑出决策要用的少量数值，拼成有界多行短文本，由 `tools/_observe._shape_summary` 放在
结构摘要**之前**（预算不够时先保结论、再砍结构）。

【契约】`PROJECTORS`：工具名 → 投影器函数
  · 签名 `(payload) -> str | None`；返回空/None = 本 payload 不认识 → 观测层退回结构摘要；
  · 只做**搬运**：不计算、不推断、不补默认值；取不到就跳过该字段（缺数据显式缺失）；
  · 长度由观测层 `QD_OBS_SUMMARY_BYTES` 统一兜底，本模块不感知上下文字节预算；
  · 任何异常由观测层 fail-open 吞掉（投影失败不影响工具结果与主链）。

【易错点】
  · 统一形态是 `{count, data:{code:{...}}}`；`data[code]` 为 list 时（get_kline）按根数投影；
    单标的部分工具会额外把字段扁平到顶层（search_intel），本模块只读 `data[code]`；
  · 字段名以 `tools/finance` 的真实返回为准（本文件与返回结构同源），改名必须同步；
  · `score_model` 身份随分数一起出现：tech6_weighted 与 bb5_weighted 是两套模型，不可混比；
  · 单位只搬运不换算（`recent_5d_main_net` 本身是万元，标签写清「万」）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

_MAX_TARGETS = 2          # 多标的只投影前 2 个，其余交给结构摘要 + 按需 json_path
_TITLE_CHARS = 36         # 情报标题裁剪（原文常 300+ 字，摘要只要可辨识）


def _bodies(payload: Any) -> List[Tuple[str, Any]]:
    """单/多标的正文：`{count,data:{code:body}}` → [(code, body)]；否则当单对象。

    带 `error` 的正文跳过（错误结果不投影，交给结构摘要如实暴露）。
    """
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if isinstance(data, dict) and data:
        out = [(str(k), v) for k, v in data.items()
               if isinstance(v, (dict, list))
               and not (isinstance(v, dict) and v.get("error"))]
        return out[:_MAX_TARGETS]
    if payload.get("error"):
        return []
    return [("", payload)]


def _num(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _f(v: Any) -> str:
    """数值 → 紧凑文本（≤2 位小数、去尾零）；非数值返回空串（不臆造 0）。"""
    x = _num(v)
    if x is None:
        return ""
    return ("%.2f" % x).rstrip("0").rstrip(".")


def _kv(label: str, value: Any) -> str:
    """`label=value`；空值整项丢掉（缺数据不占位，避免出现 `字段=None`）。"""
    s = value if isinstance(value, str) else _f(value)
    s = (s or "").strip()
    return "%s=%s" % (label, s) if s else ""


def _pct(v: Any) -> str:
    """已是百分数的字段（如 change_pct= -3.54）→ `-3.54%`；缺失返回空。"""
    s = _f(v)
    return (s + "%") if s else ""


def _join(*items: Any) -> str:
    return " ".join(str(x) for x in items if x)


def _short(v: Any, n: int = _TITLE_CHARS) -> str:
    s = str(v or "").strip()
    return s if len(s) <= n else s[:n] + "…"


def _seq(v: Any, n: int = 3) -> str:
    if not isinstance(v, (list, tuple)):
        return ""
    return "/".join(_f(x) or _short(x, 12) for x in list(v)[:n])


def _pick(d: Any, *keys: str) -> Any:
    """按序取第一个非 None 字段（bar 的 date/day/close 等别名容错）。"""
    if isinstance(d, dict):
        for k in keys:
            if d.get(k) is not None:
                return d[k]
    return None


# ═══════════════════════════════════════════════════════════════
#  各工具投影器（只搬运结论级数值；字段缺失即跳过）
# ═══════════════════════════════════════════════════════════════

def _project_realtime_quote(payload: Any) -> Optional[str]:
    rows = []
    for code, b in _bodies(payload):
        if not isinstance(b, dict):
            continue
        rows.append(_join(
            code,
            _kv("最新", b.get("last")),
            _pct(b.get("changePercent")),
            _kv("昨收", b.get("previousClose")),
            _kv("开", b.get("open")),
            _kv("高", b.get("high")),
            _kv("低", b.get("low")),
            _kv("量", b.get("volume")),
        ))
    return "\n".join(r for r in rows if r) or None


def _project_stock_profile(payload: Any) -> Optional[str]:
    rows = []
    for code, b in _bodies(payload):
        if not isinstance(b, dict):
            continue
        info = b.get("info") if isinstance(b.get("info"), dict) else b
        rows.append(_join(
            code,
            info.get("name"),
            info.get("industry"),
            _kv("价", info.get("price")),
            _pct(info.get("change_pct")),
            _kv("PE_TTM", info.get("pe_ttm")),
            _kv("PE静", info.get("pe_static")),
            _kv("PB", info.get("pb")),
            _kv("总市值亿", info.get("mcap_yi")),
            _kv("流通市值亿", info.get("float_mcap_yi")),
            _kv("换手%", info.get("turnover_pct")),
            _kv("量比", info.get("vol_ratio")),
            _kv("涨停", info.get("limit_up")),
            _kv("跌停", info.get("limit_down")),
        ))
    return "\n".join(r for r in rows if r) or None


def _project_stock_flow_daily(payload: Any) -> Optional[str]:
    rows = []
    for code, b in _bodies(payload):
        if not isinstance(b, dict):
            continue
        rows.append(_join(
            code,
            _kv("近5日主力净额万", b.get("recent_5d_main_net")),
            _kv("近5日净占比%", b.get("recent_5d_net_ratio")),
            _kv("近20日主力净额万", b.get("recent_20d_main_net")),
            _kv("近20日净占比%", b.get("recent_20d_net_ratio")),
            _kv("连续", b.get("main_net_streak")),
            _kv("方向", b.get("main_net_streak_dir")),
            _kv("峰值日", b.get("max_main_net_day")),
            _kv("峰值万", b.get("max_main_net")),
            _kv("天数", b.get("total_days")),
        ))
    return "\n".join(r for r in rows if r) or None


def _project_get_kline(payload: Any) -> Optional[str]:
    """K 线按「根数 + 区间 + 末收 + 均线/高低（summary 块）」投影，不给逐根明细。"""
    rows = []
    sums = payload.get("summary") if isinstance(payload, dict) else None
    for code, bars in _bodies(payload):
        if not isinstance(bars, list) or not bars:
            continue
        s = sums.get(code) if isinstance(sums, dict) else None
        s = s if isinstance(s, dict) else {}
        first = bars[0] if isinstance(bars[0], dict) else {}
        last = bars[-1] if isinstance(bars[-1], dict) else {}
        rng = ""
        d0 = _pick(first, "date", "day", "trade_date", "time")
        d1 = _pick(last, "date", "day", "trade_date", "time")
        if d0 and d1:
            rng = "%s~%s" % (str(d0)[:10], str(d1)[:10])
        rows.append(_join(
            code,
            "%d根" % len(bars),
            _kv("区间", rng),
            _kv("末收", _pick(last, "close")),
            _kv("MA5", s.get("ma5")),
            _kv("MA10", s.get("ma10")),
            _kv("MA20", s.get("ma20")),
            _kv("MA60", s.get("ma60")),
            _kv("20日高", s.get("high_20d")),
            _kv("20日低", s.get("low_20d")),
            _kv("60日高", s.get("high_60d")),
            _kv("复权", payload.get("adj") if isinstance(payload, dict) else None),
        ))
    return "\n".join(r for r in rows if r) or None


def _project_lockup_expiry(payload: Any) -> Optional[str]:
    rows = []
    for code, b in _bodies(payload):
        if not isinstance(b, dict):
            continue
        hist = b.get("history")
        rows.append(_join(
            code,
            _kv("未来90天解禁", b.get("upcoming_count")),
            ("历史%d笔" % len(hist)) if isinstance(hist, list) else "",
        ))
    return "\n".join(r for r in rows if r) or None


def _project_search_intel(payload: Any) -> Optional[str]:
    """情报：综合分/方向/否决 + 前 3 条标题（原文 300+ 字，只留可辨识前缀）。"""
    blocks = []
    for code, b in _bodies(payload):
        if not isinstance(b, dict):
            continue
        news = b.get("news") if isinstance(b.get("news"), list) else []
        lines = [_join(
            code or str(b.get("label") or ""),
            _kv("综合分", b.get("composite_score")),
            _kv("方向", b.get("direction")),
            _kv("否决", b.get("veto")),
            _kv("条数", b.get("count") if b.get("count") is not None else len(news)),
            _kv("时效", b.get("as_of")),
        )]
        for it in news[:3]:
            if isinstance(it, dict):
                lines.append("  · " + _join(_short(it.get("title")),
                                            str(it.get("source") or ""),
                                            str(it.get("published") or "")))
        blocks.append("\n".join(lines))
    return "\n".join(x for x in blocks if x) or None


def _project_stock_daily_analysis(payload: Any) -> Optional[str]:
    """六份分析各取 1 行结论：technical/bull_bear/chart/pattern/stats/chip。"""
    blocks = []
    for code, b in _bodies(payload):
        if not isinstance(b, dict):
            continue
        t = b.get("technical") if isinstance(b.get("technical"), dict) else {}
        bb = b.get("bull_bear") if isinstance(b.get("bull_bear"), dict) else {}
        pt = b.get("pattern") if isinstance(b.get("pattern"), dict) else {}
        ch = b.get("chart") if isinstance(b.get("chart"), dict) else {}
        st = b.get("stats") if isinstance(b.get("stats"), dict) else {}
        cp = b.get("chip") if isinstance(b.get("chip"), dict) else {}
        rsi = t.get("rsi") if isinstance(t.get("rsi"), dict) else {}
        boll = t.get("boll") if isinstance(t.get("boll"), dict) else {}
        lines = [code] if code else []
        if t:
            model = str(t.get("score_model") or "").split("(")[0]
            lines.append("  technical: " + _join(
                _kv("score", t.get("score")),
                _kv("向", t.get("direction")),
                _kv("置信", t.get("confidence")),
                _kv("模型", model),
                _kv("均线", t.get("ma_alignment")),
                _kv("趋势强度", t.get("trend_strength_grade")),
                _kv("RSI6", rsi.get("rsi6")),
                _kv("RSI12", rsi.get("rsi12")),
                _kv("布林位置%", boll.get("position_pct")),
                _kv("乖离MA20%", t.get("bias_ma20")),
            ))
        if bb:
            lines.append("  bull_bear: " + _join(
                _kv("score", bb.get("score")),
                _kv("向", bb.get("direction")),
                _kv("置信", bb.get("confidence")),
                _kv("状态", bb.get("status")),
            ))
        if ch:
            pats = ch.get("patterns")
            lines.append("  chart: " + _join(
                _kv("向", ch.get("direction")),
                _kv("形态分", ch.get("pattern_score")),
                ("形态=" + _short("；".join(str(x) for x in (pats or [])[:3]), 60)) if pats else "",
            ))
        if pt:
            lines.append("  pattern: " + _join(
                _kv("形态数", pt.get("pattern_count")),
                _kv("实体", pt.get("body_size")),
                _kv("上影", pt.get("upper_shadow")),
                _kv("下影", pt.get("lower_shadow")),
            ))
        if st:
            win = st.get("t_plus_win_rates") if isinstance(st.get("t_plus_win_rates"), dict) else {}
            rates = []
            for k, v in win.items():
                if isinstance(v, dict) and _num(v.get("win_rate")) is not None:
                    rates.append("%s=%.1f%%" % (k, 100 * float(v.get("win_rate"))))
            lines.append("  stats: " + _join(
                _kv("n", st.get("n_bars")),
                _kv("均值", st.get("mean")),
                ("历史胜率 " + "/".join(rates[:3])) if rates else "",
            ))
        if cp:
            lines.append("  chip: " + _join(
                _kv("获利盘", cp.get("profit_ratio_pct")),
                _kv("平均成本", cp.get("avg_cost")),
                _kv("现价", cp.get("current_price")),
                ("90%%区间=%s~%s" % (_f(cp.get("concentration_90_lower")),
                                     _f(cp.get("concentration_90_upper"))))
                if _num(cp.get("concentration_90_lower")) is not None else "",
                ("支撑=" + _seq(cp.get("support_prices"))) if cp.get("support_prices") else "",
                ("压力=" + _seq(cp.get("resistance_prices"))) if cp.get("resistance_prices") else "",
            ))
        blocks.append("\n".join(lines))
    return "\n".join(x for x in blocks if x) or None


# 工具名 → 投影器（工具名与 tools/ 注册名一致；未列出的工具走结构摘要）
PROJECTORS: Dict[str, Any] = {
    "get_realtime_quote": _project_realtime_quote,
    "stock_profile": _project_stock_profile,
    "stock_flow_daily": _project_stock_flow_daily,
    "get_kline": _project_get_kline,
    "get_lockup_expiry": _project_lockup_expiry,
    "search_intel": _project_search_intel,
    "stock_daily_analysis": _project_stock_daily_analysis,
}

__all__ = ["PROJECTORS"]