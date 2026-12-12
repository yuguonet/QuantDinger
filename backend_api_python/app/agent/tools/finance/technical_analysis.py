# -*- coding: utf-8 -*-
"""技术面综合分析 — 五维加权评分（趋势+指标+量价+形态+筹码），含流通盘修正。

本文件只暴露 _technical_analysis() 作为标准 tool。
内部辅助函数（_call_tools / _algo_analyze / _analyze_batch）以下划线开头，不注册。
具体的分析工具（_analyze_trend 等）在 analysis_tools.py 中定义。

【批量入口（2026-12-04 B 方案，署名：Loomy agent）】codes 支持逗号/空格分隔的多只，
一次调用内部"行情一次批量预取 + 逐只串行分析"。为什么：实测 4 个并行
_technical_analysis = 20+ 路并发打同一批数据源（每个调用内部再 fan-out 5-6 次）
⇒ zzshare/tencent/sohu 限流、个股数据缺失。批量入口把并行粒度从工具层收回到
调用内，行情只发 1 批请求；其余维度是本地库快查，串行总耗时反而更短且稳定。
"""
from __future__ import annotations

import re

from ...log import logger
from typing import Any, Dict, List

#单次批量上限：防一次调用把预算/数据源打满（超出截断并回报 truncated_from）。
_BATCH_MAX = 12
#代码分隔符：逗号（中英）/顿号/分号（中英）/空白
_CODE_SPLIT_RE = re.compile(r"[,，、;；\s]+")

def _parse_codes(codes: Any) -> List[str]:
    """把 codes 入参解析成代码列表（去重保序）。

    兼容：单串 "600519"；逗号/中文逗号/顿号/分号/空白分隔的多只；
    list/tuple 入参（模型偶尔直接给数组，schema 层未必拦得住）。
    解析结果 ≤1 只时调用方走**原单只路径**（返回结构逐字不变，向后兼容红线）。
    """
    if isinstance(codes, (list, tuple)):
        raw = [str(c) for c in codes]
    else:
        raw = _CODE_SPLIT_RE.split(str(codes or ""))
    out: List[str] = []
    for c in raw:
        c = str(c).strip()
        if c and c not in out:
            out.append(c)
    return out


def _call_tools(stock_code: str, quote: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """调用 analysis_tools 中的分析算法（同包内规范实现，非工具包装层）+ basicinfo，返回结果字典。

    说明：_analyze_trend 等是 tools/finance 包内的规范实现本身（其底层 _fetch_ohlcv/_calc_* 在
    _analysis_utils），这里同包复用属正常库调用、二者都会被扫描注册，不构成"外部层偷用工具包装层"。
    唯一被替换为底层调用的是实时行情：get_realtime_quote 工具即 _get_ds().get_tickers 的封装，
    已改为直接走数据源，不再 import 工具包装层。
    """
    from app.utils.basicinfo_db import get_stock_basic_db
    from .analysis_tools import (
        _analyze_trend, _get_indicator_snapshot, _get_volume_analysis,
        _analyze_pattern, _get_chip_distribution,
    )
    from ._analysis_utils import _get_ds

    results = {}
    for name, fn in [
        ("analyze_trend", lambda: _analyze_trend(stock_code)),
        ("get_indicator_snapshot", lambda: _get_indicator_snapshot(stock_code)),
        ("get_volume_analysis", lambda: _get_volume_analysis(stock_code)),
        ("_analyze_pattern", lambda: _analyze_pattern(stock_code)),
        ("_get_chip_distribution", lambda: _get_chip_distribution(stock_code)),
    ]:
        try:
            results[name] = fn()
        except Exception as e:
            results[name] = {"error": str(e)}

    # 实时行情：直接走底层数据源（get_realtime_quote 工具即此封装），避免 import 工具包装层
    # 批量路径：行情由 _analyze_batch 一次预取后注入，避免 N 只股票
    # 各拉一次 5 源行情造成并发风暴；quote 缺失（预取失败/该只未回）退回单只拉取。
    if quote is not None:
        results["realtime_quote"] = {"stock_code": stock_code, "market": "CNStock", **quote}
    else:
        try:
            ds = _get_ds("CNStock")
            tickers = ds.get_tickers([stock_code]) or []
            ticker_map = {t.get("symbol"): t for t in tickers}
            t = ticker_map.get(stock_code) or (tickers[0] if tickers else None)
            results["realtime_quote"] = (
                {"stock_code": stock_code, "market": "CNStock", **t} if t else {}
            )
        except Exception as e:
            results["realtime_quote"] = {"error": str(e)}

    # 估值/换手率口径（turnover_pct/pe_ttm/pb/mcap_yi）——此前从未注入，换手率因子恒 0
    try:
        from .data_tools import _stock_info
        results["stock_profile"] = {"info": _stock_info(stock_code, detail=False)}
    except Exception as e:
        results["stock_profile"] = {"error": str(e)}

    try:
        stock_db = get_stock_basic_db()
        info = stock_db.get_stock(stock_code)
        if info:
            results["basicinfo"] = info
    except Exception as e:
        results["basicinfo"] = {"error": str(e)}

    return results
def _algo_analyze(
    stock_code: str,
    tool_results: Dict[str, Any],
) -> dict:
    """纯算法技术面 + 动量分析。"""
    factors: List[dict] = []
    signals: List[str] = []

    # 1. 趋势评分（主权重 40%）
    trend = tool_results.get("analyze_trend", {})
    trend_score = 50
    ma_align = ""   # 趋势排列（供均值回归系数/方向守卫用；缺数据 → 空串）
    if isinstance(trend, dict) and "error" not in trend:
        trend_score = trend.get("trend_score", 50)
        trend_desc = trend.get("trend", "震荡")
        ma_align = trend.get("ma_alignment", "")
        bias_ma20 = trend.get("bias_ma20", 0)

        if bias_ma20 > 10:
            signals.append(f"偏离MA20达{bias_ma20:.1f}%，回调风险")
            trend_score = max(trend_score - 10, 0)
        elif bias_ma20 < -10:
            signals.append(f"偏离MA20达{bias_ma20:.1f}%，超跌反弹")

        if ma_align:
            signals.append(ma_align)

        factors.append({"name": "趋势", "value": trend_desc, "score": trend_score})
    else:
        factors.append({"name": "趋势", "value": "数据缺失", "score": 50})

    # 均值回归类修正系数
    # RSI/KDJ/BOLL 超卖、获利盘低这类加分只表达「反弹概率」，不表达方向看多；
    # 均线空头排列下照全分给 ⇒「跌得多=看多」，实测 603067 弱势空头排列下仍拿
    # 69 分/bullish，与均线/资金/筹码证据自相矛盾。故与排列反向的均值回归修正
    # 折半（超卖类遇空头 / 超买类遇多头），同向不打折。
    _mr_long_mult = 0.5 if "空头" in ma_align else 1.0   # 超卖反弹类加分
    _mr_short_mult = 0.5 if "多头" in ma_align else 1.0  # 超买回调类减分

    # 2. 动量指标（权重 25%）
    indicator = tool_results.get("get_indicator_snapshot", {})
    indicator_score = 50
    if isinstance(indicator, dict) and "error" not in indicator:
        macd = indicator.get("macd", {})
        rsi = indicator.get("rsi", {})
        kdj = indicator.get("kdj", {})
        boll = indicator.get("boll", {})

        macd_signals = macd.get("signals", []) if isinstance(macd.get("signals"), list) else []
        rsi_value = rsi.get("rsi6", 50)
        kdj_j = kdj.get("j", 50)
        boll_pos = boll.get("position_pct", 50)

        macd_has_golden = any("金叉" in s for s in macd_signals)
        macd_has_death = any("死叉" in s for s in macd_signals)
        if macd_has_golden:
            indicator_score += 15
            signals.append("MACD金叉")
        elif macd_has_death:
            indicator_score -= 15
            signals.append("MACD死叉")

        if rsi_value < 30:
            indicator_score += 10 * _mr_long_mult
            signals.append(f"RSI超卖({rsi_value:.0f})"
                           + ("，空头排列反弹分折半" if _mr_long_mult < 1 else ""))
        elif rsi_value > 70:
            indicator_score -= 10 * _mr_short_mult
            signals.append(f"RSI超买({rsi_value:.0f})"
                           + ("，多头排列回调分折半" if _mr_short_mult < 1 else ""))

        if kdj_j < 20:
            indicator_score += 5 * _mr_long_mult
        elif kdj_j > 80:
            indicator_score -= 5 * _mr_short_mult

        if isinstance(boll_pos, (int, float)):
            if boll_pos >= 80:
                indicator_score -= 5 * _mr_short_mult
            elif boll_pos <= 20:
                indicator_score += 5 * _mr_long_mult

        indicator_score = int(round(max(0, min(100, indicator_score))))
        macd_label = "金叉" if macd_has_golden else ("死叉" if macd_has_death else "中性")
        factors.append({"name": "指标", "value": f"MACD:{macd_label} RSI:{rsi_value:.0f}", "score": indicator_score})
    else:
        factors.append({"name": "指标", "value": "数据缺失", "score": 50})

    # 3. 量价分析（权重 20%）
    volume = tool_results.get("get_volume_analysis", {})
    volume_score = 50
    if isinstance(volume, dict) and "error" not in volume:
        vol_ratio = volume.get("volume_ratio", 1.0)
        # ⚠️ 生产者 `_get_volume_analysis` **不返回** `turnover_rate`
        # （其返回键见 analysis_tools.py:1190 docstring：stock_code/latest_volume/
        # avg_volume_5d/avg_volume_20d/volume_ratio/volume_status/volume_trend/
        # vol_price_relation/is_intraday）⇒ 早期写法恒取到 0，
        # `if turnover > 10` 永不触发，换手率这个因子一直是死的。
        # 换手率真实来源：`stock_profile.info.turnover_pct`（data_tools._stock_info）。
        _sp = tool_results.get("stock_profile", {}) or {}
        _si = _sp.get("info") if isinstance(_sp, dict) else None
        turnover = ((_si.get("turnover_pct") if isinstance(_si, dict) else None)
                    or volume.get("turnover_rate") or 0)
        vol_trend = volume.get("volume_trend", "")

        if vol_ratio > 2.0:
            volume_score += 15
            signals.append(f"放量({vol_ratio:.1f}倍)")
        elif vol_ratio < 0.5:
            volume_score -= 10
            signals.append(f"缩量({vol_ratio:.1f}倍)")

        if turnover > 10:
            volume_score += 5
            signals.append(f"换手率{turnover:.1f}%")

        # ⚠️ 生产者只产出 "上升"/"下降"/"平稳"/"数据不足"（analysis_tools.py:1247），
        # 早期按 "递增"/"递减" 比对 ⇒ 恒不匹配，量能趋势修正从未生效。
        if vol_trend == "上升":
            volume_score += 5
        elif vol_trend == "下降":
            volume_score -= 5

        volume_score = max(0, min(100, volume_score))
        factors.append({"name": "量价", "value": f"量比{vol_ratio:.1f} 换手{turnover:.1f}%", "score": volume_score})
    else:
        factors.append({"name": "量价", "value": "数据缺失", "score": 50})

    # 4. 形态识别（权重 10%）
    pattern = tool_results.get("_analyze_pattern", {})
    pattern_score = 50
    if isinstance(pattern, dict) and "error" not in pattern:
        raw_patterns = pattern.get("patterns", [])
        if not isinstance(raw_patterns, list):
            raw_patterns = []
        # _analyze_pattern 返回字符串列表，按关键词分看多/看空
        bullish_kw = ["底部反转", "看涨", "早晨之星", "三连阳", "红三兵", "蜻蜓线", "刺透", "上升三法"]
        bearish_kw = ["顶部反转", "看跌", "黄昏之星", "三连阴", "黑三鸦", "墓碑线", "乌云盖顶", "下降三法"]
        bullish_count = sum(1 for p in raw_patterns if any(k in p for k in bullish_kw))
        bearish_count = sum(1 for p in raw_patterns if any(k in p for k in bearish_kw))
        pattern_score = 50 + bullish_count * 10 - bearish_count * 10
        for p in raw_patterns[:3]:
            signals.append(f"形态:{p}")
        pattern_score = max(0, min(100, pattern_score))
        factors.append({"name": "形态", "value": f"{len(raw_patterns)}个形态", "score": pattern_score})
    else:
        factors.append({"name": "形态", "value": "数据缺失", "score": 50})

    # 5. 筹码分布（权重 5%）
    chip = tool_results.get("_get_chip_distribution", {})
    chip_score = 50
    if isinstance(chip, dict) and "error" not in chip:
        # ⚠️ 两处与生产者（chip_distribution._calc_chip_distribution）契约对不上：
        # ① 键名是 `concentration_90`（且值是 "高"/"中"/"低" **字符串**），
        #    不是 `concentration` ⇒ 早期写法恒取到 0，集中度信息从未生效；
        # ② `profit_ratio` 生产者口径是 **0~1**（不是 0~100），而下面的判据按
        #    百分比写（>80 / <20）⇒ 0~1 的值**永远命中 <20**，于是任何标的
        #    都被判成"获利盘低、超跌"，加分方向完全反了。
        concentration = chip.get("concentration_90", "") or ""   # "高"/"中"/"低"
        _pr = chip.get("profit_ratio", 0.5)
        profit_ratio = (_pr * 100.0) if _pr is not None and _pr <= 1.0 else float(_pr or 0)
        if profit_ratio > 80:
            chip_score -= 10 * _mr_short_mult
            signals.append(f"获利盘{profit_ratio:.0f}%，抛压风险")
        elif profit_ratio < 20:
            chip_score += 10 * _mr_long_mult
            signals.append(f"获利盘{profit_ratio:.0f}%，超跌"
                           + ("，空头排列反弹分折半" if _mr_long_mult < 1 else ""))
        chip_score = int(round(max(0, min(100, chip_score))))
        factors.append({"name": "筹码",
                        "value": f"获利{profit_ratio:.0f}%"
                                 + (f" 集中度{concentration}" if concentration else ""),
                        "score": chip_score})
    else:
        factors.append({"name": "筹码", "value": "数据缺失", "score": 50})

    # 流通盘修正
    basicinfo = tool_results.get("basicinfo", {})
    float_shares = 0
    if isinstance(basicinfo, dict):
        float_shares = basicinfo.get("float_shares", 0) or basicinfo.get("circulating_shares", 0)

    float_score = 50
    if float_shares:
        if float_shares < 50000000:
            float_score = 65
            signals.append("小盘股(流通<5000万)")
        elif float_shares > 1000000000:
            float_score = 40
            signals.append("大盘股(流通>10亿)")
    factors.append({"name": "流通盘", "value": f"{float_shares/10000:.0f}万股" if float_shares else "未知", "score": float_score})

    # 综合加权评分
    # A1a 因子权重接线：优先从 qd_agent_weights 取校准权重（按 (skill,factor)
    # 双键的时间衰减准确率），无数据则回退启发式常量并显式标 calibrated=false。
    # 禁止静默假装修准过——缺口显式 > 硬凑数字（项目红线）。
    # ★  复核（审计 A-05 / 设计 D-1）：本模块**键是自洽的** —— 上面生产的
    #   factors 名（趋势/指标/量价/形态/筹码/流通盘）与这里 `_DEFAULT_WEIGHTS` 的键
    #   **同名** ⇒ 只要攒够样本（`layer='factor'` 且 `sample_count>=5`）就会自动命中，
    #   不需要改任何键名（有 AST 守卫盯着，见
    #   `tests/test_v9_factor_weight_keys_20261014.py`）。
    #   当前仍回退是**样本层**原因：`qd_agent_weights WHERE layer='factor'` 实测 0 行。
    _DEFAULT_WEIGHTS = {"趋势": 0.40, "指标": 0.25, "量价": 0.20,
                        "形态": 0.10, "筹码": 0.05, "流通盘": 0.00}
    try:
        from ...chain.store import get_factor_weights
        _calibrated = get_factor_weights("_technical_analysis")
    except Exception as _e:
        logger.debug("[_technical_analysis] 因子权重读取失败，回退常量: %s", _e)
        _calibrated = {}
    if _calibrated:
        weights = _calibrated
        calibrated = True
    else:
        weights = _DEFAULT_WEIGHTS
        calibrated = False
    total_weight = 0
    weighted_score = 0
    for f in factors:
        w = weights.get(f["name"], 0.05)
        if f["score"] is not None and f["value"] != "数据缺失":
            weighted_score += f["score"] * w
            total_weight += w

    final_score = round(weighted_score / total_weight) if total_weight > 0 else 50
    final_score = max(0, min(100, final_score))

    # 方向判定
    if final_score >= 60:
        direction = "bullish"
    elif final_score <= 40:
        direction = "bearish"
    else:
        direction = "neutral"

    # 趋势一致性守卫：均线排列与结论反向时降为 neutral——
    # 「超跌反弹」分表达反弹概率不构成趋势反转，防止 score=69/bullish 与
    # ma_alignment=弱势空头 同时出现在同一份输出里自相矛盾。
    if direction == "bullish" and "空头" in ma_align:
        direction = "neutral"
        # 插到首位：signal 摘要只留前 5 条，降级原因必须可见（它解释了
        # 为什么 score≥60 而 direction=neutral，不是可省略的补充说明）
        signals.insert(0, "均线空头排列，看多降级为中性（反弹≠反转）")
    elif direction == "bearish" and "多头" in ma_align:
        direction = "neutral"
        signals.insert(0, "均线多头排列，看空降级为中性（回调≠反转）")

    # A1c 校准命中率（score→P(方向正确)）
    # 有校准数据用 calibration.apply，无则 None（输出标 n/a）。
    # 置信度优先用 hit_rate 区间映射（>0.6 high / 0.4-0.6 medium / <0.4 low），
    # 无校准则回退原"有效因子数"逻辑。
    try:
        from ...utils.calibration import apply as _cal_apply
        hit_rate = _cal_apply("_technical_analysis", final_score)
    except Exception:
        hit_rate = None

    # 置信度
    valid_count = sum(1 for f in factors if f["value"] != "数据缺失")
    if hit_rate is not None:
        if hit_rate >= 0.6:
            confidence = "high"
        elif hit_rate >= 0.4:
            confidence = "medium"
        else:
            confidence = "low"
    elif valid_count >= 5:
        confidence = "high"
    elif valid_count >= 3:
        confidence = "medium"
    else:
        confidence = "low"

    # 信号摘要
    signal = " | ".join(signals[:5]) if signals else "无明显信号"

    # markdown 分析
    dir_map = {"bullish": "看多", "bearish": "看空", "neutral": "中性"}
    md = f"{stock_code}({stock_code}) {final_score:.0f}分 {dir_map.get(direction, direction)}"
    if hit_rate is not None:
        md += f" 历史命中率{hit_rate*100:.0f}%"
    if factors:
        md += "\n" + " ".join(f"{f['name']}:{f['score']}" for f in factors[:4])
    if signals:
        md += "\n" + " ".join(signals[:3])
    analysis = md

    # 透传原始数据（供 stock_report 计算支撑/压力位）
    trend_raw = tool_results.get("analyze_trend", {})
    indicator_raw = tool_results.get("get_indicator_snapshot", {})

    # A3 缺数据声明（缺口显式 > 硬凑数字）
    # 复用各因子块已有的 "数据缺失" 标记，统一收集到 missing_data 供下游识别。
    missing_data = [f["name"] for f in factors if f.get("value") == "数据缺失"]

    # A4 可证伪条件（若 X 发生则本判断失效）
    # 基于实际 MA/RSI 数据生成，数据缺失时降级为 score 阈值条件。
    # ⚠️ 条件必须是**尚未发生**的事件：早期写法把当前值塞进
    # 括号（"RSI(26)跌破30"/"MA5(34.95)跌破MA20(38.49)"），条件早已触发，
    # 输出被指出自相矛盾。已触发方向 → 换成「修复落空」形态的未来事件；
    # 括号里的数字统一标注为当前值，避免被误读成阈值/周期。
    ma5 = trend_raw.get("ma5") if isinstance(trend_raw, dict) else None
    ma20 = trend_raw.get("ma20") if isinstance(trend_raw, dict) else None
    rsi_val = None
    if isinstance(indicator_raw, dict):
        rsi_dict = indicator_raw.get("rsi", {})
        if isinstance(rsi_dict, dict):
            # ⚠️ 键名对齐生产者：_get_indicator_snapshot 的 rsi 子结构给的是
            # rsi6/rsi12/rsi24（本文件 :99 取 rsi6 即据此）。早期按 "rsi"/"value"
            # 取恒 None ⇒ 可证伪条件里的 RSI 分支从未生成。
            rsi_val = (rsi_dict.get("rsi6") or rsi_dict.get("rsi")
                       or rsi_dict.get("value"))
    falsifiable = []
    if direction == "bullish":
        if ma5 and ma20:
            if ma5 >= ma20:
                falsifiable.append(f"MA5跌破MA20（当前MA5 {ma5:.2f} ≥ MA20 {ma20:.2f}）")
            else:
                falsifiable.append(f"MA5修复失败、无法上穿MA20（当前MA5 {ma5:.2f} < MA20 {ma20:.2f}）")
        if isinstance(rsi_val, (int, float)):
            if rsi_val > 30:
                falsifiable.append(f"RSI6跌破30（当前{rsi_val:.0f}）")
            else:
                falsifiable.append(f"RSI6超卖反弹落空、继续下探（当前{rsi_val:.0f}）")
        falsifiable.append(f"综合分跌破55（当前{final_score:.0f}）")
    elif direction == "bearish":
        if ma5 and ma20:
            if ma5 <= ma20:
                falsifiable.append(f"MA5突破MA20（当前MA5 {ma5:.2f} ≤ MA20 {ma20:.2f}）")
            else:
                falsifiable.append(f"MA5反弹失败、无法下穿MA20（当前MA5 {ma5:.2f} > MA20 {ma20:.2f}）")
        if isinstance(rsi_val, (int, float)):
            if rsi_val < 70:
                falsifiable.append(f"RSI6突破70（当前{rsi_val:.0f}）")
            else:
                falsifiable.append(f"RSI6超买回落夭折、续创新高（当前{rsi_val:.0f}）")
        falsifiable.append(f"综合分突破45（当前{final_score:.0f}）")
    else:
        falsifiable.append(f"综合分突破60或跌破40（当前{final_score:.0f}）")
    falsifiable_conditions = "；".join(falsifiable) if falsifiable else "数据不足，无法生成可证伪条件"

    # 派生字段（中间结果直出， 工具归组化 §3.6）
    # 口径以本块为唯一真源（纯由已取回的工具结果推导，不新增数据拉取）：
    #   ma_alignment: 均线排列，【透传】_analyze_trend 的既有结论（7 档：强多头排列/
    #     多头排列/弱势多头/强空头排列/空头排列/弱势空头/均线缠绕/震荡），缺失 → None。
    #     ⚠️ 禁止在此自算第二份排列： 曾产出 4 档劣化副本 ma_arrangement，
    #     与 _analyze_trend 的 ma_alignment 语义重叠且信息量更少（用户定案删除）。
    #   vol_price_divergence: 量价背离 = 价升量缩（vol_price_relation 含"缩量上涨"）；
    #     数据不足 → None（勿把 None 当 False，三态语义）
    #   trend_strength_grade: 趋势因子分分级（trend_score ≥65 强 / ≤35 弱 / 其余 中）
    volume_raw = tool_results.get("get_volume_analysis", {})
    ma_alignment = trend_raw.get("ma_alignment") if isinstance(trend_raw, dict) else None
    _vpr = volume_raw.get("vol_price_relation", "") if isinstance(volume_raw, dict) else ""
    if not _vpr or "数据不足" in _vpr:
        vol_price_divergence = None
    else:
        vol_price_divergence = "缩量上涨" in _vpr
    if isinstance(trend_score, (int, float)):
        trend_strength_grade = "强" if trend_score >= 65 else ("弱" if trend_score <= 35 else "中")
    else:
        trend_strength_grade = "数据不足"

    _r = {
        "score": final_score,
        "direction": direction,
        "confidence": confidence,
        # 评分模型自证：六维加权（趋势/指标/量价/形态/筹码/流通盘），
        # 其中「趋势」维取自 _analyze_trend 的复合共振分；与 _bull_bear_research 的
        # 五维加权（score_model=bb5_weighted(...)）是两套口径，引用须带身份。
        "score_model": "tech6_weighted(趋势/指标/量价/形态/筹码/流通盘)",
        "signal": signal,
        "factors": factors,
        "analysis": analysis,
        "stock_code": stock_code,
        # R6/R7 来源标注（本工具为本地六维加权计算，无外部数据源直供）
        "source": "_technical_analysis(local)",
        # A1a：权重是否来自 qd_agent_weights 校准
        "calibrated": calibrated,
        # A1c：score→P(方向正确)，无校准数据时为 None
        "hit_rate": hit_rate,
        # A3：缺失的因子名列表（空列表表示数据完整）
        "missing_data": missing_data,
        # A4：可证伪条件（若发生则本判断失效）
        "falsifiable_conditions": falsifiable_conditions,
        # 原始数据透传
        "latest_close": trend_raw.get("latest_close", 0) if isinstance(trend_raw, dict) else 0,
        "boll": trend_raw.get("boll", {}) if isinstance(trend_raw, dict) else {},
        "ma20": trend_raw.get("ma20") if isinstance(trend_raw, dict) else None,
        "ma60": trend_raw.get("ma60") if isinstance(trend_raw, dict) else None,
        "bias_ma20": trend_raw.get("bias_ma20") if isinstance(trend_raw, dict) else None,
        "rsi": indicator_raw.get("rsi", {}) if isinstance(indicator_raw, dict) else {},
        # 派生字段（中间结果直出）——模型不再自己算排列/背离/强度
        # ma_alignment 为 _analyze_trend 原值透传（非空即 7 档之一，见上）
        "ma_alignment": ma_alignment,
        "vol_price_divergence": vol_price_divergence,
        "trend_strength_grade": trend_strength_grade,
        # 中间结果全量透传（2026-12-11）：六个维度的原始结果与行情/基础信息一并给出，
        # 结果落盘、上下文只读窗口；模型需要细节时直接看这里，不必重跑子分析。
        "raw_components": tool_results,
    }
    return _r
def _analyze_batch(codes: List[str]) -> dict:
    """批量路径（2026-12-04）：行情一次批量预取 + 逐只串行分析（单只管道不变）。

    【为什么串行】并行粒度提到"工具层复制整条管道"会把 5 源行情并发打爆
    （2026-12-04 实测 4 个调用 20+ 路并发 ⇒ zzshare/tencent/sohu 限流失败、
    个股数据缺失）。行情预取 1 批 + 其余本地库快查，串行更快更稳。
    【fail-open】行情批量预取失败 ⇒ 逐只回退单拉（与单只路径同判据）。
    """
    used = codes[:_BATCH_MAX]
    qmap: Dict[str, Any] = {}
    try:
        from ._analysis_utils import _get_ds          # 与 _call_tools 同款延迟导入
        ds = _get_ds("CNStock")
        qmap = {t.get("symbol"): t for t in (ds.get_tickers(used) or [])}
    except Exception as e:
        logger.warning("[_technical_analysis] 批量行情预取失败(fail-open，逐只回退): %s", e)
    results: Dict[str, Any] = {}
    failed: List[str] = []
    for code in used:
        try:
            results[code] = _algo_analyze(code, _call_tools(code, quote=qmap.get(code)))
        except Exception as e:
            logger.warning("[_technical_analysis] 批量分析单只失败 %s: %s: %s",
                           code, type(e).__name__, e)
            results[code] = {"error": str(e), "retriable": True}
            failed.append(code)
    out: Dict[str, Any] = {"mode": "batch", "count": len(used), "codes": used,
                           "results": results, "failed": failed}
    if len(codes) > _BATCH_MAX:
        out["truncated_from"] = len(codes)
    return out


# tushare 名: stk_factor（近似，非一一对应）
def _technical_analysis(codes: str) -> dict:
    """技术面综合评分：聚合趋势/指标/量价/形态/筹码/流通盘六维分析，加权输出 0-100 分。
    支持单股深度分析，也支持**多只一次批量评分**——候选清单优先一次传完，不要逐只调用。

    ⚠️ **多只一次传完**（2026-12-04）：codes 支持逗号/空格分隔的多只
    （如 "600519,000858,002304"，≤12 只）。逐个调用本工具会复制整条取数
    管道（每个调用内部再 fan-out 5-6 次数据源）⇒ 数据源限流、整轮变慢；
    多只一次传，行情只发一批请求。单只返回与旧版逐字一致；多只返回
    {"mode":"batch","count","codes","results":{code:单只报告},"failed":[...]}。

    ⚠️ 评分口径：本分数是六维加权（score_model=tech6_weighted），「趋势」维取自复合
    共振分析。与 _bull_bear_research 的五维加权（bb5_weighted）是两套不同模型，同股
    给出不同分属设计使然，不得互相当作同一指标对比或对冲，引用时必须带 score_model。
    ⚠️ **只吃日线**。盘中结构 / 多周期方向不要在本工具分数里找：
      · VWAP/开盘区间/分时均线 → `_get_intraday_structure`
      · 日线+15m+5m 方向与一致/冲突 → `_get_multiframe_direction`

    Args:
        codes: 股票代码（6位数字），支持逗号/空格分隔的**多只**（≤12），如 "600519,000858"

    """
    parsed = _parse_codes(codes)
    if len(parsed) <= 1:
        _code = codes if isinstance(codes, str) else (parsed[0] if parsed else "")
        tool_results = _call_tools(_code)
        return _algo_analyze(_code, tool_results)
    return _analyze_batch(parsed)
