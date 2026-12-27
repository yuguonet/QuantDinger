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
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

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
                   with_factor: bool = False
                   ) -> Dict[str, Any]:
    """市场实时事实：全市场涨跌家数 + 涨停/跌停家数 + 主要指数涨幅 + 分维度强弱档。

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

    Returns:
        {as_of,
         breadth:{up,down,flat,up_ratio,total,caliber},
         sentiment:{zt,dt,broken,broken_rate,realtime_zt,realtime_dt,pool,snapshot,caliber},
         index:{sh,sz,cyb,kc50,caliber},
         grades:{width,sentiment,index},      # 各自 5 档，不合成、无总分
         split:{level,spread,detail},         # 撕裂 or 基本同向
         size_divergence,                     # 大小盘分化（上证 vs 小盘指数 + 涨跌家数）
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

    out = {
        "as_of": as_of,
        "breadth": breadth,
        "sentiment": sentiment,
        "index": {**idx, "caliber": idx_caliber},
        "grades": {k: (_GRADES.get(v) if v is not None else None)
                   for k, v in grades.items()},
        "split": _split(grades),
        "size_divergence": _divergence(idx, breadth.get("up_ratio")),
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
#  迁入聚合；评分口径零漂移，金丝雀见 tests/test_factor_migration_parity.py）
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