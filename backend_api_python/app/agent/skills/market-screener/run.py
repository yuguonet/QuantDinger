# -*- coding: utf-8 -*-
"""
market-screener/run.py — LLM 工具出口（不含任何选股规则）

2026-09-29 v7：彻底删掉 intraday.py / eod.py / post_market.py 三个「策略模块」。
这三个文件把 ① 客观计算 ② 选股规则 ③ 评分梯形 ④ 报告口径 混在一起，
LLM 只能消费别人替它算好的结论 —— 这就是「自由度太小、分析深度不够」的根因。

现在的分工：
    _facts.py                      纯客观计算（市场事实 / 多周期几何 / 形态识别）
    _helpers.py                    证据加工（证据卡 / 预测分 / 汇总）
    references/strategy-rules.md   规则（怎么解读上面的事实，由 LLM 读、采纳或推翻）

本文件只做：参数校验 → 调用 _facts / _helpers → 包 SkillResult。
本文件的每个公开函数都会被注册为一个工具，**docstring 第一行即工具描述**。

注意：本目录 .py 与 SKILL.md 行尾为 CRLF（common.py 例外为 LF），改前用 read_bytes() 判定。
"""

import json
import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from ...log import logger

from ._helpers import (select_strategy, build_report, resolve_names,
                       tech_summary, predict_one, _mood_regime,
                       prewarm_market_klines, cross_verdict, _num_or_none,
                       accum_sig, assess_position_space, _key_levels,
                       _CROSS_STRONG_SHAPES, _CROSS_WEAK_SHAPES,
                       ERROR_CATEGORIES, _format_error)
from .monitor_tags import attach_monitor   # 重点监控格（软提示，2026-11-07）
from ._facts import (market_state as _market_state,
                     multitimeframe as _multitimeframe,
                     detect_patterns as _detect_patterns,
                     _PATTERN_PARAMS_DEFAULT)
from .common import SkillResult, fetch_kline, warm_market_pool, get_limit_pct
from . import _measurement


# 单票深挖的总等待上限：外部源（龙虎榜/板块/资金）偶发挂起，不能拖死整轮选股
_INSPECT_DEADLINE_S = 15.0


def market_state() -> dict:
    """市场层面事实：资金流向、涨停/跌停家数、炸板率、板块强弱、情绪描述标签。

    2026-10-30 增：指数日内强弱（index_intraday/intraday_bias）、大盘资金近5日
    方向（fund_flow_days）、走弱环境标记（cautious=True 时选股应更谨慎）。

    返回:
        dict: fund_flow=当日净流入；zt_count/dt_count/broken_count/broken_rate=涨停/跌停/炸板；
            strong_sectors/weak_sectors=行业涨跌；
            market_mood/market_mood_score=**大盘情绪**（指数日内+大盘资金）；
            stock_mood/stock_mood_score=**个股情绪**（涨跌停比/涨停活跃度/炸板率）；
            两档独立、常背离，不可互相替代，均非入场规则；
            index_intraday=三大指数涨跌/相对开盘位置；fund_flow_days=近5日大盘资金方向；
            intraday_bias=偏强/震荡/偏弱；cautious=走弱环境标记。
    """
    try:
        return SkillResult(_market_state())
    except Exception as e:
        logger.warning("[market-screener] market_state 失败: %s", e)
        return SkillResult({"error": str(e), "market_mood": "未知", "market_mood_score": None,
                            "stock_mood": "未知", "stock_mood_score": None,
                            "error_type": "API"})


def multitimeframe(code: str, daily_days: int = 60, minute_days: int = 5) -> dict:
    """单票多周期结构量：日线位置 + 15m/5m 走势。

    分钟数据统一取 1m 后本地聚合（15m/5m/30m/60m 查表恒返回 0 行，勿再直接查）。
    weak_to_strong / volume_pattern / macd_strength 是对几何关系的**速记标签**，
    怎么解读写在 references/strategy-rules.md，本身不含任何方向建议。

    参数:
        code: 6 位股票代码
        daily_days: 日线回溯根数，默认 60
        minute_days: 分钟线回溯自然日，默认 5

    返回:
        dict: daily{close,ma5/10/20/60,macd_bar,rsi,vol_ratio,above_ma5/20,ma5_slope_pct}；
            m15/m5{close,above_ma5,rsi,vol_ratio,trend}；m5 另含 macd_strength；missing=缺口明细。
    """
    code = str(code or "").strip()
    if not code:
        return SkillResult({"error": "code 不能为空"})
    try:
        return SkillResult(_multitimeframe(code, daily_days=int(daily_days or 60),
                                           minute_days=int(minute_days or 5)))
    except Exception as e:
        logger.warning("[market-screener] multitimeframe %s 失败: %s", code, e)
        return SkillResult({"ok": False, "code": code, "error": str(e), "missing": [str(e)]})


def detect_patterns(codes: str, days: int = 60, params: str = None) -> dict:
    """识别 K 线形态。只回答「是不是」，不回答「好不好」。

    形态共有六种：平台突破 / 底部放量启动 / 均线支撑回踩 / MACD金叉 / 缩量回调放量突破 / 突破前高。
    params 是这些形态的**几何定义**（不是推荐门槛），可以改来做敏感性检查。

    参数:
        codes: 逗号分隔股票代码
        days: 日线回溯根数，默认 60
        params: JSON 串，覆盖几何定义，如 {"platform_range_pct": 10, "breakout_vol_ratio": 1.5}

    返回:
        dict: patterns={code: [{pattern, ...几何量}]}；params_used=实际使用的定义参数；
            missing=取数失败的票。
    """
    import json

    overrides: dict = {}
    if params:
        try:
            overrides = json.loads(params) if isinstance(params, str) else dict(params)
        except Exception as e:
            return SkillResult({"error": f"params 解析失败: {e}",
                                "params_allowed": sorted(_PATTERN_PARAMS_DEFAULT)})

    code_list = [c.strip() for c in str(codes or "").split(",") if c.strip()]
    if not code_list:
        return SkillResult({"error": "codes 不能为空", "patterns": {}})

    out: dict = {}
    missing: list = []
    for code in code_list:
        try:
            bars = fetch_kline(code, days=int(days or 60))
            if len(bars) < 15:
                missing.append(f"{code}: 日线不足15根（实得{len(bars)}）")
                continue
            out[code] = _detect_patterns(bars, overrides)
        except Exception as e:
            missing.append(f"{code}: {type(e).__name__}: {e}")

    used = dict(_PATTERN_PARAMS_DEFAULT)
    used.update({k: float(v) for k, v in overrides.items() if k in used})
    return SkillResult({"patterns": out, "params_used": used, "missing": missing})


_REPORT_GUIDE = {
    "OUTPUT_FORM": (
        "★ 全文 ≤800 汉字，一次写完（写不完=交付失败）；只写结论，不复述规则、不罗列指标、不解释过程。\n"
        "## 买什么（N 只，N=A+ 实际只数）\n"
        "| 代码 | 现价 | 买点价位 | 止损价(触发口径) | 目标价/止盈条件 | 仓位 | T+1/T+3/T+5 | 一句话理由 |\n"
        "每只一行，保留 6 位代码+名称；`name` 缺失时**只写代码，禁止凭代码猜名称**"
        "（猜错=事实错误，实测把 688333 猜成「西部超导」，实为铂力特）。N=0 写"
        "「## 空仓卡  今日无符合标的，空仓等待：<一行证据>」"
        "＋环境读数 ≤2 行，禁止硬凑。\n"
        "## 风险与证伪（≤3 行）\n"
        "尾注固定一行：尾注：market-screener ｜ 漏斗 {funnel_note} ｜ "
        "快照 {selection_snapshot.day} {selection_snapshot.as_of} ｜ 资金=量价方向净额\n"
        "★ 进表资格：主线龙头 / 弱转强确认 / 放量突破 至少一类，且加分项 ≥2；重心为当日涨幅 <5% 的早段确认，"
        ">8% 追击档可留但非主力；早段 amp≥8% 仅放量突破确认可进。资金是资格级证据：连续多日净流出或脉冲后回吐=不进表；"
        "3~5 日累计为负（归一后显著）但当日回流=只给试仓/条件单。无确认超跌反抽（接刀）与 B 级机会不进表；"
        "没有 A+ 写空仓卡。缺证据=坏证据，证据缺失或矛盾须写明，不得编造或把未知当已确认。\n"
        "★ 买点/止损必须落在关键位置，**且买点价必须等于以下关键位之一（±0.3%）："
        "tech.support.supports[0].px / resists[0].px / rt.high（=当日最高，粗筛 rank 作 hi_today）/ "
        "tech.support.anchor.primary.px**，"
        "否则视为自创价位（典型错误：取现价上方一个整数，如 63.99 写成「突破 64.00 追」）不得进表；"
        "不许用 VWAP/分时均价。止损=位置外侧缓冲，**宽度必须 ≤ stop_max_pct（=min(amp_avg5,8%)）**："
        "实际止损距买点超过它 = 买点或止损选错，改位置或淘汰，不得越过 -8% 深亏线；写明「盘中触价」或「收盘确认」。"
        "★ 赔率：`rr`（= up_space_pct ÷ operating_space_pct，即「现价→远端压力」的涨幅 ÷ "
        "「现价→支撑外侧」的跌幅）；rr<1.5 仅在 space_ok=true 时仍可进表，见 gate_ok；"
        "无合格止损或 rr 不足只说明追高不划算，写空仓卡。A股 T+1：买入当日不可卖，跳空/跌停可能无法按触发价成交。\n"
        "★ 必须有止盈（目标价或触发条件），无目标不进表。仓位档只写：空仓 / 试仓(≤1成) / 标准(2~3成) / "
        "重仓(3~5成，仅 A+：三类强信号齐且无证据冲突)。\n"
        "★ **进表闸（硬）**：`gate_ok=true` 才可进表——`gate_ok = space_ok（op_pct≥5%）或"
        "（rr≥1.5 且 op_pct≥2%）`，二者**二选一**（空间与赔率是同一件事的两个侧面，"
        "同时要求会误杀「贴支撑启动、远端压力很远」的强势股）；两个都没过=淘汰，不降档。"
        "★ **按 A+ 实际数出票**：满卡（≤10 张）中每只独立判 A+（三类强信号齐且无证据冲突），"
        "符合条件的 A+ 有几只写几只，不设数量上限、不看「常态只数」；"
        "零 A+ 才写空仓卡（N=0 是正常输出）。B 级仍是资格闸，不因只数少而放宽。\n"
        "T+N 列只填 看多/中性/看空/未知：中性须有证据支撑，证据不足、无法相互验证或矛盾填未知；"
        "三周期全中性不得进表。全文中文白话，禁止出现字段名；不写排除/不买/观察栏目。"
    ),
    "STEPS": "run_skill 一次交付；market 已含在结果里，不要再 get_market_overview / get_hot_sectors / 逐只 quote；"
             "禁止 search_tools / read_skill / get_dragon_tiger / agent_get_kline / 二次 run_skill。"
             "先查 preview_note 与候选行数：若 analyzed_rank 被裁剪、行数少于 funnel.deep_n 或 "
             "candidate_integrity.ok=false，须说明候选不完整，不得据此推荐。"
             "挑 codes 只能取自本次交付的 analyzed_rank，禁止引用会话记忆/参考资料/历史相似案例里的股票代码。",
    "limit_up_ref": "涨停参考：盘中/尾盘已封板买不进、不进 deep，满卡价位对它无操作意义，"
                    "只作板块情绪旁证、不是可买清单；每项 {code,name,board,track,t_first,dup_n,reason}。"
                    "盘后本字段仍作情绪旁证，涨停票已并入候选池统一排序、正常出满卡与买点，"
                    "按延续候选核对连板高度/封单厚度/开板次数，不用盘中「买不进」口径排除。",
    "monitor": "monitor 字段是 1m 全样本回测的软提示（134 交易日），并入题材/量价/位置/可执行性判断，"
               "不单独成分析项、不罗列格子名；可被当日证据否决。冲突时以个股可执行性、支撑/分时承接、多日资金为准。"
               "loc=hot 触板高但深亏也高，cool 深亏低但触板不高；涨幅 2~5% 不按涨幅排除；"
               "前5日下跌只是背景，不等于洗盘或买点。",
    "buyable": "buyable=unknown 是行情缺失，不能推断可买；盘中 buyable=false 不得写成可立即成交；"
               "盘后封板票的 buyable=false 是当日事实，不否定次日延续候选；"
               "stale_bar 不代表实时可成交性。跌停后的接刀不进表。",
    "seal": "封板结构（只描述今天封得如何，不是分数）：tag=none/one_word/open0/open1_2/open3_5/open6p/unknown "
            "切开板次数；seal_tier=thin(≤5%)/mid(≤15%)/thick(≤40%)/vthick(>40%) 切封单厚薄。"
            "两个正交事实合读：开板越多越差、封单越厚越强；open0+thin 与 open6p 同为最可疑，"
            "one_word/vthick/thick 才是真强封。连板 2 板最弱、4+ 板最强。",
    "entry_exit": "① 先定姿态：market_mood 偏强 + fund_flow_days 净流入 → 可给突破/追价买点、容忍较高乖离；"
                  "cautious 或 market_mood 偏弱 → 收紧，只给回踩条件单、买点压深一档。"
                  "个股档 stock_mood 另算：它衡量赚钱效应，偏弱时不追高；两档背离按收紧执行。\n"
                  "② 再挑关键位置（不固定 MA5）：候选 MA5/10/20、hi20/lo20、前高前低、密集区、缺口、涨停起点；"
                  "rank 已给两侧：sup=现价下方最近（承接位）、res=上方最近（突破位）；选「最近且当日量价确认」的，"
                  "写具体价+位置名；强环境可直接挂，弱环境往下一档。\n"
                  "③ 止损=该位置失效价（跌破 X），买点必须高于止损。走坏=收盘破止损或量价净额转净流出。\n"
                  "④ 盘后给条件单而非一口价：突破条件单次日 09:30-10:00 三条同时成立才买——"
                  "(a) 突破 D0 最高价 hi_today；(b) 早盘成交明显放大；(c) 强于大盘。任一不成立当天放弃，不追不补。"
                  "**盘后涨停票与普通票统一排序**，买点写次日竞价口径：不高于涨停价买入（可加「高开>3% 或一字板放弃」），"
                  "止损写跌破封板价/涨停起点；连板高度≥3 只写 T+1。\n"
                  "⑤ 买卖触发=状态转移：承接位是挂单位置（在哪等），弱转强=买点触发（何时进），强转分歧=卖点触发（何时走）。"
                  "弱转强任一 + 位置合格：W1 收回均价站稳(vwap_hold_bars)；W2 资金由出转进(streak_flip=out2in)；"
                  "W3 上穿锚且带宽内净额>0(anchor.cross_today=up)；W4 触板(seal_tier 非 thin)。"
                  "位置合格：锚带内=标准买点；锚上方>8% 禁追；锚下方远处=未确认不买。"
                  "强转分歧任一：S1 价升钱出(divergence，持仓一票否决)；S2 破均价且资金转出；"
                  "S3 上影/开板/封单降档；S4 streak_flip=in2out；S5 大盘或板块转灰。"
                  "处置：轻仓冲高即走；重仓减半+棘轮上移；板块级出弱留强。无 W 不写买点，无 S 不写卖点。",
    "strength_rule": "★ 强度是加减分项、不是准入闸，用于同名单内排序。加分：ret5_pct 高且 zt_streak=1（1 板上攻）；"
                     "vol_ratio≥1.5；zt10≤2；dist_ma5_pct 温和；ret5_pct 偏低且 zt_streak=0 仅在弱转强确认后加分。"
                     "减分：ret5_pct 高且 zt_streak=0；zt10≥3；vol_ratio<1。缩量回踩是减分不是加分。"
                     "连板/高动能不是减分项，按高波动档收紧仓位/触发/止损。"
                     "位置透支看 dist_ma20_pct/pos20/ret5_pct 三件套（rank 已合成 loc：hot 透支/cool 干净/normal）。"
                     "资金流入流出与位置同为核心证据，资金优先于量能；不得用位置或新增提示稀释、替代资金判断。"
                     "加分项不足 2 条不进「买什么」。凑数才是错的。",
    "stance_rule": "禁止不看环境机械套「回踩均线」，也禁止把 sup.px 直接当买点（sup 恒在现价下方，照抄则当天一只也买不到）。"
                   "强环境给「突破 res 追」或「不破 sup 持有」；弱环境把买点压到 sup 下方一档并只留能当日成交的。"
                   "加分项多的给「突破 hi_today 追」，少的只给回踩。",
    "horizon": "表内只写 T+1/T+3/T+5（看多/中性/看空/未知）。每个周期独立判断：中性是有充分证据支持的明确结论、"
               "不是缺省值；数据不足、无法相互验证或证据矛盾且无法消解时为未知，并说明缺口或冲突；"
               "不得把未知写成中性或用其他周期结论代替。zt_streak≥3 只写 T+1。",
    "priority": "支撑与弱转强/强转弱 ≫ 涨跌幅；禁止按涨跌幅排序",
    "support_rule": "盘中红绿不决定安全，无支撑阴跌才可怕：-8% 弱转强+有支撑 可以比 +8% 转分歧更安全。",
    "fields": "满卡（analyzed，细筛交付口径，已去重压缩）一行一只：price/chg_pct；"
              "tech{ma5/ma10/ma20/hi20/lo20(价位)/pos_in_20d_pct(0~100)/location/"
              "dist_ma5_pct/dist_ma20_pct/amp_avg5(止损宽度基准)/vol_ratio/vr_rel(全天量比÷大盘)/rsi14/"
              "ret_5d_pct/ret_20d_pct/zt_streak/zt_10d/regime/rs_d0/rs_5d/"
              "support{supports/resists 各≤2 档 {k,px,d}、sr_gap_pct、"
              "anchor{primary{k,px,src},dist_pct,cross_today,"
              "evidence{touched_today,hold_minutes,band_net_wan,level}}}/"
              "flow{net_wan(当日)、net_pct_of_amount、flow_rel、"
              "recent{as_of_day,net_5d_wan,net_20d_wan,ratio_5d_pct,streak_dir,streak_days,sign_5d}、"
              "intraday{open_net_wan,after_net_wan}}/"
              "mtf{daily{ma60,ma5_slope_pct,macd_bar}、m15/m5{trend,above_ma5,macd_strength}、volume_pattern}/"
              "shape{shape,vwap_dist,above_ratio,above_ratio_pm,divergence,vwap_hold_bars}/"
              "rt{price,change_pct,high(当日最高=次日突破基准),limit_up_price}/"
              "position_assess{operating_space_pct(=op_pct),space_ok,support_strength,resistance_strength}/"
              "up_space_pct(上行到远端 resists 的空间%)/stop_max_pct(最大允许止损宽度%=min(amp_avg5,8))/"
              "rr(赔率=up_space_pct÷operating_space_pct，低于 1.5 视为不足)/"
              "gate_ok(进表硬闸=space_ok 或 (rr≥1.5 且 op_pct≥2%)，二选一；false=不得进表)/"
              "patterns/seal/confidence/flags/missing/flow_risks。"
              "缺键即正常：无 limit_up=未涨停、无 seal=未封板、无 zt_streak=无连板、"
              "无 name=名称未取到、无 vr_rel_st=非盘中（用全天 vr_rel）。"
              "★ 粗筛已交付的 board_rank/turn_pct/turn_cov_5d/tier_ctx 不重复；"
              "资金口径与大盘同刻基准见 card_notes（逐卡相同，只写一次）。"
              "★ deep_analyze 直调仍给全量 analyzed_rank（满卡超集，另含 gaps/hi_today/seal_tier 等）。",
    "board_cut": "zt_streak≥3 默认只写 T+1",
    "words": "方向只写 看多/中性/看空/未知；中性与未知不可混用；用户问持仓才写「兑现」。",
    "market": "环境决定姿态，两半都用：cautious 或 market_mood 偏弱 → 提高门槛、减少只数、买点压深；"
              "market_mood 偏强 + fund_flow_days 净流入 → 放宽（可给突破买点、容忍较高乖离、只数可多）。"
              "market_mood 回答指数与资金强不强、决定整体姿态；stock_mood 回答钱好不好赚、决定敢不敢追高；"
              "两档背离按收紧执行并写进风险行。大盘本身最多进「风险」一行，不作筛选主条件。",
    "fund_trend": "资金流入流出是选股、排序、买卖的核心证据，优先于量能；冲突时以资金为准，量比<2 不构成否决；"
                  "不因新增位置/形态/回测提示而降权。资金持续净流出或脉冲后回吐=降权/否决；资金流入是确认项、"
                  "不是独立买入信号。资格看近 3~5 日连续性，时机看当日抢筹与 10:00 后分段吸筹，20 日只作语境。"
                  "★ 净额口径速查（引用前对表）：flow.net_wan=当日；flow.recent.last_day_net_wan=最近资金日线那一日；"
                  "flow.recent.net_5d_wan=近5个交易日累计；flow.recent.net_20d_wan=近20个交易日累计——必须写明 N 日口径，写不出口径的不引用"
                  "（实测有把 20 日净流出当「近5日」、把 5 日净额当「当日」）。"
                  "★ 涨幅/乖离同理：ret5_pct=近5日涨幅、chg_pct=当日涨跌、chg_prev_pct=昨日涨跌、"
                  "dist_ma20_pct=距 MA20 乖离（乖离≠跌幅，实测有把 -9.48% 乖离写成「跌 -9.48%」）。"
                  "资金数据缺失须标明，不能当作零或流入。"
                  "★ 跨票比量级必须归一：绝对净额只读方向/连续性；量级看 net_pct_of_amount（净额÷成交额=当日边际压力，"
                  "换手率进这个口径）与 fund_circ_ratio（净额÷流通市值=多日火力）；低换手小盘高净占比是双刃剑（出口窄）。"
                  "★ 口径：caliber=price_direction 是量价方向净额（按分钟涨跌方向累计成交额派生），"
                  "不是东财四档主力净额，量级不同不可换算 ⇒ 正文只能写「量价净流入/资金净额」，"
                  "禁止写「主力净流入/主力资金/主力承接」。"
                  "★ 止损棘轮：已持仓止损以入场计划为准、只紧不松，本表是新开仓视角。",
    "fund_micro": "资金微观=确认项，非准入闸、非独立买入信号、不加分：① 仅 10:00 之后分段净额转正可作为偏强确认"
                  "（after_net_wan，t=1.05 不显著）；开盘窗(09:30~10:00)净流入不作偏强解读，须与「开盘脉冲后撤」合读。"
                  "② 资金承接落在 sup.px 附近是独立确认项，但位置不替代资金方向、不因此上调买入结论。"
                  "仅此两项，不作命中计数、禁止写「命中越多越强」。",
    "pump_dump": "flow_risks/warnings 含「开盘脉冲」「疑似拉高出货」「趋势背离」→ 拉高出货嫌疑，"
                 "无强反证（如尾盘重新放量收回）则降权或不买。",
    "funnel": "漏斗数字只出现在末行尾注，禁止写进正文",
    "regime": "日线 regime 只报位置与跨日方向、不判盘中动作：高位(前5日>10%且当日涨>2%，或跑输大盘大跌)/"
              "高位分歧/跳水回踩(高位大跌但 rs_d0≥-1.5=大盘带崩，关键位企稳可按回踩接、当日反抽不追)/"
              "弱转强(前5日≤10% 且昨日跌今日涨>2%，真伪看量比与资金；量比≥2 可给追价，<2 优先给回踩并写明理由，"
              "量比本身不否决；vr_rel<2 且资金持续流出时才降权)/低位启动(看支撑)/低位走弱(按普通档读)。"
              "rs_d0/rs_5d=个股−上证超额(%)；大盘暴跌个股横盘(rs_d0 明显为正)=有支撑。"
              "量能确认项：盘中有 intraday 看 vr_rel_st，收盘后用 vr_rel；≥2 为放量确认，<2 须资金与支撑补证、"
              "不得单独否决；两个口径别混用。",
    "location": "loc=位置透支分档（三件套合成，缺项即无 loc，不猜档）：hot=三项全高且非 1 板（透支，深亏高发，降仓/谨慎；"
                "zt_streak=1 不算 hot）；cool=三项全低（位置干净，但低位不必然反转，须弱转强/放量确认）；"
                "normal=其余按单字段读。loc 是风险提示，不是准入闸。",
    "cross": "cross=日线 regime × 分时 shape 叠加，只在两侧矛盾时作额外提示，不覆盖单侧："
             "fake_strong=位置已高却走出分时强形态（该格 86% 为封板，−3.02%）⇒ 无强确认的次日开盘接力禁止，"
             "主线龙头+强确认才给接力条件单（仓位上限/宽止损）；非封板子样本不足，不可泛化为「高位偏强即不追」。"
             "fake_weak=跨日刚转强但盘中回踩 ⇒ 洗盘不是走坏，别杀（+1.70%）；double_strong 两边都强；"
             "oversold_rebound 低位走弱后盘中拉强（超跌反弹，不算假强）；high_weak 高位且日内弱（−1.88%）。"
             "缺 cross 按单侧读。",
    "intraday_shape": "分时 shape 独立维度，只印证/精细化日线 regime，不改写它：weak_to_strong 先破低后收复均价站稳翻红 / "
                      "weak_to_divergence 收复过但没站住 / strong_to_weak 冲高后跌破均价压不回 / "
                      "strong_to_divergence 回撤卡在均价附近 / sustained_strong·sustained_weak 单边 / "
                      "limit_up_locked·limit_down_locked 封板 / flat 无转折。配套 first_extreme、vwap_dist、"
                      "above_ratio·above_recent、cur_ret·peak_ret·trough_ret、dd_from_peak、vol_up_down(>1 涨放跌缩)。"
                      "同名不同义：日线「弱转强」看跨日位置，分时 weak_to_strong 看当日换手——双向都强转强=最强；"
                      "日线弱转强+分时 strong_to_weak=日内已走坏（降权）；日线强+分时 weak_to_divergence=等确认再买。",
}


# 流程口径（2026-11-29 两轮接线）：
#   第一轮 run()        三层漏斗（_topdown 截断 150）+ VWAP 准入 + 龙头打标
#                       → `_deliver_coarse` 交付 ≤150 行压缩 rank（廉价日线赔率
#                       px/op_pct/rr 同批给出）→ LLM 从中挑 30~50 只。
#   第二轮 run(codes=)  `_fine_narrow` 规则收窄 30~50 → ≤30（资金→位置→可买性，
#                       不重跑 L2 板块闸，避免重复粗筛工作）→ ≤25 只/轮多轮 deep
#                       → 只交满卡（全程 ≤10 张）→ 报告层按 A+ 实际数出票、零 A+ 空仓。
_FUNNEL_N = 150                # 漏斗候选 / 第一轮粗筛交付上限（对齐 QD_TOPDOWN_L3_LIMIT）
_COARSE_KEEP = _FUNNEL_N       # 粗筛轮：漏斗候选 → 压缩 rank 交付上限
_FINE_KEEP = 10                # 细筛轮单轮满卡交付上限
_FINE_CARD_CAP = 25            # 单轮 deep_analyze 输入上限（多轮分块大小）
_FINE_MAX_N = 200              # 一次 run(codes) 可传入代码上限
_FINE_NARROW_MAX = int(os.getenv("QD_SCREENER_FINE_NARROW_MAX", "30") or 30)  # 细筛规则收窄上限
_MAX_FINE_CARDS = 10           # 多轮全程总交付满卡上限
_LIMIT_UP_REF_MAX = 12         # 第一轮涨停参考交付上限（完整清单在 coarse_audit 快照）；
                               # 150 行 rank 已接近观察值上限，只留最强板块的少数代表。
# 细筛轮不再交付紧凑 rank（只交满卡，见 build_deliverability_note 与 _run_fine_*），
# 因此无 compact rank 行总数硬顶；完整 per-round rank 只落 fine_audit（快照）。
_MIN_DELIVERY_CARDS = 5        # 满卡保底下限（细筛交付 10 已高于它，兜底历史调用）
_DEEP_WORKERS = 16              # deep 并发：25 只/轮 ≈2 波
_DEEP_BUDGET_CHARS = 44500      # observation 闸 45000 内留 500；超出由 _pack 实测回退减卡
_DEEP_BUDGET_ENV = "QD_SCREENER_DEEP_BUDGET"


def _deep_budget() -> int:
    """满卡预算（字符）：env 优先，非法/≤0 回落缺省。"""
    try:
        v = int(os.getenv(_DEEP_BUDGET_ENV, "") or "")
    except (TypeError, ValueError):
        return _DEEP_BUDGET_CHARS
    return v if v > 0 else _DEEP_BUDGET_CHARS


def _delivery_key(card: dict, sealed_last: bool = True) -> tuple:
    """交付序（升序）：**非涨停优先**，再按「位置安全度」排。

    `sealed_last`（默认 True）= 涨停沉底：满卡名额尽量给可操作的票 —— 封板票
    此刻买不进，满卡的长字段对它当期没有操作意义，简卡足够。
    **盘后（post_market）必须传 False**：A股 T+1，盘后选股=次日竞价买入，
    涨停票是可买标的，沉底会把它挤出满卡名额（2026-11-29 用户裁定「统一排序」）。
    涨停取 rt.limit_up（实时口径）优先，缺则退 card.limit_up / tech.limit_up
    （日线收盘口径）。三项位置分量都取画像现成字段，零新增计算：
      ① 距 20 日均线偏离度 `dist_ma20_pct` → **落在 [-10%, +5%] 视为贴近均线**，
         区间内记 0，区间外记超出量。注意不是「越负越好」：越负是断崖下跌票
         （实测中位 -25% 那组，深亏 9.8%），贴均线那组才最低（4.5%）。
      ② `pos_in_20d_pct`（20 日区间分位 0~100）→ 距 35 分位越近越好，
         要的是「偏低位但非最低」，不是抄在 20 日地板。
      ③ `ret_5d_pct`（前 5 日涨幅%）→ 只罚上涨不罚下跌（占位用 max(0, x)），
         避免把「刚跌过一波」当成负面而推高追涨票。
    缺值按最差处理（沉底），不猜。

    位置键的实测依据（每日前 6 只 = 满卡张数，深亏 = 持仓期最低价 ≤ -15%）：
      · 9-10 月弱势窗：p_up 降序 30.9% → 本键 7.0%（逐日配对 t=-5.88），
        净收益 -1.42% → -1.86%（代价 0.44pp）；
      · 4-5 月强势窗：19.4% → 3.8%（t=-5.56），净 +0.70% → -0.63%（代价 1.33pp），
        T+3 仍为正（+0.14%）。
    即「深亏大幅下降、收益小幅让出」。数据见 tmp/probe_deep_order_20261103.py。
    """
    tech = card.get("tech") if isinstance(card.get("tech"), dict) else {}
    rt = card.get("rt") if isinstance(card.get("rt"), dict) else {}
    sealed = bool(rt.get("limit_up")) or bool(card.get("limit_up")) \
        or bool(tech.get("limit_up"))

    def _v(key, miss):
        x = _num_or_none(tech.get(key))
        return miss if x is None else x

    d20 = _v("dist_ma20_pct", 99.0)
    band = 0.0 if -10.0 <= d20 <= 5.0 else min(abs(d20 + 10.0), abs(d20 - 5.0))
    return (1 if (sealed and sealed_last) else 0,
            band,
            abs(_v("pos_in_20d_pct", 50.0) - 35.0),
            max(0.0, _v("ret_5d_pct", 99.0)))


# 关键资格证据键（固定序=gaps 输出序）。这些判据缺列时按坏读：
# 代码只把「真缺」变成可复测事实，不做闸；读法见 _REPORT_GUIDE["fields"]/["OUTPUT_FORM"]。
# 刻意排除「缺键即正常」的约定字段（res/chg_prev_pct/vr_rel/flow_rel/flow_rel_st/
# vr_rel_st/regime/seal/zt_streak/hi_today/confidence 等，口径见 fields 缺键清单）。
_EVIDENCE_KEYS = (
    "chg_pct",       # 当日涨幅：早段/资格判据
    "vol_ratio",     # 量比：缩量/放量确认判据
    "amp_avg5",      # 止损宽度基准（min(amp_avg5, 8%)）
    "sr_gap_pct",    # 支撑-压力间距：资格判据
    "pos20",         # 位置透支判据（高位排除标准要用）
    "sup",           # 现价下方最近结构位：缺=无承接证据
    "net5d_wan",     # 资金资格核心
    "ratio5d_pct",   # 资金显著度（归一判据，区分噪声带）
    "streak_dir",    # 资金连续方向：逐日否决判据
    "streak_days",
    "sign_5d",       # 5日逐日符号
    "flow_data_day",  # 资金新鲜度锚（口径日期）
)


def _rank_row(card: dict) -> dict:
    """把一张满卡压成一行横向可比字段（只搬已有值，不做新计算）。

    价位 ma5/ma10/ma20/hi20/lo20 让 LLM 直接算买点/止损/压力：只给百分比推不出
    具体价，模型会自己去调 agent_get_kline 补（实测一次 19.9s / 3.3k token）。
    sup/res 是同一个「关键位置」表的**两侧**（sup=现价下方最近、res=现价上方最近）：
    只给 sup 时模型的买点会 3/3 直接照抄 sup.px ⇒ 全部低于现价 ⇒ 可执行 0 只，
    强环境该用的「突破 res 追」分支根本没有数可用（2026-10-31 对拍实测）。
    强度四件套 ret5_pct / zt10 / vol_ratio / dist_ma5_pct 是**加减分项**（不是闸）：
    实测封板组与炸板组在这四项上 D0 就已分开（前 5 日 +26.1% vs +13.9%、D0 量比
    3.11 vs 1.24、10 日涨停 1.5 vs 3.1 次），不给数值就只能靠模型读 K 线。
    hi_today 是条件单的突破基准（次日 09:30-10:00 突破它才买），否则模型只能给
    「回踩现价下方」这一种买点。
    默认值不写（limit_up=False / stale_bar=False / risks=0 / buyable=True / 无 res /
    seal=none 未封板 / zt_streak=0 无连板 / 空 name /
    hi_today==hi20 当日最高就是 20 日最高），缺键即正常，
    口径见 _REPORT_GUIDE["fields"]。唯一例外：关键资格判据缺列时写 `gaps`
    （缺键清单，序=_EVIDENCE_KEYS；证据缺省按坏读，打标不是闸）。
    limit_up 与 seal 冗余（seal 存在即封过板），
    只在 True 时出现。
    """
    rt = card.get("rt") or {}
    tech = card.get("tech") or {}
    st = card.get("intraday") or {}
    _sh = (card.get("shape") or {}).get("shape")
    _shb = card.get("shape") or {}
    rec = (card.get("flow") or {}).get("recent") or {}
    sup = tech.get("support") or {}
    seal = card.get("seal") or {}
    pa = card.get("position_assess") or {}
    # 赔率三件套由满卡统一计算（deep_analyze 里的 position_assess 同批），这里只复制，
    # 避免两处公式漂移；旧卡没有这三个键 → None → 不写。
    _up = card.get("up_space_pct")
    _stop_max = card.get("stop_max_pct")
    _rr = card.get("rr")
    row = {
        "code": card.get("code"),
        "name": card.get("name"),
        "price": rt.get("price"),
        "chg_pct": rt.get("change_pct"),
        "chg_prev_pct": tech.get("chg_prev_pct"),
        "cpos": tech.get("close_pos_in_day"),
        "pos20": tech.get("pos_in_20d_pct"),
        "ma5": tech.get("ma5"),
        "ma10": tech.get("ma10"),
        "ma20": tech.get("ma20"),
        "hi20": tech.get("hi20"),
        "lo20": tech.get("lo20"),
        "hi_today": tech.get("hi_today"),
        "seal": seal.get("tag"),
        "seal_tier": seal.get("seal_tier"),
        "seal_pct": seal.get("seal_ratio_pct"),
        "vol_ratio": tech.get("vol_ratio"),
        "vr_rel": tech.get("vr_rel"),
        "vr_rel_st": st.get("vr_rel_same_t"),
        "ret5_pct": tech.get("ret_5d_pct"),
        "zt10": tech.get("zt_10d"),
        "zt_streak": tech.get("zt_streak"),
        "dist_ma5_pct": tech.get("dist_ma5_pct"),
        "dist_ma20_pct": tech.get("dist_ma20_pct"),
        "amp_avg5": tech.get("amp_avg5"),
        "sr_gap_pct": sup.get("sr_gap_pct"),
        # 操作空间是否够（进表硬闸，见 _REPORT_GUIDE["OUTPUT_FORM"]）：满卡来自
        # position_assess.space_ok；只出现于 rank 行时也必须能核验，否则「空间不足
        # 一律不进表」这条规则会漏网（2026-11-29 用户加固）。缺值=无法评估，不写。
        "space_ok": pa.get("space_ok"),
        # 上行空间（到**远端** res.px）% / 最大允许止损宽度% / 赔率（上行÷下行）
        "up_space_pct": _up,
        "stop_max_pct": _stop_max,
        "rr": _rr,
        # 进表闸：space_ok 或 (rr≥1.5 且 op_pct≥2%)，二选一（满卡统一计算，rank 只复制）
        "gate_ok": card.get("gate_ok"),
        "loc": tech.get("location"),
        "sup": (sup.get("supports") or [None])[0],
        "res": (sup.get("resists") or [None])[0],
        "net5d_wan": rec.get("net_5d_wan"),
        "net20d_wan": rec.get("net_20d_wan"),
        "ratio5d_pct": rec.get("ratio_5d_pct"),
        "streak_dir": rec.get("streak_dir"),
        "flow_data_day": rec.get("as_of_day"),
        "flow_last_day_wan": rec.get("last_day_net_wan"),
        "sign_5d": rec.get("sign_5d"),
        "streak_days": rec.get("streak_days"),
        "flow_today_wan": (card.get("flow") or {}).get("net_wan"),
        "flow_risks": card.get("flow_risks"),
        "flow_rel": (card.get("flow") or {}).get("flow_rel"),
        "flow_rel_st": st.get("flow_rel_same_t"),
        "regime": tech.get("regime"),
        "shape": _sh if _sh != "flat" else None,
        "rs_d0": tech.get("rs_d0"),
        "rs_5d": tech.get("rs_5d"),
        # 承接位/建仓签名/触发观察（实施规格 3.5）：W/S 判定的可观测体
        "anchor": (sup.get("anchor") or {}).get("primary"),
        "above_ratio": _shb.get("above_ratio"),
        "above_ratio_pm": _shb.get("above_ratio_pm"),
        "divergence": _shb.get("divergence"),
        "vwap_hold_bars": _shb.get("vwap_hold_bars"),
    }
    for _k in ("sup", "res"):
        if row.get(_k) is None:
            row.pop(_k, None)
    for _k in ("chg_prev_pct", "cpos", "pos20", "loc", "vr_rel", "flow_rel", "vr_rel_st", "flow_rel_st", "shape", "amp_avg5", "sr_gap_pct",
               "anchor", "above_ratio", "above_ratio_pm", "divergence", "vwap_hold_bars", "space_ok",
               "up_space_pct", "stop_max_pct", "rr"):
        if row.get(_k) is None:
            row.pop(_k, None)
    if row.get("regime") in (None, "低位蓄势"):
        row.pop("regime", None)
    if row.get("loc") in (None, "unknown"):
        row.pop("loc", None)
    if not row.get("name"):
        row.pop("name", None)
    if row.get("hi_today") is not None and row.get("hi_today") == row.get("hi20"):
        row.pop("hi_today", None)
    if row.get("seal") == "none":
        row.pop("seal", None)
    if row.get("zt_streak") == 0:
        row.pop("zt_streak", None)
    if rt.get("buyable") is None:
        row["buyable"] = "unknown"
    elif rt.get("buyable") is False:
        row["buyable"] = False
    if rt.get("limit_up"):
        row["limit_up"] = True
    if not row.get("seal_tier"):
        row.pop("seal_tier", None)
        row.pop("seal_pct", None)
    if card.get("stale_bar"):
        row["stale_bar"] = True
    _risks = len(card.get("rt_risks") or []) + len(card.get("flow_risks") or [])
    if _risks:
        row["risks"] = _risks
    # 日线 × 分时叠加判定：只给非 neutral 的（省字符，neutral 即无结论可下）。
    # regime 缺键 = 低位蓄势（见上方「默认值不写」约定），这里要补回默认值再判，
    # 否则所有中性票都会被当成「无 regime」跳过叠加。
    _cv = (cross_verdict(tech.get("regime") or "低位蓄势", _sh) or {}).get("verdict")
    if _cv and _cv != "neutral":
        row["cross"] = _cv
    # 缺证据=坏证据（2026-11-25 用户定调）：关键资格判据缺列时打标 gaps。
    # 是证据完整性标签不是闸——LLM 可用满卡 analyzed 补证推翻；证据齐全时不出现。
    _gaps = [k for k in _EVIDENCE_KEYS if row.get(k) is None]
    if _gaps:
        row["gaps"] = _gaps
    return row


def _dumps_len(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False, default=str))


def _elapsed(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)


def _log_run(t0: float, ms: dict, funnel: dict, result) -> None:
    """run() 分段耗时日志：服务侧「慢在哪」的唯一依据。

    外部探针只能复现干净进程的耗時；服务进程内因 scheduler / 复权因子 / 共用连接池
    竞争可差出数十秒，没有这条日志无法归因。total 含预热与序列化，
    故 total ≥ 各段之和。
    """
    if not isinstance(result, dict):
        return
    cards = result.get("analyzed") or []
    rank = result.get("analyzed_rank") or []
    baseline = funnel.get("baseline") or 0
    logger.info(
        "[MktScreen] run %.1fs pool=%d pre_screen=%.1fs profile=%.1fs score=%.1fs "
        "deep=%.1fs rounds=%d baseline=%d deep_n=%d cards=%d chars=%d",
        (time.perf_counter() - t0),
        funnel.get("pool_raw") or 0,
        ms.get("pre_screen", 0) / 1000.0,
        ms.get("profile", 0) / 1000.0,
        ms.get("score", 0) / 1000.0,
        ms.get("deep", 0) / 1000.0,
        funnel.get("rounds") or 0,
        baseline,
        funnel.get("deep_n") or 0,
        len(cards),
        _dumps_len(result),
    )


def _slim_card(card: dict) -> dict:
    """满卡瘦身，省下的字符换成更多满卡张数（预算与 observation 闸都是硬顶）。

    去掉的只有三类：① evidence_dims（与 confidence 同源，可推）；② 空容器
    （missing/patterns/flow_risks 为 []）；③ 值为 None 的键与 stale_bar=False。
    seal 未封板时除 tag 外全是 None，只留 tag 即可表达「今天没封板」。
    不删任何有信息的字段——尤其 tech/flow/rt 明细一个不动。
    """
    out = {}
    for k, v in card.items():
        if k == "evidence_dims":
            continue
        if k in ("missing", "patterns", "flow_risks") and not v:
            continue
        if v is None or v == "":
            continue
        if k == "stale_bar" and v is False:
            continue
        if k == "seal" and isinstance(v, dict):
            out[k] = {kk: vv for kk, vv in v.items() if vv is not None}
            continue
        out[k] = v
    return out


# ── 满卡交付口径（2026-11-29 用户裁定：粗筛+细筛之后不再重复交付）──
# 粗筛轮已经交付过板块身份/板块资金/共识/换手/护栏 flags；细筛轮的满卡只需要
# 「定买点/止损/目标/仓位」的证据，以下三类一律不再交付：
#   ① 同卡已有字段可推出的：close=rt.price、change_pct=rt.change_pct、
#      hi_today=rt.high、stop_max_pct=min(amp_avg5,8)、ma_bull_stack、is_20d_high、
#      ret5_base_close、bars/data_asof、mtf.daily 的 ma5/ma10/ma20/rsi/vol_ratio
#      （与 tech 同值）；
#   ② 与粗筛 rank 重复的：board_rank/turn_pct/turn_cov_5d/tier_ctx（细筛不再需要
#      重新表述排名过程，board/dup_n 保留供「主线龙头」判定）；
#   ③ 每次运行恒定、却逐卡重复的：flow.caliber/caliber_note、intraday 的大盘同刻
#      基准（mkt_vr/mkt_fp_pct/mkt_fp_prev_pct/idx_ret_same_t）——提成交付级
#      `card_notes` 只写一次。
# 实测单卡 3.6K → ~1.5K（8 张 29K → 12K），预算不再把满卡挤掉。
# ⚠ 只作用于 run() 的**交付载荷**：deep_analyze 直调与快照 fine_audit 仍是全量证据。
_CARD_TECH_KEYS = (
    "ma5", "ma10", "ma20", "hi20", "lo20", "pos_in_20d_pct", "location",
    "dist_ma5_pct", "dist_ma20_pct", "amp_avg5", "vol_ratio", "vr_rel", "rsi14",
    "ret_5d_pct", "ret_20d_pct", "zt_streak", "zt_10d", "regime", "rs_d0", "rs_5d",
)
_CARD_FLOW_KEYS = ("net_wan", "net_pct_of_amount", "flow_rel")
_CARD_FLOW_RECENT_KEYS = ("as_of_day", "net_5d_wan", "net_20d_wan", "ratio_5d_pct",
                          "streak_dir", "streak_days", "sign_5d")
_CARD_MTF_DAILY_KEYS = ("ma60", "ma5_slope_pct", "macd_bar")
_CARD_SHAPE_KEYS = ("shape", "vwap_dist", "above_ratio", "above_ratio_pm",
                    "divergence", "vwap_hold_bars")
_CARD_RT_KEYS = ("price", "change_pct", "high", "limit_up_price")
_CARD_PA_KEYS = ("operating_space_pct", "space_ok", "support_strength",
                 "resistance_strength", "intensity_ok")
_CARD_KEEP_KEYS = ("code", "name", "patterns", "confidence", "flags", "board", "dup_n",
                   "is_leader", "vwap_dist_pct",
                   "limit_up", "up_space_pct", "stop_max_pct", "rr", "gate_ok",
                   "missing", "rt_risks", "flow_risks", "stale_bar")
_CARD_EMPTY_OK = ("missing", "rt_risks", "flow_risks")


def _pick(d, keys) -> dict:
    """按白名单取非 None 键（缺键=正常，不补默认值）。"""
    if not isinstance(d, dict):
        return {}
    return {k: d[k] for k in keys if d.get(k) is not None}


def _compact_support(sup: dict) -> dict:
    """支撑/压力只留 2 档 + 锚位与承接证据（其余派生解释删掉）。"""
    if not isinstance(sup, dict) or not sup:
        return {}
    out = _pick(sup, ("sr_gap_pct", "near_support"))
    for side in ("supports", "resists"):
        rows = [_pick(r, ("k", "px", "d")) for r in (sup.get(side) or [])[:2]
                if isinstance(r, dict)]
        rows = [r for r in rows if r]
        if rows:
            out[side] = rows
    anchor = sup.get("anchor") or {}
    _a = {}
    primary = _pick(anchor.get("primary") or {}, ("k", "px", "src"))
    if primary:
        _a["primary"] = primary
    _a.update(_pick(anchor, ("dist_pct", "cross_today")))
    # ⚠ anchor_evidence 是 support 的兄弟键（不在 anchor 里），这里按 support 读
    ev = _pick(sup.get("anchor_evidence") or {},
               ("touched_today", "hold_minutes", "band_net_wan", "level"))
    if ev:
        _a["evidence"] = ev
    if _a:
        out["anchor"] = _a
    return out


def _compact_intraday(st: dict, notes: dict) -> dict:
    """分时同刻只留个股侧；大盘同刻基准逐卡相同 → 提成 notes 只写一次。"""
    if not isinstance(st, dict) or not st:
        return {}
    mkt = notes.setdefault("intraday_market", {})
    for k in ("mkt_vr", "mkt_fp_pct", "mkt_fp_prev_pct", "idx_ret_same_t"):
        if st.get(k) is not None and k not in mkt:
            mkt[k] = st[k]
    return _pick(st, ("t", "vr_rel_st", "flow_rel_st", "rs_same_t", "ret_same_t"))


def _compact_card(card: dict, notes: dict) -> dict:
    """一张满卡 → 交付口径（白名单投影，不做任何新计算）。

    保留：价位/位置/资金/形态/封板/闸门三件套（买点、止损、目标、仓位直接要用）。
    删除：见常量块 _CARD_TECH_KEYS 上方三类（可推导、与粗筛重复、逐卡恒定）。
    缺键即正常，不补默认值；`missing`/`flags` 等提示性证据非空才出现。
    """
    out = {}
    for k in _CARD_KEEP_KEYS:
        v = card.get(k)
        if v is None or (k in _CARD_EMPTY_OK and not v):
            continue
        out[k] = v

    tech = card.get("tech") or {}
    _t = _pick(tech, _CARD_TECH_KEYS)
    _sup = _compact_support(tech.get("support") or {})
    if _sup:
        _t["support"] = _sup
    if _t:
        out["tech"] = _t

    flow = card.get("flow") or {}
    _f = _pick(flow, _CARD_FLOW_KEYS)
    _cal = flow.get("caliber_note") or flow.get("caliber")
    if _cal:
        notes.setdefault("flow_caliber", _cal)
    _rec = _pick(flow.get("recent") or {}, _CARD_FLOW_RECENT_KEYS)
    # last_day_net_wan 与当日 net_wan 同源时（盘后 kline_1m 定格）不再重复；
    # 浮点尾差（486.3308 vs 486.3）按 1 位小数比较，避免「同值却重复交付」。
    _last = (flow.get("recent") or {}).get("last_day_net_wan")
    _today = flow.get("net_wan")
    try:
        _same = (_last is not None and _today is not None
                 and round(float(_last), 1) == round(float(_today), 1))
    except (TypeError, ValueError):
        _same = False
    if _last is not None and not _same:
        _rec["last_day_net_wan"] = round(float(_last), 1) if isinstance(_last, (int, float)) else _last
    if _rec:
        _f["recent"] = _rec
    _fi = _pick(flow.get("intraday") or {}, ("open_net_wan", "after_net_wan"))
    if _fi:
        _f["intraday"] = _fi
    if _f:
        out["flow"] = _f

    mtf = card.get("mtf") or {}
    _m = {}
    _d = _pick(mtf.get("daily") or {}, _CARD_MTF_DAILY_KEYS)
    if _d:
        for _k in ("ma60", "ma5_slope_pct", "macd_bar"):
            if _d.get(_k) is not None:
                _d[_k] = round(float(_d[_k]), 3)
        _m["daily"] = _d
    for k in ("m15", "m5"):
        _s = _pick(mtf.get(k) or {}, ("trend", "above_ma5", "macd_strength"))
        if _s:
            _m[k] = _s
    for k in ("volume_pattern", "weak_to_strong", "strong_to_weak"):
        if mtf.get(k):
            _m[k] = mtf[k]
    if _m:
        out["mtf"] = _m

    _sh = _pick(card.get("shape") or {}, _CARD_SHAPE_KEYS)
    if _sh:
        out["shape"] = _sh

    rt = card.get("rt") or {}
    _r = _pick(rt, _CARD_RT_KEYS)
    if rt.get("limit_up"):
        _r["limit_up"] = True
    if rt.get("limit_down"):
        _r["limit_down"] = True
    if rt.get("buyable") is False:
        _r["buyable"] = False
    elif rt.get("buyable") is None:
        _r["buyable"] = "unknown"
    if rt.get("limit_band") not in (None, "price"):
        _r["limit_band"] = rt["limit_band"]
    if _r:
        out["rt"] = _r

    _pa = _pick(card.get("position_assess") or {}, _CARD_PA_KEYS)
    if _pa:
        out["position_assess"] = _pa

    _seal = card.get("seal") or {}
    if isinstance(_seal, dict) and _seal.get("tag") not in (None, "none"):
        out["seal"] = _seal

    _st = _compact_intraday(card.get("intraday") or {}, notes)
    if _st:
        out["intraday"] = _st
    return out


def _compact_cards(cards: list) -> tuple:
    """满卡交付瘦身：返回 (压缩后卡片, 交付级公共注记)。注记逐卡相同，只交一次。"""
    notes: dict = {}
    out = [_compact_card(c, notes) for c in (cards or []) if isinstance(c, dict)]
    return out, notes


def _full_card_quota(head: dict, cards: list, rank: list, budget: int) -> int:
    """预算内能放几张满卡：head（信封）+ rank（全量）先扣，余量按整卡装。"""
    avail = budget - _dumps_len(head) - _dumps_len(rank)
    if avail <= 0:
        return 0
    n = used = 0
    for c in cards:
        size = _dumps_len(c) + 2
        if used + size > avail:
            break
        used += size
        n += 1
    return n


def deep_analyze(codes: str, limit: int = 8, with_flow: bool = True,
                 with_patterns: bool = True, with_mtf="auto",
                 budget: int = None, min_cards: int = 0) -> dict:
    """对指定股票批量汇总全部可用证据，并按标定模型的 P(次日涨) 排序。

    这里**没有**主观评分梯形：唯一的数字是 _helpers.predict_one 给出的已标定模型分（满卡 `score`）。
    你要加权、改口径、加自己的判断都可以 —— 请基于返回的 tech / patterns / flow / mtf 自己写。

    参数:
        codes: 逗号分隔股票代码，如 "000001,600519,300750"
        limit: 最多分析几只，默认 8
        with_flow: 是否取资金流
        with_patterns: 是否识别 K 线形态
        with_mtf: 是否取多周期结构（需要分钟源，更慢）。默认 "auto" 表示根据市场状态自动决定：
            - 弱势市场（mkt_score<40）→ True（扩大视野，寻找反转机会）
            - 强势市场（mkt_score>=70）→ False（关注短线快打，不需多周期）
            - 中性市场（40<=mkt_score<70）→ True（常规分析）
            显式传入 bool 值则按值执行（True/False）。
        budget: 整份返回值的字符预算（含信封+rank+满卡）；默认 QD_SCREENER_DEEP_BUDGET
            （44500，observation 闸 45000 内留 500）。run() 会把外层 market/hints/funnel 的体量与随后追加的 src 标注
            一并扣掉再传，使「最终交付」而不是「本函数输出」受预算约束。
        min_cards: 最少保留的满卡数，不超过实际分析数；大于 0 时允许暂时超过预算，
            由 run() 的最终交付阶段压缩或明确报错。

    返回:
        dict: analyzed_rank[]=**全部票**的横向可比字段（code/name/
            price/chg_pct/**ma5/ma10/ma20/hi20/lo20**（价位绝对值）/
            **sup**/**res**={k 位置名, px 价位, d 距离%}（sup=现价下方最近、res=现价上方最近的
            关键位置，k 见 tech_summary 的 _key_levels：均线/近端低点/缺口下沿/密集区/涨停起点/hi20）/
            **seal/seal_tier/seal_pct**/**hi_today**（当日最高，条件单突破基准）/
            vol_ratio/**ret5_pct/zt10/zt_streak**/dist_ma5_pct/dist_ma20_pct/
            **amp_avg5**（近5日平均振幅%，止损宽度基准）/**sr_gap_pct**（支撑-压力间距%）/
            net5d_wan/net20d_wan/streak_dir（20 日位置按 (price-lo20)÷(hi20-lo20) 自算）；
            **vr_rel_st/flow_rel_st**（分时同刻口径，**仅盘中给**：截至此刻的量比÷大盘同刻量比、
            净占比−大盘同刻净占比；收盘后同刻≡全天，改用 vr_rel/flow_rel）；
            limit_up/buyable/stale_bar/risks/seal/zt_streak/confidence/**flags** **缺键即正常**
            （未涨停/可买/未滞后/无风险/未封板/没连板/证据满维/无打标命中；flags=闸门打标
            命中原因：连板放量/吸筹不足/已过度拉升——高波动档护栏证据（仓位/触发/止损收紧），
            不是排除令）——
            **比强弱看这张表，它不截断，也不含明细**；
            analyzed[]=满卡，按交付预算截断（analyzed_note 写明给了几只），
            两档**同序，按位置透支升序**（距20日均线近 / 20日区间低位 / 近5日涨幅小者在前；
            **模型分不参与排序**，只作字段给值），故满卡 = 位置最干净的 N 只，不是「最强 N 只」；
            每张 {code,name,patterns,tech,flow,**intraday**,mtf,score,direction,confidence,
            signal,missing,**seal**,stale_bar,rt_risks,flow_risks}；
            intraday={t 截断时刻,day 目标日,vr_same_t 个股同刻量比,vr_rel_st,fp_same_t 个股
            同刻净占比%,flow_rel_st,ret_same_t 昨收→t 涨幅%,idx_ret_same_t 上证同期涨跌%,
            rs_same_t 超额,mkt_vr/mkt_fp_pct 大盘同刻基准,mkt_fp_prev_pct 前5日同刻均值}；
            rt{price,change_pct,previous_close,high,low,limit_up,limit_up_price,
            limit_down_price,limit_band,time}；排在满卡之外的票用 inspect_stock(code) 定点取。
            seal = {tag(none|one_word|open0|open1_2|open3_5|open6p|unknown)/
            seal_tier(thin|mid|thick|vthick)/open_count/seal_ratio_pct(封单÷成交额 %)/
            zt_days/turnover_pct}
            ——封板结构的**客观事实 + 硬标签**，不打分、不排序：tag 只切开板次数、
            seal_tier 只切封单厚薄（两个正交事实，要合起来读）。不是可买性（盘后次日按
            涨停价挂单即可，买不到不是决策问题）。实证：开板越多次日越差、封单越厚越强。
            标签边界见 QD_SCREENER_SEAL_TAG。
            strategy / missing / errors。confidence 是**证据完整度**（拿到几维 / 共几维），
            不是模型对自己判断的把握。
            flow = {ok, net_wan, caliber=price_direction, caliber_note, net_pct_of_amount,
            recent{近5/20日累计/连续方向/逐日符号/
            剔除最大单日/上一交易日}, intraday{开盘窗 vs 其后净额}}——资金看多日总体，
            单日大额流入 ≠ 趋势（口径=量价方向净额，非真实主力）。
            flow_risks = 拉高出货线索（开盘脉冲后转流出/冲高回落/单日脉冲背离，经验型，可否决）。
            rt = 实时快照；limit_band=price|no_limit|missing（新股无涨跌幅为 no_limit，
            两价为 None 且 limit_up=false，勿用公式回退）。stale_bar=True 表示本地日线滞后，
            tech 的收盘/涨跌停已按 rt 修正（MA/RSI 等历史指标仍基于 bar）。
            **有 rt 就不必再主对话重拉实时行情**。
    """
    strategy = select_strategy()
    errors: list = []
    missing: list = []

    code_list = [c.strip() for c in str(codes or "").split(",") if c.strip()][:max(1, int(limit or 8))]
    if not code_list:
        return SkillResult({
            "report_guide": _REPORT_GUIDE,
            "score": 45.0, "direction": "neutral", "confidence": 0.5,
            "signal": "无股票可分析", "analyzed": [], "strategy": strategy,
            "errors": [], "missing": [],
        })

    market = {}
    try:
        market = _market_state()
    except Exception as e:
        missing.append(f"市场状态: {type(e).__name__}: {e}")

    # with_mtf="auto"：强弱市自动决定是否取多周期（强势关、其余开）。
    # 复用上方已取的 market（60s memo 内零开销）——原实现的
    # `'mkt_info' not in locals()` 条件恒真、再调一次 _market_state()，已修。
    if with_mtf == "auto":
        try:
            mkt_score = float(market.get("market_mood_score", 50) or 50)
            mtf_enabled = (mkt_score < 70)  # 中性及以下 → 开启 MTF
        except Exception:
            mtf_enabled = True  # 默认开启
    else:
        mtf_enabled = bool(with_mtf)

    name_map = resolve_names(code_list)

    # 分时校准只在盘中做：收盘后「同刻」≡全天，日线口径的 vr_rel/flow_rel 已经是
    # 最优解，再叠一份 snapshot 版只会给出两个不同的 flow_rel（实测最多差 17pp，
    # 因 snapshot 60s 采样与 1m bar 的方向口径不同），LLM 无从取舍。
    from ._helpers import _now_hhmm, same_time_batch, intraday_shape_batch
    st_on = _now_hhmm() != "15:00"
    st_map: dict = {}
    if st_on:
        # 一次 `symbol = ANY(...)` 取全部票的同刻序列：逐票查会打满连接池（实测丢
        # 9/45 只票），批量后与票数几乎无关（~60ms + 一次大盘基准 TTL）。
        try:
            st_map = same_time_batch(code_list)
        except Exception as e:
            missing.append(f"分时校准: {type(e).__name__}: {e}")
    # 分时形态：盘中/盘后都给（盘前取最近一个完整交易日）。它是**独立维度**，
    # 只用于与日线 regime 相互印证与精细化，不覆盖、不改写日线判断。
    shape_map: dict = {}
    try:
        shape_map = intraday_shape_batch(code_list, names=name_map)
    except Exception as e:
        missing.append(f"分时形态: {type(e).__name__}: {e}")

    def _one(item: dict) -> dict:
        code = str(item.get("code") or "")
        name = item.get("name") or ""
        miss: list = list(item.get("missing") or [])
        # _evidence 记录「这一维数据有没有拿到」，与「有没有触发信号」是两回事
        row = {"code": code, "name": name, "missing": miss, "_evidence": {}}

        try:
            bars = fetch_kline(code, days=120)
        except Exception as e:
            miss.append(_format_error(code, "DATA_SOURCE", f"日线异常 {type(e).__name__}: {e}"))
            bars = []
        if not bars:
            miss.append(_format_error(code, "INSUFFICIENT_DATA", "日线缺失"))
            row["tech"] = None
            row["patterns"] = []
            row["_bars"] = []
            return row

        ts = tech_summary(bars, code, name)
        if ts.get("ok"):
            row["tech"] = {k: v for k, v in ts.items() if k != "ok"}
        else:
            miss.append(_format_error(code, "INSUFFICIENT_DATA", f"技术指标缺失:{ts.get('reason')}"))
            row["tech"] = None
        row["_evidence"]["tech"] = bool(ts.get("ok"))

        row["patterns"] = []
        if with_patterns:
            try:
                row["patterns"] = _detect_patterns(bars)
                row["_evidence"]["patterns"] = True
            except Exception as e:
                miss.append(_format_error(code, "PARSING", f"形态识别 {type(e).__name__}: {e}"))
                row["_evidence"]["patterns"] = False

        row["flow"] = None
        if with_flow:
            try:
                from ._helpers import flow_summary
                fs = flow_summary(code)
                row["flow"] = fs
                if not fs.get("ok"):
                    miss.append(_format_error(code, "INSUFFICIENT_DATA", f"资金流缺失:{fs.get('reason')}"))
                row["_evidence"]["flow"] = bool(fs.get("ok"))
            except Exception as e:
                miss.append(_format_error(code, "API", f"资金流异常 {type(e).__name__}: {e}"))
                row["_evidence"]["flow"] = False

        # 分时（同刻）大盘校准：目标日 T 前 vs 前 5 个交易日同一时刻，个股与大盘同源
        # （见 same_time_batch）。日线口径的 vr_rel/flow_rel 在盘中等于拿昨天收盘的
        # 全天数据校今天的盘中，越早越失真，故 deep 另给一份分时口径。
        row["intraday"] = st_map.get(code) if st_on else None
        if row["intraday"]:
            row["_evidence"]["intraday"] = True
        # 分时形态（与日线 regime 并行，供相互印证）
        row["shape"] = shape_map.get(code)

        row["mtf"] = None
        if with_mtf:
            try:
                mtf = _multitimeframe(code)
                row["mtf"] = mtf
                miss.extend(_format_error(code, "INSUFFICIENT_DATA", f"多周期:{m}")
                            for m in (mtf.get("missing") or []))
            except Exception as e:
                miss.append(_format_error(code, "DATA_SOURCE", f"多周期异常 {type(e).__name__}: {e}"))

        row["_bars"] = bars
        return row

    items = [{"code": c, "name": name_map.get(c, "")} for c in code_list]

    # 逐票取证据：K线/资金流都是 IO，串行会把 8 只票拖到十几秒
    from ._helpers import _FETCH_TIMEOUT_S
    raw: list = []
    done: set = set()
    futs: dict = {}
    # C7（假超时）：这里**不能**用 `with ThreadPoolExecutor(...)` —— 退出 __exit__
    # 等价于 shutdown(wait=True)，会一直阻塞到挂死线程结束，于是 as_completed 的
    # timeout 形同虚设（外部源挂起时调用线程照样被钉死，_FETCH_TIMEOUT_S 失效）。
    # 改显式 shutdown(wait=False, cancel_futures=True)：超时立即返回，未开始的任务
    # 取消，仍在跑的线程不再等待（挂起源由其自身超时收尾）。
    ex = ThreadPoolExecutor(max_workers=min(_DEEP_WORKERS, len(items)))
    try:
        futs = {ex.submit(_one, it): str(it.get("code") or "") for it in items}
        for fut in as_completed(futs, timeout=max(30.0, _FETCH_TIMEOUT_S * 2)):
            done.add(fut)
            _code = futs[fut]
            try:
                r = fut.result()
                if r is not None:
                    raw.append(r)
                else:
                    errors.append({"code": _code, "error": "分析返回 None（多为数据不足）"})
            except Exception as e:
                errors.append({"code": _code, "error": f"{type(e).__name__}: {e}"})
    except Exception as e:  # 线程池超时 / 崩溃：已入场的结果照用，缺席的必须留痕
        missing.append(f"并发分析中断: {type(e).__name__}: {e}")
    else:
        for fut, _code in futs.items():
            if fut not in done:
                errors.append({"code": _code, "error": "未在时限内返回（多为外部源挂起）"})
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    if len(raw) < len(items):
        missing.append(f"{len(items) - len(raw)} 只票未在时限内完成")
    if st_on:
        _no_st = sum(1 for r in raw if not r.get("intraday"))
        if _no_st:
            missing.append(f"{_no_st} 只无分时校准（停牌/新股/当日无 tick，按全天口径读）")

    order = {c: k for k, c in enumerate(code_list)}
    raw.sort(key=lambda r: order.get(str(r.get("code")), 999))

    # 实时覆盖层（2026-10-14）：本地日线盘后可能未刷当日 bar，tech 的涨跌停/收盘
    # 会与真值打架（实测 600408 bar +4.53% 非涨停 vs 实时 +10.03% 封板）。历史指标
    # 仍用 bar，可执行性字段以 rt 为准；缺 rt 不阻断。
    from ._helpers import fetch_rt_map, apply_rt_overlay
    rt_map = fetch_rt_map(code_list)
    if not rt_map:
        missing.append("实时行情缺失（tech 为日线口径，涨跌停/收盘可能滞后）")
    from ._helpers import seal_summary, pump_dump_risk, zt_index
    zt_map = zt_index()          # 封板票开板次数/封单额来源；空则按「未知」降级
    _sealed_need_zt = 0
    for r in raw:
        _rt = rt_map.get(str(r.get("code") or ""))
        apply_rt_overlay(r, _rt, code=str(r.get("code") or ""), name=str(r.get("name") or ""))
        if _rt is None and r.get("tech"):
            r.setdefault("missing", []).append("实时行情缺失")
        # 封板结构（2026-10-30）：只给事实与硬标签，不打分——「买不买得到」在盘后
        # 不是决策问题（次日按涨停价挂单即可），故不做可买性维度。
        _sealed = (r.get("rt") or {}).get("limit_up")
        _zt_row = zt_map.get(str(r.get("code") or ""))
        if _sealed and _zt_row is None:
            _sealed_need_zt += 1
        r["seal"] = seal_summary(
            sealed=_sealed,
            zt_streak=(r.get("tech") or {}).get("zt_streak") or 0,
            zt_row=_zt_row,
            rt=r.get("rt"))
        # 拉高出货线索（2026-10-30 缺陷②）：rt 到手后判冲高回落才准，单独成键
        # 不混进 rt_risks（那是可执行性风险），由 LLM 自行定夺。
        try:
            r["flow_risks"] = pump_dump_risk(r.get("flow") or {},
                                            tech=r.get("tech"), rt=r.get("rt"))
        except Exception as e:
            r["flow_risks"] = []
            missing.append(f"拉高出货识别:{type(e).__name__}: {e}")
    if _sealed_need_zt:
        missing.append(f"涨停池缺 {_sealed_need_zt} 只封板票（封板结构只有标签，开板/封单未知）")

    # 支撑/压力位强度 + 操作空间评估（2026-11-27 用户改进）：进表前空间/强度判据，
    # 由满卡客观字段（tech.support/resists/anchor/amp_avg5/现价）计算，供 LLM 判定
    # 「进表前空间是否合理、压力/支撑位强度是否够」；阈值 env QD_SCREENER_SPACE_MIN_PCT
    # （默认 3.0）。字段名在 SKILL.md 进表规则中引用。
    from ._helpers import assess_position_space
    for r in raw:
        tech = r.get("tech") or {}
        support = tech.get("support") or {}
        anchor = support.get("anchor") or {}
        anchor_ev = (support.get("anchor_evidence") or {}) \
            if isinstance(support.get("anchor_evidence"), dict) else {}
        _pa = assess_position_space(
            anchor=anchor, sup=support, res=support.get("resists"),
            price=(r.get("rt") or {}).get("price"),
            amp_avg5=tech.get("amp_avg5"), anchor_evidence=anchor_ev)
        r["position_assess"] = _pa
        # 赔率三件套（2026-11-29）：space_ok 只量「买点→止损」的下方空间。
        # ★ 上行必须用**远端**压力：resists 由近到远 ≤2 档，取 [0] 时几乎都在现价上方
        #   2~5%，而止损宽 5~8%，rr 结构性 <1 —— 6 天回放 53 张满卡因此 100% 被拒。
        #   下行用 position_assess 的 operating_space_pct（现价→支撑外侧），同一口径。
        # 零新增取数；写在满卡上，rank 行直接复制（单一真源）。
        _px = _num_or_none((r.get("rt") or {}).get("price"))
        _amp = _num_or_none(tech.get("amp_avg5"))
        _res_list = support.get("resists") or []
        _res_px = _num_or_none((_res_list[-1] or {}).get("px")) if _res_list else None
        _down = _num_or_none(_pa.get("operating_space_pct"))
        _up = round((_res_px / _px - 1) * 100, 1) if (_px and _res_px) else None
        _smax = round(min(_amp, 8.0), 1) if _amp else None
        # 下行空间过小时赔率会被除爆（实测 0.1% → rr=37），这种 rr 没有意义，判为无法评估
        _rr = round(_up / _down, 2) if (_up is not None and _down and _down >= 1.0) else None
        r["up_space_pct"] = _up
        r["stop_max_pct"] = _smax
        r["rr"] = _rr
        # 进表闸（2026-11-29 用户裁定）：空间与赔率是同一件事的两个侧面，**二选一**：
        #   · 有空间：op_pct ≥5%（原 space_ok）；
        #   · 或有赔率：rr ≥1.5 且 op_pct ≥2%（2% 下限防止 0.x% 的假赔率）。
        # 两个闸同时要求会把「贴着支撑启动、远端压力很远」的强势股系统性误杀
        # （11-05 回放 9 只里 8 只 op_pct<5，但 5 只 rr≥1.5）。
        _gate_ok = bool(_pa.get("space_ok")) or (
            _rr is not None and _rr >= 1.5 and bool(_down) and _down >= 2.0)
        r["gate_ok"] = _gate_ok

    for r in raw:
        r.pop("_bars", None)
        r.pop("_pred", None)
        pred_ok = bool(r.get("has_pred"))
        r.pop("has_pred", None)
        # confidence = 证据完整度（这一维的数据有没有拿到），不是模型对判断的把握
        ev = dict(r.pop("_evidence", {}) or {})
        ev["prediction"] = pred_ok
        # 维度按开关计数：with_flow=False 时 flow 不该拉低证据完整度
        dims = ["tech", "prediction"]
        if with_patterns:
            dims.append("patterns")
        if with_flow:
            dims.append("flow")
        have = [k for k in dims if ev.get(k)]
        r["confidence"] = round(len(have) / len(dims), 2)
        r["evidence_dims"] = have
        _tech = r.get("tech") or {}
        _bits = []
        if r.get("patterns"):
            _bits.append("形态:" + "、".join(p["pattern"] for p in r["patterns"]))
        if isinstance(_tech, dict) and _tech:
            _bits.append(
                f"收盘价位于20日区间{_tech.get('pos_in_20d_pct')}%、"
                f"距MA20 {_tech.get('dist_ma20_pct')}%、量比{_tech.get('vol_ratio')}、"
                f"RSI{_tech.get('rsi14')}"
            )
        _rt = r.get("rt") or {}
        if _rt.get("price") is not None:
            _rt_chg = _rt.get("change_pct")
            _bits.append(
                f"实时{_rt.get('price')}"
                + (f"（{_rt_chg:+.2f}%）" if _rt_chg is not None else "")
                + ("·涨停封板" if _rt.get("limit_up") else "")
                + ("·跌停封死" if _rt.get("limit_down") else "")
            )
        if _rt.get("buyable") is False:
            _bits.append("不可买（封板）")
        if r.get("stale_bar"):
            _bits.append("⚠日线滞后，收盘/涨跌停以实时为准")
        r["signal"] = "；".join(_bits) or "无形态与技术信号"

    report = build_report(raw, selected_codes=code_list)
    analyzed = []
    if hasattr(report, "output_data") and report.output_data:
        analyzed = report.output_data.get("analyzed", [])
    for a in analyzed:
        a.pop("_bars", None)
    analyzed = sorted(analyzed, key=lambda c: _delivery_key(
        c, sealed_last=(strategy != "post_market")))

    # 2026-10-30 双档交付：analyzed_rank 覆盖全部票（横向可比），满卡按预算截断
    rank = [_rank_row(a) for a in analyzed]
    analyzed = [_slim_card(a) for a in analyzed]
    head = {
        # report_guide 放最前：skill_run 预览= json.dumps，键序即阅读序
        "report_guide": _REPORT_GUIDE,
        "score": report.score,
        "direction": report.direction,
        "confidence": report.confidence,
        "signal": report.signal,
        "strategy": strategy,
        "confidence_note": "confidence = 证据完整度（tech/patterns/flow/prediction 拿到几维），非模型自信度",
        "errors": errors,
        "missing": missing,
    }
    _b = _deep_budget() if budget is None else max(0, int(budget))

    def _pack(n: int) -> dict:
        h = dict(head)
        if n < len(analyzed):
            h["analyzed_note"] = (
                f"analyzed 只含前 {n} 只满卡（按交付预算裁剪），全部 "
                f"{len(analyzed)} 只的横向可比字段在 analyzed_rank；"
                "未交付的满卡证据不得猜测。")
        return {**h, "analyzed_rank": rank, "analyzed": analyzed[:n]}

    minimum = min(len(analyzed), max(0, int(min_cards)))
    keep_n = max(minimum, _full_card_quota(head, analyzed, rank, _b))
    while keep_n > minimum and _dumps_len(_pack(keep_n)) > _b:
        keep_n -= 1
    return SkillResult(_pack(keep_n))


def inspect_stock(code: str, deep: bool = False) -> dict:
    """单票定点深挖：把一只票的相关证据一次拉齐，用于交叉验证或推翻排序结论。

    默认拉用量价/位置/资金/题材/涨停史/模型分；deep=True 追加龙虎榜席位与板块排名（更慢）。

    参数:
        code: 6 位股票代码
        deep: 是否追加慢速源（龙虎榜席位、板块排名），默认 False

    返回:
        dict: code/name/strategy；quote=实时快照；tech=量价位置；
            flow=资金流（net_wan 为量价方向净额）；fund_hist=近 10 日逐日净额；theme=行业与概念标签；
            zt_history=近 8 日涨停记录；prediction=P(次日涨) 与模型内部量；
            risks=客观风险标记（不代表看空）；missing=数据缺口明细。
    """
    code = str(code or "").strip()
    if not code:
        return SkillResult({"error": "code 不能为空"})

    strategy = select_strategy()
    missing: list = []
    out: dict = {"code": code, "strategy": strategy, "missing": missing}

    def _task(name: str, fn):
        try:
            return name, fn()
        except Exception as e:
            missing.append(f"{name}: {type(e).__name__}: {e}")
            return name, None

    def _quote():
        from ...tools.finance.data_tools import get_realtime_quote
        return get_realtime_quote(code)

    def _bars():
        return fetch_kline(code, days=60)

    def _flow():
        from ._helpers import flow_summary
        return flow_summary(code)

    def _fund_hist():
        from ...tools.finance.fund_flow_tools import get_fund_flow
        return get_fund_flow(scope="stock_daily", codes=code, days=10)

    def _theme():
        from ...tools.finance.sector_analysis_tools import get_stock_sector_info
        return get_stock_sector_info(code)

    def _zt():
        from .common import fetch_recent_zt_pools
        pools = fetch_recent_zt_pools(8)
        hist = []
        for d, pool in sorted(pools.items(), reverse=True):
            for s in pool or []:
                if str(s.get("stock_code", "")) == code:
                    hist.append({
                        "date": d,
                        "continuous_days": s.get("continuous_zt_days"),
                        "reason": s.get("reason", ""),
                    })
        return hist

    def _dragon():
        from ...tools.finance.dragon_tools import get_dragon_tiger
        return get_dragon_tiger(codes=code, detail=True)

    def _boards():
        from ...tools.finance.sector_analysis_tools import get_sector_board
        return get_sector_board(view="ranking", top_n=30)

    def _same_t():
        from ._helpers import same_time_stats
        return same_time_stats(code)

    tasks = [_quote, _bars, _flow, _theme, _zt, _same_t]
    if deep:
        tasks += [_dragon, _fund_hist, _boards]

    results = {}
    fut_names = {}
    ex = ThreadPoolExecutor(max_workers=max(1, len(tasks)))   # 同 C7：不用 with
    try:
        fut_names = {ex.submit(_task, fn.__name__.lstrip("_"), fn): fn.__name__.lstrip("_")
                     for fn in tasks}
        for fut in as_completed(fut_names, timeout=_INSPECT_DEADLINE_S):
            name, val = fut.result()
            results[name] = val
    except Exception as e:
        missing.append(f"并发取数: {type(e).__name__}: {e}")
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    # 超时未返回的源必须留痕 —— 否则 LLM 会把「拿不到」误读成「没有」
    for fut, name in fut_names.items():
        if name not in results:
            missing.append(f"{name}: 超时>{_INSPECT_DEADLINE_S}s 未返回")

    quote = results.get("quote") or {}
    qdata = (quote.get("data") or {}) if isinstance(quote, dict) else {}
    if isinstance(qdata, dict):
        qdata = qdata.get(code) or (list(qdata.values())[0] if qdata else {})
    out["name"] = (qdata or {}).get("name") or ""

    bars = results.get("bars") or []
    ts = tech_summary(bars, code, out["name"])
    if ts.get("ok"):
        out["tech"] = {k: v for k, v in ts.items() if k != "ok"}
        out["prediction"] = predict_one(code, bars, _mood_regime(_safe_market()))
    else:
        missing.append(f"tech: {ts.get('reason')}")
        out["prediction"] = {"ok": False, "reason": "日线不足，无法预测"}

    # 三对账修正（2026-09-30）：get_realtime_quote 行情dict 的真实键是
    # last/changePercent/volume（见工具 Returns 契约）——旧读 price/change_pct 等
    # 幻觉键，除价格有 K 线兜底外其余恒 None。保留旧键兜底以防源字段漂移。
    _p = ((qdata or {}).get("last") or (qdata or {}).get("price")
          or (bars[-1]["close"] if bars else None))
    out["quote"] = {
        "price": round(float(_p), 2) if _p else None,
        "change_pct": (qdata or {}).get("changePercent", (qdata or {}).get("change_pct")),
        "turnover_pct": (qdata or {}).get("turnover_rate") or (qdata or {}).get("turnover_pct"),
        "amount": (qdata or {}).get("amount"),
        "volume": (qdata or {}).get("volume"),
        "volume_ratio": (qdata or {}).get("volume_ratio"),
    }
    out["flow"] = results.get("flow")
    st = results.get("same_t")
    out["same_t"] = st if isinstance(st, dict) and st.get("ok") else None
    if isinstance(st, dict) and not st.get("ok"):
        missing.append(f"同时刻比对: {st.get('reason')}")
    if deep:
        out["fund_hist"] = results.get("fund_hist")
        out["dragon"] = results.get("dragon")
        out["boards"] = results.get("boards")

    theme = results.get("theme") or {}
    tdata = (theme.get("data") or {}).get(code, {}) if isinstance(theme, dict) else {}
    out["theme"] = {
        "industry": tdata.get("industry"),
        "boards": [b.get("name") for b in (tdata.get("boards") or [])][:6],
        "concept_tags": (tdata.get("concept_tags") or [])[:8],
    }
    out["zt_history"] = results.get("zt") or []

    # 客观风险标记（事实罗列，不是买卖建议）
    risks = []
    tech = out.get("tech") or {}
    if tech.get("is_20d_high"):
        risks.append("处于20日最高位（追高风险）")
    if (tech.get("rsi14") or 0) >= 75:
        risks.append(f"RSI{tech['rsi14']} 超买")
    if (tech.get("dist_ma20_pct") or 0) >= 15:
        risks.append(f"离MA20已有 {tech['dist_ma20_pct']}%（乖离偏大）")
    if (tech.get("zt_streak") or 0) >= 2:
        risks.append(f"{tech['zt_streak']}连板（次日分歧概率高）")
    if (tech.get("vol_ratio") or 0) >= 4:
        risks.append(f"量比{tech['vol_ratio']}异常放大（注意出货）")
    if isinstance(out.get("flow"), dict) and out["flow"].get("ok") and (out["flow"].get("net_wan") or 0) < 0:
        risks.append(f"当日量价净流出{abs(out['flow']['net_wan'])}万（派生口径，非主力）")
    # 多日资金总体（2026-10-30 缺陷①）：连续净流出比单日净流出更值得警惕
    _rec = (out.get("flow") or {}).get("recent") or {}
    if _rec.get("ok") and (_rec.get("streak_dir") == "outflow") and (_rec.get("streak_days") or 0) >= 3:
        risks.append(f"资金连续{_rec['streak_days']}日净流出（趋势未转向）")
    try:
        from ._helpers import pump_dump_risk
        risks.extend(pump_dump_risk(out.get("flow") or {}, tech=tech))
    except Exception:
        pass
    if tech.get("limit_up"):
        risks.append("当日涨停封板（次日竞价溢价已 price in，需防冲高回落）")
    out["risks"] = risks

    if not out["name"]:
        missing.append("名称解析失败（不影响数值分析）")
    return SkillResult(out)


def _safe_market() -> dict:
    """内部用：拿市场状态（失败返回空 dict，不抛）。市场状态只是预测的上下文标签，缺了不致命。"""
    try:
        return _market_state() or {}
    except Exception:
        return {}


def _delivery_sizes(out: dict) -> tuple:
    """Measure the preview and the observation produced by the existing runner."""
    from ...scripts.skill_run import _preview_limit
    from ...tools._base import ToolResult

    preview = json.dumps(out, ensure_ascii=False, default=str)
    preview_limit = _preview_limit()
    limit = int(os.getenv("QD_MAX_OBSERVATION_CHARS", "45000"))
    job = os.getenv("QD_SKILL_JOB_DIR", "")
    if job:
        full_path = str(Path(job) / "result.json")
    else:
        full_path = str(Path(__file__).resolve().parents[4] / "tmp" / "skill_output"
                        / "00000000_000000_market-screener.json")
    envelope = {
        "ok": True, "name": "market-screener", "fn": "run",
        "next_action": "直接写结论；禁止 read/grep full_path、activate_tools、bash/python 重算",
        "result": preview, "full_path": full_path,
        "elapsed_s": 999999999999999.0, "job_dir": job,
    }
    return len(preview), preview_limit, len(ToolResult.from_raw(envelope).to_str()), limit


def _delivery_fits(out: dict) -> bool:
    preview_size, preview_limit, observation_size, observation_limit = _delivery_sizes(out)
    return (preview_size <= preview_limit
            and (observation_limit <= 0 or observation_size <= observation_limit))


def _compact_delivery(out: dict, min_cards: int = 0) -> dict:
    """Preserve the complete ranking and required cards within the delivery budget."""
    cards = out.get("analyzed")
    if min_cards > 0 and (not isinstance(cards, list) or len(cards) < min_cards):
        raise RuntimeError(f"选股结果缺少满卡，要求至少 {min_cards} 张；不得推荐或加入自选。")
    if _delivery_fits(out):
        return out
    notes = []

    def note(message: str) -> None:
        notes.append(message)
        out["delivery_note"] = "；".join(notes) + "。缺失的证据和解释不得猜测。"

    if isinstance(cards, list) and len(cards) > min_cards:
        original_count = len(cards)
        notes.append("")
        while len(cards) > min_cards:
            cards.pop()
            removed = original_count - len(cards)
            notes[-1] = f"省略{removed}张满卡"
            out["analyzed_note"] = f"交付预算只容纳{len(cards)}张满卡；缺失证据不得猜测。"
            out["delivery_note"] = "；".join(notes) + "。缺失的证据和解释不得猜测。"
            if _delivery_fits(out):
                return out

    boards = out.get("boards")
    if isinstance(boards, dict) and isinstance(boards.get("picked"), list):
        picked_boards = boards["picked"]
        if all(isinstance(board, dict) for board in picked_boards):
            duplicates = [
                tier for tier in ("main", "reserve")
                if isinstance(boards.get(tier), list)
                and json.dumps(boards[tier], ensure_ascii=False, default=str)
                == json.dumps([board for board in picked_boards if board.get("tier") == tier],
                              ensure_ascii=False, default=str)
            ]
            for tier in duplicates:
                del boards[tier]
            if duplicates:
                note("重复的板块分组已省略，按picked的tier读取")
                if _delivery_fits(out):
                    return out

    removed_monitor = False
    for key in ("analyzed_rank", "picked_detail", "limit_up_ref"):
        for row in out.get(key) or []:
            if isinstance(row, dict) and "monitor" in row:
                del row["monitor"]
                removed_monitor = True
    if removed_monitor:
        note("省略回测监控提示")
        if _delivery_fits(out):
            return out

    if isinstance(boards, dict) and boards.get("picked"):
        omitted = [key for key in ("industry", "concept") if key in boards]
        for key in omitted:
            del boards[key]
        if omitted:
            note("省略未合并板块明细，保留入选板块")
            if _delivery_fits(out):
                return out

    flow_fields = ("net5d_wan", "net20d_wan", "ratio5d_pct", "streak_dir",
                   "streak_days", "sign_5d", "flow_data_day", "flow_last_day_wan",
                   "flow_today_wan", "flow_risks", "flow_rel", "flow_rel_st")
    omitted_empty_flow = False
    for row in out.get("analyzed_rank") or []:
        if isinstance(row, dict):
            for key in flow_fields:
                if key in row and row[key] is None:
                    del row[key]
                    omitted_empty_flow = True
    if omitted_empty_flow:
        note("省略空资金字段，缺字段表示未知，不是零")
        if _delivery_fits(out):
            return out

    details = out.get("picked_detail")
    if isinstance(details, list):
        targets = {str(row.get("code")): row for key in ("analyzed_rank", "limit_up_ref")
                   for row in out.get(key) or [] if isinstance(row, dict) and row.get("code")}
        remaining = []
        moved = False
        for detail in details:
            target = targets.get(str(detail.get("code"))) if isinstance(detail, dict) else None
            if target is None or any(
                key in target and target[key] != value
                for key, value in detail.items() if value is not None
            ):
                remaining.append(detail)
                continue
            target.update({key: value for key, value in detail.items()
                           if value is not None and key not in target})
            moved = True
        if moved:
            out["picked_detail"] = remaining
            note("部分选人明细合并到对应候选和涨停参考，其余保留")
            if _delivery_fits(out):
                return out

    guide = dict(out.get("report_guide") or {})
    optional_guides = ("monitor", "fund_micro", "regime", "intraday_shape",
                       "cross", "seal", "location")
    omitted_guides = [key for key in optional_guides if key in guide]
    for key in omitted_guides:
        del guide[key]
    if omitted_guides:
        guide["fields"] = (
            "analyzed_rank 是全部候选；价位、资金和量能直接按字段读取。"
            "sup/res 是现价两侧最近关键位置；buyable=unknown 表示未知。"
            "flow_data_day 是最近资金日线数据的对应日期，flow_today_wan 是当日净额，不能混作同一时点；"
            "sign_5d 的 + 包含零。关键证据缺失或冲突时须说明，不得猜测。"
        )
        out["report_guide"] = guide
        note("省略部分历史经验及形态说明")
        if _delivery_fits(out):
            return out

    omitted_reasons = False
    for row in out.get("analyzed_rank") or []:
        if isinstance(row, dict) and "reason" in row:
            del row["reason"]
            omitted_reasons = True
    if omitted_reasons:
        note("省略选人原因文本，保留打标和客观字段")
        if _delivery_fits(out):
            return out

    # gaps 是读法加速器不是事实（缺键本身仍可见，缺列=坏证据的读法不受影响），
    # 预算不够时最后丢它，保候选完整交付优先。
    dropped_gaps = False
    for row in out.get("analyzed_rank") or []:
        if isinstance(row, dict) and row.pop("gaps", None) is not None:
            dropped_gaps = True
    if dropped_gaps:
        note("省略缺列打标，缺键读法不变")
        if _delivery_fits(out):
            return out

    rank = out.get("analyzed_rank")
    if isinstance(rank, list) and rank and all(isinstance(row, dict) for row in rank):
        counts = Counter(key for row in rank for key in row)
        used = set(counts)
        aliases = {}
        index = 0
        alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        for key in sorted(counts, key=lambda k: (-counts[k] * len(k), k)):
            if key in ("code", "name") or counts[key] < 2:
                continue
            alias = alphabet[index] if index < len(alphabet) else f"@{index - len(alphabet)}"
            while alias in used:
                index += 1
                alias = alphabet[index] if index < len(alphabet) else f"@{index - len(alphabet)}"
            if len(alias) >= len(key):
                continue
            aliases[key] = alias
            used.add(alias)
            index += 1
        if aliases:
            out["analyzed_rank"] = [
                {aliases.get(key, key): value for key, value in row.items()}
                for row in rank
            ]
            out["analyzed_rank_keymap"] = {alias: key for key, alias in aliases.items()}
            note("候选行短键按analyzed_rank_keymap还原字段名，未列出的键不变，值和缺失语义不变")
            if _delivery_fits(out):
                return out

    preview_size, preview_limit, observation_size, observation_limit = _delivery_sizes(out)
    raise RuntimeError(
        "选股结果超过观察值预算，无法完整交付全部候选"
        f"及至少 {min_cards} 张满卡；不得推荐或加入自选，请调整范围后重试。"
        f"预览字符={preview_size}/{preview_limit}，观察值字符={observation_size}/{observation_limit}，"
        f"候选数={len(out.get('analyzed_rank') or [])}。"
    )


# 强信号判定的形态词表（满卡 patterns 命名，与 SKILL.md deliverability 表格一致）
_DELIV_STRONG_PATTERNS = ("平台突破", "底部启动", "均线支撑回踩", "放量突破")


def build_deliverability_note(analyzed: list) -> str:
    """deliverability_note 生成（纯函数，可单测）：位置 / 分时形态 / 强信号三维。

    三维与 SKILL.md「deliverability_note 生成逻辑」表格一一对应；不做主观评分，
    不输出“B级/买入”等主观结论。

    ★ 只读满卡（2026-11-27 去紧凑 rank）：价格/量比/分时/形态/封板结构/patterns
    全部在满卡，紧凑 rank 只是满卡字段的精简投影、缺 anchor_evidence 等子证据，
    不能作为分析输入（否则买点/承接/强信号判定会缺证据、失真）——因此本函数
    只接受满卡 `analyzed`，从满卡读 price/hi20/vr_rel/shape/patterns/seal。
    ★ patterns 与 seal(dict) 只存在于满卡 analyzed；无满卡的票按「证据未交付」处理，
      不编造「未命中」（缺证据=坏证据）。
    ★ 分时维度用英文标签（shape 的真实取值，见 _helpers.intraday_shape，与 cross
      同一套强弱分类）：旧实现匹配中文「冲高回落/跌破」恒不命中，分时维度同样
      恒输出「中性」（2026-11-25 审查修复）。
    """
    card_map = {str(a.get("code") or ""): a
                for a in (analyzed or []) if isinstance(a, dict)}
    dn: list = []
    for a in analyzed or []:
        if not isinstance(a, dict):
            continue
        c = str(a.get("code") or "")
        card = card_map.get(c) or a
        rt = card.get("rt") or {}
        tech = card.get("tech") or {}
        shape_block = card.get("shape") or {}
        price = _num_or_none(rt.get("price"))
        hi20 = _num_or_none(tech.get("hi20"))
        vr_rel = _num_or_none(tech.get("vr_rel"))
        shape = shape_block.get("shape") or ""
        patterns = card.get("patterns") or []
        seal_obj = card.get("seal") or {}
        if isinstance(seal_obj, dict):
            seal_tag = seal_obj.get("tag") or "none"
        elif seal_obj:
            seal_tag = str(seal_obj)
        else:
            seal_tag = "none"
        nts = []
        # 位置：距 20 日高点
        if price is not None and hi20 is not None and hi20 > 0:
            dist_pct = round((price - hi20) / hi20 * 100, 2)
            if dist_pct <= -3.0:
                nts.append(f"位置清洁（距20日高点 {dist_pct}%<=-3%）")
            else:
                nts.append(f"位置偏高（距20日高点 {dist_pct}%>-3%）")
        else:
            nts.append("位置数据不足")
        # 分时形态（英文标签，weak/strong 分类与 cross_verdict 同源）
        if shape in _CROSS_WEAK_SHAPES:
            nts.append(f"分时走势偏弱（{shape}）")
        elif shape in _CROSS_STRONG_SHAPES:
            nts.append(f"分时走势偏强（{shape}）")
        else:
            nts.append("分时走势中性")
        # 强信号：patterns + seal.tag + vr_rel（证据来自满卡）
        if not card:
            nts.append("形态/封板证据未交付（无满卡，不判强信号）")
        else:
            pnames = [str(p.get("pattern") or "") for p in patterns if isinstance(p, dict)]
            strong = any(k in ",".join(pnames) for k in _DELIV_STRONG_PATTERNS)
            if strong and seal_tag in ("one_word", "open0") and (vr_rel or 0) >= 2.0:
                nts.append("强信号命中（平台突破/底部启动/均线支撑回踩/放量突破 + 封板结构清洁 + 放量）")
            elif strong:
                nts.append("形态信号存在（未达强信号阈值：需封板结构 one_word/open0 且 vr_rel>=2）")
            else:
                nts.append("未命中强信号形态")
        dn.append(f"{c}: {'；'.join(nts)}")
    return " | ".join(dn) if dn else "无可分析候选"


# ── 证据快照落盘（P2 可复测基建，2026-11-26）─────────────────────────────
# 目标：证据层已两口径定格（盘后资金=kline_1m、涨停集合=曾触板池），重放对拍
# 还需要**当时的完整交付**做 diff。rank/满卡/funnel/market 全量落 JSON：
#   · {day}_{HHMMSS}_market-screener.json  时间戳快照（保留最近 _SNAPSHOT_KEEP 份）
#   · latest_market-screener.json          固定名，供重放工具取最新
# 交付给 LLM 的载荷（out 本体）不动；落盘失败只告警不阻断主流程。
_SNAPSHOT_DIR = Path(__file__).resolve().parents[4] / "tmp" / "skill_output"
_SNAPSHOT_KEEP = 30
# 第二轮回填 L3 上下文：从当日第一轮证据快照的 `coarse_audit.picked_detail` 读取
# （run() 先落盘再 pop 审计块）。只回填选人层事实，不重跑 L1/L2、不额外取数。
_L3_CTX_FILES = 5
_L3_CTX_KEYS = ("code", "name", "board", "track", "tier", "kind", "reason", "flags",
                "dup_n", "board_rank", "t_first", "flow_valid", "circ_mv",
                "turn_pct", "turn_cov_5d", "tier_ctx",
                "vwap_dist_pct", "above_vwap", "is_leader")


def _dump_evidence_snapshot(result, codes: list = None) -> None:
    """run() 交付快照落盘：day/as_of/round 元信息 + 完整交付载荷。

    含 report_guide（同轮重复文本）换取「与交付完全一致」的 diff 基准，
    单份 ~40KB 可接受。清理：按文件修改时间保留最近 _SNAPSHOT_KEEP 份
    （latest 固定名不计入、不清理）。

    ★ 不能按文件名排序清理：目录里并存 `YYYYMMDD_HHMMSS`（旧）与
      `YYYY-MM-DD_HHMMSS`（新）两种格式，Python 的序数排序会让 `-`(0x2D)
      排在数字之前 —— 新格式快照永远被当成「最旧」，刚写出的那份会在同一次
      调用里自我删除（实测回放 6 天全部被删，第二轮 _load_l3_context 取不到
      第一轮快照）。按 mtime 才是「最近」的真实语义。
    """
    try:
        if not isinstance(result, dict):
            return
        _SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        meta = {
            "snapshot_version": 1,
            "day": (result.get("funnel") or {}).get("day") or now.strftime("%Y-%m-%d"),
            "as_of": (result.get("selection_snapshot") or {}).get("as_of"),
            "run_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "round": "fine" if codes else "coarse",
            "codes": ",".join(str(c) for c in (codes or [])) or None,
            "pipeline": (result.get("funnel") or {}).get("pipeline"),
        }
        text = json.dumps({"meta": meta, "deliver": result},
                          ensure_ascii=False, default=str)
        ts_path = _SNAPSHOT_DIR / f"{meta['day']}_{now.strftime('%H%M%S')}_market-screener.json"
        ts_path.write_text(text, encoding="utf-8")
        latest = _SNAPSHOT_DIR / "latest_market-screener.json"
        latest.write_text(text, encoding="utf-8")
        snaps = sorted((p for p in _SNAPSHOT_DIR.glob("*_market-screener.json")
                        if p.name != latest.name),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        for old in snaps[_SNAPSHOT_KEEP:]:
            old.unlink(missing_ok=True)
        logger.info("[MktScreen] 证据快照已落盘: %s", ts_path.name)
    except Exception as e:
        logger.warning("[MktScreen] 证据快照落盘失败（不阻断主流程）: %s", e)


def _parse_codes(codes: str) -> list:
    """从自由文本里抓 6 位代码，去重保序；空输入返回空表。"""
    out = []
    for m in re.findall(r"\d{6}", codes or ""):
        if m not in out:
            out.append(m)
    return out


def _load_l3_context(codes: list, day: str,
                     max_files: int = _L3_CTX_FILES) -> tuple:
    """第二轮回填第一轮 L3 选人上下文（不重跑 L1/L2、不额外取数）。

    数据源：当日第一轮证据快照 `{day}_*_market-screener.json` 的
    `deliver.coarse_audit.picked_detail`（`run()` 在 pop 审计块**之前**落盘）。
    在最近 `max_files` 份快照里取「覆盖请求代码最多」的一份，返回
    `({code: 投影行}, meta)`；找不到返回 `({}, None)`。

    并发说明：同日多用户时各快照的 L3 事实同源（按日一致），取覆盖最多者；
    时间敏感字段（`vwap_dist_pct`/`flags`）保留第一轮 as_of 口径，
    `meta["as_of"]` 随交付给出，供判定时标注时效。
    """
    want = {str(c).strip() for c in (codes or []) if str(c).strip()}
    if not want or not day:
        return {}, None
    try:
        files = sorted(_SNAPSHOT_DIR.glob(f"{day}_*_market-screener.json"),
                       key=lambda p: p.stat().st_mtime, reverse=True)[:max_files]
    except Exception as e:
        logger.warning("[MktScreen] L3 上下文快照枚举失败: %s", e)
        return {}, None
    best: dict = {}
    best_hit, best_meta = -1, None
    for f in files:
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        meta = doc.get("meta") or {}
        if meta.get("round") != "coarse":
            continue
        rows = ((doc.get("deliver") or {}).get("coarse_audit") or {}).get("picked_detail") or []
        ctx = {}
        for x in rows:
            if not isinstance(x, dict):
                continue
            c = str(x.get("code") or "")
            if c in want:
                ctx[c] = {k: x.get(k) for k in _L3_CTX_KEYS if x.get(k) is not None}
        if len(ctx) > best_hit:
            best, best_hit, best_meta = ctx, len(ctx), meta
    if best:
        logger.info("[MktScreen] 第二轮回填 L3 上下文 %d/%d（快照 as_of=%s）",
                    len(best), len(want), (best_meta or {}).get("as_of"))
    return best, best_meta


def _fine_narrow(codes: list, as_of: str = None, day: str = None) -> list:
    """第二轮规则收窄：30~50 → ≤`_FINE_NARROW_MAX`（默认 30）。

    2026-11-29 两轮接线：第一轮由 LLM 按主线板块选人，第二轮**不重跑 L2 板块闸**
    （重复粗筛工作），只用一次 `snap_panel`（当日资金净占比）+ 一次 `kline_batch`
    （60 日位置）做机器排序：
        资金净占比降序 → 位置安全度（复用 _delivery_key）→ 可买性（涨停沉底）
    资金净占比 = 当日量价方向净额 ÷ 当日成交额；缺失按 0 中性。
    位置键与满卡交付序同一公式，避免两处口径漂移（贴近 20 日线 / 20 日偏低位 /
    近 5 日涨幅小者在前；盘中涨停沉底，盘后不沉底）。
    任一取数失败只降级为「原序截断」，不中断选股。
    """
    from app.data_sources import screen_query as _sq
    lst = [str(c).strip() for c in (codes or []) if str(c).strip()]
    if len(lst) <= _FINE_NARROW_MAX:
        return lst
    snap: dict = {}
    try:
        snap = (_sq.snap_panel(as_of=as_of, codes=lst, days=1, end_day=day,
                               with_net=True, with_last=True) or {}).get("rows") or {}
    except Exception as e:
        logger.warning("[MktScreen] 细筛收窄取资金失败，按原序截断: %s", e)
        return lst[:_FINE_NARROW_MAX]
    try:
        bars_map = (_sq.kline_batch(lst, days=60, as_of=day) or {}).get("codes") or {}
    except Exception as e:
        logger.warning("[MktScreen] 细筛收窄取日线失败，按原序截断: %s", e)
        return lst[:_FINE_NARROW_MAX]

    post = select_strategy() == "post_market"
    scored = []
    for code in lst:
        rec = (snap.get(code) or {}).get(str(day or "")) or {}
        net, amt = rec.get("net"), rec.get("amt")
        fund = (float(net) / float(amt) * 100
                if (amt is not None and net is not None and float(amt) > 0) else None)
        bars = bars_map.get(code) or []
        closes = [float(b["close"]) for b in bars if b.get("close")]
        tech: dict = {}
        rt: dict = {}
        if len(closes) >= 6:
            px = closes[-1]
            win = closes[-20:]
            hi20, lo20 = max(win), min(win)
            ma20 = sum(win) / len(win)
            tech = {
                "dist_ma20_pct": (px / ma20 - 1) * 100 if ma20 else None,
                "pos_in_20d_pct": ((px - lo20) / (hi20 - lo20) * 100
                                   if hi20 > lo20 else None),
                "ret_5d_pct": (px / closes[-6] - 1) * 100 if closes[-6] else None,
            }
            lim = get_limit_pct(code, "")
            rt = {"limit_up": px >= closes[-2] * (1 + lim / 100.0) * 0.999}
        card = {"tech": tech, "rt": rt}
        scored.append((-(fund if fund is not None else 0.0),
                       _delivery_key(card, sealed_last=not post), code))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [c for _, _, c in scored][:_FINE_NARROW_MAX]


def _run_fine(codes: list, t0: float, ms: dict, run_started_at: str = ""):
    """第二轮（细筛）入口（2026-11-29 两轮接线）：规则收窄 → 多轮 deep → 只交满卡。

    输入是第一轮 LLM 挑出的 30~50 只（也接受 30~200 只）。流程：
      ① 解析/去重/上限 _FINE_MAX_N；
      ② `_fine_narrow` 按「资金 → 位置 → 可买性」规则收窄到 ≤_FINE_NARROW_MAX（默认 30），
         **不重跑 L1/L2**（避免重复粗筛工作）；
      ③ 候选 ≤_FINE_CARD_CAP → 单轮 deep；> → 多轮循环（每轮 ≤25 只、每轮 ≤10 张满卡、
         全程总满卡 ≤_MAX_FINE_CARDS），只交满卡、无紧凑 rank，载荷有界。

    market/mood_regime 必须随行交付（2026-11-25 审查修复）：report_guide 的
    entry_exit①「先定姿态（读 market 的两档情绪）」与 market 条「market 已在
    本结果、不要再 get_market_overview」对第二轮同样生效。
    第二轮不重算漏斗打标（flags 属选人层），第一轮 rank 行的 flags 仍是有效
    护栏证据，判定时合并使用——flags_note 写进载荷本身。
    """
    from app.utils.trading_calendar import current_data_day
    lst = codes if isinstance(codes, (list, tuple)) else _parse_codes(codes)
    lst = list(dict.fromkeys(str(c).strip() for c in lst if str(c).strip()))[:_FINE_MAX_N]
    if not lst:
        return SkillResult({
            "ok": False, "pipeline": "fine", "codes": [],
            "error": "codes 为空：请把第一轮粗筛 analyzed_rank 中挑出的 30~50 只代码传入",
        })
    _d = str(current_data_day())[:10]
    _t_narrow = time.perf_counter()
    narrowed = _fine_narrow(lst, as_of=None, day=_d)
    ms["fine_narrow"] = ms.get("fine_narrow", 0) + _elapsed(_t_narrow)

    try:
        mkt = _market_state() or {}
    except Exception as e:
        logger.warning("[market-screener] fine 取大盘状态失败: %s", e)
        mkt = {}
    # ★ 2026-11-29 接线：第二轮回填第一轮 L3 上下文（board/board_rank/dup_n/
    #   turn_pct/tier_ctx/flags/is_leader/vwap），让 _deep_and_deliver 的合并
    #   真正生效——否则满卡只有深算字段，板块龙头身份与护栏证据断供。
    #   数据来自当日第一轮证据快照，不重跑 L1/L2、不新增取数。
    l3_ctx, l3_meta = _load_l3_context(narrowed, _d)
    l3_rows = [l3_ctx[c] for c in narrowed if c in l3_ctx]
    funnel = {"rounds": 2, "pipeline": "fine", "verdict": None,
              "pool_raw": len(lst), "baseline": len(narrowed), "deep_n": len(narrowed),
              "fine_input_n": len(lst), "fine_kept_n": len(narrowed),
              "l3_ctx_covered_n": len(l3_rows),
              "fine_narrow_max": _FINE_NARROW_MAX,
              "fine_keep": _FINE_KEEP, "short_of_limit": False}
    outer = {"market": mkt, "mood_regime": _mood_regime(mkt),
             "strategy": select_strategy(),
             "selection_snapshot": {"day": _d, "as_of": (l3_meta or {}).get("as_of")},
             # L3 上下文行只用于合并，_deep_and_deliver 合并后会清空，不进交付载荷。
             "picked_detail": l3_rows,
             "l3_context": {"source": "round1_snapshot" if l3_rows else "none",
                            "as_of": (l3_meta or {}).get("as_of"),
                            "covered_n": len(l3_rows), "requested_n": len(narrowed)},
             "flags_note": ("L3 上下文已从第一轮证据快照回填 {n}/{m} 只（as_of={a}）："
                            "flags/龙头/板块身份/换手/共识按第一轮口径合并；"
                            "未回填的票只有深算证据，不得猜测。").format(
                                n=len(l3_rows), m=len(narrowed),
                                a=(l3_meta or {}).get("as_of") or "未知")}
    if len(narrowed) <= _FINE_CARD_CAP:
        return _deep_and_deliver(narrowed, outer, funnel, t0, ms,
                                 card_floor=_FINE_KEEP)
    # 收窄后仍超过单轮上限（≤30 时可发生）：多轮循环，每轮只吃 ≤_FINE_CARD_CAP 只，
    # 全程交付受总预算硬顶 ⇒ 不随候选数增长而爆上下文。
    return _run_fine_multi_round(narrowed, outer, funnel, t0, ms, run_started_at)


def _chunk_codes(codes: list) -> list:
    """把候选代码按 ≤_FINE_CARD_CAP 只分块（保持原顺序，供多轮循环分块）。"""
    return [list(codes[i:i + _FINE_CARD_CAP]) for i in range(0, len(codes), _FINE_CARD_CAP)]


def _run_fine_multi_round(codes: list, outer: dict, funnel: dict,
                          t0: float, ms: dict, run_started_at: str = ""):
    """细筛轮多轮循环（2026-11-27 漏斗+多轮循环防上下文爆）：选人层候选 1~200 只时，
    按 ≤_FINE_CARD_CAP 只/轮分块，每轮跑**一次** deep_analyze(≤25)，
    每轮交付 ≤_FINE_KEEP 张满卡；全程总满卡 ≤_MAX_FINE_CARDS（无 compact rank 行，
    见构建契约），未交付候选的深度证据只落快照（fine_audit）。

    细筛轮只交付满卡（analyzed），不再交付紧凑 rank——紧凑 rank 是满卡字段的精简
    投影、缺 anchor_evidence 等子证据，作为分析输入会缺证据导致买点/承接/强信号判定失真。
    每轮载荷都有界（≤_FINE_KEEP 满卡），合计受总满卡硬顶 ⇒ 即使选人层提供 1~200 只，
    deep 层（每轮 ≤_FINE_CARD_CAP 只）与 LLM 载荷都不随候选数增长而爆；未交付候选缺失
    证据不得猜测、禁止二次 run_skill。完整 per-round rank/满卡只落 fine_audit（快照），
    不进交付载荷。
    """
    chunks = _chunk_codes(codes)
    n_rounds = len(chunks)
    f = dict(funnel)
    f.update({
        "rounds": 1 + n_rounds,            # coarse 轮 1 + fine 多轮 N
        "pipeline": "fine",
        "verdict": None,
        "pool_raw": len(codes),
        "baseline": len(codes),
        "deep_n": n_rounds * _FINE_CARD_CAP,
        "fine_keep": _FINE_KEEP,
        "short_of_limit": False,
        "fine_rounds": n_rounds,
        "delivered_cards": 0,
        "not_delivered_n": len(codes),
    })
    outer = dict(outer)
    if run_started_at:
        outer["run_started_at"] = run_started_at

    card_list: list = []        # 交付满卡（全程总预算硬顶，切片后）
    round_entries: list = []    # 每轮载荷（有界：轮号/代码/深算只数/本轮交付满卡数）
    report_guide = None
    fine_audit = {"per_round": []}
    card_notes: dict = {}       # 交付级公共注记（资金口径/大盘同刻基准），逐卡相同只交一次
    total_cards = 0
    for idx, chunk in enumerate(chunks, start=1):
        floor = min(_FINE_KEEP, _MAX_FINE_CARDS - total_cards)
        r = _deep_and_deliver(chunk, outer, f, t0, ms, card_floor=floor)
        rd = dict(r)
        # 逐轮硬顶：remaining 预算不足时本轮只交付 remaining 张满卡（可能为 0）
        remaining_cards = _MAX_FINE_CARDS - total_cards
        rd["analyzed"] = (rd.get("analyzed") or [])[:max(0, remaining_cards)]
        delivered_cards = len(rd["analyzed"])
        total_cards += delivered_cards
        card_list.extend(rd["analyzed"])
        # 全量 per-round rank/满卡只落快照（fine_audit）：完整短名单 rank 不进交付载荷（省预算）
        fa = rd.get("fine_audit") or {}
        if not report_guide:
            report_guide = rd.get("report_guide") or _REPORT_GUIDE
        if not card_notes:
            card_notes = dict(rd.get("card_notes") or {})
        # 每轮载荷只留有界元信息（轮号/代码/深算只数/本轮交付满卡数），
        # 满卡只放在顶层（已受总预算硬顶），避免逐轮重复撑爆载荷。
        round_entries.append({
            "round": idx,
            "codes": chunk,
            "deep_n": len(chunk),
            "cards": delivered_cards,
            "delivered": delivered_cards > 0,
        })
        fine_audit.setdefault("per_round", []).append({
            "round": idx,
            "codes": chunk,
            "analyzed_rank": fa.get("analyzed_rank") or [],
            # 快照保留全量满卡（交付侧是压缩口径），复盘时才不缺证据
            "analyzed": fa.get("analyzed") or rd.get("analyzed") or [],
            "report_guide": rd.get("report_guide")})

    # 全程总预算硬顶：交付满卡合计有界（不随候选数增长而爆）
    card_list = card_list[:_MAX_FINE_CARDS]
    delivered_cards = len(card_list)
    f["delivered_cards"] = delivered_cards
    f["not_delivered_n"] = max(0, len(codes) - delivered_cards)

    # 候选完整性：交付代码必须都在选入池内、无重复（不完整/重复 → 不推荐）
    expected = set(str(c) for c in codes)
    delivered_codes = [str(c.get("code")) for c in card_list if c.get("code")]
    actual = set(delivered_codes)
    if actual - expected or len(actual) != len(delivered_codes):
        out = {
            "report_guide": report_guide or _REPORT_GUIDE,
            "market": outer.get("market") or {},
            "mood_regime": outer.get("mood_regime"),
            "selection_snapshot": outer.get("selection_snapshot") or {},
            "run_started_at": run_started_at or outer.get("run_started_at"),
            "funnel": f,
            "hints": outer.get("hints") or {},
            "pipeline": "fine",
            "strategy": outer.get("strategy") or "",
            "rounds": round_entries,
            "analyzed": card_list,
            "analyzed_note": "多轮循环候选不完整或代码重复，不能据此生成推荐。",
            "candidate_integrity": {
                "ok": False, "missing_codes": sorted(actual - expected),
                "reason": "多轮循环交付候选与选入代码不一致或代码重复，不能据此生成推荐。"},
            "fine_audit": fine_audit,
            "notes": ["多轮循环候选完整性校验失败，禁止据此生成买入推荐。"],
        }
        if card_notes:
            out["card_notes"] = card_notes
        attach_monitor(out)
        _log_run(t0, ms, f, out)
        return SkillResult(out)

    out = {
        "report_guide": report_guide or _REPORT_GUIDE,
        "market": outer.get("market") or {},
        "mood_regime": outer.get("mood_regime"),
        "selection_snapshot": outer.get("selection_snapshot") or {},
        "run_started_at": run_started_at or outer.get("run_started_at"),
        "funnel": f,
        "hints": outer.get("hints") or {},
        "pipeline": "fine",
        "strategy": outer.get("strategy") or "",
        "l3_context": outer.get("l3_context") or {},
        "rounds": round_entries,
        "analyzed": card_list,
        "analyzed_note": (
            f"多轮循环：选人层候选 {len(codes)} 只，按 {n_rounds} 轮（每轮 ≤{_FINE_CARD_CAP} 只）"
            f"分块 deep，每轮交付 ≤{_FINE_KEEP} 张满卡；全程总满卡 ≤{_MAX_FINE_CARDS}；"
            f"未交付候选的深度证据在快照 fine_audit，缺失证据不得猜测、禁止二次 run_skill。"
        ),
        "deliverability_note": build_deliverability_note(card_list),
        "notes": [
            "多轮循环：deep 层按轮分块（每轮 ≤25 只），全程只交付满卡（无紧凑 rank），"
            "总满卡受总预算硬顶，候选数 1~200 只都不爆 deep 层与 LLM 载荷；"
            "未交付候选深度证据只落快照。"
        ],
    }
    if card_notes:
        out["card_notes"] = card_notes
    attach_monitor(out)
    # 预算兜底：超观察值预算时按上限交付，绝不抛给 LLM 触发重试。
    # ★ fine_audit（每轮完整 rank/满卡）**必须在压缩之后再挂**：它在交付前计入
    #   预算时会把 2 轮 ×25 只的完整证据算进来（实测 114K/47K），导致整轮失败；
    #   与单轮 _deep_and_deliver 的「先压缩、后挂审计」口径保持一致。
    try:
        out = _compact_delivery(out, min_cards=0)
    except RuntimeError as e:
        out["analyzed_note"] = (
            "多轮循环交付受观察值预算限制：仅交付满卡受总预算硬顶；"
            "其余候选深度证据在快照 fine_audit，缺失证据不得猜测，禁止二次 run_skill。"
        )
        out["delivery_note"] = f"预算超限已按上限交付；{e}"
        out = _compact_delivery(out, min_cards=0)
    # L3 覆盖元信息与单轮同口径落 fine_audit（多轮路径原先漏了这个审计字段）
    fine_audit["l3_context"] = outer.get("l3_context") or {}
    out["fine_audit"] = fine_audit
    _log_run(t0, ms, f, out)
    return SkillResult(out)


def _coarse_odds(rows: list) -> None:
    """粗筛赔率初估：只用日线算 `px` / `op_pct` / `rr`，供 LLM 选人（2026-11-29 用户裁定）。

    为什么必须补：细筛只深算 ≤10 只，选人靠粗筛 rank；而 rank 原本只有板块/资金/共识，
    与次日收益负相关（回放实测「按粗筛序取前 10」的过闸票 -0.62%，全量 25 只 +0.73%，
    被前 10 排除的过闸票平均 +1.43%）。补上赔率后，选人才有和收益正相关的依据。

    口径与满卡一致（同一 `assess_position_space` / `_key_levels`），区别是这里没有分时
    承接证据（anchor_evidence 为空），因此打 `rr_src="coarse"`，细筛满卡的 `rr` 才是终值。
    数据只多取一次批量日线（≤35 只），不跑 deep。
    """
    from app.data_sources import screen_query as _sq
    codes = [str(r.get("code")) for r in rows if r.get("code")]
    if not codes:
        return
    data = _sq.kline_batch(codes, days=60) or {}
    bmap = data.get("codes") or {}
    for r in rows:
        bars = bmap.get(str(r.get("code"))) or []
        if len(bars) < 6:
            continue
        closes = [float(b["close"]) for b in bars if b.get("close")]
        if not closes:
            continue
        px = closes[-1]
        ma = {f"ma{n}": (sum(closes[-n:]) / n if len(closes) >= n else None)
              for n in (5, 10, 20, 60)}
        seg = [b for b in bars[-5:] if b.get("close")]
        amp5 = sum((float(b["high"]) - float(b["low"])) / float(b["close"]) * 100
                   for b in seg) / len(seg)
        lv = _key_levels(bars, px, ma, get_limit_pct(r["code"], r.get("name") or ""))
        pa = assess_position_space(anchor={}, sup=lv, res=lv.get("resists"),
                                   price=px, amp_avg5=amp5)
        op = pa.get("operating_space_pct")
        resists = lv.get("resists") or []
        up = (resists[-1]["px"] / px - 1) * 100 if resists else None
        r["px"] = round(px, 2)
        r["op_pct"] = op
        r["rr"] = round(up / op, 2) if (up is not None and op and op >= 1.0) else None
        r["rr_src"] = "coarse"


def _deliver_coarse(outer: dict, funnel: dict, t0: float, ms: dict) -> dict:
    """第一轮（粗筛）：漏斗候选 → ≤150 行压缩 rank → 交 LLM 挑 30~50。

    2026-11-29 两轮接线：本函数是第一轮出口，不跑 deep。交付的行只带漏斗自带
    排名证据（板块身份 board_rank / 板块资金 / 共识 dup_n / 时刻 t_first / 护栏
    flags / 龙头 is_leader / 当日 VWAP 位置）+ 日线初估赔率（px/op_pct/rr），
    让 LLM 在 150 只里挑 30~50 只时有量化依据。
    `reason`、原始 `tier_ctx`（含 note/代码表）、`turn_cov_5d` 与完整 picked_detail
    只落 `coarse_audit` 证据快照（能力不删，只压缩交付形态，防 150 行撑爆预算）。
    """
    details = outer.get("picked_detail") or []
    # 完整 picked_detail（含涨停票与全部漏斗字段）留作审计：被筛掉的候选也要能逐票复盘，
    # 但只在证据快照保留，不交付给 LLM（省预算、防上下文膨胀）。
    full_picked = list(details)
    # 盘中/尾盘：涨停票已封板买不进，粗筛只交付非涨停候选（涨停只进 limit_up_ref）。
    # 盘后（post_market）：A股 T+1，次日竞价可买，涨停票与跳变票**统一排序**一并交细筛深算。
    _post = (outer.get("strategy") == "post_market")
    coarse_detail = [d for d in details
                     if isinstance(d, dict) and (_post or d.get("kind") != "limit_up")]
    # picked_detail 已按漏斗排名排序（board_rank→板块资金→共识→时刻），直接取前 N
    coarse_detail = coarse_detail[:_COARSE_KEEP]

    coarse_rank = []
    for d in coarse_detail:
        row = {}
        for k in ("code", "name", "board", "board_rank", "dup_n", "t_first",
                  "kind", "flags", "turn_pct", "flow_valid",
                  "vwap_dist_pct", "above_vwap", "is_leader"):
            v = d.get(k)
            if v is not None:
                row[k] = v
        # tier_ctx 只交四件事实（人数/同伴/资金质量/孤板），note 与 T-1 代码表
        # 留在 coarse_audit；150 行下原样五件套会多占 ~20K 字符。
        _tc = d.get("tier_ctx") or {}
        for k in ("participants_5d", "today_peers", "funds_ok_n", "lone_surge"):
            if _tc.get(k) is not None:
                row[k] = _tc[k]
        coarse_rank.append(row)

    # 赔率初估（日线口径）：让 LLM 在 ≤150 只里挑 30~50 只时有量化依据
    _coarse_odds(coarse_rank)

    # 审计块：完整 picked_detail + 板块/涨停参考/漏斗明细只落快照，不进 LLM 交付。
    # ★ 不把 funnel["deep_n"] 清零（2026-11-27 漏斗+多轮循环修复）：deep_n 是漏斗层
    #   「真正进 deep 的非涨停只数」的事实统计（_run_topdown 已按 non-zt 计数写入），
    #    粗筛轮不跑 deep 是轮次事实、不是漏斗统计事实——清零会让尾注/复盘显示成
    #    deep_n=0 而 zt_ref_n 仍为 73，非涨停 73 只与 deep_n=0 不自洽
    #    （漏斗实际选了 73 只非涨停进 deep，由细筛轮深算）。
    funnel["coarse_keep"] = _COARSE_KEEP
    funnel["coarse_kept"] = len(coarse_rank)
    coarse_audit = {
        "picked_detail": full_picked,
        "boards": outer.get("boards"),
        "limit_up_ref": outer.get("limit_up_ref"),
        "topdown_notes": outer.get("topdown_notes"),
        "funnel": dict(funnel),
    }
    # 粗筛是中间结果，只交付紧凑 rank + 简短口径。完整 report_guide / boards /
    # limit_up_ref 不重复塞进载荷（SKILL.md 已加载、快照已留存）——它们每次调用
    # 白付约 23k 字符，正是上下文膨胀、细筛轮「候选超预算」的主因。
    coarse_guide = {
        "coarse_step": (
            "第一轮粗筛结果（未跑 deep）：请从 analyzed_rank（交付上限 150 行；若受预算"
            "裁剪会标 coarse_kept/coarse_total）里按"
            "「主线板块 → 资金 → **rr 降序**（`rr`/`op_pct` 是日线初估，rr_src=coarse；"
            "缺失=无法评估）→ 位置 → 次日可买性」**挑 30~50 只**（不超过 50；"
            "`is_leader=true` 是板块龙头，`vwap_dist_pct` 是现价相对当日均价，"
            "负值=当日参与者浮亏）。把选中的代码作为 `codes=` 传给 run()。"
            "第二轮会按「资金→位置→可买性」把 30~50 只规则收窄到 ≤30，再≤25 只/轮"
            "多轮 deep，全程只交 ≤10 张满卡；收窄外的候选不会再深算，所以第一轮"
            "选人要覆盖你想看的板块与形态。"
            "⚠ 漏斗序（board_rank→板块资金）与次日收益无关甚至负相关，选人请以 rr 为主依据。"
            "完整报告口径见 SKILL.md 与第二轮结果，本块不重复。"),
    }
    out = {"report_guide": coarse_guide,
           "market": outer.get("market") or {},
           "mood_regime": outer.get("mood_regime"),
           "selection_snapshot": outer.get("selection_snapshot") or {},
           "run_started_at": outer.get("run_started_at"),
           "funnel": dict(funnel),
           "pipeline": outer.get("pipeline", "topdown"),
           "strategy": outer.get("strategy") or ""}
    # 紧凑交付：picked_detail 完整证据已落快照，交付只保留收窄后的 rank，省预算。
    # limit_up_ref 随行（涨停板块情绪旁证；4.1 能力不删），但做交付压缩：
    # 只留 8 个事实键并限 12 条；完整清单（含 reason/track/open_count）在 coarse_audit。
    _zt_keys = ("code", "name", "board", "t_first", "dup_n",
                "seal_ratio_pct", "seal_tier", "is_leader", "vwap_dist_pct")
    out["picked_detail"] = []
    out["analyzed_rank"] = coarse_rank
    out["analyzed"] = []
    out["limit_up_ref"] = [{k: x[k] for k in _zt_keys if x.get(k) is not None}
                           for x in (outer.get("limit_up_ref") or [])[:_LIMIT_UP_REF_MAX]]
    out["coarse_total"] = len([d for d in details
                               if isinstance(d, dict) and (_post or d.get("kind") != "limit_up")])
    out["coarse_kept"] = len(coarse_rank)
    _coarse_note = (
        "第一轮粗筛：漏斗候选 {tot} 只，交付前 {kept} 只（压缩 rank，含日线初估 rr / "
        "龙头 / VWAP 位置）{cut}。无满卡（deep 只在第二轮跑）。请从中挑 **30~50 只**代码"
        "作为 codes= 传入 run()；第二轮按资金→位置→可买性收窄到 ≤30 再深算，满卡 ≤10 张。"
    )
    out["analyzed_note"] = _coarse_note.format(tot=out["coarse_total"], kept=len(coarse_rank), cut="")

    attach_monitor(out)
    try:
        out = _compact_delivery(out, min_cards=0)
    except RuntimeError:
        # 别名压缩后仍超观察值预算（150 行 rank + 真实 market 块可能顶满）：
        # 粗筛是**排序列表**，在已压缩的行上二分裁剪尾部并如实标注 kept/total
        # （完整名单在 coarse_audit），避免整轮失败、也不掩盖「候选不完整」。
        rank = out.get("analyzed_rank") or []
        lo, hi, best = 1, len(rank) - 1, []
        while lo <= hi:
            mid = (lo + hi) // 2
            out["analyzed_rank"] = rank[:mid]
            if _delivery_fits(out):
                best, lo = rank[:mid], mid + 1
            else:
                hi = mid - 1
        out["analyzed_rank"] = best
        out["coarse_kept"] = len(best)
        if isinstance(out.get("funnel"), dict):
            out["funnel"]["coarse_kept"] = len(best)
        out["analyzed_note"] = _coarse_note.format(
            tot=out["coarse_total"], kept=len(best),
            cut="；因观察值预算从尾部裁剪，完整名单见快照 coarse_audit，**结论须说明候选不完整**")
        out = _compact_delivery(out, min_cards=0)
    _log_run(t0, ms, funnel, out)
    # 审计块挂在 _log_run 之后，保证日志统计的字符量反映的是实际交付载荷，
    # 不含审计全量明细。
    out["coarse_audit"] = coarse_audit
    return SkillResult(out)


def _deep_and_deliver(codes: list, outer: dict, funnel: dict,
                      t0: float, ms: dict, card_floor: int = None):
    """细筛轮（下层）：对短名单跑一次 deep，内部收窄到 _FINE_KEEP 张满卡交付。

    deep 只在这里跑一次——粗筛轮（上层）不跑 deep，见 `_deliver_coarse`。
    交付契约：`analyzed_rank` = 全部短名单的深度横向字段（不截断，供比强弱/追溯）；
    `analyzed` = 前 _FINE_KEEP 张满卡（按交付序：非涨停优先、位置透支升序），
    且已过 `_compact_cards` 压缩（可推导/与粗筛重复/逐卡恒定的字段不再交付，
    全量满卡留在 fine_audit）。
    card_floor：满卡下限，默认 _FINE_KEEP。
    """
    _t = time.perf_counter()
    floor = _FINE_KEEP if card_floor is None else card_floor
    result = deep_analyze(",".join(codes), limit=_FINE_CARD_CAP,
                          budget=_deep_budget() - _dumps_len(outer),
                          min_cards=floor)
    ms["deep"] = ms.get("deep", 0) + _elapsed(_t)
    if isinstance(result, dict):
        out = {"report_guide": result.get("report_guide", _REPORT_GUIDE), **outer}
        out.update({k: v for k, v in result.items() if k != "report_guide"})
        attach_monitor(out)          # 重点监控格：rank/picked_detail/limit_up_ref 软标记
        # 闸门打标（连板放量/吸筹/过度拉升）从 picked_detail 合入 rank，
        # 比强弱的表要能看到护栏证据（flags 缺键 = 无命中）。
        # 板块上下文（board/board_rank/dup_n）同样随行——排序层算好的
        # 「板块龙头身份」是「主线龙头」资格判定与强弱排序的直接证据，
        # rank 行与满卡行都合并（2026-11-26 补：原实现 rank 行不带板块上下文）。
        _pm = {str(x.get("code")): x for x in (out.get("picked_detail") or [])}
        for r in out.get("analyzed_rank") or []:
            _p = _pm.get(str(r.get("code"))) or {}
            _fl = _p.get("flags")
            if _fl:
                r["flags"] = _fl
            for _k in ("board", "board_rank", "dup_n",
                       "turn_pct", "turn_cov_5d", "tier_ctx",
                       "vwap_dist_pct", "above_vwap", "is_leader"):
                _v = _p.get(_k)
                if _v is not None:
                    r[_k] = _v
            # 建仓日签名（实施规格 3.5/4.5）：弱转强潜伏档的判定输入
            _ac = accum_sig(_p.get("turn_pct"), r.get("chg_pct"),
                            r.get("above_ratio"), r.get("above_ratio_pm"))
            if _ac.get("accum_day") is not None:
                r["accum_day"] = _ac["accum_day"]
                if _ac.get("pm_confirm") is not None:
                    r["accum_pm"] = _ac["pm_confirm"]
                r["accum_note"] = _ac.get("note")
        for r in out.get("analyzed") or []:
            _p = _pm.get(str(r.get("code"))) or {}
            # 护栏证据必须随满卡交付：最终报告只看满卡，rank 上的 flags 到不了
            # 决策层（2026-11-29 接线修复：原实现只合并 rank）。
            if _p.get("flags"):
                r["flags"] = _p["flags"]
            for _k in ("board", "board_rank", "dup_n",
                       "turn_pct", "turn_cov_5d", "tier_ctx",
                       "vwap_dist_pct", "above_vwap", "is_leader"):
                _v = _p.get(_k)
                if _v is not None:
                    r.setdefault(_k, _v)
        # L3 上下文行只做上面的合并，不留在交付载荷（完整行在当日第一轮快照）；
        # 覆盖元信息随 fine_audit 落盘，便于复盘核对证据来源与时效。
        _l3_meta = out.get("l3_context") or {}
        out["picked_detail"] = []
        expected = set(codes)
        actual = [str(r.get("code")) for r in out.get("analyzed_rank") or []
                  if isinstance(r, dict) and r.get("code")]
        missing_codes = sorted(expected - set(actual))
        if missing_codes or len(actual) != len(expected) or set(actual) != expected:
            out["candidate_integrity"] = {
                "ok": False, "missing_codes": missing_codes,
                "reason": "深度分析候选不完整或代码重复，不能据此生成推荐。",
            }
        # 细筛内部收窄：短名单 → 只交付前 _FINE_KEEP 张满卡（受观察值预算硬顶约束）。
        # ★ 完整短名单深度 rank 只落快照（fine_audit），交付仅保留交付满卡对应的紧凑 rank：
        #   25 行完整 rank 会挤占满卡预算，导致 _compact_delivery 抛 RuntimeError，
        #   skill_run 把异常转成 ok:false 让 LLM 反复重试 run_skill（上下文膨胀、报告错乱）。
        cards = out.get("analyzed") or []
        delivered = cards[:_FINE_KEEP]
        out["analyzed"] = delivered
        full_rank = out.get("analyzed_rank") or []
        full_guide = out.get("report_guide")
        by_code = {str(r.get("code")): r for r in full_rank
                   if isinstance(r, dict) and r.get("code")}
        out["analyzed_rank"] = [by_code[str(c.get("code"))] for c in delivered
                               if isinstance(c, dict) and str(c.get("code")) in by_code]
        # ★ 移除细筛紧凑 rank：交付只留满卡（analyzed），完整 per-round rank 只落
        #   快照（fine_audit）。紧凑 rank 是满卡字段的精简投影、缺 anchor_evidence
        #   等子证据，作为分析输入会缺证据导致买点/承接/强信号判定失真；完整 rank
        #   在 fine_audit 可查，不进入交付载荷。
        out.pop("analyzed_rank", None)
        # ── deliverability_note（给决策层的买入/观望客观提示）──
        # 生成逻辑抽为模块级 build_deliverability_note（纯函数、可单测）。
        # ★ 必须在 _compact_delivery 之前生成：压缩会把 rank 行键名换成短键
        #   （analyzed_rank_keymap）、满卡裁掉，届时 price/patterns 读取全部降级。
        #   此处只对交付满卡生成，未交付候选在快照 fine_audit 里，不进载荷。
        out["deliverability_note"] = build_deliverability_note(out.get("analyzed") or [])
        if len(cards) > _FINE_KEEP or len(delivered) < _FINE_KEEP:
            out["analyzed_note"] = (
                "细筛轮：短名单 {total} 只 → 交付前 {keep} 张满卡（非涨停优先、位置透支升序）；"
                "完整 {rank} 只深度 rank 与满卡证据在快照（fine_audit），"
                "未交付的不得猜测。").format(
                    total=len(cards), keep=len(delivered), rank=len(full_rank))
        # 交付口径压缩（2026-11-29）：粗筛已交过的板块/换手/共识，与同卡可推导或
        # 逐卡恒定的字段不再重复；全量满卡留给快照 fine_audit（复盘用）。
        _compacted, _card_notes = _compact_cards(delivered)
        out["analyzed"] = _compacted
        if _card_notes:
            out["card_notes"] = _card_notes
        _floor = min(floor, len(delivered))
        try:
            out = _compact_delivery(out, min_cards=_floor)
        except RuntimeError as e:
            # 预算兜底：交付已能容纳的满卡，如实标注，绝不抛给 LLM 触发重试。
            out["analyzed_note"] = (
                "细筛交付受观察值预算限制：仅交付前 {n} 张满卡；"
                "其余候选证据在快照，缺失证据不得猜测，禁止二次 run_skill。").format(
                    n=len(out.get("analyzed") or []))
            out["delivery_note"] = f"预算超限已按上限交付；{e}"
            out = _compact_delivery(out, min_cards=0)
        _log_run(t0, ms, funnel, out)
        out["fine_audit"] = {"analyzed_rank": full_rank, "report_guide": full_guide,
                             "analyzed": delivered, "l3_context": _l3_meta}
        return SkillResult(out)
    return result


def _run_topdown(t0: float, ms: dict, run_started_at: str = ""):
    """第一轮：三层漏斗选人（大盘闸 → 板块闸 → 板块内选股 → VWAP/龙头 → 截断 150）
    → `_deliver_coarse` 交付压缩 rank（≤150），交 LLM 挑 30~50 只。

    2026-11-29 两轮接线：第一轮**不跑 deep**；第二轮 `run(codes=...)` 收窄后深算。
    失败时**如实返回**，不回落 classic —— 回落会把「漏斗选不出」伪装成
    「classic 有票」，掩盖数据或阈值问题。
    """
    from . import _topdown as _T
    run_started_at = run_started_at or datetime.now().astimezone().isoformat(timespec="seconds")
    snapshot = {"day": None, "as_of": None}
    funnel = {"rounds": 1, "pool_raw": 0, "baseline": 0, "baseline_hard": 0,
              "baseline_risk": 0, "deep_n": 0, "eastmoney_ok": True,
              "pipeline": "topdown", "verdict": None,
              "short_of_limit": False}
    try:
        mkt = _market_state() or {}
    except Exception as e:
        logger.warning("[market-screener] topdown 取大盘状态失败: %s", e)
        mkt = {}

    _t = time.perf_counter()
    try:
        td = _T.topdown_pick()
    except Exception as e:
        logger.warning("[market-screener] topdown 选人失败: %s", e)
        _out = {"report_guide": _REPORT_GUIDE, "pipeline": "topdown",
                "selection_snapshot": snapshot, "run_started_at": run_started_at,
                "market": mkt, "funnel": funnel,
                "analyzed": [], "analyzed_rank": [], "signal": "三层漏斗执行失败",
                "missing": [f"topdown: {type(e).__name__}: {e}"]}
        _out = _compact_delivery(_out)
        _log_run(t0, ms, funnel, _out)
        return SkillResult(_out)
    ms["pre_screen"] = ms.get("pre_screen", 0) + _elapsed(_t)

    gate = td.get("gate") or {}
    snapshot = {"day": gate.get("day"), "as_of": gate.get("as_of")}
    f = td.get("funnel") or {}
    funnel.update({"verdict": f.get("verdict"),
                   "idx_ret": f.get("idx_ret"),
                   "pool_raw": f.get("picked_raw") or 0,
                   "baseline": f.get("picked") or 0,
                   "limit": f.get("limit"),
                   "deep_n": len(td.get("picked") or []),
                   "dup_max": f.get("dup_max"),
                   "dup_min_gate": f.get("dup_min_gate"),
                   "flow_invalid_n": f.get("flow_invalid_n"),
                   "streak_surge_tagged": f.get("streak_surge_tagged"),
                   "streak_surge_unknown": f.get("streak_surge_unknown"),
                   "early_accum_tagged": f.get("early_accum_tagged"),
                   "early_accum_unknown": f.get("early_accum_unknown"),
                   "short_of_limit": bool(f.get("short_of_limit"))})
    picked = td.get("picked") or []
    if not picked:
        _out = {"report_guide": _REPORT_GUIDE, "pipeline": "topdown",
                "selection_snapshot": snapshot, "run_started_at": run_started_at,
                "market": mkt, "mood_regime": _mood_regime(mkt),
                "funnel": funnel, "boards": td.get("boards") or {},
                "analyzed": [], "analyzed_rank": [], "signal": "三层漏斗无候选",
                "missing": (td.get("missing") or [])[:8]}
        _out = _compact_delivery(_out)
        _log_run(t0, ms, funnel, _out)
        return SkillResult(_out)

    # 涨停票盘中不进入第二轮深算：已封板，可成交价在涨停价附近或之上，满卡的长字段
    # （价位/支撑/分时形态）对它当期没有操作意义；只作「该板块已封板、封板时刻、
    # 多板块共识」的参考清单（limit_up_ref），供 LLM 判断未涨停票所在板块的强弱。
    # 盘后（post_market）T+1：次日竞价可买，涨停票并入统一排序（`_deliver_coarse` 处理），
    # 但仍保留 limit_up_ref 供参考（2026-11-29 两轮接线，4.1 能力不删）。
    _strategy = select_strategy()
    zt_ref = [x for x in picked if x.get("kind") == "limit_up"]
    cand = [x for x in picked if x.get("kind") != "limit_up"]
    codes = [x["code"] for x in cand if x.get("code")][:_COARSE_KEEP]
    funnel["deep_n"] = len(codes)
    funnel["zt_ref_n"] = len(zt_ref)
    _zt_note = "并入候选" if _strategy == "post_market" else "仅参考"
    funnel["funnel_note"] = (
        f"{funnel.get('pool_raw') or 0}→{funnel.get('baseline') or 0}→{len(codes)} 只进粗筛"
        f"+{len(zt_ref)} 只涨停{_zt_note}")

    limit_up_ref = [{k: x.get(k) for k in
                     ("code", "name", "board", "track", "t_first", "dup_n", "reason",
                      "seal_ratio_pct", "seal_tier", "open_count",
                      "is_leader", "vwap_dist_pct", "above_vwap")}
                    for x in zt_ref]
    if not codes:
        _out = {"report_guide": _REPORT_GUIDE, "pipeline": "topdown",
                "selection_snapshot": snapshot, "run_started_at": run_started_at,
                "market": mkt, "mood_regime": _mood_regime(mkt),
                "funnel": funnel, "boards": td.get("boards") or {},
                "strategy": _strategy,
                "limit_up_ref": limit_up_ref,
                "analyzed": [], "analyzed_rank": [],
                "signal": "候选全部已封板：仅列涨停参考，无可分析标的",
                "missing": (td.get("missing") or [])[:8]}
        attach_monitor(_out)          # 涨停参考只补充板块情绪与次日验证提示
        _out = _compact_delivery(_out)
        _log_run(t0, ms, funnel, _out)
        return SkillResult(_out)

    outer = {"market": mkt, "mood_regime": _mood_regime(mkt),
             "selection_snapshot": snapshot, "run_started_at": run_started_at,
             "hints": {}, "funnel": funnel,
             "strategy": _strategy,           # 三时段（盘中/尾盘/盘后）口径，驱动「盘后龙头优先」规则
             "pipeline": "topdown",
             "boards": td.get("boards") or {},
             "limit_up_ref": limit_up_ref,
             "topdown_notes": (td.get("missing") or [])[:8],
             "picked_detail": [{k: x.get(k) for k in _L3_CTX_KEYS}
                               for x in picked]}
    return _deliver_coarse(outer, funnel, t0, ms)


def run(codes: str = "") -> dict:
    """两轮选股入口：无参=第一轮粗筛；传 codes=第二轮细筛。

    第一轮（codes 为空）：L1 大盘闸 → L2 板块闸 → L3 板块内选股（跟随/跳变双分支）
    → 连板放量/吸筹打标（不放弃，挂 flags）→ VWAP 准入 + 龙头打标 → 截断 150 →
    `_deliver_coarse` 交付压缩 rank（≤150 行，含日线初估 rr / is_leader / vwap 位置）。
    请从 analyzed_rank 中挑 **30~50 只**代码，再调 `run(codes="...")`。

    第二轮（codes 非空）：`_fine_narrow` 按「资金 → 位置 → 可买性」把 30~50 只规则
    收窄到 ≤30（不重跑 L2 板块闸）→ 每轮 ≤25 只多轮 deep → 只交满卡（全程 ≤10 张）。
    报告层按 A+ 实际数出票，有几只写几只、零 A+ 写空仓卡。

    两轮都不接受 date/strategy 参数：分析哪一天由服务端按交易日历决定。
    失败如实返回，不回落任何备用链路。
    """
    _t0 = time.perf_counter()
    _started = datetime.now().astimezone().isoformat(timespec="seconds")
    _ms: dict = {}
    prewarm_market_klines()
    warm_market_pool()
    _has_codes = bool(str(codes or "").strip()) or isinstance(codes, (list, tuple))
    result = (_run_fine(codes, _t0, _ms, _started) if _has_codes
              else _run_topdown(_t0, _ms, _started))
    # 证据快照落盘（P2 可复测基建）：完整交付 + day/as_of 元信息，供跨时刻重放 diff
    _dump_evidence_snapshot(result)
    if isinstance(result, dict):
        # 审计块只随快照落盘，不进 LLM 交付载荷
        result.pop("coarse_audit", None)
        result.pop("fine_audit", None)
        # 闭环测量旁路记录（不参与任何取舍）：只记第二轮交付满卡（第一轮无满卡不写账本），
        # 供 T+N 结算与单位时间收益。
        _strategy = select_strategy()
        pick_records = [{"code": str(x.get("code")), "name": str(x.get("name") or "")}
                        for x in (result.get("analyzed") or [])
                        if isinstance(x, dict) and x.get("code")]
        if pick_records:
            _measurement.record_run(
                pick_records, _strategy, time.perf_counter() - _t0,
                date=(result.get("selection_snapshot") or {}).get("day"),
                funnel=result.get("funnel") or {},
                meta={"round": "fine" if _has_codes else "coarse"})
    return result


def settle_picks(codes=None, lookback_days: int = 60, horizons: str = "1,3,5",
                 limit: int = None) -> dict:
    """结算已选股票的 T+N 收益并写入闭环账本，返回结算摘要。

    入场价 = 选股日收盘价；出场价 = T+N 交易日收盘价。只结算选股日早于今天的票，
    缺失的周期留空，下次调用补齐（与已有值合并，不回退已结算值）。

    参数:
        codes: 逗号分隔或列表的股票代码；留空=结算全部已成熟 pick。
        lookback_days: 每只取 K 线的交易日数，默认 60。
        horizons: 逗号分隔的收益周期，如 "1,3,5"，默认 1/3/5。
        limit: 本次最多结算的 pick 数；留空=不限。

    返回:
        dict: targets/settled/skipped/horizons/codes_needed。
    """
    try:
        h = tuple(int(x) for x in str(horizons).split(",") if x.strip())
    except Exception:
        h = (1, 3, 5)
    try:
        return _measurement.settle_picks(
            codes=codes, lookback_days=int(lookback_days), horizons=h,
            limit=limit)
    except Exception as e:
        logger.warning("[market-screener] settle_picks 失败: %s", e)
        return {"error": str(e)}


def measurement_summary(horizons: str = "1,3,5") -> dict:
    """汇总闭环测量：各 T+N 周期收益分布与单位时间收益。

    单位时间收益 = 已结算 pick 合计收益(bp) ÷ 全部 run 累计耗时(秒) × 60。
    分母含未结算 run 的耗时（时间照花），口径在返回的 unit_time_basis 显式标注。

    参数:
        horizons: 逗号分隔的收益周期，如 "1,3,5"，默认 1/3/5。

    返回:
        dict: n_runs/total_elapsed_s/total_elapsed_min/total_picks/settled_picks/
            horizons/unit_time_basis/metrics（各周期 win_rate/avg_ret/total_ret_bp/
            unit_time_bp_per_min 等）。
    """
    try:
        h = tuple(int(x) for x in str(horizons).split(",") if x.strip())
    except Exception:
        h = (1, 3, 5)
    try:
        return _measurement.measurement_summary(horizons=h)
    except Exception as e:
        logger.warning("[market-screener] measurement_summary 失败: %s", e)
        return {"error": str(e)}
