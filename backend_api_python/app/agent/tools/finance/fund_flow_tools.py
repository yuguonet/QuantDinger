# -*- coding: utf-8 -*-
"""
Fund Flow Tools — 资金流向（个股/板块/大盘）。

个股：本地量价派生（kline_1m 日级 / realtime_snapshot 分钟级），
      口径是「价格方向净额」，**不是**主力/机构资金，详见 get_fund_flow_daily。
板块/大盘：远端多源（market_cn.index 已内置多源容灾）。
"""
from __future__ import annotations
import json

from ...log import logger
from typing import Any, Dict, List
from ...utils.md_format import _batch_execute, _to_md

_STOCK_FLOW_CALIBER = "价格方向净额近似（按涨跌方向分配成交额；非真实主力/机构资金分类）"



# ── 预选元数据（解耦方案 P1，2026-11-28）───────────────────────────
# 工具名只住本文件；域→候选表由注册表派生（preselect/domain_builder）。
# domains=(域, 域内候选序位)：0=该域首选（lint R1 补位用），序位即候选顺序。
# 改名/增删工具时同步本表——加载期有校验，陈旧会告警，不再静默。
from .._preselect_meta import PreselectMeta  # noqa: E402

PRESELECT_META: Dict[str, PreselectMeta] = {
    "get_fund_flow": PreselectMeta(domains=(("fundflow", 0),)),
    "get_fund_flow_daily": PreselectMeta(domains=(("fundflow", 1),)),
    "get_sector_fund_flow": PreselectMeta(domains=(("fundflow", 2), ("sector", 3),)),
}

def _mark_stock_flow_caliber(result: dict) -> dict:
    """Make the stock-level proxy caliber explicit alongside legacy main_net names."""
    if isinstance(result, dict) and "error" not in result:
        result["caliber"] = _STOCK_FLOW_CALIBER
        result["approx"] = True
        result["main_net_semantics"] = "价格方向近似值，不代表主力或机构账户净流入"
    return result


def _fund_flow_stock_realtime(codes: str) -> dict:
    """个股当日「价格方向净额」+ 5日/20日累计（本地派生，非主力资金口径）。

    返回字段同 tape.get_fund_flow_realtime（total_main_net / main_pct / data），
    再并入 daily 的 recent_5d/20d_main_net 与 recent_5d/20d_net_ratio。
    口径见 get_fund_flow_daily：比较强度用 main_pct / net_ratio，不用绝对金额。
    私有函数不注册（_ 前缀），仅供 get_fund_flow(scope="stock") 分发。
    """
    if not codes or not codes.strip():
        return {"error": "codes 不能为空", "retriable": False}

    codes = [c.strip() for c in codes.split(",") if c.strip()][:20]
    from app.market_cn.tape import get_fund_flow_realtime, get_fund_flow_daily

    results = {}
    for code in codes:
        try:
            rt = get_fund_flow_realtime(code)
            # 补全多日累计（daily 有就合并进 realtime 结果）
            if isinstance(rt, dict) and "error" not in rt:
                try:
                    daily = get_fund_flow_daily(code, days=30)
                    if isinstance(daily, dict) and "error" not in daily:
                        rt["recent_5d_main_net"] = daily.get("recent_5d_main_net")
                        rt["recent_20d_main_net"] = daily.get("recent_20d_main_net")
                        rt["recent_5d_net_ratio"] = daily.get("recent_5d_net_ratio")
                        rt["recent_20d_net_ratio"] = daily.get("recent_20d_net_ratio")
                except Exception as e:
                    logger.debug("_fund_flow_stock_realtime(%s) daily 汇总失败: %s", code, e)
                rt = _mark_stock_flow_caliber(rt)
            results[code] = rt
        except Exception as e:
            results[code] = {"error": str(e)}

    return {"count": len(results), "data": results}


def _fund_flow_trend(rows: List[Dict[str, Any]]) -> dict:
    """资金趋势判定（中间结果直出）：从日频 main_net 序列算连续净流入/流出天数+方向。

    口径：取末日符号为方向，向前数连续同号天数；末日为 0 或无数据 → direction=none。
    易错点：空序列/全 0 序列要给 none 而不是 inflow（勿把无数据当净流入）。
    """
    if not rows:
        return {"direction": "none", "streak_days": 0, "as_of": ""}
    as_of = str(rows[-1].get("date", ""))
    signs = [1 if (r.get("main_net") or 0) > 0 else (-1 if (r.get("main_net") or 0) < 0 else 0)
             for r in rows]
    if signs[-1] == 0:
        return {"direction": "none", "streak_days": 0, "as_of": as_of}
    last = signs[-1]
    streak = 0
    for s in reversed(signs):
        if s != last:
            break
        streak += 1
    return {"direction": "inflow" if last > 0 else "outflow",
            "streak_days": streak, "as_of": as_of}


def _fund_flow_boards_view(src: dict) -> dict:
    """sectors/concepts 键统一为 boards（2026-09-27 归组契约）。

    破坏点：旧键不再出现（方案 §3.1 已明写）；只改键名不改行结构。
    """
    if not isinstance(src, dict):
        return src
    out = dict(src)
    for old in ("sectors", "concepts"):
        if old in out:
            out["boards"] = out.pop(old)
    return out


def get_fund_flow(scope: str = "stock", codes: str = "", days: int = 120,
                  indicator: str = "今日") -> dict:
    """资金流向统一入口：个股返回「价格方向净额」，板块/大盘返回远端板块汇总净额。

    字段名沿用上游 main_net/main_pct，但不含东财四档主力/机构/散户单型拆分：
    日线口径是 kline_1m 量价方向近似（涨计流入、跌计流出），远端板块/大盘
    同样是板块汇总。对外只能写「资金净额」「全市场净离场」，不得写
    「主力净流入/主力净流出」。

    Args:
        scope: stock | stock_daily | market | sector | concept
        codes: 股票代码，多股逗号分隔（scope=stock/stock_daily 用）
        days: 历史回溯天数（scope=stock_daily 用），默认120
        indicator: 时间维度（scope=sector/concept 用），"今日"|"5日"|"10日"

    Returns:
        信封格式（scope 决定结构）：
        stock       → {"count": N, "data": {CODE: {caliber, approx, total_main_net, main_pct,
                        recent_5d_main_net, recent_5d_net_ratio, ...}}}
        stock_daily → {"count": N, "data": {CODE: {caliber, approx,
                        data:[{date, main_net, net_ratio,...}]}}}
        market      → {"source","main_net","in_net","out_net",...}
                      main_pct = main_net/(in_net+out_net)*100，分母是
                      流入+流出总额、不是成交额；对外写「资金净占比」，
                      不得写成「占成交额比例」，也不得重复作证；data 为板块明细，
                      Σ(板块 main_net) = main_net，加总为负即全市场净离场，
                      仅凭少数板块净流入不能判「资金在板块间切换」。
        sector/concept → {"indicator","count","boards":[{name, main_net, ...}]}
                      源不可用/无数据时 count=0、boards=[]，表示「未获取」；
                      不得据此写任何净额、合计、板块数或守恒比数字。
        统一顶层键: "data"/"count"/"error"(失败)。切片迭代先取 result["data"]。
    """
    s = (scope or "stock").strip().lower()
    if s == "stock":
        return _fund_flow_stock_realtime(codes)
    if s == "stock_daily":
        out = get_fund_flow_daily(codes, days)
        data = out.get("data") if isinstance(out, dict) else None
        if isinstance(data, dict):
            for one in data.values():
                if isinstance(one, dict) and "error" not in one:
                    one["资金趋势判定"] = _fund_flow_trend(one.get("data") or [])
        return out
    if s == "market":
        return _get_market_fund_flow()
    if s == "sector":
        return _fund_flow_boards_view(get_sector_fund_flow(indicator))
    if s == "concept":
        return _fund_flow_boards_view(_get_concept_fund_flow(indicator))
    return {"error": f"scope 无效: {scope!r}，可选 stock|stock_daily|market|sector|concept",
            "retriable": False}
def get_sector_fund_flow(indicator: str = "今日") -> dict:
    """行业资金流向：返回各行业板块主力资金净流入排名。

    Returns:
        dict: {indicator, count, sectors:[{name,change_pct,main_net,...}]}。行业列表在 sf['sectors']（list）；异常含 error。

    Args:
        indicator: 时间维度，可选 "今日" "5日" "10日"
    """
    from app.market_cn.index import get_sector_fund_flow as _get
    try:
        data = _get(indicator=indicator)
        return {"indicator": indicator, "count": len(data), "sectors": data}
    except Exception as e:
        logger.warning("get_sector_fund_flow failed: %s", e)
        return {"error": str(e)}
def _get_concept_fund_flow(indicator: str = "今日") -> dict:
    """概念资金流向：返回各概念板块主力资金净流入排名。

    Returns:
        dict: {indicator, count, concepts:[{name,change_pct,main_net,...}]}。概念列表在 cf['concepts']（list，非 'sectors'）。

    Args:
        indicator: 时间维度，可选 "今日" "5日" "10日"
    """
    from app.market_cn.index import get_sector_fund_flow as _get
    try:
        data = _get(indicator=indicator, board_type="concept")
        return {"indicator": indicator, "count": len(data), "concepts": data}
    except Exception as e:
        logger.warning("_get_concept_fund_flow failed: %s", e)
        return {"error": str(e)}
def get_fund_flow_daily(codes: str, days: int = 30) -> dict:
    """个股近 N 日「价格方向净额」序列与摘要。

        Args:
        codes: 多股用逗号分隔
        days: 回溯天数，默认 30

    Returns:
        统一结构：{"count": N, "data": {代码: 单股结果}, "error": None}；
        失败 → {"error": "...", "retriable": False}。单股结果字段：
        {code, total_days,
         recent_5d_main_net, recent_20d_main_net（近5/20日净额累计，元）,
         recent_5d_net_ratio, recent_20d_net_ratio（区间净额÷成交额，%，跨票可比）,
         main_net_streak（连续同向天数）, main_net_streak_dir, max_main_net_day,
         max_main_net, recent_20d_main_net_ex_max（剔除最大单日）,
         recent_5d_sign（近5日逐日符号串）,
         data:[{date, main_net, net_ratio, turnover, small_net..super_net}]}
    """
    # ── days 默认 30 的依据（2026-10-21 实测；论证不进 docstring：docstring 是
    # 工具契约，模型逐轮读，只该讲"干什么/怎么传/返回什么"）──
    #   ① 返回头已有 recent_5d/recent_20d 摘要 ⇒ 30 天覆盖 20 天窗口；
    #   ② 实测 120 天明细 8,496 字符（占单轮输入约 29%），而模型输出只引用 4 个
    #      日期（10-14/10-15/10-20/10-21）⇒ 缩到 30 省约 6,372 字符。
    # 权威口径落工具层：auto-* 技能会被 chain/skill_brewer.maybe_revise 重写，
    #   且实测模型不传参时直接走这里。
    code_list = [c.strip() for c in codes.split(",") if c.strip()][:20]
    if not code_list:
        return {"error": "codes 不能为空", "retriable": False}

    def _one(stock_code: str) -> dict:
        from app.market_cn.tape import get_fund_flow_daily as _get
        try:
            return _mark_stock_flow_caliber(_get(stock_code, days=days))
        except Exception as e:
            logger.warning("get_fund_flow_daily(%s) failed: %s", stock_code, e)
            return {"error": str(e)}

    return _batch_execute(_one, code_list)
def _get_market_fund_flow() -> dict:
    """大盘资金流向：远端板块汇总的当日累计净额，不含主力/散户单型拆分。

    Returns:
        dict: {source,timestamp,main_net,main_pct,in_net,out_net,data}。
        main_net 元，等于 data 中各板块 main_net 之和；main_pct =
        main_net/(in_net+out_net)*100，分母是流入+流出总额而非成交额；
        timestamp 是拉取时刻，不是数据截止时刻；data 为板块明细；
        sectors_count/points 或缺；异常含 error。
        对外表述用「资金净额」，不得写「主力净流出」。
    """
    from app.market_cn.index import get_market_fund_flow_realtime as _get
    try:
        return _get()
    except Exception as e:
        logger.warning("_get_market_fund_flow failed: %s", e)
        return {"error": str(e)}
# 2026-09-14 移除 `get_northbound_flow`：上游（同花顺 hexin 实时接口）已不可用，
# 调用恒返回 {"error": ...}。留在工具面只会诱导模型反复试探、白烧步数与 token。
# 底层 `app.market_cn.index.get_northbound_realtime` 仍被 fear_greed_index 与
# cards/overview 依赖，故只摘除 agent 工具层的暴露，不动底层实现。
