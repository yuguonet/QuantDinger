# -*- coding: utf-8 -*-
"""market_breadth — 市场实时强度（大盘五档 + 大小盘分化 + 板块截面），盘中/盘后同一口径。

【为什么需要这个工具】盘中的「大盘强弱」原先拼不出来：涨停/跌停/炸板来自日频
`stock_rank(date=数据日)`，而盘中数据日 = **上一交易日** ⇒ 拿到的是昨日的家数；
全市场涨跌家数与指数涨幅压根没取；`market_flow` 的 `breadth_in_pct` 是**板块净流入
宽度**（其注释明确禁止当涨跌家数用）。本工具一次给出实时的事实，不掺预测。

【口径（全部实时，盘中即当日此刻）】
  · 宽度：`snapshot_latest` —— 每票只取**最新一拍**（`DISTINCT ON (symbol)`），
    实测 4.5s。**不用 `cross_section`**：那个走 `snap_panel(days=1)`，窗口下限 8 个
    自然日（为 vol_ratio 的前 5 日同刻均值留的），实时横截面被拖着扫全市场 8 天快照，
    实测 11~15s（历史日口径仍归 `snap_panel`，与本工具无关）
  · 情绪（默认走快照估算）：封板 = `change_pct ≥ 该板涨停幅度`；炸板 = `high_pct`
    曾触及涨停但未封住；炸板率 = broken ÷ (zt + broken)
    + 可选 `with_pool=True` 拉当日三池（`dragon_limit.get_*_pool`，按真实封板价，最准，
      但远端 12s 且并发不掉，故默认关闭；实测两者只差约 3 只）
  · 指数：`get_index_quote` 的上证/深证/创业板/科创50 实时涨幅
  · 大小盘分化：上证涨幅 − 小盘指数涨幅，叠加涨跌家数比（跌多而指数跌不动 = 权重护盘）

【强弱怎么给：分维度五档 + 撕裂，**不给综合档**】
  三个维度（宽度/情绪/指数）各自 -2…+2 → 五档文案，但**不合成"整体弱/中/强"**：
  市场常是撕裂的（2026-12-21 13:39 实测：宽度 4570涨/883跌=强，而上证 +0.14%、
  科创50 −0.64%=中性），取中位会把矛盾抹成"中性"，等于用算术掩盖结构。
  两维档位差 ≥2 档时 `split.level="撕裂"` 并指明谁强谁弱，结论交模型。
  阈值全走 env（`QD_MKT_*`），不写死。

【易错点】
  · `limit_pool` 抛错 → None（**未获取**）；返回 `[]` → 0（**确无**）。两者绝不能混，
    否则"取数失败"会被写成"今天没有涨停"。
  · 炸板率的分母是 `zt + broken`（当日曾触及涨停的全部），不是 `zt`。
  · 涨跌家数用**全市场**（含北交所），板块宽度不能拿来顶替。
  · 非交易时段 `resolve_as_of` 会落 15:00；指数与 snapshot 的口径可能不同步，
    故每块都带自己的 `as_of`，`meta.caliber` 汇总。

【市场语境（2026-12-27 自 screen_pool 迁入）】
  · 市场分析归 market_breadth / market_flow 两文件所有；选股（screen_pool）不再产出
    市场语境，SKILL 改由 `market_breadth()` 直接取这三块。
  · 三源合成：涨跌停/炸板率（stock_rank limit）+ 当日资金方向/净额（market_flow_realtime）
    + 5 日净额与方向序列（market_flow_daily）→ `market` 视图（缺项 None 不猜）。
  · 板块资金聚焦 = `_sector_focus`（盘中读 market_flow_realtime.state.boards；盘后读
    sector_flow_daily 的 3/5/20 日累计）。
  · 两层事实 = `_offhours_regime`（盘后）/ `_intraday_regime`（盘中）。
  · `market_breadth()` 工具默认（with_context=True）把 `market` / `sector_focus` / `regime`
    三块一起返回：完整数据给出去，用哪些/怎么判由技能决定。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from ...log import logger


def _envf(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except (TypeError, ValueError):
        return default


def _num(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


#: 五档标签（-2…+2 → 文案）。判定只用离散档位，不给分数。
_GRADES = {-2: "弱", -1: "偏弱", 0: "中性", 1: "偏强", 2: "强"}


def _grade_up_ratio(up: Optional[int], dn: Optional[int]) -> Optional[int]:
    """宽度档：涨家数占比，五档。"""
    if up is None or dn is None or (up + dn) <= 0:
        return None
    r = up / float(up + dn)
    for thr, g in ((_envf("QD_MKT_UP_G2", 0.68), 2), (_envf("QD_MKT_UP_G1", 0.56), 1),
                   (_envf("QD_MKT_UP_G_1", 0.44), 0), (_envf("QD_MKT_UP_G_2", 0.32), -1)):
        if r >= thr:
            return g
    return -2


def _grade_sentiment(zt: Optional[int], dt: Optional[int],
                     broken_rate: Optional[float]) -> Optional[int]:
    """情绪档：涨停/跌停家数 + 炸板率（资金意志）。

    炸板率高 = 资金意志不坚定、连续性差；低 = 意志坚定。跌停多 = 市场弱。
    """
    if zt is None and dt is None and broken_rate is None:
        return None
    if (dt is not None and dt >= _envf("QD_MKT_DT_WEAK", 30)) or \
            (broken_rate is not None and broken_rate >= _envf("QD_MKT_BRK_WEAK", 40)):
        return -2
    if zt is not None and zt >= _envf("QD_MKT_ZT_STRONG", 80):
        # 炸板率缺失时**不满档**：没有"资金意志"这一维，最多算偏强，不能判最强。
        if broken_rate is None:
            return 1
        if broken_rate <= _envf("QD_MKT_BRK_STRONG", 20):
            return 2
    if (zt is not None and zt >= _envf("QD_MKT_ZT_MID", 40)) and \
            (dt is None or dt <= _envf("QD_MKT_DT_OK", 10)):
        return 1
    if (dt is not None and dt >= _envf("QD_MKT_DT_MID", 15)) or \
            (broken_rate is not None and broken_rate >= _envf("QD_MKT_BRK_MID", 30)):
        return -1
    return 0


def _grade_index(pct: Optional[float]) -> Optional[int]:
    """指数档：以上证涨幅为准（1% / 0.3% / -0.3% / -1% 四条线）。"""
    if pct is None:
        return None
    if pct >= _envf("QD_MKT_IDX_G2", 1.0):
        return 2
    if pct >= _envf("QD_MKT_IDX_G1", 0.3):
        return 1
    if pct > _envf("QD_MKT_IDX_G_1", -0.3):
        return 0
    if pct > _envf("QD_MKT_IDX_G_2", -1.0):
        return -1
    return -2


def _split(grades: Dict[str, Optional[int]]) -> Dict[str, Any]:
    """撕裂识别：分维度档位差 ≥2 档即"撕裂"，并指明谁强谁弱。

    撕裂 = 指数与宽度/情绪不同向（权重护盘、题材补跌、二八分化都属此类）。
    这是**事实标签**，不是结论：撕裂时"整体强弱"这个词本身不成立。
    """
    named = {k: v for k, v in grades.items() if v is not None}
    if len(named) < 2:
        return {"level": "无法判定", "spread": None,
                "detail": "分维度档位不足两维，无法判断是否撕裂"}
    xs = sorted(named.values())
    spread = xs[-1] - xs[0]
    label = {0: "宽度", 1: "情绪", 2: "指数"}
    order = ["width", "sentiment", "index"]
    hi = [label.get(order.index(k)) for k, v in named.items() if v == xs[-1]]
    lo = [label.get(order.index(k)) for k, v in named.items() if v == xs[0]]
    detail = "；".join(f"{label.get(order.index(k))}={_GRADES.get(v)}"
                      for k, v in named.items())
    if spread >= 2:
        return {"level": "撕裂", "spread": spread,
                "detail": f"{detail}（{'/'.join(str(x) for x in hi)}偏强，"
                          f"{'/'.join(str(x) for x in lo)}偏弱）"}
    return {"level": "基本同向", "spread": spread, "detail": detail}


def _divergence(idx: Dict[str, Optional[float]], up_ratio: Optional[float]
                ) -> Optional[str]:
    """大小盘分化：指数相对强弱 + 涨跌家数（跌多但指数跌不动 = 权重护盘）。"""
    sh = idx.get("sh")
    small = max([x for x in (idx.get("cyb"), idx.get("kc50")) if x is not None],
                default=None)
    if sh is None and up_ratio is None:
        return None
    if up_ratio is not None and up_ratio < _envf("QD_MKT_DIV_UP_WEAK", 0.40) \
            and sh is not None and sh > _envf("QD_MKT_DIV_SH_HOLD", -0.5):
        return "权重护盘·小盘走弱（跌家数多但上证跌幅不大）"
    if up_ratio is not None and up_ratio > _envf("QD_MKT_DIV_UP_STRONG", 0.60) \
            and sh is not None and sh < _envf("QD_MKT_DIV_SH_FLAT", 0.3):
        return "小盘活跃·权重滞涨（涨家数多但上证涨幅不大）"
    if sh is not None and small is not None:
        spread = round(sh - small, 2)
        if spread >= _envf("QD_MKT_DIV_SPREAD", 1.0):
            return f"大盘显著强于小盘（上证−小盘 {spread:+g}pp）"
        if spread <= -_envf("QD_MKT_DIV_SPREAD", 1.0):
            return f"小盘显著强于大盘（上证−小盘 {spread:+g}pp）"
        return f"大小盘基本同步（上证−小盘 {spread:+g}pp）"
    return None


# ═══════════════════════════════════════════════════════════
#  市场视图（涨跌停/炸板率/资金方向/5日序列）—— 三源合成
#  2026-12-27 自 screen_pool.py 迁入：市场分析是 market_breadth / market_flow
#  的职责（选股技能的市场数据由这里提供）；screen_pool 改为 import 本函数，口径不变。
# ═══════════════════════════════════════════════════════════

def _market_view(limit_res: Optional[dict], flow_rt: Optional[dict],
                 flow_daily: Optional[dict]) -> Dict[str, Any]:
    """市场资金视图：涨停/跌停/炸板计数 + 炸板率 + 当日方向 + 5 日序列。

    三源输入由调用方取数后注入（本函数只合成，不取数）：
      · limit_res  — stock_rank(view="limit", date=day)：counts(zt/dt/broken) + broken_rate
      · flow_rt    — market_flow_realtime：summary.main_net_yi/direction + as_of/session
      · flow_daily — market_flow_daily：series 逐日净额 + direction_seq 方向序列
    缺失一律 None（不猜）；`cautious` 阈值走 QD_SCR_BROKEN_RATE_CAUTION（默认 30）。
    """
    counts = (limit_res or {}).get("counts") or {}
    broken_rate = (limit_res or {}).get("broken_rate")
    summary = (flow_rt or {}).get("summary") or {}
    series = [x for x in ((flow_daily or {}).get("series") or []) if isinstance(x, dict)]
    # direction 是 flow_daily 的**并列序列**（series 元素只有净额），不能从 series 里取
    seq = [str(x) for x in ((flow_daily or {}).get("direction_seq") or []) if x][-5:]
    nets = [_num(x.get("main_net_yi")) for x in series[-5:]]
    nets = [x for x in nets if x is not None]
    frt = flow_rt or {}
    st = frt.get("state") or {}
    mk = st.get("market") or {}
    net_as_of = (mk.get("as_of") or mk.get("timestamp")
                 or frt.get("as_of") or frt.get("timestamp"))
    # 时段取自 payload 自身（market_flow_realtime 的 session）：只有 auction/intraday/lunch
    # 才是「当日盘中快照（≠数据日）」；盘后/盘前/非交易日取到的是数据日收盘累计。
    live = str(frt.get("session") or "") in ("auction", "intraday", "lunch")
    return {
        "zt": counts.get("zt"), "dt": counts.get("dt"),
        "broken": counts.get("broken"), "broken_rate": broken_rate,
        "main_net_yi": summary.get("main_net_yi"),
        "intraday_direction": summary.get("direction"),
        # 主力净额时点必须写明：盘中段=当日盘中快照（≠数据日）；非盘中=数据日收盘累计
        "main_net_as_of": net_as_of,
        "main_net_caliber": ("当日盘中累计快照（非数据日收盘）" if live
                             else "数据日收盘累计（EM fflow 指数成分主力净额，时点见 main_net_as_of）"),
        "direction_seq_5d": seq,
        "net5_sum_yi": round(sum(nets), 2) if nets else None,
        "last_net_yi": nets[-1] if nets else None,
        "cautious": bool(broken_rate is not None
                         and broken_rate > _envf("QD_SCR_BROKEN_RATE_CAUTION", 30.0)),
    }


# ═══════════════════════════════════════════════════════════
#  市场语境取数 / 板块资金聚焦 / 数据日与缓存（2026-12-27 自 screen_pool 迁入）
#  screen_pool（全市场选股）的市场分析与板块分析全部委托本模块提供数据；
#  本模块只提供可复核事实（不做强弱/主线判断，判断归 SKILL.md）。
# ═══════════════════════════════════════════════════════════

#: 非题材标签（属性/指数/地域/财报类）：成分动辄上千，不能当"板块效应"。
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


def _names(rows: Optional[List[dict]], n: int = 5) -> List[dict]:
    """板块榜行归一：盘中源给 `main_net_yi`（亿），盘后给 `net_yi`（亿），两套都接。

    【易错】盘中 boards 用的是 `main_net_yi`，旧版只读 `net_yi` → 全为 null，
    写作层只能拿 `change_pct` 顶替，于是"资金前三"被写成"涨幅前三"（12-21 实测）。
    """
    out = []
    for r in (rows or []):
        if not (isinstance(r, dict) and r.get("name")):
            continue
        net = _num(r.get("net_yi"))
        if net is None:
            net = _num(r.get("main_net_yi"))
        if net is None:
            mn = _num(r.get("main_net"))
            net = round(mn / 1e8, 2) if mn is not None else None
        out.append({"name": r.get("name"), "net_yi": net,
                    "change_pct": _num(r.get("change_pct", r.get("pct")))})
        if len(out) >= n:
            break
    return out


def _sector_focus(flow_rt: Optional[dict], sector: Dict[str, dict],
                  intraday: bool) -> Dict[str, Any]:
    """板块资金聚焦：只给板块资金事实（top/集中度等）；强弱/主线判断归 SKILL.md。

    盘中读 market_flow_realtime.state.boards（已取，零额外成本）；盘后读
    sector_flow_daily 的 3/5/20 日累计（DB，便宜）。两套口径不混比数值。
    """
    out: Dict[str, Any] = {"caliber": ("盘中=当日板块资金榜（state.boards，双源并列）"
                                       if intraday else
                                       "盘后=板块日线定稿（qd_fund_flow_sector，3/5/20日累计）"),
                           "industry": {}, "concept": {}, "concentration": None}
    if intraday:
        boards = ((flow_rt or {}).get("state") or {}).get("boards") or {}
        noise = _tag_noise()
        for kind in ("industry", "concept"):
            v = boards.get(kind) or {}
            rows = [x for x in (_names(v.get("inflow_top") or v.get("top"), n=20) or [])
                    if not _is_noise_tag(str(x.get("name") or ""), noise)]
            out[kind] = {
                "available": bool(v.get("available")),
                "top": rows[:5],
                "breadth_in_pct": _num(v.get("breadth_in_pct")),
                "conservation_ratio": _num(v.get("conservation_ratio")),
                "skewed": bool(v.get("skewed")),
                "source": v.get("source"),
            }
        out["concentration"] = None  # 盘中榜只有 top，不给"集中度"数值（不编）
    else:
        for kind in ("industry", "concept"):
            rec = sector.get(kind) or {}
            periods = [p for p in (rec.get("periods") or []) if isinstance(p, dict)]
            pos = [p for p in periods if (_num(p.get("net_5d_yi")) or 0) > 0]
            pos.sort(key=lambda p: -(_num(p.get("net_5d_yi")) or 0))
            tot = sum((_num(p.get("net_5d_yi")) or 0) for p in pos)
            top3 = sum((_num(p.get("net_5d_yi")) or 0) for p in pos[:3])
            out[kind] = {
                "available": bool(periods),
                "top": [{"name": p.get("name"), "net_5d_yi": _num(p.get("net_5d_yi")),
                         "net_20d_yi": _num(p.get("net_20d_yi")),
                         "streak_days": p.get("streak_days"),
                         "streak_dir": p.get("streak_dir")} for p in pos[:5]],
                "outflow": [{"name": p.get("name"), "net_5d_yi": _num(p.get("net_5d_yi"))}
                             for p in sorted(periods,
                                            key=lambda p: (_num(p.get("net_5d_yi")) or 0)
                                            )[:3]
                             if (_num(p.get("net_5d_yi")) or 0) < 0],
                "inflow_boards": len(pos),
                "as_of": rec.get("as_of"),
                "concentration": (round(top3 / tot, 2) if tot else None),
            }
        # 顶层 concentration = 行业口径（SKILL §3.6「行业资金集中度」）；
        # 旧实现把它写在 for kind 循环里，被 concept 的最后一轮覆盖。
        out["concentration"] = (out.get("industry") or {}).get("concentration")
    return out


def _offhours_regime(market: Dict[str, Any], focus: Dict[str, Any]) -> Dict[str, Any]:
    """非盘中（盘后口径）两层事实：大盘 → 板块资金榜强度。

    盘前 = 上一交易日盘后。非实时没有宽度/成员涨跌，故只给数据日收盘可复核事实；
    `up_ratio`/`vs_index_pp` 缺数据即 null（不猜、不造）。只作参考，不改档、不删候选。
    """
    brate = _num(market.get("broken_rate"))
    seq = [str(x) for x in (market.get("direction_seq_5d") or []) if x]
    mkt = {
        "zt": market.get("zt"), "dt": market.get("dt"),
        "broken": market.get("broken"), "broken_rate": brate,
        "cautious": market.get("cautious"),
        "direction_seq_5d": seq, "net5_sum_yi": market.get("net5_sum_yi"),
        "caliber": "盘后口径（数据日收盘）：无实时宽度/成员涨跌，强弱看涨跌停+炸板率+资金方向",
    }
    strength: List[dict] = []
    for kind in ("industry", "concept"):
        for i, t in enumerate(((focus.get(kind) or {}).get("top") or []), 1):
            nm = str(t.get("name") or "")
            if nm:
                strength.append({"kind": kind, "name": nm, "rank": i,
                                 "net_yi": _num(t.get("net_yi")),
                                 "net_5d_yi": _num(t.get("net_5d_yi")),
                                 "up_ratio": None, "vs_index_pp": None})
    return {"market": mkt, "board_strength": strength,
            "caliber": "盘后口径两层事实：大盘(涨跌停/炸板率/资金方向) + 板块资金榜；"
                       "无实时宽度，缺项为 null；只作参考，不改档、不删候选"}


def _intraday_regime(market: Dict[str, Any], focus: Dict[str, Any],
                     pct: Dict[str, float], sh: Optional[float]) -> Dict[str, Any]:
    """盘中两层事实：大盘（涨跌停/炸板率/资金方向）→ 板块强度（资金榜名次+成员涨跌）。

    强弱是**参考**不是闸——只产出事实与建议文字，不改 verdict、不删候选；
    分维度档位/撕裂/大小盘分化看顶层 `grades`/`split`/`size_divergence`。
    【板块强度三张证据】① 资金榜名次与净额 ② 板块内涨跌家数 ③ 成员等权涨幅 vs 上证。
    """
    brate = _num(market.get("broken_rate"))
    seq = [str(x) for x in (market.get("direction_seq_5d") or []) if x]
    mkt = {
        "zt": market.get("zt"), "dt": market.get("dt"),
        "broken": market.get("broken"), "broken_rate": brate,
        "cautious": market.get("cautious"),
        "direction_seq_5d": seq, "net5_sum_yi": market.get("net5_sum_yi"),
        "caliber": "盘中口径：大盘(涨跌停/炸板率/资金方向)+板块强度；"
                   "分维度档位/撕裂/大小盘分化看顶层 grades/split/size_divergence",
    }
    want: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for kind in ("industry", "concept"):
        for i, t in enumerate(((focus.get(kind) or {}).get("top") or []), 1):
            nm = str(t.get("name") or "")
            if nm:
                want[(kind, nm)] = {"rank": i, "net_yi": _num(t.get("net_yi"))}
    strength: Dict[str, Dict[str, Any]] = {}
    if want:
        try:
            from app.data_sources.screen_query import board_members
            tags = board_members(kind="both")
            inv: Dict[Tuple[str, str], List[str]] = {}
            for kind in ("industry", "concept"):
                for code, boards in (tags.get(kind) or {}).items():
                    for b in boards or []:
                        if (kind, b) in want:
                            inv.setdefault((kind, b), []).append(str(code))
            for key, meta in want.items():
                codes = [c for c in inv.get(key) or [] if c in pct]
                if not codes:
                    continue
                vals = [pct[c] for c in codes]
                up = sum(1 for v in vals if v > 0)
                dn = sum(1 for v in vals if v < 0)
                avg = round(sum(vals) / len(vals), 2)
                strength[f"{key[0]}|{key[1]}"] = {
                    "rank": meta["rank"], "net_yi": meta["net_yi"],
                    "members": len(codes), "up": up, "down": dn,
                    "up_ratio": round(up / float(len(codes)), 3),
                    "avg_change_pct": avg,
                    "vs_index_pp": (round(avg - sh, 2) if sh is not None else None)}
        except Exception as e:
            strength = {"error": f"板块强度计算失败: {type(e).__name__}: {e}"}
    return {"market": mkt, "board_strength": strength,
            "caliber": "盘中两层事实：大盘(涨跌停/炸板率/资金方向) + 板块(资金榜名次/成员涨跌/"
                       "涨幅vs上证)；只作参考，不改 verdict、不删候选"}


# ── 新闻面（2026-12-28）：四类财经新闻事实 ──────────────────────────────
#: key / 中文名 / fetch_financial_news 的 market / symbol（与 market-prediction 同一套四类）
_NEWS_SOURCES = (
    ("policy", "政策", "CNStock", "POLICY"),
    ("domestic", "国内财经", "CNStock", ""),
    ("intl_news", "国际新闻", "all", ""),
    ("intl_finance", "国际财经", "MacroIntl", ""),
)


def _news_block() -> Dict[str, Any]:
    """四类财经新闻事实：分类 top 标题（含时间/来源/规则评分）+ 每类 composite/direction/veto。

    · 走 `app.services.news_search.fetch_financial_news`（自带缓存/多源）；
    · 每类给 |score| 最大的前 N 条（`QD_MKT_NEWS_TOPN` 默认 3）——给模型做
      「全球事件 → 整体情况 → 对 A 股影响」判断用（**判断在 SKILL，不在本函数**）；
    · 单类失败 → 该类 `error` 入 `errors`（不编数、不拖垮其它类）。
    """
    from concurrent.futures import ThreadPoolExecutor

    from app.services.news_analysis import composite_score, keyword_score_article
    from app.services.news_search import fetch_financial_news

    topn = max(1, int(_envf("QD_MKT_NEWS_TOPN", 3.0)))
    # 金融基础设施语境的「清算」不是破产清算（与 market-prediction 同款假阳性降级）
    _infra_clearing = ("清算系统", "清算所", "中央清算", "清算机构", "清算中心",
                       "结算系统", "支付清算", "清算网络", "清算银行")
    _real_bankruptcy = ("破产清算", "资不抵债", "清算组", "进入清算", "破产重整")

    def _one(src):
        key, label, market, symbol = src
        try:
            raw = fetch_financial_news(lang="all", market=market, symbol=symbol) or {}
            items = list(raw.get("cn") or []) + list(raw.get("en") or [])
            news_type = ("policy" if symbol == "POLICY"
                         else ("general" if market == "all" else "market"))
            scored, rows = [], []
            for it in items:
                title = str(it.get("title") or "").strip()
                if not title or title.startswith("__empty_"):
                    continue
                snip = str(it.get("snippet") or "")
                kw = keyword_score_article(title, snip, news_type=news_type)
                sc = float(kw.get("score") or 0)
                if sc <= -999:
                    text = title + snip
                    if any(w in text for w in _infra_clearing) and not any(
                            w in text for w in _real_bankruptcy):
                        sc = 0.0
                published = str(it.get("published") or it.get("published_date") or "")
                scored.append({"score": sc, "published_date": published})
                rows.append({"title": title, "published": published,
                             "source": str(it.get("source") or ""),
                             "score": round(sc, 1),
                             "snippet": snip[:200]})
            if not scored:
                return key, {"label": label, "count": 0, "composite": 0.0,
                             "direction": "中性", "veto": False, "top": [],
                             "no_data": True}
            # 一票否决需 >=2 篇独立命中（同 market-prediction：单条子串假阳性不否决）
            _vh = [r for r in rows if r["score"] <= -999]
            if len(_vh) < 2:
                for r in _vh:
                    r["score"] = 0.0
                for s in scored:
                    if s["score"] <= -999:
                        s["score"] = 0.0
            info = composite_score(scored)
            rows.sort(key=lambda r: (abs(r["score"]), r["published"] or ""), reverse=True)
            return key, {"label": label, "count": len(scored),
                         "composite": round(float(info.get("composite_score", 0) or 0), 3),
                         "direction": info.get("direction", "中性"),
                         "veto": bool(info.get("veto", False)),
                         "top": rows[:topn]}
        except Exception as e:  # 单类失败：显式 error，不影响其它类
            return key, {"label": label, "error": f"{type(e).__name__}: {e}"}

    out: Dict[str, Any] = {
        "as_of": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "categories": {}, "errors": [],
        "caliber": "四类财经新闻（政策/国内财经/国际新闻/国际财经）· 标题+时间+来源+规则评分；"
                   "composite∈[-5,5]（负=偏空）；只给事实，是否/如何影响 A 股由技能判断",
    }
    with ThreadPoolExecutor(max_workers=len(_NEWS_SOURCES)) as _nx:
        results = dict(f.result() for f in [_nx.submit(_one, src) for src in _NEWS_SOURCES])
    for key, label, _mk, _sy in _NEWS_SOURCES:
        v = results.get(key) or {}
        out["categories"][key] = v
        if v.get("error"):
            out["errors"].append(f"{label}: {v['error']}")
    return out


# ── 数据日 / 时段 ──────────────────────────────────────────────────────

def _settled_day(day: str = "") -> str:
    """数据日归一：盘中（未到 15:00）不把"正在形成"的当日当数据日。

    【根因】涨停/炸板池与日线都在**收盘后**才定稿，而 `current_data_day()` 在
    09:15 之后就把锚点翻到"今天"。此时向 `limit_pool` 要今天的池 → 库内必然空
    → 回落远端 akshare → 超时（实测 8s×三池）→ `limit_pool` 按纪律抛 RuntimeError
    → 整条 screen_pool 失败（2026-12-18 09:30 实测：候选池全空）。
    盘中要选股，正确锚点就是**上一个已完结交易日**（当日池还在变）。
    15:00 之后不再改锚——那时当日的池/日线开始落库。
    """
    d = str(day or "").strip()[:10]
    today = datetime.now().strftime("%Y-%m-%d")
    if d and d != today:
        return d
    try:
        from app.utils.trading_calendar import is_trading_day_today, prev_trading_day
        from app.utils.trading_calendar import current_data_day
        d = d or str(current_data_day())[:10]
        if (d == today and datetime.now().strftime("%H:%M") < "15:00"
                and is_trading_day_today()):
            return str(prev_trading_day(d, 1) or d)[:10]
    except Exception:
        return d
    return d


def _session(day: str) -> Dict[str, Any]:
    """执行时点判定：只有 intraday 才有盘中分钟分段与实时资金闸（规则④⑥）。

    按**墙钟**判，不按数据日：盘中数据日仍是上一交易日，两者必须分开看。
    非交易日一律 postmarket（周末 10:00 也拿不到当日实时快照）。
    """
    now = datetime.now()
    hhmm = now.strftime("%H:%M")
    try:
        from app.utils.trading_calendar import is_trading_day_today
        trading = bool(is_trading_day_today())
    except Exception:
        trading = now.weekday() < 5
    if not trading:
        mode = "postmarket"
    elif hhmm < "09:15":
        mode = "premarket"
    elif hhmm < "09:30":
        mode = "auction"
    elif hhmm < "15:00":
        mode = "intraday"
    else:
        mode = "postmarket"
    note = {
        "premarket": "开盘前：无盘中分钟分段，只有数据日日线事实",
        "auction": "集合竞价中：分钟净额未成形，只有数据日日线事实",
        "intraday": "盘中：提供分钟分段 seg1(最近5分钟)/seg2(09:30→T−5min) 原始净额",
        "postmarket": "收盘后：无盘中分钟分段，只有数据日日线事实",
    }.get(mode, "")
    return {"mode": mode, "is_intraday": mode == "intraday",
            "now": now.strftime("%Y-%m-%d %H:%M"), "hhmm": hhmm,
            "data_day": day, "note": note}


# ── 缓存 + 取数封装（写 tmp/market_screener；供市场语境三源用）────────────

_CACHE_TTL_INTRADAY = 60


def _root_dir() -> str:
    """定位 backend_api_python（cwd 无关）：向上找含 app/agent/tools 的祖先。"""
    f = os.path.abspath(__file__)
    for _ in range(8):
        f = os.path.dirname(f)
        if os.path.isdir(os.path.join(f, "app", "agent", "tools")):
            return f
    return os.getcwd()


def _cache_dir() -> str:
    d = os.path.join(_root_dir(), "tmp", "market_screener")
    os.makedirs(d, exist_ok=True)
    return d


def _cget(name: str, ttl: Optional[int] = None) -> Optional[Any]:
    """读缓存：ttl 秒内才有效（盘中类 60s）；文件缺失/损坏 → None（重新取数）。"""
    p = os.path.join(_cache_dir(), name)
    try:
        if ttl is not None and (time.time() - os.path.getmtime(p)) > ttl:
            return None
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _cput(name: str, obj: Any) -> None:
    """写缓存。失败只影响下次是否命中，不影响本轮结论，故不抛出。"""
    try:
        with open(os.path.join(_cache_dir(), name), "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False)
    except Exception:
        pass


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


def _fetch_limit(day: str) -> Tuple[Optional[dict], Optional[str], bool]:
    """涨停/炸板计数（stock_rank，全市场口径）。"""
    name = f"limit_{day}.json"
    hit = _cget(name)
    if isinstance(hit, dict):
        return hit, None, True
    from .stock_rank_tools import stock_rank
    res, err = _safe("stock_rank", stock_rank, view="limit", date=day)
    if res is not None:
        _cput(name, res)
    return res, err, False


def _fetch_flow_rt(detail: bool, day: str, intraday: bool
                   ) -> Tuple[Optional[dict], Optional[str], bool]:
    """大盘实时资金：detail（state 块）只在盘中取。

    state 要跑两次全市场板块聚合（实测 30s+），盘后取它是纯浪费；盘后需要的
    「板块资金聚焦」改用 sector_flow_daily（DB 读，便宜）。
    """
    name = f"market_rt_{day}_{int(detail)}.json"
    hit = _cget(name, ttl=_CACHE_TTL_INTRADAY if intraday else None)
    if isinstance(hit, dict):
        return hit, None, True
    from .market_flow import market_flow_realtime
    res, err = _safe("market_flow_realtime", market_flow_realtime,
                     with_overview=False, with_state=detail)
    if res is not None:
        _cput(name, res)
    return res, err, False


def _fetch_flow_daily(days: int, day: str) -> Tuple[Optional[dict], Optional[str], bool]:
    """大盘多日净额序列（5 日方向/分位）。"""
    name = f"market_daily_{day}_{days}.json"
    hit = _cget(name)
    if isinstance(hit, dict):
        return hit, None, True
    from .market_flow import market_flow_daily
    res, err = _safe("market_flow_daily", market_flow_daily, days=days)
    if res is not None:
        _cput(name, res)
    return res, err, False


def _fetch_sector_daily(day: str, days: int) -> Tuple[Dict[str, dict], Dict[str, str]]:
    """板块日线资金（行业+概念）：盘后「板块资金聚焦」的唯一来源，按 day 定稿。"""
    out: Dict[str, dict] = {}
    errs: Dict[str, str] = {}
    for kind in ("industry", "concept"):
        name = f"sector_{kind}_{day}_{days}.json"
        hit = _cget(name)
        if isinstance(hit, dict):
            out[kind] = hit
            continue
        from .fund_flow_tools import sector_flow_daily
        res, err = _safe(f"sector_flow_daily[{kind}]", sector_flow_daily,
                         board_type=kind, days=days)
        if res is None:
            errs[kind] = err or "未获取"
            continue
        out[kind] = res
        _cput(name, res)
    return out, errs


def _limit_pct(code: str) -> float:
    """按板块给涨停幅度：科创/创业 20%，北交所 30%，其余主板 10%。

    容差由 `QD_MKT_LIMIT_TOL`(0.15) 控制：change_pct 是快照瞬时值，封板瞬间会有
    几分钱的价格误差，用 0.15pp 容差吸收，避免 9.97% 被漏判。
    """
    c = str(code).split(".")[0][:6]
    if c.startswith(("300", "301", "688", "689")):
        return 20.0
    if c.startswith(("8", "4", "920")):
        return 30.0
    return 10.0


#: 预热槽：主线程在跑 DB 截面（12~15s）时，后台线程把三池与指数先拉好。
#: 三池的 getter 自带进程内缓存（`dragon_limit._rt_zt_pool` 等），预热后主线程再调
#: 就是零网络；指数结果直接放这里避免二次取数。**不是业务缓存**，每轮都会重算。
_PREWARM: Dict[str, Any] = {}


def _prewarm(index_codes: List[str], with_pool: bool) -> None:
    """后台预热：指数实时报价（+ 可选三池）并发拉取，失败的静默留给主路径报。

    三池（涨停/跌停/炸板）走远端 HTTP，实测**并发不掉**（provider 内部串行），
    合计 12s 左右；而快照估算（`snapshot_latest` 的 change_pct + high_pct）已能给出
    涨停/跌停/炸板，实测与池只差约 3 只（池 83/10/31 vs 快照 86/12/37）。
    所以池默认不启用，只有确实需要"按真实封板价"的场合才传 `with_pool=True`。
    """
    from concurrent.futures import ThreadPoolExecutor

    def _pools() -> None:
        try:
            from app.market_cn.dragon_limit import (get_broken_board, get_dt_pool,
                                                    get_zt_pool)
            with ThreadPoolExecutor(max_workers=3) as ex:
                list(ex.map(lambda f: f(), (get_zt_pool, get_dt_pool, get_broken_board)))
        except Exception as e:                  # 预热失败不影响主路径的如实上报
            logger.debug("[market_breadth] 三池预热失败: %s", e)

    def _index() -> None:
        try:
            from app.agent.tools.finance.index_tools import get_index_quote
            _PREWARM["index"] = get_index_quote(index_codes)
        except Exception as e:
            logger.debug("[market_breadth] 指数量价预热失败: %s", e)

    tasks = [_index] + ([_pools] if with_pool else [])
    with ThreadPoolExecutor(max_workers=max(1, len(tasks))) as ex:
        list(ex.map(lambda f: f(), tasks))


def market_breadth(index_codes: str = "000001.SH,399001.SZ,399006.SZ,000688.SH",
                   with_pool: bool = False,
                   snapshot: Optional[Dict[str, Any]] = None,
                   with_factor: bool = False,
                   with_context: bool = True,
                   with_news: bool = True
                   ) -> Dict[str, Any]:
    """**市场语境入口**：全市场涨跌家数+涨停/跌停家数+主要指数涨幅+分维度强弱档，只给事实不下结论。

    另附**市场语境**（with_context=True 默认）：`market` = 涨停/跌停/炸板/炸板率/
    主力净额/资金方向/5 日序列(方向+累计)/cautious（数据日口径）；`sector_focus` =
    行业/概念资金前 3、流出前 3、集中度；`regime` = 两层事实（盘中=大盘+板块强度，
    非盘中=数据日收盘口径）。选股的市场与板块分析复用同一份事实
    （工具只给数据，用哪些/怎么判是技能的事）。
    另附**新闻面**（with_news=True 默认）：`news` = 四类财经新闻（政策/国内财经/国际新闻/
    国际财经）每类 top 标题+时间+来源+规则评分（composite∈[-5,5]、direction、veto）——
    供「全球事件 → 整体情况 → 对 A 股影响」判断（判断归技能）。
    盘中即当日此刻（realtime_snapshot / 指数实时报价），盘后为当日收盘。
    **只给事实与分维度档位，不给"整体弱/中/强"**：市场常是撕裂的（宽度强而指数不动），
    综合成一个词等于用算术掩盖结构，是否撕裂由 `split` 明示、结论交模型。

    Args:
        index_codes: 指数代码，逗号分隔。默认 上证(000001.SH)/深证(399001.SZ)/
            创业板(399006.SZ)/科创50(000688.SH)；换成 000016.SH(上证50)、
            000905.SH(中证500)、000852.SH(中证1000) 可看大小盘。
        with_pool: 是否额外拉当日涨停/跌停/炸板池（远端 HTTP，约 +12s，且并发不掉）。
            默认 False —— 用最新快照的 change_pct/high_pct 估算已够用（实测与池差
            约 3 只）。需要"按真实封板价"的口径时才置 True。
        snapshot: 调用方已取好的 `snapshot_latest()` 结果；传入则**不再重复取数**
            （省 4.5s，供同时要全市场逐票涨幅的调用方注入）。
        with_factor: 是否附 factor 情绪面因子段（涨跌停/炸板率/贪恐/宽度 →
            0-100 分 + 明细）。2026-12-27 代码下沉聚合（自 market-prediction 技能
            scripts 迁入，评分口径零漂移）；默认 False 省 token，技能/需要时显式开。
        with_context: 是否附市场语境三块（2026-12-27 合并自 screen_pool）：
            `market` = 涨跌停/炸板率/主力净额/资金方向/5 日序列（三源合成，数据日口径），
            `sector_focus` = 行业/概念资金前 3、流出前 3、集中度（板块资金焦点），
            `regime` = 两层事实（盘中=大盘+板块强度；非盘中=数据日收盘口径）。
            默认 True（工具给完整数据，用哪些由技能决定）；内部只要盘面强度时置 False。
        with_news: 是否附 `news` 四类财经新闻事实块（政策/国内财经/国际新闻/国际财经 →
            每类 top 标题+时间+来源+规则评分、composite∈[-5,5]、veto；2026-12-28 加）。
            给「全球事件 → 对 A 股影响」判断用（判断归技能）；新闻走网络（服务端有缓存），
            不需要时置 False。

    Returns:
        {as_of,
         breadth:{up,down,flat,up_ratio,total,caliber},
         sentiment:{zt,dt,broken,broken_rate,realtime_zt,realtime_dt,pool,snapshot,caliber},
         index:{sh,sz,cyb,kc50,caliber},
         grades:{width,sentiment,index},      # 各自 5 档，不合成、无总分
         split:{level,spread,detail},         # 撕裂 or 基本同向
         size_divergence,                     # 大小盘分化（上证 vs 小盘指数 + 涨跌家数）
         market:{zt,dt,broken,broken_rate,main_net_yi,intraday_direction,main_net_as_of,
                 main_net_caliber,direction_seq_5d,net5_sum_yi,last_net_yi,cautious},
         sector_focus:{caliber,industry,concept,concentration},
         regime:{market:{zt,dt,broken,broken_rate,cautious,direction_seq_5d,net5_sum_yi,caliber},
                 board_strength,caliber},
         news:{as_of,categories:{policy,domestic,intl_news,intl_finance →
               {label,count,composite,direction,veto,top:[{title,published,source,score,snippet}]}},
               errors[]},
         meta:{caliber,notes,env}}
        sentiment 三路并列（迁自 `skills/market-prediction`）：
          · `pool` = 当日实时涨跌停/炸板池（`dragon_limit.get_*_pool`，可用时最准）
          · `snapshot` = `emotion` 情绪快照（`stale=true` 表示滞后一日，别当今日用）
          · `realtime_zt/dt` = 全市场 change_pct 阈值实时估算（真实时，判不出炸板）
        任何一块取数失败 → 该块为 None 并写 meta.notes，**不回落 0**。
    """
    from datetime import datetime

    from app.data_sources.screen_query import cross_section
    from app.agent.tools.finance.index_tools import get_index_quote

    notes: List[str] = []
    now = datetime.now()
    as_of = now.strftime("%Y-%m-%d %H:%M")
    today = now.strftime("%Y-%m-%d")
    want = [c.strip() for c in (index_codes or "").split(",") if c.strip()]

    # 【并行】三块互不依赖，且耗时分布很不均衡（DB 截面 12~15s / 三池 HTTP 12s /
    # 指数 2.5s）。串行实测 32s；把两块 HTTP 丢进线程、DB 留在主线程，
    # 总耗时降到 DB 那块（12~15s）。不用 `with` 是为了让下面三段代码保持原缩进。
    from concurrent.futures import ThreadPoolExecutor
    _ex = ThreadPoolExecutor(max_workers=1)
    _f = _ex.submit(_prewarm, want, with_pool)

    # ── 1) 全市场涨跌家数（宽度）：实时专用接口，只取每票最新一拍 ──────────
    # 【为什么不用 cross_section】它走 `snap_panel(days=1)`，而后者窗口下限是 8 个
    # 自然日（为 vol_ratio 的前 5 日同刻均值留的），实时横截面被拖去扫全市场 8 天
    # 快照，实测 11~15s。`snapshot_latest` 只碰当日、走 (symbol,time) 索引，实测 4.5s，
    # 且顺带给出当日 high → 炸板率不再依赖三池。
    pct_by_code: Dict[str, float] = {}
    high_by_code: Dict[str, float] = {}
    breadth: Dict[str, Any] = {"up": None, "down": None, "flat": None,
                              "up_ratio": None, "total": None,
                              "caliber": "snapshot_latest 最新一拍"}
    try:
        from app.data_sources.screen_query import snapshot_latest
        res = snapshot if isinstance(snapshot, dict) else snapshot_latest()
        for code, row in ((res or {}).get("rows") or {}).items():
            p = _num(row.get("change_pct"))
            if p is not None:
                pct_by_code[str(code)[:6]] = p
            hp = _num(row.get("high_pct"))
            if hp is not None:
                high_by_code[str(code)[:6]] = hp
        breadth["caliber"] = str((res or {}).get("caliber") or breadth["caliber"])
    except Exception as e:
        notes.append(f"全市场涨跌家数失败: {type(e).__name__}: {e}")
    if pct_by_code:
        up = sum(1 for v in pct_by_code.values() if v > 0)
        dn = sum(1 for v in pct_by_code.values() if v < 0)
        breadth.update({"up": up, "down": dn, "flat": len(pct_by_code) - up - dn,
                        "total": len(pct_by_code),
                        "up_ratio": round(up / float(up + dn), 3) if (up + dn) else None})

    # ── 2) 涨跌停 / 炸板：三路并列给出，各自标来源与时点（不隐式回落）──────
    # 迁自 `skills/market-prediction/scripts/_factors.py::compute_sentiment_factors`
    # （该技能将作废）。三条路实测（2026-12-21 盘中）：
    #   · `dragon_limit.get_zt_pool/get_dt_pool/get_broken_board`：按**真实封板价**判定，
    #     最准；但远端三池约 12s 且并发不掉 ⇒ 默认不启用（`with_pool=True` 才拉）。
    #   · `emotion.fetch_emotion_cycle()`：1.0s，稳定可用，但 **date1 滞后一日**
    #     （实测 2026-12-18），其 ztjs/dtjs/zbjs/szbl 是**上一交易日收盘**；
    #     绝不能当今日情绪用，故带 `stale` 标注。
    #   · 最新快照估算（默认）：封板看 change_pct、炸板看 high_pct（曾触及未封住），
    #     与池实测只差约 3 只（83/10/31 vs 86/12/37）—— 4.5s 拿到，够盘中判断。
    pool: Dict[str, Any] = {"zt": None, "dt": None, "broken": None,
                            "broken_rate": None, "ok": False, "skipped": not with_pool,
                            "as_of": today, "caliber": "dragon_limit 当日实时池"}
    try:
        if not with_pool:
            raise RuntimeError("with_pool=False，跳过（用最新快照估算）")
        from app.market_cn.dragon_limit import (get_broken_board, get_dt_pool,
                                                get_zt_pool)
        zt_p = get_zt_pool()
        dt_p = get_dt_pool()
        bk_p = get_broken_board()
        pool.update({"zt": len(zt_p or []), "dt": len(dt_p or []),
                     "broken": len(bk_p or [])})
        pool["ok"] = bool((zt_p or []) or (dt_p or []) or (bk_p or []))
        if pool["broken"] is not None and pool["zt"] is not None \
                and (pool["zt"] + pool["broken"]) > 0:
            pool["broken_rate"] = round(pool["broken"] / float(pool["zt"] + pool["broken"]) * 100, 1)
        if not pool["ok"]:
            notes.append("当日涨跌停/炸板池为空（实时协调器未返回数据）")
    except Exception as e:
        if with_pool:
            notes.append(f"当日涨跌停/炸板池失败: {type(e).__name__}: {e}")

    snap: Dict[str, Any] = {"available": False, "date": None, "zt": None, "dt": None,
                            "broken": None, "broken_rate": None, "up_ratio": None,
                            "stale": None, "caliber": "emotion 情绪快照"}
    try:
        from app.market_cn.emotion import fetch_emotion_cycle
        row = ((fetch_emotion_cycle() or {}).get("data") or {}).get("emotion") or {}
        d = str(row.get("date1") or "")
        if d:
            d = f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) >= 8 else d
        zt_s, dt_s, bk_s = (_num(row.get("ztjs")), _num(row.get("dtjs")),
                            _num(row.get("zbjs")))
        snap.update({"available": any(x is not None for x in (zt_s, dt_s, bk_s)),
                     "date": d or None,
                     "zt": int(zt_s) if zt_s is not None else None,
                     "dt": int(dt_s) if dt_s is not None else None,
                     "broken": int(bk_s) if bk_s is not None else None,
                     "up_ratio": _num(row.get("szbl")),
                     "stale": (bool(d) and d != today)})
        if bk_s is not None and zt_s is not None and (zt_s + bk_s) > 0:
            snap["broken_rate"] = round(bk_s / float(zt_s + bk_s) * 100, 1)
        if snap["stale"]:
            notes.append(f"情绪快照滞后一日（date1={d}，非今日）：其炸板率/涨跌停不可当今日用")
    except Exception as e:
        notes.append(f"情绪快照失败: {type(e).__name__}: {e}")

    # 实时替代：同一份最新快照，用「当日最高涨幅」判曾否触及涨停 → 炸板率也能算
    tol = _envf("QD_MKT_LIMIT_TOL", 0.15)
    rt_zt = rt_dt = rt_broken = None
    if pct_by_code:
        rt_zt = rt_dt = rt_broken = 0
        for code, p in pct_by_code.items():
            thr = _limit_pct(code) - tol
            sealed = p >= thr
            if sealed:
                rt_zt += 1
            elif p <= -thr:
                rt_dt += 1
            # 曾触及但没封住 = 炸板（high_pct 缺当期数据时不计，不猜）
            hp = high_by_code.get(code)
            if not sealed and hp is not None and hp >= thr:
                rt_broken += 1
    rt_rate = (round(rt_broken / float(rt_zt + rt_broken) * 100, 1)
               if rt_zt and rt_broken is not None and (rt_zt + rt_broken) > 0 else None)

    sentiment: Dict[str, Any] = {
        # 情绪档用的家数：池可用用池（真封板价口径），否则用实时快照估算
        "zt": pool["zt"] if pool["ok"] else rt_zt,
        "dt": pool["dt"] if pool["ok"] else rt_dt,
        "broken": pool["broken"] if pool["ok"] else rt_broken,
        "broken_rate": pool["broken_rate"] if pool["ok"] else rt_rate,
        "realtime_zt": rt_zt,
        "realtime_dt": rt_dt,
        "realtime_broken": rt_broken,
        "realtime_broken_rate": rt_rate,
        "pool": pool,
        "snapshot": snap,
        "caliber": ("涨跌停/炸板=当日实时池（按真实封板价）" if pool["ok"] else
                    "涨跌停/炸板=最新快照估算：封板看 change_pct、炸板看 high_pct"
                    "（曾触及涨停但未封住），无 high 的票不计炸板"),
    }

    # ── 3) 指数实时涨幅 ──────────────────────────────────────────────
    idx: Dict[str, Optional[float]] = {"sh": None, "sz": None, "cyb": None, "kc50": None}
    idx_caliber = "get_index_quote 实时"
    key_of = {"000001": "sh", "399001": "sz", "399006": "cyb", "000688": "kc50"}
    try:
        _f.result(timeout=_envf("QD_MKT_PREWARM_WAIT", 30.0))
    except Exception as e:
        notes.append(f"预热未完成（按主路径重新取数）: {type(e).__name__}")
    try:
        q = _PREWARM.get("index") or get_index_quote(want)
        items = (q or {}).get("data") or (q or {}).get("quotes") or {}
        if isinstance(items, dict):
            rows_iter = [{"code": k, **(v if isinstance(v, dict) else {})}
                         for k, v in items.items()]
        elif isinstance(items, list):
            rows_iter = [x for x in items if isinstance(x, dict)]
        else:
            rows_iter = []
        for r in rows_iter:
            # 返回的 code 是**裸代码**（"000001"），不带 .SH/.SZ —— 用裸码做映射，
            # 否则 000001 上证与 000001 平安银行会混。
            code = str(r.get("code") or r.get("symbol") or "")[:6]
            p = _num(r.get("change_percent",
                           r.get("change_pct", r.get("pct", r.get("changePercent")))))
            k = key_of.get(code)
            if k and p is not None:
                idx[k] = p
        if not rows_iter:
            notes.append("指数实时报价为空（get_index_quote 未返回行）")
    except Exception as e:
        notes.append(f"指数实时报价失败: {type(e).__name__}: {e}")

    # ── 4) 分维度档位（不合成总分）＋ 撕裂判定 ─────────────────────
    g_w = _grade_up_ratio(breadth.get("up"), breadth.get("down"))
    g_s = _grade_sentiment(sentiment.get("zt"), sentiment.get("dt"),
                           _num(sentiment.get("broken_rate")))
    g_i = _grade_index(idx.get("sh"))
    grades = {"width": g_w, "sentiment": g_s, "index": g_i}

    # ── 5) 市场语境（2026-12-27 合并）：市场视图 + 板块资金聚焦 ──────────
    # 数据日 = 已完结交易日（与 screen_pool 同口径）；取数封装用 `_fetch_*`
    # （缓存 tmp/market_screener，按 day 复用）。工具只给事实，判断归 SKILL.md。
    market_view: Dict[str, Any] = {}
    sector_focus: Dict[str, Any] = {}
    regime: Dict[str, Any] = {}
    if with_context:
        _day = _settled_day("")
        _intra = bool(_session(_day).get("is_intraday"))
        _limit_res, _e_lim, _ = _fetch_limit(_day)
        _flow_rt2, _e_rt2, _ = _fetch_flow_rt(_intra, _day, _intra)
        _flow_dl, _e_dl, _ = _fetch_flow_daily(int(_envf("QD_SCR_FLOW_DAYS", 5.0)), _day)
        _sector_d: Dict[str, dict] = {}
        _e_sec: Dict[str, str] = {}
        if not _intra:
            _sector_d, _e_sec = _fetch_sector_daily(
                _day, int(_envf("QD_SCR_SECTOR_DAYS", 20.0)))
        market_view = _market_view(_limit_res, _flow_rt2, _flow_dl)
        # 谁优用谁：涨跌停/炸板率 以数据日定稿（stock_rank limit）为准；
        # 取不到才回退本工具 sentiment 的实时口径（同一个字段只出一个值）。
        if market_view.get("zt") is None and sentiment.get("zt") is not None:
            market_view.update({
                "zt": sentiment.get("zt"), "dt": sentiment.get("dt"),
                "broken": sentiment.get("broken"),
                "broken_rate": sentiment.get("broken_rate"),
                "cautious": bool(
                    _num(sentiment.get("broken_rate")) is not None
                    and _num(sentiment.get("broken_rate"))
                    > _envf("QD_SCR_BROKEN_RATE_CAUTION", 30.0)),
            })
        sector_focus = _sector_focus(_flow_rt2, _sector_d, _intra)
        # 第三块 regime：盘中=大盘(涨跌停/资金方向)+板块强度；非盘中=数据日收盘两层事实
        if market_view:
            if _intra:
                regime = _intraday_regime(market_view, sector_focus,
                                          pct_by_code, _num(idx.get("sh")))
            else:
                regime = _offhours_regime(market_view, sector_focus)
        for _e in (_e_lim, _e_rt2, _e_dl):
            if _e:
                notes.append("市场语境: " + str(_e))
        for _k, _ev in (_e_sec or {}).items():
            if _ev:
                notes.append(f"板块资金聚焦[{_k}]: {_ev}")

    # ── 6) 新闻面（2026-12-28）：四类财经新闻事实（标题/时间/评分；不做影响判断）──
    news_data: Dict[str, Any] = {}
    if with_news:
        try:
            news_data = _news_block()
        except Exception as _e:
            notes.append("新闻面: %s: %s" % (type(_e).__name__, _e))

    out = {
        "as_of": as_of,
        "breadth": breadth,
        "sentiment": sentiment,
        "index": {**idx, "caliber": idx_caliber},
        "grades": {k: (_GRADES.get(v) if v is not None else None)
                   for k, v in grades.items()},
        "split": _split(grades),
        "size_divergence": _divergence(idx, breadth.get("up_ratio")),
        "market": market_view,
        "sector_focus": sector_focus,
        "regime": regime,
        "news": news_data,
        "meta": {
            "caliber": "；".join([str(breadth.get("caliber") or ""),
                                 str(sentiment.get("caliber") or ""),
                                 idx_caliber]),
            "notes": notes,
            "note_grade": ("grades 只到分维度，**没有总分/综合档** —— 撕裂时"
                           "（split.level=撕裂）不得把市场说成单一的弱/中/强"),
            "env": {k: _envf(k, d) for k, d in (
                ("QD_MKT_UP_G2", 0.68), ("QD_MKT_UP_G1", 0.56), ("QD_MKT_UP_G_1", 0.44),
                ("QD_MKT_UP_G_2", 0.32), ("QD_MKT_ZT_STRONG", 80.0),
                ("QD_MKT_BRK_STRONG", 20.0), ("QD_MKT_ZT_MID", 40.0),
                ("QD_MKT_DT_OK", 10.0), ("QD_MKT_DT_MID", 15.0),
                ("QD_MKT_BRK_MID", 30.0), ("QD_MKT_DT_WEAK", 30.0),
                ("QD_MKT_BRK_WEAK", 40.0), ("QD_MKT_IDX_G2", 1.0),
                ("QD_MKT_IDX_G1", 0.3), ("QD_MKT_IDX_G_1", -0.3),
                ("QD_MKT_IDX_G_2", -1.0), ("QD_MKT_DIV_SPREAD", 1.0),
                ("QD_MKT_LIMIT_TOL", 0.15))},
        },
    }
    _ex.shutdown(wait=False)
    if with_factor:
        out["factor"] = _sentiment_factor(sentiment=sentiment, snap=snap)
    return out


# ═══════════════════════════════════════════════════════════
#  情绪面因子（2026-12-27 代码下沉：自 skills/market-prediction/scripts/_factors.py
#  迁入聚合；评分口径零漂移由本侧实现自身断言覆盖（原计划的金丝雀从未落地，
#  技能侧源已移除、无法对拍；2026-12-28 修正幻觉引用））
# ═══════════════════════════════════════════════════════════
# 【数据路径（用户约束：数据尽量走 data_sources）】zt/dt/broken/宽度复用本工具
#   已取的 sentiment/snap（其底层 data_sources.screen_query / 情绪快照协调器），
#   零二次取数；仅贪恐 fear_greed_index（自带 5 分钟缓存）为增量取数。
# 【口径】composite = limit_up_down*0.40 + broken_rate*0.20 + fear_greed*0.25
#   + breadth*0.15（子权重属因子定义，五维层权重留在技能编排）；zt/dt 全 0 回退
#   情绪快照 ztjs/dtjs，broken 0 回退 zbjs，宽度取快照 szbl（缺省 50）。
#   失败降级 {"score": 50, "details": {"error": …}}，降级 ≠ 0 分。
# 【唯一有意差异】details.emotion_date 用快照归一后的日期（原实现给原始 date1）；
#   仅展示字段，不影响评分。


def _score_limit_up_down(emotion: Dict) -> float:
    up = int(emotion.get("limit_up_count", 0) or 0)
    down = int(emotion.get("limit_down_count", 0) or 0)
    ratio = up / max(down, 1)
    score = 50
    if up > 80:
        score += 30
    elif up > 50:
        score += 20
    elif up > 30:
        score += 10
    elif up < 10:
        score -= 15
    elif up < 5:
        score -= 25
    if down > 30:
        score -= 20
    elif down > 15:
        score -= 10
    if ratio > 5:
        score += 15
    elif ratio > 3:
        score += 10
    elif ratio > 1:
        score += 5
    elif ratio < 0.2:
        score -= 25
    elif ratio < 0.5:
        score -= 15
    return max(0.0, min(100.0, score))


def _score_broken_rate(emotion: Dict) -> float:
    broken = int(emotion.get("broken_count", 0) or 0)
    total_zt = int(emotion.get("limit_up_count", 0) or 0) + broken
    if total_zt == 0:
        return 50
    rate = broken / total_zt
    if rate < 0.15:
        return 90
    if rate < 0.25:
        return 75
    if rate < 0.35:
        return 60
    if rate < 0.50:
        return 40
    if rate < 0.65:
        return 25
    return 10


def _score_fear_greed(fg: Dict) -> float:
    """贪恐：{timestamp, composite_score, label, indicators}，无 data 包裹。"""
    score = fg.get("composite_score")
    if score is None:
        return 50
    score = float(score)
    if score > 80:
        return 60
    if score > 65:
        return 75
    if score > 55:
        return 65
    if score > 45:
        return 55
    if score > 35:
        return 50
    if score > 25:
        return 55
    if score > 15:
        return 65
    return 70


def _score_breadth(up_ratio_pct: float) -> float:
    """市场宽度：上涨家数占比（情绪快照 szbl，单位 %）。"""
    if up_ratio_pct >= 80:
        return 90
    if up_ratio_pct >= 65:
        return 80
    if up_ratio_pct >= 55:
        return 68
    if up_ratio_pct >= 45:
        return 55
    if up_ratio_pct >= 30:
        return 40
    if up_ratio_pct >= 20:
        return 25
    return 15


_FACTOR_CACHE: Dict[str, Any] = {}
_FACTOR_CACHE_TTL = 600


def _factor_cached(key: str, loader):
    """自取模式的进程内 600s 缓存（与原 _factors 实现同 TTL 口径）。"""
    import time as _time
    rec = _FACTOR_CACHE.get(key)
    if rec and _time.time() - rec[0] < _FACTOR_CACHE_TTL:
        return rec[1]
    val = loader()
    _FACTOR_CACHE[key] = (_time.time(), val)
    return val


def _sentiment_factor(sentiment: Optional[Dict[str, Any]] = None,
                      snap: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """情绪面因子（原 market-prediction 的 compute_sentiment_factors）：
    涨跌停 + 炸板率 + 贪恐 + 宽度 → {score, details}。

    Args:
        sentiment: 已取好的 sentiment 段（zt/dt/broken…）；缺省自取（技能薄壳路径，
        组装口径与原实现逐字段一致：三池优先、快照字段兜底）。
        snap: 已取好的情绪快照段（zt/dt/broken/up_ratio/date）；缺省自取。

    Returns:
        dict: {"score": 0-100 一位小数, "details": {...}}，任何失败降级为
        {"score": 50, "details": {"error": …}}。
    """
    try:
        from app.market_cn.fear_greed_index import fear_greed_index

        if sentiment is None or snap is None:
            sentiment, snap = _sentiment_factor_inputs()
        fg = fear_greed_index() or {}
        zt = int(sentiment.get("zt") or 0)
        dt = int(sentiment.get("dt") or 0)
        broken = int(sentiment.get("broken") or 0)
        # 池全空时用情绪快照语义字段兜底，避免误判"情绪冰点"（与原实现同则）
        if zt == 0 and dt == 0:
            zt = int(snap.get("zt") or 0)
            dt = int(snap.get("dt") or 0)
        if broken == 0:
            broken = int(snap.get("broken") or 0)
        breadth = float(snap.get("up_ratio") or 50)

        ltd_score = _score_limit_up_down({"limit_up_count": zt, "limit_down_count": dt})
        broken_score = _score_broken_rate({"broken_count": broken, "limit_up_count": zt})
        fg_score = _score_fear_greed(fg)
        breadth_score = _score_breadth(breadth)
        composite = ltd_score * 0.40 + broken_score * 0.20 + fg_score * 0.25 + breadth_score * 0.15

        details = {
            "limit_up_down": round(ltd_score, 1),
            "broken_rate": round(broken_score, 1),
            "fear_greed": round(fg_score, 1),
            "breadth": round(breadth_score, 1),
            "zt_count": zt,
            "dt_count": dt,
            "broken_count": broken,
            "up_ratio_pct": breadth,
            "fg_composite": fg.get("composite_score"),
            "fg_label": fg.get("label"),
            "emotion_date": snap.get("date"),
        }
        if zt == 0 and dt == 0 and not (snap.get("available") or snap.get("up_ratio") is not None):
            details.setdefault("warnings", []).append("涨跌停池与情绪快照均无数据")
        return {"score": round(composite, 1), "details": details}
    except Exception as e:
        logger.warning("[market_breadth] sentiment factor failed: %s", e)
        return {"score": 50, "details": {"error": str(e)}}


def _sentiment_factor_inputs() -> tuple:
    """自取模式的输入组装（与原 _factors.compute_sentiment_factors 逐字段同口径）：
    三池 len 计数优先，全空回退情绪快照 ztjs/dtjs，broken 0 回退 zbjs，宽度取 szbl。
    """
    from app.market_cn.dragon_limit import get_broken_board, get_dt_pool, get_zt_pool
    from app.market_cn.emotion import fetch_emotion_cycle

    emo = _factor_cached("emotion", lambda: fetch_emotion_cycle() or {}) or {}
    row = (emo.get("data") or {}).get("emotion") or {}
    pools = _factor_cached("limit_pools", lambda: {
        "zt": len(get_zt_pool() or []),
        "dt": len(get_dt_pool() or []),
        "broken": len(get_broken_board() or []),
    })
    snap = {
        "available": bool(row),
        "zt": int(row.get("ztjs", 0) or 0),
        "dt": int(row.get("dtjs", 0) or 0),
        "broken": int(row.get("zbjs", 0) or 0),
        "up_ratio": float(row.get("szbl", 50) or 50),
        "date": row.get("date1"),
    }
    sentiment = {"zt": pools["zt"], "dt": pools["dt"], "broken": pools["broken"]}
    return sentiment, snap