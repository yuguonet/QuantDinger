# -*- coding: utf-8 -*-
"""market-screener 的 Agent 交付层：把 Phase 1+2 结果压成一次可读的结论包。

为什么需要这一层（2026-12-03 实测）：
  · phase1() 的 rows 是「日 × 股 × 板块」粒度（80 票 → 688 行、约 366KB），
    phase2() 的 boards 是全市场板块（113+223 行、约 102KB）、ranked 80 行约 69KB；
  · skill_run 预览上限 47KB，按整条目裁尾 ⇒ 只能看到第一组板块的 4~5 只票，
    模型拿不到全池与排序，反复 run_skill 重试，上下文 4 轮涨到 19 万字符。
  · 本层只负责「交付视图」：top N 完整、其余票保留 rank/code/name/score/predict
    （上限 QD_SCR_DELIVER_REST_N，超出聚合成 rest_more 统计），boards 只留强弱最高的
    前 N 个，market 压成一段摘要；全量仍可由 Python 直调 phase1()/phase2() 取得，
    不影响任何数值口径。

所有裁剪都是**只读展示**，不参与评分、不改排序、不改票数。
阈值走 env：QD_SCR_DELIVER_TOP_N（默认 15）、QD_SCR_DELIVER_BOARD_N（默认 6）、
QD_SCR_DELIVER_REST_N（默认 100）。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional
from ...utils.env_helpers import _env_int as _env_int_impl

def _env_int(name, default, lo, hi):
    return _env_int_impl(name, default, lo=lo, hi=hi, clamp=True)

_REPORT_GUIDE: Dict[str, str] = {
    "STEPS": (
        "一次 run_skill 即交付：先读 market 定基调，再读 top/rest 写候选表，"
        "最后读 boards 写板块集群与风险。禁止再派本技能（codes 过滤除外），"
        "禁止逐只 quote / _technical_analysis 重验。"
    ),
    "CONTRACT": (
        "本结果即全部证据：没有 analyzed/tech/flow/p_up/rt 字段（旧口径，别等、别补、"
        "别为它们重派 run_skill）；没有 deep/with_mtf 参数（传入会被拒并提示可用参数）。"
        "一次调用即完整；合法参数仅 codes/day/top_n/with_intraday；"
        "追问个股池内明细用 codes 再派一次。早晚竞价是短线重点证据但默认不含："
        "用户问当日操作/竞价/尾盘时再派一次 run_skill(with_intraday=true)"
        "（竞价标签覆盖排名前5，QD_SCR_P3_TOP_N 可调）。"
    ),
    "FIELDS": (
        "rank=池内排名；score=池内相对排序分(0-100，不是上涨概率)；predict=同池强弱标签；"
        "ret5=近5日涨幅%；slope=MA10三日斜率%；align=多头排列(close>MA10>MA20)；"
        "lianban=连板高度；seal_yi=封单额(亿)；role=龙头/跟风（板内连板最高者）；"
        "wave_start/wave_days/wave_zt=**低位首板起的N天M板**（K线波次口径，高度判定优先用它）；"
        "wave_density=波内涨停密度(涨停数/交易日数)，断板占比>50%(密度<0.5)的散板不计入波；"
        "wave_low_price=波首前一日收盘（低位启动价）；"
        "close/close_pct/ma5/ma10/ma20=收盘/当日涨跌幅%/均线；dist_ma5_pct=收盘距MA5乖离%；"
        "turnover=换手率%；vol_up=当日是否放量(true/false，null=缺价未知)；"
        "pos_in_day=收盘在当日高低区间位置(1=收最高/0=收最低)；"
        "profit_pct=获利盘比例%；avg_cost=筹码平均成本；lhb_net_yi=龙虎榜净买入(亿，无该字段即未上榜)；"
        "board_best/boards=所属板块及板块分(强/偏强/中性/偏弱/弱)；"
        "rest=[排名,代码,名称,分数,强弱]全池清单（超上限时 rest_more 只给计数与分数区间，"
        "明细在 full_path）。"
    ),
    "OUTPUT_FORM": (
        "★ 结论先行（首行，**加粗**）：「**可买 N 只：代码（理由一句）；应回避 "
        "M 只：代码（理由一句）**」——用户只看这一行就要能下单：应回避 = ⑤ 的"
        "深亏高发区 ∪ ⑥ 的看空票，全聚合不遗漏；等回踩但**未到关键点位**的票"
        "不显示（用户不需要分析过程）。明细四节："
        "① 市场状态一句（mood/涨跌停/炸板率/资金方向/因子截至日）；"
        "② 候选表：10 点后台**前 5**（排序越靠前越是加分项，越靠后相对越差，"
        "全表机会递减——10 点后只显示前 5）；竞价时段（10 点前）前置 top10；"
        "列：排名/代码/名称/分数/ret5/角色(龙头/跟风)/最强板块；"
        "★ 判定/回避结论只对 top/assessments 里**实际评估过的票**（默认前 5）下——"
        "禁止把 top 的『高位追涨区/深亏高发区/偏空区』结论推广成全池 count 只；"
        "count 只是**通过过滤的票数**、不等于都已验证；全池其余票只进 rest 清单不写判定；"
        "③ 风险一句：高位判断(wave_zt>=3 或 ret5>=30%=高位降档；wave_density<0.5"
        "=散板不算高度；lianban 只作辅助)；cautious=True 降档；"
        "④ 重点票（只显示可行动的）：T+1/T+3 看**多**或带明确买点的才显示——"
        "T+1+T+3 都看空或未知的票不进本段（已并进结论应回避，无行动=不显示=换股）；"
        "「T+1 看多(把握X%)｜条件：站稳 MA5（价）｜证伪：收盘跌破 MA5」；"
        "价位用 top 行 close/ma5/ma10/ma20（标数据截至日）。方向只写一句结论+证伪位，"
        "不写分析过程。"
        "⑤ 管线口径不进正文：六池计数/过滤漏斗（均线多头+换手→均线过滤→封单硬闸）/"
        "打分权重（ret5/连板/多头排列/MA10斜率数值）/拒绝数——这些是**内部管线事实**，"
        "只进 full_path 明细文件、不出现交付正文（流向 index 同款哲学：正文只给结论与"
        "风险。明细在文件里，不拼正文）。"
        "⑤ 竞价/早盘策略（10 点前）：重点看**2进3 连板晋级**（辨识度共振关键节点）"
        "——条件：主线题材 + 分歧转一致（竞价承接强、封板质量高）+ **只做龙头"
        "（role=龙头），后排跟风不做**；1进2 次之；**cautious=True 或炸板率>25%"
        "时全部降档不推**（弱势市场胜率显著降）。胜率口径=隔日溢价"
        "（次日竞价卖出）。晋级档位 1进2/2进3/…/n进n+1 全适用，按连板高度"
        "递减优先级；**封板质量**：前一日封板资金 seal_yi>0.5 亿（5000万）胜率"
        "更高；烂板（开板次数 broken_count>0）胜率打折，开板越多折扣越大。"
        "有 with_intraday 竞价数据时按晋级结构给「可追/不追」，"
        "没有竞价数据不编。",
    ),
    "DIRECTION": (
        "方向只对重点票给 T+1/T+3/T+5 三档（写成「T+1看多(把握65%)」或"
        "「T+1看空(把握65%)」——轴词必须带，支撑压力位同句）；连板>=3 只写 T+1；"
        "没把握写中性/证据不足，不编造目标价。score 不可换成上涨概率，"
        "也不要写 P(T+1涨)=score/100。"
    ),
    "CALIBER": (
        "day 是最近交易日收盘口径；caliber.kline_as_of=排序因子所用K线最后一根bar日期，"
        "应等于 day；小于 day 即数据滞后，结论必须注明「因子截至kline_as_of收盘」。"
        "本交付不含当日实时报价、逐票 RSI/MACD、主力资金明细——"
        "这是技能边界，不是数据失败。用户要单票深度诊断时明确说明超出本技能范围、"
        "另走单票分析链路；不要重复派本技能，也不要逐只 quote 重验。"
    ),
    "FOLLOWUP": (
        "追问某只票的池内明细：再派一次 run_skill 并传 codes（如 688820,301316；"
        "会重跑一次流水线，只回该票完整行）；仍不要逐只 quote / _technical_analysis。"
    ),
    "FLOW": (
        "market 已含大盘资金方向与板块资金；fund_flow_days 口径："
        "last_day_net_yi=末日单日净额(亿)、net5_sum_yi=近5日净额合计(亿)、"
        "direction_seq=近5日方向序列、direction=末日方向——禁止把末日单日值写成5日累计；"
        "realtime.fund_flow_yi=盘中快照(亿)，与 daily 口径不同，不得并列当成同一口径。"
        "若用户明确问高低切换/资金性质，"
        "按系统纪律另调一次 market_flow_realtime()（≤1 轮，state 已并入），不要逐只取数。"
    ),
    "CHIPS": (
        "筹码近似字段：profit_pct=获利盘比例%(近N日日线量价均匀分布近似，非精确CYQ)；"
        "avg_cost=筹码平均成本(上方≈压力粗锚/下方≈支撑粗锚)；pos_in_day=收盘在当日"
        "高低区间位置。获利盘>85%且ret5>50% ⇒ 高位密集追高风险；获利盘<40% ⇒ 上方"
        "套牢盘重；收盘站上avg_cost=多数持仓获利。禁把近似值当精确仓位/精确成本价写。"
    ),
    "LHB": (
        "lhb_net_yi=龙虎榜净买入(亿)：席位普遍一日游特性，仅作当日资金关注度/分歧信号，"
        "不构成持续流入证据；净卖出同样只作分歧信号，不单独定方向。"
    ),
    "AUCTION": (
        "signals.auction（with_intraday=true 时）：双口径因子。"
        "auction_0925 真竞价（盘前/盘中可得）：gap_pct=开盘竞价涨幅%；amount_yi=竞价金额(亿)；"
        "match_volume_wan=捉合量(万手)；order_count=笔数；overnight_ratio=隔夜承接比"
        "（今开竞价金额/昨收竞价金额，>=5 显著承接、>=10 常见消息/连板驱动）。"
        "kline_1m 代理（盘后/历史回放）：open_gap/op5_ret/op5_vr/tail3_ret/cl5_ret/cl5_vr。"
        "标签：overnight_strong=隔夜抢筹（confirm_hint）、gap_overheat=竞价过热（veto_hint）。"
        "纪律：竞价信号日内时效强，不单独定方向；与龙虎榜同为关注度证据非持续流入。"
        "全市场竞价异动扫描另有工具 scan_eltdx_auction（热度榜+承接比）。"
    ),
    "EARLY": (
        "signals.early（with_intraday=true 时，09:25~09:50 三框架，用户关注的早盘结构）："
        "① high_health=高位票健康度（ret5>=阈值）：state=放量上涨/缩量回撤/放量下跌/"
        "缩量横盘/未知，vol_ratio_day=当日累计量/昨日全天量——高位票集体「放量下跌」"
        "或扎堆缩量破位 ⇒ 早盘市场转弱信号，当日所有买入档位降一档；"
        "② promo=1进2/2进3 候选（昨1/2连板）：mode=promo_run(盘中涨幅达起步阈)或"
        "promo_auction(竞价承接比达阈)，当日重点买入对象，写清 from=N板；"
        "③ pullback=前期涨幅回踩（ret5>=20%且回撤在带内）：healthy=true=站稳动态MA5"
        "健康回踩（重点关注对象）、false=破MA5破位回踩（不接）。"
        "纪律：三张清单全部 decision=False，是关注框架非交易指令；"
        "高位票健康度是市场信号，读法优先于个股结论。"
    ),
    "MISSING": "market.source_errors / missing 里的项如实写「来源不可用」；缺的字段写未知，不补 0。",
}


def _yi(v: Any) -> Optional[float]:
    try:
        return round(float(v) / 1e8, 2)
    except (TypeError, ValueError):
        return None


def _market_view(market: Dict[str, Any]) -> Dict[str, Any]:
    """市场事实摘要：保留 mood/涨跌停/指数/资金方向与源错误，去掉未用的长字段。"""
    m = market or {}
    rt = m.get("realtime") or {}
    dy = m.get("daily") or {}
    return {
        "mood": rt.get("mood"),
        "mood_score": rt.get("mood_score"),
        "zt_count": rt.get("zt_count"),
        "dt_count": rt.get("dt_count"),
        "broken_count": rt.get("broken_count"),
        "broken_rate": rt.get("broken_rate"),
        "fund_flow_yi": _yi(rt.get("fund_flow")),
        "fund_flow_day": dy.get("fund_flow_day") or {},
        "intraday_bias": rt.get("intraday_bias"),
        "cautious": rt.get("cautious"),
        "index_intraday": rt.get("index_intraday") or [],
        "fund_flow_days": dy.get("fund_flow_days") or {},
        "source_errors": m.get("source_errors") or [],
    }


def _board_view(boards: Dict[str, Any], n: int) -> Dict[str, List[Dict[str, Any]]]:
    """板块强弱前 N（同 kind 已按 score 降序，见 _boards.board_stats）。"""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for kind in ("industry", "concept"):
        rows: List[Dict[str, Any]] = []
        for b in (boards.get(kind) or [])[:n]:
            rt = b.get("realtime") or {}
            dy = b.get("daily") or {}
            flow = rt.get("flow_today") or {}
            rows.append({
                "name": b.get("name"),
                "score": b.get("score"),
                "predict": b.get("predict"),
                "kept": rt.get("kept_count"),
                "kept_codes": (rt.get("kept_codes") or [])[:8],
                "zt": rt.get("zt_count"),
                "broken": rt.get("broken_count"),
                "seal_yi": rt.get("seal_yi"),
                "max_lianban": rt.get("max_lianban"),
                "leaders": (rt.get("leaders") or [])[:5],
                "flow_yi": flow.get("main_net_yi"),
                "flow_pct": flow.get("main_pct"),
                "flow5_yi": (dy.get("flow_5d") or {}).get("main_net_yi"),
            })
        out[kind] = rows
    return out


def _price_index(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """从 phase1 rows（日×股×板块）取每股价格结构，同票多板块取最强/最大口径。"""
    idx: Dict[str, Dict[str, Any]] = {}
    for r in rows or []:
        c = str(r.get("stock_code") or "")
        if not c:
            continue
        cur = idx.setdefault(c, {"close": None, "ma10": None, "ma20": None,
                                 "turnover": None, "close_pct": None, "vol_up": None})
        for key, rk in (("close", "close_px"), ("ma10", "ma10"), ("ma20", "ma20"),
                        ("turnover", "turnover_rate"), ("close_pct", "close_pct")):
            try:
                v = float(r.get(rk) or 0)
            except (TypeError, ValueError):
                continue
            if v and (cur[key] is None or v > cur[key]):
                cur[key] = round(v, 2)
        # vol_up 的三态：price_judge=True ⇒ 该票价格可判，vol_up 是定论（true/false）；
        # 价格缺失 ⇒ None（未知），不能把「缺价」伪装成「未放量」
        if r.get("price_judge") is True:
            cur["vol_up"] = bool(r.get("vol_up"))
        elif r.get("vol_up"):
            cur["vol_up"] = True
    return idx


def _slim_row(r: Dict[str, Any], px: Dict[str, Any], board_n: int = 3) -> Dict[str, Any]:
    """top 行：保留判断所需字段，boards 只留最强的 N 个，避免同票重复展开。"""
    best = r.get("board_best") or {}
    raw_boards = r.get("boards") or []
    # 口径性标签（融资融券/沪股通等）在 board_stats 里无 score；排序时沉底且不挤占前 N
    scored = [x for x in raw_boards if x.get("score") is not None]
    pick = sorted(scored or raw_boards,
                  key=lambda x: -(float(x.get("score") or -1)),)[:board_n]
    return {
        "rank": r.get("rank"),
        "code": r.get("code"),
        "name": r.get("name"),
        "score": r.get("score"),
        "predict": r.get("predict"),
        "ret5": r.get("ret5"),
        "slope": r.get("slope"),
        "align": r.get("align"),
        "lianban": r.get("lianban"),
        # 波次口径（低位首板起 N天M板）：高度判定优先用它，lianban 只是连续天数
        "wave_start": r.get("wave_start"),
        "wave_days": r.get("wave_days"),
        "wave_zt": r.get("wave_zt"),
        "wave_density": r.get("wave_density"),
        "wave_valid": r.get("wave_valid"),
        "wave_low_price": r.get("wave_low_price"),
        "seal_yi": r.get("seal_yi"),
        "role": r.get("role"),
        "close": px.get("close"),
        "close_pct": px.get("close_pct"),
        "ma5": r.get("ma5"),
        "dist_ma5_pct": r.get("dist_ma5_pct"),
        "ma10": px.get("ma10"),
        "ma20": px.get("ma20"),
        "turnover": px.get("turnover"),
        "vol_up": px.get("vol_up"),
        "pos_in_day": r.get("pos_in_day"),
        "profit_pct": r.get("profit_pct"),
        "avg_cost": r.get("avg_cost"),
        "lhb_net_yi": r.get("lhb_net_yi"),
        "turnover": px.get("turnover"),
        "vol_up": px.get("vol_up"),
        "board_best": {"name": best.get("name"), "kind": best.get("kind"),
                       "score": best.get("score"), "predict": best.get("predict")},
        "boards": [{"name": b.get("name"), "score": b.get("score")} for b in pick],
    }


def _rejected_view(rejected: Dict[str, str]) -> Dict[str, Any]:
    counts: Dict[str, int] = {}
    codes: Dict[str, List[str]] = {}
    for code, reason in sorted((rejected or {}).items()):
        key = str(reason or "unknown")
        counts[key] = counts.get(key, 0) + 1
        codes.setdefault(key, []).append(str(code))
    return {"total": len(rejected or {}), "counts": counts, "codes": codes}


def build(p1: Dict[str, Any], p2: Dict[str, Any], *,
          codes: str = "", top_n: Optional[int] = None,
          board_n: Optional[int] = None) -> Dict[str, Any]:
    """组装 Agent 交付包（纯函数，不改 p1/p2）。

    Args:
        p1: phase1() 结果
        p2: phase2() 结果
        codes: 逗号分隔代码，非空时只交付这些票（用于聚焦/追问；调用方仍会跑流水线）
        top_n: 完整字段的 top 行数；None 取 QD_SCR_DELIVER_TOP_N（默认 15）
        board_n: 每个 kind 保留的板块数；None 取 QD_SCR_DELIVER_BOARD_N（默认 6）
    """
    top_n = max(1, min(50, int(top_n))) if top_n else \
        _env_int("QD_SCR_DELIVER_TOP_N", 15, 1, 50)
    board_n = max(1, min(20, int(board_n))) if board_n else \
        _env_int("QD_SCR_DELIVER_BOARD_N", 6, 1, 20)
    rest_n = _env_int("QD_SCR_DELIVER_REST_N", 100, 0, 300)
    rest_n = _env_int("QD_SCR_DELIVER_REST_N", 100, 0, 300)

    ranked_obj = p2.get("ranked") or {}
    ranked = list(ranked_obj.get("ranked") or [])
    px = _price_index(p1.get("rows") or [])

    want = {c.strip() for c in str(codes or "").split(",") if c.strip()}
    note = ""
    if want:
        ranked = [r for r in ranked if str(r.get("code")) in want]
        missing_codes = sorted(want - {str(r.get("code")) for r in ranked})
        note = f"已按 codes 过滤：命中 {len(ranked)} 只"
        if missing_codes:
            note += f"；不在本池：{','.join(missing_codes)}"

    top = [_slim_row(r, px.get(str(r.get("code"))) or {}) for r in ranked[:top_n]]
    tail = ranked[top_n:] if not want else []
    rest = [[r.get("rank"), r.get("code"), r.get("name"), r.get("score"), r.get("predict")]
            for r in tail[:rest_n]]
    rest_more: Optional[Dict[str, Any]] = None
    if len(tail) > rest_n:
        extra = tail[rest_n:]
        rest_more = {"n": len(extra), "rank_from": extra[0].get("rank"),
                     "rank_to": extra[-1].get("rank"), "score_max": extra[0].get("score"),
                     "score_min": extra[-1].get("score"),
                     "note": "超 rest 上限未展开，明细在 full_path"}

    rmeta = ranked_obj.get("meta") or {}
    kline_as_of = rmeta.get("kline_as_of")
    kline_stale = bool(rmeta.get("kline_stale"))
    day = p2.get("day") or p1.get("day")
    caliber = {
        "day": day,
        "kline_as_of": kline_as_of,
        "latest_data_day": _latest_data_day(),
        "note": "最近交易日收盘口径；kline_as_of=排序因子所用K线最后一根bar日期（应=day，"
                "小于day即数据滞后）；盘中实时价/封单状态/逐票技术指标不在本技能交付内",
    }
    missing = list(p2.get("missing") or [])
    if kline_stale:
        missing.append({"code": "*", "reason":
                        f"K线最新bar={kline_as_of} < 目标日{day}：排序因子(ret5/多头排列/斜率)"
                        f"按{kline_as_of}收盘计算(当日bar未落库、非当日定稿)；价格闸状态见下条"})
    # ── 口径披露（2026-12-15）：把管线里会静默改变候选池/闸门强度的条件显式说清，
    #    避免 agent 把「通过过滤」误读成「三道闸都过了」或把早盘低估当成真实缩池。
    stages_in = p1.get("stages") or {}
    fmeta = stages_in.get("filter") or {}
    if fmeta.get("turnover_snapshot_used"):
        _n = fmeta.get("turnover_snapshot_count")
        missing.append({"code": "*", "reason":
                        f"换手率含盘中快照({_n}只)"
                        + ("，早盘(<10:00)换手未累积、候选池被系统性低估，勿据此断言『池就这么多』"
                           if _is_early_session() else "，盘中快照随交易日累积")})
    gmeta = stages_in.get("gates") or {}
    if gmeta.get("price_gate_judged") is False:
        missing.append({"code": "*", "reason":
                        "价格闸(4.2高开低走/4.3破线+动量衰竭)本次未判、全部放行；"
                        "实际生效仅：均线多头排列 + 换手≥阈 + 4.1封单(限涨停来源票)"})
    elif gmeta.get("gap_gate_judged") is False:
        missing.append({"code": "*", "reason":
                        "价格闸：4.3破线/动量已用盘中快照**末价**(未收盘近似)判，"
                        "结论随分时不稳；4.2高开腿因快照无开盘价不判、放行"})
    lmeta = stages_in.get("leader") or {}
    if (lmeta.get("solo_board_dropped") or 0) > 0:
        missing.append({"code": "*", "reason":
                        f"{lmeta['solo_board_dropped']}只因所属板块不足2只(无法做龙头对比)"
                        f"未进入候选池(隐性过滤，非掉出涨停池)"})
    pmeta = stages_in.get("pools") or {}
    _by_pool = pmeta.get("by_pool") or {}
    _empty = [k for k in ("lhb", "hot") if _by_pool.get(k) == 0]
    if _empty:
        missing.append({"code": "*", "reason":
                        f"六池中 {'/'.join(_empty)} 池本次为空(盘中未发布或源空)，"
                        f"universe 主要来自历史池({_by_pool.get('history', 0)}只)"
                        f"+当日涨停/炸板/连板"})
    out = {
        "report_guide": dict(_REPORT_GUIDE),
        "day": caliber["day"],
        "caliber": caliber,
        "count": len(ranked),
        "market": _market_view(p2.get("market") or {}),
        "boards": _board_view(p2.get("boards") or {}, board_n),
        "top": top,
        "rest": rest,
        "rejected": _rejected_view(p1.get("rejected") or {}),
        "stages": p1.get("stages") or {},
        "meta": {
            "pool_count": p1.get("count"),
            "ranked_n": len(ranked_obj.get("ranked") or []),
            "weights": rmeta.get("weights"),
            "kline_ok": rmeta.get("kline_ok"),
            "kline_as_of": kline_as_of,
            "kline_stale": kline_stale,
            "board_rows": {k: len((p2.get("boards") or {}).get(k) or [])
                           for k in ("industry", "concept")},
        },
        "missing": missing,
        "note": note,
    }
    if rest_more is not None:
        out["rest_more"] = rest_more
    return out


def _latest_data_day() -> str:
    """最近交易日（只用于标注口径；取不到不影响交付）。"""
    try:
        from app.utils.trading_calendar import current_data_day
        return str(current_data_day())[:10]
    except Exception:
        return ""


def _is_early_session() -> bool:
    """是否早盘（<10:00 北京时间）。仅用于换手快照低估的口径披露。

    优先按 Asia/Shanghai；Windows 无 tzdata 时 ZoneInfo 会抛错，回落固定 UTC+8，
    不依赖 tzdata 也能算对北京时间；两者都失败才返回 False(fail-soft)。
    """
    try:
        from datetime import datetime, timedelta, timezone
        try:
            from zoneinfo import ZoneInfo
            now = datetime.now(ZoneInfo("Asia/Shanghai"))
        except Exception:
            now = datetime.now(timezone(timedelta(hours=8)))
        return now.strftime("%H:%M") < "10:00"
    except Exception:
        return False


def _auc_slim(row: Dict[str, Any]) -> Dict[str, Any]:
    """竞价行瘦身：留 factors/labels，丢 auction_raw（逐拍原文 ~1.9KB/票，不进结论）。"""
    out = {"band": row.get("band"), "source": row.get("source"),
           "factors": row.get("factors"), "labels": row.get("labels")}
    if row.get("vr_capped"):
        out["vr_capped"] = row["vr_capped"]
    return out


def _early_view(early: Dict[str, Any]) -> Dict[str, Any]:
    """早盘三框架扫描摘要：只留三张清单 + 阈值，丢 missing 明细（meta 留计数）。"""
    e = early or {}
    if not e.get("ok"):
        return {"ok": False, "error": e.get("error"), "decision": False}
    out: Dict[str, Any] = {"ok": True, "as_of": e.get("as_of"), "decision": False}
    for key in ("high_health", "promo", "pullback"):
        out[key] = (e.get(key) or [])[:15]
    m = e.get("meta") or {}
    out["meta"] = {"n_pool": m.get("n_pool"), "n_snap": m.get("n_snap"),
                    "n_missing": len(m.get("missing") or []),
                    "thresholds": m.get("thresholds")}
    return out


def signals_view(signals: Dict[str, Any]) -> Dict[str, Any]:
    """Phase 3 盘中标签摘要（仅 with_intraday=True 时附加，全部 decision=False）。"""
    sig = signals or {}
    auc = sig.get("auction") or {}
    brd = sig.get("boards") or {}
    early = sig.get("early")
    out = {
        "auction": {
            "rows": {str(c): _auc_slim(r) for c, r in (auc.get("rows") or {}).items()},
            "meta": {k: (auc.get("meta") or {}).get(k)
                     for k in ("caliber", "as_of", "auction_raw_available", "missing")},
        },
        "boards": {
            "inflow_top": brd.get("board_inflow_top"),
            "outflow_top": brd.get("board_outflow_top"),
            "candidates": brd.get("candidates") or {},
        },
        "decision": False,
    }
    if early is not None:
        out["early"] = _early_view(early)
    return out