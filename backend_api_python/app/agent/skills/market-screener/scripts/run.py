# -*- coding: utf-8 -*-
"""market-screener/scripts/run.py — 全市场短中线选股（执行型技能入口，v3）。

**为什么改版（2026-12-18）**：旧版是"纯方法论"——22KB SKILL.md 判据 + 6 个工具
由模型逐步调用。实测单问 22 次 LLM / 4 分钟，其中 11 次消耗在 read/grep 技能源码，
且探索路径不稳定导致复现性差。v3 把**取数 + 判读**下沉到本文件一次跑完：模型只调
一次 `run_skill`，拿回结构化证据与确定性结论，只负责按模板写作（LLM 往返 20+ → 2-3）。

**数据源**（全部复用既有工具，单一真源，不另建取数链）：
  · screen_pool          七池聚合 + 均线/换手过滤（候选宇宙；返回值是落盘渐进披露版，
                         全量必须读 `path` 里的 `filtered.kept` / `pools`，top5 ≠ 全量）
  · stock_rank(limit)    涨停/跌停/炸板三池计数 + 炸板率（工具已算好，不重算）
  · market_flow_realtime / market_flow_daily  大盘资金方向与多日序列
                        （state 块只在 intraday 模式取：其余模式取它是 30s+ 的纯浪费）
  · scan_eltdx_auction   **执行日**（next_trade_day）开盘竞价承接；执行日未落库
                        （收盘后/09:25 前）就如实标"未获取"，不用数据日早盘竞价顶替
  · get_kline            候选批量日线（≤20 只一次取）；`summary` 已给 ma5/10/20、
                         vol_ratio、high/low_20d——禁止再从明细逐根算

**判据**（与 SKILL.md v2 维度 0-6 对齐，只保留可确定性计算的部分）：
  涨停≠可买 > 位置赔率（dist_ma20/pos20）> 支撑结构 > 量价 > 市场状态 > 可执行性。
  多维投票：同向 ≥2 且与反向差值 ≥2 才给方向，否则观察/证据不足；不产数值、不排名。

**易错点**：
  · 任何数据源失败 → 写 `source_errors` + `unknowns`，绝不回落 0、绝不编；
  · 竞价数据盘中可能未落库 → 2进3 只按封板质量判，不写抢筹；
  · 本文件不读 references/，判据已在此与 SKILL.md 输出规则中闭环。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

#: run_skill 默认入口（skill_run.py 的 SKILL_DEFAULT_ENTRY 语义）
SKILL_DEFAULT_ENTRY = "run"


# ── 小工具 ──────────────────────────────────────────────────────────────

def _envf(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except (TypeError, ValueError):
        return default


def _envi(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except (TypeError, ValueError):
        return default


def _num(v: Any) -> Optional[float]:
    """宽松取数：None/空串/坏值 → None（不回落 0）。"""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


def _yi(v: Any) -> Optional[float]:
    f = _num(v)
    return round(f / 1e8, 2) if f is not None else None


def _safe(label: str, fn, *args, **kwargs) -> Tuple[Optional[dict], Optional[str]]:
    """调用数据源：成功返回 (dict, None)，失败返回 (None, "label: 原因")。"""
    try:
        r = fn(*args, **kwargs)
    except Exception as e:  # 数据源失败绝不拖垮整轮：显式记录，交给 unknowns
        return None, f"{label}: {type(e).__name__}: {e}"
    if not isinstance(r, dict):
        err = getattr(r, "error", "") or type(r).__name__
        return None, f"{label}: {err}"
    if r.get("error") and not r.get("data"):
        return None, f"{label}: {r.get('error')}"
    return r, None


def _resolve_day(day: str) -> str:
    """数据日 = **已完结**交易日（盘中不锚"正在形成的今天"）。

    09:15 后 `current_data_day()` 会翻到"今天"，但当日涨停/炸板池与日线要到收盘
    才落库；按今天去要，本地必空 → 回落远端 akshare → 超时 → 整轮失败
    （2026-12-18 09:30 实测候选池全空）。锚点归一与 `screen_pool` 工具同一份实现。
    """
    d = (day or "").strip()[:10]
    try:
        from ....tools.finance.screen_pool import _settled_day
        return _settled_day(d)
    except Exception:
        if d:
            return d
        try:
            from .....utils.trading_calendar import current_data_day
            return str(current_data_day())[:10]
        except Exception:
            return ""


def _next_day(day: str) -> str:
    """数据日的下一交易日 = **竞价候选的执行窗口**。

    注意（2026-12-18 用户实测）：凌晨/盘前跑时 `current_data_day()` 返回上一交易日，
    报告若写"明日竞价"会与墙钟的"今天"冲突（002045 那样：数据日 12-17 的"明日"
    就是 12-18 今天开盘）。一律用日期锚定，不写"明日"。
    """
    try:
        from .....utils.trading_calendar import next_trading_day
        return str(next_trading_day(day))[:10]
    except Exception:
        return ""


# ── 取数 ────────────────────────────────────────────────────────────────

def _fetch_screen(day: str) -> Tuple[Optional[dict], Optional[str]]:
    """七池 + 过滤。返回 {"kept": {code: rec}, "pools": {name: {code: rec}}, "counts"}。"""
    from ....tools.finance.screen_pool import screen_pool
    res, err = _safe("screen_pool", screen_pool, day)
    if res is None:
        return None, err
    kept: Dict[str, Any] = {}
    pools: Dict[str, Any] = {}
    p = str(res.get("path") or "")
    # 落盘渐进披露：全量在 path 文件里；读不到就退化为 top5（候选变少但诚实）
    if p and os.path.isfile(p):
        try:
            with open(p, encoding="utf-8") as fh:
                data = json.load(fh)
            kept = ((data.get("filtered") or {}).get("kept")) or {}
            pools = data.get("pools") or {}
        except Exception as e:
            return None, f"screen_pool 落盘文件读取失败: {type(e).__name__}: {e}"
    return {"kept": kept, "pools": pools,
            "counts": res.get("counts") or {},
            "meta": res.get("filtered_meta") or {},
            "missing": res.get("missing") or []}, None


def _fetch_limit(day: str) -> Tuple[Optional[dict], Optional[str]]:
    from ....tools.finance.stock_rank_tools import stock_rank
    return _safe("stock_rank", stock_rank, view="limit", date=day)


def _fetch_flow_rt(detail: bool) -> Tuple[Optional[dict], Optional[str]]:
    """大盘实时资金：detail 决定是否附 state/overview。

    state（板块宽度/守恒比/斜率）只在 intraday 块用得到，但它要跑两次全市场板块
    聚合 + 5m 板块窗口（实测 30s+）。收盘后/盘前只取方向与净额，置 detail=False。
    overview/main_net_options 本技能从不消费，两种模式都不取（省一次市场概览）。
    """
    from ....tools.finance.market_flow import market_flow_realtime
    return _safe("market_flow_realtime", market_flow_realtime,
                 with_overview=False, with_state=detail)


def _fetch_flow_daily(days: int) -> Tuple[Optional[dict], Optional[str]]:
    from ....tools.finance.market_flow import market_flow_daily
    return _safe("market_flow_daily", market_flow_daily, days=days)


def _fetch_auction(next_day: str) -> Tuple[Optional[dict], Optional[str]]:
    """竞价承接：必须取**执行日**（next_day）的开盘竞价，不是数据日那场。

    【为什么】`overnight_ratio/gap_pct` 描述的是"某日开盘竞价 vs 前一交易日收盘竞价"，
    是那一场集合竞价的强度。数据日 09:25 那场只能解释数据日自己怎么开的，
    拿它标注明日"竞价强承接"属跨日错配（2026-12-19 实测：002583 用 12-18 早盘竞价
    被写成 12-21 竞价强承接）。执行日竞价未落库（收盘后/09:25 前）就如实标未获取。
    """
    if not next_day:
        return None, "scan_eltdx_auction: 下一交易日不可解析"
    from ....tools.finance.eltdx_auction_tools import scan_eltdx_auction
    return _safe("scan_eltdx_auction", scan_eltdx_auction,
                 date=next_day, top_n=_envi("QD_SCR_AUCTION_TOPN", 60),
                 min_amount_yi=_envf("QD_SCR_AUCTION_MIN_YI", 0.5))


def _trim_kline_to_day(res: dict, day: str) -> dict:
    """把 get_kline 结果裁到**数据日**，重算 summary（同 `_kline_summary` 口径）。

    【为什么必须裁】`get_kline` 盘中会给当日补一根 snapshot 合成根（open/high/low=None，
    close=最新价）。数据日取上一交易日时，这根"今天"的半截日线会被算进 ma10/ma20/
    pos20 → 同一数据日两次运行给出不同乖离（实测 09:07 与 09:43 的 603232：25.01%
    vs 24.48%；600719 结构 多头→震荡），报告却写着"截至 12-17 收盘"。
    裁掉后重算 summary，指标严格止于数据日收盘。
    """
    if not day or not isinstance(res, dict):
        return res
    from ....tools.finance._analysis_utils import _kline_summary
    data = res.get("data") or {}
    kept: Dict[str, list] = {}
    changed = False
    for code, rows in data.items():
        lst = list(rows or [])
        keep = [r for r in lst if str(r.get("t") or "")[:10] <= day]
        if len(keep) != len(lst):
            changed = True
        kept[code] = keep
    if not changed:
        return res
    out = dict(res)
    out["data"] = kept
    summ: Dict[str, Any] = {}
    for code, rows in kept.items():
        try:
            # last_bar_ts 只在盘中做量能时间归一；数据日已收盘 ⇒ 不传
            summ[code] = _kline_summary(rows, timeframe="1D")
        except Exception:
            summ[code] = ((res.get("summary") or {}).get(code) or {})
    out["summary"] = summ
    out["as_of"] = day
    return out


def _fetch_kline(codes: List[str], day: str = "") -> Tuple[Optional[dict], Optional[str]]:
    if not codes:
        return None, "get_kline: 无候选代码"
    from ....tools.finance.kline_tools import get_kline
    res, err = _safe("get_kline", get_kline, codes=",".join(codes[:20]),
                     timeframe="1D", days=_envi("QD_SCR_KLINE_DAYS", 30))
    if res is not None:
        res = _trim_kline_to_day(res, day)
    return res, err


# ── 候选与事实 ──────────────────────────────────────────────────────────

def _kept_rows(kept: Dict[str, Any], zt_map: Dict[str, Any],
               broken_map: Dict[str, Any]) -> List[dict]:
    """可买候选：kept（已过均线多头+换手）∪ 炸板未回封；封板中的票剔除。"""
    rows: List[dict] = []
    seen = set()
    for src in (kept, broken_map):
        for code, rec in (src or {}).items():
            if not isinstance(rec, dict) or code in seen:
                continue
            seen.add(code)
            rows.append({"_code": str(code), **rec})
    out: List[dict] = []
    for rec in rows:
        code = str(rec.get("stock_code") or rec.get("_code") or "")
        if not code or code in zt_map:
            continue
        out.append({
            "code": code,
            "name": str(rec.get("stock_name") or ""),
            "pools": [str(x) for x in (rec.get("pools") or [])][:4],
            "pool_count": int(_num(rec.get("pool_count")) or 0),
            "turnover": _num(rec.get("turnover_rate")),
            "seal_yi": _yi(rec.get("seal_amount")),
            "zt_streak": int(_num(rec.get("continuous_zt_days")) or 0),
            "open_count": int(_num(rec.get("open_count")) or 0),
            "limit_up": False,
        })
    # 确定性排序：多池交集优先 → 换手更活跃优先 → 代码升序兜底
    out.sort(key=lambda r: (-r["pool_count"], -(r["turnover"] or 0), r["code"]))
    return out


def _zt_rows(zt_map: Dict[str, Any],
             leads: Optional[Dict[str, Dict[str, Any]]] = None) -> List[dict]:
    """竞价候选：今日封板票（含首板）。排序=龙头优先 → 离 2 板最近 → 封单厚度。

    `leads` 来自 `_leader_map`：早盘只做龙头（2026-12-18 用户裁定），所以龙头排最前，
    跟风/孤票排在后面并带 lead_type 标注（判定在 `_judge_auction` 里降档）。
    """
    leads = leads or {}
    out: List[dict] = []
    for code, rec in (zt_map or {}).items():
        if not isinstance(rec, dict):
            continue
        ld = leads.get(str(code)) or {}
        out.append({
            "code": str(code),
            "name": str(rec.get("stock_name") or ""),
            "stage": int(_num(rec.get("continuous_zt_days")) or 0),
            "seal_yi": _yi(rec.get("seal_amount")),
            "open_count": int(_num(rec.get("open_count")) or 0),
            "turnover": _num(rec.get("turnover_rate")),
            "board": str(rec.get("sector") or ""),
            "zt_time": str(rec.get("zt_time") or ""),
            "lead_type": ld.get("lead_type"),
            "lead_role": ld.get("lead_role"),
            "theme": ld.get("theme"),
            "theme_kind": ld.get("theme_kind"),
            "theme_zt_count": ld.get("theme_zt_count"),
            "lead_rank": ld.get("lead_rank"),
        })
    order = {"龙头": 0, "跟风": 1, "孤票": 2}
    out.sort(key=lambda r: (order.get(r.get("lead_type"), 3), abs(2 - r["stage"]),
                            -(r["seal_yi"] or 0), r["code"]))
    return out


#: 非题材标签（属性/指数/地域/财报类）：它们成分动辄上千，不能当"板块效应"。
#: 可用 `QD_SCR_TAG_NOISE`（逗号分隔）整体覆盖；后缀规则见 `_is_noise_tag`。
_TAG_NOISE_DEFAULT = (
    "融资融券,沪股通,深股通,专精特新,次新股,证金持股,机构重仓,基金重仓,社保重仓,"
    "预盈预增,转债标的,ST板块,标普道琼斯A股,MSCI中国,富时罗素,HS300_,上证50_,中证500_"
)


def _tag_noise() -> set:
    raw = os.getenv("QD_SCR_TAG_NOISE") or _TAG_NOISE_DEFAULT
    return {t.strip() for t in raw.split(",") if t.strip()}


def _is_noise_tag(tag: str, noise: set) -> bool:
    """属性/地域/财报类标签：不构成"题材板块"。"""
    return (tag in noise or tag.endswith("板块") or tag.endswith("自贸区")
            or "新区" in tag or tag.endswith("预增") or tag.endswith("重仓"))


def _auc_window() -> Tuple[str, str]:
    """竞价有效窗口（默认 09:25~09:35，env 可调）。

    用户口径（2026-12-18）：集合竞价 09:25 出结果，09:35 前开盘瞬封仍算竞价承接；
    09:35 之后的涨停属盘中拉升，**不进竞价清单**，也不参与"日内领涨"判定。
    """
    start = os.getenv("QD_SCR_AUC_WIN_START") or "09:25"
    end = os.getenv("QD_SCR_AUC_WIN_END") or "09:35"
    return start, end


def _in_auction_window(zt_time: str) -> bool:
    t = str(zt_time or "")[:8]
    if len(t) < 5:
        return False
    start, end = _auc_window()
    return f"{start}:00" <= (t if len(t) == 8 else f"{t}:00") <= f"{end}:59"


def _leader_map(zt_map: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """龙头 / 跟风 / 孤票判定（确定性，2026-12-18 用户裁定口径）。

    【口径 —— 谁先领涨谁是龙头】
      · 组内当日**涨停时间最早**者 = `日内领涨`龙头；
      · 组内**最高板（≥2 板且严格高于最早那只）**也算龙头 = `空间高度`；
        两者是同一只 ⇒ `双料`；
      · 分组优先**细分行业**（成员 ≥2），行业单只时退回**概念题材**（剔除属性/地域
        噪声后成员 ≥2）；两者都没有 ⇒ 孤票；
      · 一票多组时**行业 > 题材硬优先**：只要有成员 ≥2 的行业组，就只用行业组
        定向（哪怕在行业组里是跟风），概念组不再翻案。

    【为什么行业优先】概念标签会把不同炒作线并成一组：实测 002045 国光电器与
    300608 思特奇同挂"华为概念 10 家"，但前者炒消费电子、后者炒软件/信创；按概念
    比时间，002045 差 3 秒被判跟风。行业口径下 002045 是消费电子板块内最早涨停的
    （09:30:24），与用户判断一致。
    【为什么仍保留题材】行业名有截断、一票挂多行业，且不少票行业成分只有自己，
    单靠行业会漏掉真实题材聚集（如传感器 2 家）。

    取数失败返回空表 → 候选不带 lead_type，`_judge_auction` 按"未定级"处理（早盘不做）。
    """
    codes = [str(c) for c in (zt_map or {})]
    if not codes:
        return {}
    try:
        from app.data_sources.screen_query import _tag_map  # 私有只为读标签，与板块聚合同源
        ind_map = _tag_map("industry", codes) or {}
        con_map = _tag_map("concepts", codes) or {}
    except Exception:
        return {}
    noise = _tag_noise()

    def _height(c: str) -> int:
        r = zt_map.get(c) or {}
        return int(_num(r.get("wave_zt") or r.get("continuous_zt_days")) or 0)

    def _time(c: str) -> str:
        return str((zt_map.get(c) or {}).get("zt_time") or "99:99:99")

    def _seal(c: str) -> float:
        return float(_num((zt_map.get(c) or {}).get("seal_amount")) or 0)

    def _members(tag_src: Dict[str, List[str]]) -> Dict[str, List[str]]:
        acc: Dict[str, List[str]] = {}
        for c in codes:
            for t in tag_src.get(c, []):
                acc.setdefault(t, []).append(c)
        return {t: m for t, m in acc.items() if len(m) >= 2}

    con_src = {c: [t for t in con_map.get(c, []) if not _is_noise_tag(t, noise)] for c in codes}
    groups: List[Tuple[str, str, List[str]]] = []
    for kind, src in (("industry", ind_map), ("concept", con_src)):
        for name, mem in _members(src).items():
            groups.append((kind, name, mem))

    roles: Dict[str, Dict[str, str]] = {}   # code -> {组key: 角色}
    ranks: Dict[str, Dict[str, int]] = {}   # code -> {组key: 组内时间名次}
    size: Dict[str, int] = {}
    for kind, name, mem in groups:
        key = f"{kind}|{name}"
        size[key] = len(mem)
        ordered = sorted(mem, key=lambda c: (_time(c), -_height(c), -_seal(c)))
        lead, top = ordered[0], max(mem, key=lambda c: (_height(c), -_seal(c), _time(c)))
        for i, c in enumerate(ordered, 1):
            ranks.setdefault(c, {})[key] = i
        day_ok = _in_auction_window(_time(lead))
        if day_ok:
            roles.setdefault(lead, {})[key] = "双料" if top == lead else "日内领涨"
        if top != lead and _height(top) >= 2 and _height(top) > _height(lead):
            roles.setdefault(top, {})[key] = "空间高度"
        elif not day_ok and _height(top) >= 2:
            # 最早那只太晚（不算领涨）时，组内最高板仍是空间龙头
            roles.setdefault(top, {})[key] = "空间高度"

    def _pick(c: str, keys) -> str:
        # 成员多者 → 组内名次靠前 → key 字典序（确定性）
        return sorted(keys, key=lambda k: (-size.get(k, 0), ranks.get(c, {}).get(k, 99), k))[0]

    # 归属组按**行业 > 题材**的硬优先级收集：一只票只要有成员≥2 的行业组，
    # 就只用行业组定向（哪怕在行业组里是跟风），不再用概念组翻案。
    # 为什么必须硬优先：603266 在 汽车零部件(5 家) 里排第 3 是跟风，但在
    # 传感器(2 家) 里排第 1——若按"能当龙头就当"，它会被概念口径抬成龙头。
    owner: Dict[str, List[str]] = {}
    for kind, name, mem in groups:
        for c in mem:
            owner.setdefault(c, []).append(f"{kind}|{name}")

    out: Dict[str, Dict[str, Any]] = {}
    for c in codes:
        all_keys = owner.get(c) or []
        ind_keys = [k for k in all_keys if k.startswith("industry|")]
        key = _pick(c, ind_keys or all_keys) if all_keys else None
        if not key:
            out[c] = {"lead_type": "孤票", "lead_role": None, "theme": None,
                      "theme_zt_count": 0, "lead_rank": None, "theme_kind": None}
            continue
        kind, name = key.split("|", 1)
        role = (roles.get(c) or {}).get(key)
        out[c] = {"lead_type": "龙头" if role else "跟风", "lead_role": role, "theme": name,
                  "theme_zt_count": size.get(key, 0),
                  "lead_rank": (ranks.get(c) or {}).get(key), "theme_kind": kind}
    return out


def _facts(code: str, kline: Optional[dict]) -> Dict[str, Any]:
    """单票事实：只读 get_kline 的 summary/明细尾根，不重算指标。"""
    rows = ((kline or {}).get("data") or {}).get(code) or []
    summ = ((kline or {}).get("summary") or {}).get(code) or {}
    closes = [float(x.get("c") or 0) for x in rows if float(x.get("c") or 0) > 0]
    close = closes[-1] if closes else None
    ma5, ma10, ma20 = summ.get("ma5"), summ.get("ma10"), summ.get("ma20")
    high20, low20 = summ.get("high_20d"), summ.get("low_20d")
    vol_ratio = summ.get("vol_ratio")
    ret5 = (round((close / closes[-6] - 1) * 100, 2)
            if close and len(closes) >= 6 else None)
    pos20 = (round((close - low20) / (high20 - low20) * 100, 1)
             if None not in (close, high20, low20) and high20 != low20 else None)
    dist_ma20 = round((close / ma20 - 1) * 100, 2) if close and ma20 else None
    if None in (close, ma5, ma10):
        structure = "未知"
    elif close > ma5 > ma10:
        structure = "多头"
    elif close < ma10 and (ma20 is None or close < ma20):
        structure = "空头"
    else:
        structure = "震荡"
    return {
        "close": round(close, 2) if close else None,
        "ma5": ma5, "ma10": ma10, "ma20": ma20,
        "ret5_pct": ret5, "pos20": pos20, "dist_ma20_pct": dist_ma20,
        "vol_ratio": vol_ratio, "structure": structure,
        "high_20d": high20, "low_20d": low20,
    }


# ── 判读（确定性） ──────────────────────────────────────────────────────

def _market_view(limit_res: Optional[dict], flow_rt: Optional[dict],
                 flow_daily: Optional[dict], broken_caution: float,
                 outflow_days: int) -> Dict[str, Any]:
    counts = (limit_res or {}).get("counts") or {}
    broken_rate = (limit_res or {}).get("broken_rate")
    summary = (flow_rt or {}).get("summary") or {}
    series = [x for x in ((flow_daily or {}).get("series") or []) if isinstance(x, dict)]
    # direction 是 flow_daily 的**并列序列**（series 元素只有净额），不能从 series 里取
    seq_all = [str(x) for x in ((flow_daily or {}).get("direction_seq") or []) if x]
    seq = seq_all[-5:]
    nets = [_num(x.get("main_net_yi")) for x in series[-5:]]
    nets = [x for x in nets if x is not None]
    net5 = round(sum(nets), 2) if nets else None
    last3 = seq[-3:]
    cautious = bool(
        (broken_rate is not None and broken_rate > broken_caution)
        or (len(last3) >= outflow_days and all(x == "outflow" for x in last3[-outflow_days:]))
    )
    frt = flow_rt or {}
    st = frt.get("state") or {}
    mk = st.get("market") or {}
    # 非盘中不取 state，时点改从返回体顶层 as_of/timestamp 读（与 state.market 同源同值）
    net_as_of = (mk.get("as_of") or mk.get("timestamp")
                 or frt.get("as_of") or frt.get("timestamp"))
    return {
        "zt": counts.get("zt"), "dt": counts.get("dt"),
        "broken": counts.get("broken"), "broken_rate": broken_rate,
        "main_net_yi": summary.get("main_net_yi"),
        "intraday_direction": summary.get("direction"),
        # 主力净额来自**当日盘中快照**（与数据日不是同一天）：必须写明时点，
        # 不得标成"数据日收盘值"——实测 09:30 与 09:43 两轮为 -72.33 / +13.56 亿，
        # 差异全部来自盘中累计在变。
        "main_net_as_of": net_as_of,
        "main_net_caliber": "当日盘中累计快照（非数据日收盘）",
        "direction_seq_5d": seq,
        "net5_sum_yi": net5,
        "last_net_yi": nets[-1] if nets else None,
        "cautious": cautious,
    }


def _judge_buyable(f: Dict[str, Any], market: Dict[str, Any]) -> Dict[str, Any]:
    """六档 verdict 的确定性版本：买不进已在外面分流；这里判其余五档。"""
    dist, pos = f.get("dist_ma20_pct"), f.get("pos20")
    # ① 深亏高发区（位置三项同时高）
    if dist is not None and pos is not None and dist > 15 and pos > 95:
        return {"verdict": "深亏高发区", "score": -3,
                "reasons": [f"乖离MA20={dist}%>15", f"20日位置={pos}>95"]}
    score, reasons = 0, []
    struct = f.get("structure")
    if struct == "多头":
        score += 2
        reasons.append("均线多头")
    elif struct == "空头":
        score -= 2
        reasons.append("均线空头")
    elif struct == "未知":
        reasons.append("均线缺失")
    if dist is not None and dist > 15:
        score -= 1
        reasons.append(f"乖离MA20={dist}%")
    vr = f.get("vol_ratio")
    if vr is not None:
        if vr >= 1.5 and (pos is None or pos >= 60):
            score += 1
            reasons.append(f"放量({vr})且收盘高位")
        elif vr >= 1.5:
            score -= 1
            reasons.append(f"放量滞涨({vr})")
        elif vr < 1:
            reasons.append(f"缩量({vr})")
    if market.get("cautious") and score > 0:
        # 市场谨慎只作**降档修正**：降低多头证据，不把负分票往上抬（差值<2 落观察区）
        score -= 1
        reasons.append("市场谨慎(高炸板/连续流出)")
    tn = f.get("turnover")
    if tn is not None and tn < 2:
        score -= 1
        reasons.append(f"换手{round(tn, 2)}%<2")
    if score >= 2:
        verdict = "机会区"
    elif score <= -2:
        verdict = "偏空区"
    else:
        verdict = "观察区"
    if struct == "未知" and score > -2:
        verdict = "证据不足"
    return {"verdict": verdict, "score": score, "reasons": reasons}


def _horizons(f: Dict[str, Any], judged: Dict[str, Any],
              market: Dict[str, Any]) -> Dict[str, Any]:
    """三档方向：方向词五选一；只有 T+1 给把握度（其余不给概率）。"""
    score, verdict = judged["score"], judged["verdict"]
    ma5, ma10 = f.get("ma5"), f.get("ma10")
    stop = round((ma5 or 0) * 0.985, 2) if ma5 else None
    if verdict in ("买不进", "深亏高发区"):
        return {"T+1": {"direction": "证据不足", "reason": "位置/可执行性否决"}}
    t1 = "看多" if score >= 2 else ("看空" if score <= -2 else "中性")
    t3 = ("看多" if score >= 3 and not market.get("cautious")
          else ("看空" if score <= -2 else "中性"))
    t5 = ("看多" if score >= 4 and not market.get("cautious") else "中性")
    out: Dict[str, Any] = {
        "T+1": {"direction": t1,
                "confidence": (min(75, 55 + 5 * score) if t1 == "看多" else None),
                "trigger": f"站稳MA5({ma5})" if ma5 else None,
                "invalidate": f"跌破MA5({stop})" if stop else None},
        "T+3": {"direction": t3,
                "trigger": f"站稳MA10({ma10})" if ma10 else None,
                "invalidate": f"跌破MA10({ma10})" if ma10 else None},
        "T+5": {"direction": t5},
    }
    return out


def _session(next_day: str) -> Dict[str, Any]:
    """执行时点判定：竞价清单是"待执行 / 执行中 / 已过期"，还是该转盘中资金。

    用户口径（2026-12-18）：竞价窗口只有 09:25~09:35；10:30 还把竞价清单当行动项
    属过期信息。窗口过后同一批数据只剩复盘价值，盘中要看**实时资金**。
    """
    now = datetime.now()
    hhmm, today = now.strftime("%H:%M"), now.strftime("%Y-%m-%d")
    start, end = _auc_window()
    if not next_day or str(next_day)[:10] != today:
        mode, note = "postmarket", "收盘后选股：竞价清单供下一交易日开盘使用"
    elif hhmm < start:
        mode, note = "premarket", f"竞价待执行：{next_day} {start}~{end}"
    elif hhmm <= end:
        mode, note = "auction", f"竞价执行中（{start}~{end}），仅窗口内有效"
    else:
        mode, note = "intraday", (f"竞价窗口已于 {end} 截止：竞价候选仅作复盘，"
                                  "当前应看盘中实时资金")
    return {"mode": mode, "now": now.strftime("%Y-%m-%d %H:%M"),
            "auction_window": f"{start}~{end}", "auction_expired": mode == "intraday",
            "note": note}


def _now_quotes(codes: List[str]) -> Tuple[List[dict], Optional[str]]:
    """盘中实时涨幅/换手（当日快照口径）：只查这批票，窗口 8 天。"""
    if not codes:
        return [], None
    try:
        from app.data_sources.screen_query import cross_section
        cs = cross_section(features=["change_pct", "turnover_pct"], codes=codes) or {}
        rows = [{"code": str(r.get("code")), "change_pct": r.get("change_pct"),
                 "turnover_pct": r.get("turnover_pct")} for r in (cs.get("rows") or [])]
        return rows, None
    except Exception as e:
        return [], f"cross_section: {type(e).__name__}: {e}"


def _intraday_block(flow_rt: Optional[dict], market: Dict[str, Any],
                    now_rows: List[dict]) -> Dict[str, Any]:
    """盘中资金深度块：净额/斜率/宽度/轮动 + 板块榜 + 候选实时涨幅。

    只转述 market_flow_realtime 已给的事实（state.slope/breadth/rotation），不重算、
    不补零：字段缺失即 None，由报告如实写"未获取"。
    """
    st = (flow_rt or {}).get("state") or {}
    boards = st.get("boards") or {}

    def _names(view: Optional[dict], n: int = 5) -> List[str]:
        v = view or {}
        rows = v.get("top") or v.get("inflow_top") or []
        return [str(r.get("name")) for r in rows[:n] if isinstance(r, dict) and r.get("name")]

    return {
        "caliber": "当日盘中快照累计（非数据日收盘）",
        "main_net_yi": market.get("main_net_yi"),
        "main_net_as_of": market.get("main_net_as_of"),
        "direction": market.get("intraday_direction"),
        "slope": st.get("slope"),
        "breadth": st.get("breadth"),
        "rotation": st.get("rotation"),
        "top_industry": _names(boards.get("industry")),
        "top_concept": _names(boards.get("concept")),
        "boards_available": {"industry": bool((boards.get("industry") or {}).get("available")),
                             "concept": bool((boards.get("concept") or {}).get("available"))},
        # 板块榜残缺时宽度/守恒比会失真（实测净额为流出而 breadth=100%）：
        # 如实带出偏斜标记，报告不得用宽度反驳净额方向。
        "boards_skewed": {"industry": bool((boards.get("industry") or {}).get("skewed")),
                          "concept": bool((boards.get("concept") or {}).get("skewed"))},
        "watch_now": now_rows,
        "rule": ("盘中只谈当日实时资金；竞价窗口外的竞价候选不得作为当前行动项；"
                 "个股实时涨幅/换手取快照，缺失即未获取"),
    }


def _judge_auction(c: Dict[str, Any], au: Optional[dict],
                   lead_type: Optional[str] = None,
                   in_window: bool = True) -> Dict[str, Any]:
    """竞价候选判定（封板质量 + 竞价承接 + 龙头门禁 + 竞价窗口）。

    龙头门禁（2026-12-18 用户裁定「早盘只做龙头」）：封板质量再好，只要不是龙头
    （跟风/孤票/未定级），早盘都不进接力——降为「观察（X，早盘不做）」。
    竞价窗口（09:25~09:35）：之后才封板的票不属于竞价承接，同样不进接力清单。
    """
    stage = int(c.get("stage") or 0)
    seal = c.get("seal_yi")
    oc = int(c.get("open_count") or 0)
    turn = c.get("turnover")
    reasons: List[str] = []
    if stage >= 4:
        return {"verdict": "回避", "reasons": [f"{stage}板高位，分歧概率显著"]}
    if stage >= 3:
        return {"verdict": "仅T+1博弈", "reasons": [f"{stage}板，默认只配T+1"]}
    if not in_window:
        return {"verdict": "观察（非竞价窗口，早盘不做）",
                "reasons": [f"涨停 {c.get('zt_time')} 晚于竞价窗口 {_auc_window()[1]}"]}
    if turn is not None and turn < 1:
        return {"verdict": "观望", "reasons": [f"换手{round(turn, 2)}%：一字缩量未换手"]}
    if oc >= 2:
        return {"verdict": "观望", "reasons": [f"开板{oc}次，承接弱"]}
    if seal is not None and seal >= _envf("QD_SCR_SEAL_MIN_YI", 0.5) and oc == 0:
        verdict = "可接力"
        reasons.append(f"封单{seal}亿、开板0次")
        if au:
            ratio = _num(au.get("overnight_ratio"))
            if ratio is not None and ratio >= 5 and (_num(au.get("gap_pct")) or 0) > 0:
                verdict = "可接力(竞价强承接)"
                reasons.append(f"隔夜承接比{ratio}")
            elif ratio is not None and ratio < 1:
                reasons.append(f"隔夜承接弱({ratio})")
        else:
            reasons.append("竞价数据未获取，仅按封板质量")
        if lead_type != "龙头":
            grade = lead_type or "未定级"
            return {"verdict": f"观察（{grade}，早盘不做）",
                    "reasons": [f"{grade}：早盘只做龙头（先领涨/最高板）"] + reasons[:2]}
        role = c.get("lead_role") or "龙头"
        reasons.append(f"{role}（{c.get('theme') or '-'} {c.get('theme_zt_count') or 0} 家）")
        return {"verdict": verdict, "reasons": reasons}
    return {"verdict": "观察", "reasons": reasons or ["封板质量中性"]}


def _summarize(cands: List[dict], auc: List[dict], next_day: str = "",
               session: Optional[Dict[str, Any]] = None,
               market: Optional[Dict[str, Any]] = None,
               day: str = "") -> Dict[str, Any]:
    """生成首行结论（确定性）：可买只统计 candidates 的机会区；竞价候选单列。

    为什么必须由技能生成：2026-12-18 首跑实测，模型把 auction_candidates 里
    「可接力」的封板票写进首行「可买 2 只」，违反「涨停≠可买」硬规则；同时给
    竞价候选编了 horizons（该字段只在 candidates 上存在）。首行与分桶由代码给出，
    模型只负责转述，才能保证口径不被自由发挥破坏。

    竞价窗口用**日期锚定**（next_day），不写"明日"——凌晨/盘前跑时"明日"会与
    用户墙钟的"今天"打架（002045：数据日 12-17 的下一交易日就是 12-18 今天开盘）。
    """
    buy = [c for c in cands if c.get("verdict") == "机会区"]
    avoid = [c for c in cands if c.get("verdict") in ("偏空区", "深亏高发区")]
    avoid += [a for a in auc if a.get("verdict") == "回避"]
    relay = [a for a in auc if str(a.get("verdict") or "").startswith("可接力")]
    skip = [a for a in auc if "早盘不做" in str(a.get("verdict") or "")]

    def _fmt(rows: List[dict]) -> str:
        return "、".join(f"{r.get('code')} {r.get('name')}".strip() for r in rows[:8])

    # 可买必须带执行日锚定：凌晨/盘前跑时数据日是上一交易日，"可买"实际是
    # 下一交易日开盘可参与的票；只写「可买 N 只」会与用户墙钟的今天错位
    # （2026-12-19 实测报告标题写成「明日（12-21）」，属相对日期歧义）。
    _exec = next_day or "下一交易日"
    head = (f"**{_exec} 可买 {len(buy)} 只"
            + (f"：{_fmt(buy)}" if buy else "") + "**")
    sess = session or {}
    if sess.get("mode") == "intraday":
        # 竞价窗口已截止（用户口径）：不再把竞价清单当行动项，直接转盘中资金
        mn = (market or {}).get("main_net_yi")
        as_of = str((market or {}).get("main_net_as_of") or "")
        head += f"；竞价窗口（{sess.get('auction_window')}）已截止，转盘中资金"
        if mn is not None:
            head += f"（主力净额 {mn:+.2f} 亿{('，' + as_of[11:16]) if as_of else ''}）"
    elif relay:
        _win = f"{next_day} 开盘" if next_day else "下一交易日开盘"
        head += f"；{_win}竞价可接力 {len(relay)} 只：{_fmt(relay)}"
    if skip:
        head += f"；跟风/孤票早盘不做 {len(skip)} 只"
    if avoid:
        head += f"；回避 {len(avoid)} 只：{_fmt(avoid)}"
    return {
        # 标题也由技能给：相对日期（明日/今天）是模型自由发挥的重灾区，日期锚定后
        # 写作层只负责原样复制，不再自己造标题。
        "title": f"{_exec} 可买与竞价候选（数据截至 {day} 收盘）",
        "headline": head,
        "session_mode": sess.get("mode"),
        "auction_expired": bool(sess.get("auction_expired")),
        "today_buyable": [c.get("code") for c in buy],
        "auction_relay": [a.get("code") for a in relay],
        "auction_skip": [a.get("code") for a in skip],
        "avoid": [c.get("code") for c in avoid],
        "auction_window": next_day or "",
    }


# ── 入口 ────────────────────────────────────────────────────────────────

def run(day: str = "", max_candidates: int = 6, with_auction: bool = True) -> Dict[str, Any]:
    """全市场短中线选股（一次取数 + 确定性判读）。

    Args:
        day: 目标交易日 YYYY-MM-DD；空 = 当前数据日（盘前取上一交易日）
        max_candidates: 可买候选上限（默认 6，≤10）
        with_auction: 是否取竞价承接（盘中无数据时自动降级为"未获取"）

    Returns:
        {"ok", "day", "market", "candidates", "auction_candidates",
         "unknowns", "source_errors", "report_guide"}
    """
    day = _resolve_day(day)
    next_day = _next_day(day)
    max_n = max(1, min(int(max_candidates or 6), 10))
    unknowns: List[str] = []
    source_errors: Dict[str, str] = {}
    # 执行时点先定（纯本地时间计算，无取数），再按它决定要取多重的资金块：
    # state（板块宽度/守恒比/斜率）只有 intraday 块消费，其余模式取它是白跑 30s+。
    session = _session(next_day)

    # 串行取市场源（2026-12-18 用户裁定：撤回并行）。
    # screen_pool 的 snapshot 量能扫描是整轮的 IO 大头，与其它源并发只会互相抢页缓存/
    # 连接池、把单段耗时搅成不可复现的 31s 级噪声；串行后每段可独立计时定位。
    screen, e_sp = _fetch_screen(day)
    limit_res, e_lim = _fetch_limit(day)
    flow_rt, e_rt = _fetch_flow_rt(session["mode"] == "intraday")
    flow_daily, e_dl = _fetch_flow_daily(_envi("QD_SCR_FLOW_DAYS", 5))
    auction, e_au = _fetch_auction(next_day) if with_auction else (None, None)
    for key, err in (("screen_pool", e_sp), ("stock_rank", e_lim),
                     ("market_flow_realtime", e_rt), ("market_flow_daily", e_dl),
                     ("scan_eltdx_auction", e_au)):
        if err:
            source_errors[key] = err
    if e_sp:
        unknowns.append("候选宇宙未获取（screen_pool 失败）")
    if e_lim:
        unknowns.append("涨停/炸板计数未获取")
    if e_rt or e_dl:
        unknowns.append("大盘资金方向未获取")
    if with_auction and e_au:
        unknowns.append(f"{next_day or '下一交易日'} 竞价快照未落库"
                        "（执行日 09:25 后才有）：1进2/2进3 竞价承接无法验证，"
                        "竞价候选只能按封板质量判")
    if not with_auction:
        unknowns.append("未请求竞价维度")

    pools = (screen or {}).get("pools") or {}
    kept = (screen or {}).get("kept") or {}
    zt_map = pools.get("zt") or {}
    broken_map = pools.get("broken") or {}
    lhb_map = pools.get("lhb") or {}
    if not lhb_map:
        unknowns.append("龙虎榜净买未获取")

    buyable = _kept_rows(kept, zt_map, broken_map)
    leads = _leader_map(zt_map)
    auction_rows = _zt_rows(zt_map, leads)
    sel_buy = buyable[:max_n]
    sel_auc = auction_rows[:max_n]
    # 高板位（≥3 板）与"强封单但非龙头"的票即使排序靠后也进表：前者的结论是
    # 「回避/仅T+1」，后者是「早盘不做」——不展示反而让报告漏掉风险项与被剔除的大票
    # （实测 002045 强封单但概念口径下是孤票，不进表会让用户以为它凭空消失）。
    _seal_min = _envf("QD_SCR_SEAL_MIN_YI", 0.5)
    _seen_auc = {r["code"] for r in sel_auc}
    for r in auction_rows:
        notable = (int(r.get("stage") or 0) >= 3
                   or ((r.get("seal_yi") or 0) >= _seal_min
                       and int(r.get("open_count") or 0) == 0))
        if notable and r["code"] not in _seen_auc:
            sel_auc.append(r)
            _seen_auc.add(r["code"])
            if len(sel_auc) >= max_n + 4:
                break

    # 批量 K 线（一次 ≤20 只）：可买 + 竞价候选
    codes = [r["code"] for r in sel_buy] + [r["code"] for r in sel_auc]
    codes = list(dict.fromkeys(codes))[:20]
    kline, e_kl = _fetch_kline(codes, day)
    if e_kl:
        source_errors["get_kline"] = e_kl
        unknowns.append("候选 K 线未获取（方向/触发位不可算）")

    market = _market_view(limit_res, flow_rt, flow_daily,
                          _envf("QD_SCR_BROKEN_RATE_CAUTION", 25.0),
                          _envi("QD_SCR_OUTFLOW_DAYS", 3))

    # 可买候选：事实 + verdict + 三档方向
    au_map = {str(r.get("code")): r for r in ((auction or {}).get("top") or [])
              if isinstance(r, dict)}
    cands: List[dict] = []
    for c in sel_buy:
        f = _facts(c["code"], kline)
        judged = _judge_buyable({**f, "turnover": c["turnover"]}, market)
        cands.append({
            **c,
            **f,
            "verdict": judged["verdict"],
            "reasons": judged["reasons"][:4],
            "horizons": _horizons(f, judged, market),
        })

    # 竞价候选：封板质量 + 竞价承接
    auc_out: List[dict] = []
    for a in sel_auc:
        f = _facts(a["code"], kline)
        judged = _judge_auction(a, au_map.get(a["code"]), a.get("lead_type"),
                                _in_auction_window(a.get("zt_time")))
        auc_out.append({
            **a,
            "close": f.get("close"), "structure": f.get("structure"),
            "in_auction_window": _in_auction_window(a.get("zt_time")),
            "verdict": judged["verdict"], "reasons": judged["reasons"][:3],
        })

    if not cands and not auc_out:
        unknowns.append("候选为空：七池未产出或过滤后无票（空也是结论）")

    intraday = None
    if session["mode"] == "intraday":
        watch_codes = [r["code"] for r in (sel_auc + sel_buy)][:12]
        now_rows, e_now = _now_quotes(watch_codes)
        if e_now:
            source_errors["cross_section"] = e_now
            unknowns.append("盘中实时涨幅/换手未获取")
        intraday = _intraday_block(flow_rt, market, now_rows)

    return {
        "ok": True,
        "day": day,
        "next_trade_day": next_day,
        "caliber": {
            "market": "沪深指数成分合计（非全市场）",
            "candidate": "七池聚合 → MA10/MA20 多头 + 换手≥4% 过滤；封板票单独归竞价候选",
            "leader": ("龙头 = 同板块（细分行业优先，行业单只时用概念题材）内**当日涨停时间最早**"
                       "者（lead_role=日内领涨）；组内最高板（≥2 且高于最早那只）也算龙头"
                       "（空间高度），同一只记双料；其余跟风，无 ≥2 成员板块为孤票"),
            "verdict": "确定性投票（支撑/位置/量价/市场/可执行），非排序",
            "auction_window": (f"{_auc_window()[0]}~{_auc_window()[1]}（集合竞价+开盘瞬封）；"
                               "窗口内封板才算竞价承接，之后封板不进竞价清单"),
            "action_window": (f"数据截至 {day} 收盘；竞价候选的执行窗口 = {next_day} 开盘"
                              if next_day else f"数据截至 {day} 收盘"),
        },
        "market": market,
        "session": session,
        "intraday": intraday,
        "summary": _summarize(cands, auc_out, next_day, session, market, day),
        "candidates": cands,
        "auction_candidates": auc_out,
        # counts 只回计数（不含 counts.boards 的板块明细——那是页级大对象，会挤爆预览）
        "counts": {
            "universe": ((screen or {}).get("counts") or {}).get("universe"),
            "kept": ((screen or {}).get("counts") or {}).get("kept"),
            "pools": ((screen or {}).get("counts") or {}).get("pools") or {},
        },
        "unknowns": unknowns,
        "source_errors": source_errors,
        "report_guide": {
            "TITLE": (
                "标题**原样复制** summary.title（已带日期锚定）；"
                "全文禁止「明日/今天/次日」这类相对日期词，一律写具体日期。"
            ),
            "HEADLINE": (
                "首行**原样复制** summary.headline。可买只统计 candidates 里 "
                "verdict=机会区；auction_candidates（含首板/2板「可接力」）不得并入"
                "「可买」——它们是 next_trade_day 开盘的竞价候选，不是数据日当天可买。"
            ),
            "AUCTION": (
                "auction_candidates **没有 horizons**：只写封单/开板/换手/竞价承接与 "
                "verdict；严禁为其编造 T+1 方向、触发位或证伪位。"
                "竞价承接（隔夜承接比/gap）取自 next_trade_day 那场集合竞价；"
                "unknowns 标注未落库时只能写「竞价数据未获取，仅按封板质量」，"
                "不得拿数据日早盘的竞价数值冒充执行日竞价。"
            ),
            "LEADER": (
                "早盘只做龙头：auction_candidates 的 lead_type/lead_role 必须如实写出"
                "（龙头=先领涨或空间高度 / 跟风 / 孤票）+ theme + theme_zt_count + lead_rank；"
                "verdict 含「早盘不做」的票（跟风/孤票/非竞价窗口）只能写进「不做/回避」一栏，"
                "严禁改写成可接力或建议竞价买入。"
            ),
            "AUCTION_WINDOW": (
                "竞价窗口仅 09:25~09:35：窗口内封板才算竞价承接；"
                "09:35 之后封板的票（in_auction_window=false）不进竞价可接力，"
                "也不得把其涨停时间当作竞价强度。"
            ),
            "SESSION": (
                "先看 session.mode：premarket=竞价待执行、auction=执行中、"
                "intraday=竞价窗口已截止、postmarket=收盘后待下一交易日。"
                "mode=intraday 时**禁止**把竞价候选写成当前行动项（只能作复盘），"
                "主段改写 intraday 块：主力净额(含时点)/方向/斜率/行业与概念宽度/"
                "轮动守恒比/板块榜/watch_now 的实时涨幅与换手；缺失字段写「未获取」。"
            ),
            "HORIZONS": "horizons 只存在于 candidates，直接照抄，不改判。",
            "OUTPUT_FORM": (
                "② 可买候选表（代码/名称/池(pools)/结构/换手/判定/依据，取自 candidates）；"
                "③ 竞价候选表（代码/名称/板高(stage)/封单/龙头档/判定，取自 auction_candidates）；"
                "④ 重点票只对 candidates 写 horizons；⑤ 风险一句（炸板率/连板高度/仓位）。"
            ),
            "NUMBERS": (
                "数字只用本返回体（market/summary/candidates/auction_candidates）；"
                "unknowns 里列的维度写「未获取」；禁止引用未返回的数字或自行排名。"
                "禁止自算分数：炸板率直接写 market.broken_rate（分母是 涨停+炸板，"
                "不是 涨停数），不要写「27/48」这类自拼比例。"
            ),
            "MARKET_CALIBER": (
                "market.main_net_yi 是**当日盘中累计快照**（时点见 market.main_net_as_of），"
                "与数据日不是同一天；写市场环境时必须标出这个时点，不能署成数据日收盘值。"
                "net5_sum_yi / direction_seq_5d 才是日线口径。"
            ),
            "VERDICT": "verdict 与 horizons 已定；按字段写，不改判、不二次投票。",
            "NO_TOOLS": "本技能已一次取全：不要再 read/grep/bash/调其他工具；"
                        "同参重跑会被去重短路，别当验证。",
        },
    }