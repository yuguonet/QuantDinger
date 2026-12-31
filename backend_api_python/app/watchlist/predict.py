# -*- coding: utf-8 -*-
"""app/watchlist/predict.py — **次日方向预测**（评分 v2 口径的核心）

设计依据（用户裁定 2026-09）：
  1. **语义**：`score` = P(下一交易日上涨)×100（主），预期收益作辅助（extras）。
     用户见分即知今日操作：高=偏多可持/可买，低=偏空宜减/回避。
     **不再**是「过去形态健康度」——那是 v1，对行动无意义。
  2. **两层结构**：
        大盘基础分  →  个股独立分  →  按 beta/相关性合成  →  叠加「庄/筹码异动」
     大盘涨跌带动个股；反向票（beta<0）自动**反转**大盘贡献；
     独立/有庄票削弱大盘权重、放大个股自身信号。
  3. **可回测**：全部特征可从日 K 复现；系数冻结在 `model.PRED_*`，
     标定脚本重拟合后必须 `SCORE_VERSION += 1`。

链路：
    services/kline + data_sources.cn_stock_ext.get_index_daily（经 load_market_klines）
      → extract_* 纯特征
      → model.predict_from_features  （logistic，可手算）
      → {p_up, exp_ret_bp, market, beta, regime, zhuang, ...}

纪律
  - 本文件**不 import** `app.agent.*` / `app.market_cn.auto.*`
  - 预测目标是 **T+1**（用截至 T 收盘的数据），不是回看 T 日涨跌
"""
from __future__ import annotations

import json
import math
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from app.utils.logger import get_logger
from app.watchlist import model

logger = get_logger(__name__)

#: 大盘/个股对齐用的收益率窗口
BETA_WINDOW = 60
#: 「庄」代理：近 N 根看量能异常
ZHUANG_VOL_WINDOW = 20
ZHUANG_BASE_VOL_WINDOW = 60
#: 最少样本：特征窗 + 1 根次日标签（训练）/ 对齐
MIN_BARS = 60


def _closes(klines: Sequence[Dict[str, Any]]) -> List[float]:
    return [float(k["close"]) for k in klines]


def _returns(closes: Sequence[float]) -> List[float]:
    out: List[float] = []
    for i in range(1, len(closes)):
        p = closes[i - 1]
        out.append((closes[i] - p) / p if p > 0 else 0.0)
    return out


def _mean(xs: Sequence[float]) -> Optional[float]:
    return (sum(xs) / len(xs)) if xs else None


def _std(xs: Sequence[float]) -> Optional[float]:
    n = len(xs)
    if n < 2:
        return None
    m = sum(xs) / n
    var = sum((x - m) ** 2 for x in xs) / (n - 1)
    return math.sqrt(var)


def _corr(a: Sequence[float], b: Sequence[float]) -> Optional[float]:
    n = min(len(a), len(b))
    if n < 10:
        return None
    a, b = list(a[-n:]), list(b[-n:])
    ma, mb = sum(a) / n, sum(b) / n
    num = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    da = math.sqrt(sum((x - ma) ** 2 for x in a))
    db = math.sqrt(sum((y - mb) ** 2 for y in b))
    if da <= 0 or db <= 0:
        return None
    return num / (da * db)


def _beta(stock_ret: Sequence[float], mkt_ret: Sequence[float]) -> Optional[float]:
    n = min(len(stock_ret), len(mkt_ret))
    if n < 20:
        return None
    s, m = list(stock_ret[-n:]), list(mkt_ret[-n:])
    ms, mm = sum(s) / n, sum(m) / n
    num = sum((x - ms) * (y - mm) for x, y in zip(s, m))
    den = sum((y - mm) ** 2 for y in m)
    if den <= 0:
        return None
    return num / den


# ═══════════════════════════════════════════════════════════════════
# 1. 大盘基础分（T+1 次日上涨倾向）
# ═══════════════════════════════════════════════════════════════════

def market_raw_features(index_klines: Sequence[Dict[str, Any]]) -> Dict[str, Optional[float]]:
    """指数侧原料（已归一到 ~N(0,1) 量纲的 z 或有界分）。

    与 optimizer/market_sentiment 同源思想，但输出改为 **可进 logistic 的特征**，
    而不是 0~100 情绪展示分。
    """
    closes = _closes(index_klines)
    n = len(closes)
    if n < MIN_BARS:
        return {"m_trend": None, "m_mom5": None, "m_mom20": None, "m_vol": None, "m_rev": None}

    rets = _returns(closes)
    c = closes[-1]
    ma20 = sum(closes[-20:]) / 20
    ma60 = sum(closes[-60:]) / 60 if n >= 60 else ma20

    # 趋势：价相对均线
    m_trend = (c / ma20 - 1) + 0.5 * (c / ma60 - 1) if ma20 > 0 and ma60 > 0 else None
    # 动量
    m_mom5 = (c / closes[-6] - 1) if n >= 6 else None
    m_mom20 = (c / closes[-21] - 1) if n >= 21 else None
    # 波动（近 20 日收益 std）——高波动压低可预测性/抬高风险
    m_vol = _std(rets[-20:]) if len(rets) >= 20 else None
    # 短期反转：3 日连涨后的均值回归压力（负向）
    r3 = (c / closes[-4] - 1) if n >= 4 else None
    m_rev = r3

    return {
        "m_trend": m_trend,
        "m_mom5": m_mom5,
        "m_mom20": m_mom20,
        "m_vol": m_vol,
        "m_rev": m_rev,
    }


def market_score_from_features(mfeats: Dict[str, Optional[float]]) -> Dict[str, Any]:
    """大盘 → 次日 P(涨)。经 `model.market_p_up`。"""
    return model.market_p_up(mfeats)


def load_market_klines(days: int = 120) -> List[Dict[str, Any]]:
    """上证指数日 K（CN 大盘代理）——统一从 data_sources 取数。

    走 `data_sources.cn_stock_ext.get_index_daily`（本地 kline_index_5m 聚合三重门控
    → coord_index 多源兜底）。失败返回 []（个股降级为仅独立分）。
    """
    try:
        from app.data_sources.cn_stock_ext import get_index_daily
        raw = get_index_daily("000001", days) or []
        # 统一成 label 侧 kline 形状: time/close/...
        out = []
        for r in raw:
            if not isinstance(r, dict):
                continue
            day = r.get("day") or r.get("date") or r.get("time")
            close = r.get("close")
            if day is None or close is None:
                continue
            try:
                if isinstance(day, (int, float)):
                    ts = int(day)
                else:
                    ts = int(datetime.strptime(str(day)[:10], "%Y-%m-%d").timestamp())
                out.append({
                    "time": ts,
                    "open": float(r.get("open") or close),
                    "high": float(r.get("high") or close),
                    "low": float(r.get("low") or close),
                    "close": float(close),
                    "volume": float(r.get("volume") or 0),
                })
            except Exception:
                continue
        return out
    except Exception as e:
        logger.warning("[label.v2] 大盘指数加载失败: %s", e)
        return []


# ═══════════════════════════════════════════════════════════════════
# 2. 个股特征 + beta/反向 + 庄代理
# ═══════════════════════════════════════════════════════════════════

def stock_raw_features(klines: Sequence[Dict[str, Any]],
                       chip_core: Optional[Dict[str, Any]] = None) -> Dict[str, Optional[float]]:
    """个股原料（无未来函数：只用截至末根 bar 的数据）。"""
    closes = _closes(klines)
    highs = [float(k["high"]) for k in klines]
    lows = [float(k["low"]) for k in klines]
    vols = [float(k.get("volume") or 0) for k in klines]
    n = len(closes)
    if n < MIN_BARS:
        return {k: None for k in (
            "s_trend", "s_mom5", "s_mom20", "s_rev", "s_vol",
            "s_vr", "s_profit", "s_amp", "s_macd",
        )}

    c = closes[-1]
    rets = _returns(closes)
    ma20 = sum(closes[-20:]) / 20
    ma5 = sum(closes[-5:]) / 5

    s_trend = (c / ma20 - 1) + 0.5 * (ma5 / ma20 - 1) if ma20 > 0 else None
    s_mom5 = (c / closes[-6] - 1) if n >= 6 else None
    s_mom20 = (c / closes[-21] - 1) if n >= 21 else None
    s_rev = (c / closes[-4] - 1) if n >= 4 else None  # 3 日过涨 → 反转压力
    s_vol = _std(rets[-20:]) if len(rets) >= 20 else None

    # 量能比 5/20
    s_vr = None
    if n >= 20:
        mv20 = _mean(vols[-20:]) or 0
        mv5 = _mean(vols[-5:])
        if mv20 > 0 and mv5 is not None:
            s_vr = mv5 / mv20

    s_profit = None
    if chip_core and "error" not in chip_core:
        s_profit = chip_core.get("profit_ratio_raw")

    # 20 日振幅
    if n >= 20 and c > 0:
        w_hi = max(highs[-20:])
        w_lo = min(lows[-20:])
        s_amp = (w_hi - w_lo) / c
    else:
        s_amp = None

    # MACD hist 方向（简化）
    s_macd = None
    if n >= 26:
        def _ema(xs, p):
            k = 2 / (p + 1)
            e = xs[0]
            for x in xs[1:]:
                e = x * k + e * (1 - k)
            return e
        ema12 = _ema(closes, 12)
        ema26 = _ema(closes, 26)
        dif = ema12 - ema26
        # 近似 hist：dif 与 9 日 dif 均值差
        # （完整 MACD 在 utils.indicators；此处避免重复依赖细节，用 dif 动量）
        s_macd = dif / c if c > 0 else None

    # ── T+N 增强特征（2026-12-16 P1-6 B2：长 horizon 标签需更长窗信号）──
    # s_mom60：60 日动量（长趋势方向——T+3/T+5 的趋势延续信号比 5/20 日更相关）
    s_mom60 = (c / closes[-61] - 1) if n >= 61 else None
    # s_drift20：20 日价格漂移斜率/收盘（线性回归 β≈方向偏置——长持有期的
    # 趋势漂移比短期反转更决定兑现）
    s_drift20 = None
    if n >= 20 and closes[-20] > 0:
        xm = list(range(20))
        xb = sum(xm) / 20.0
        yb = sum(closes[-20:]) / 20.0
        num = sum((xm[i] - xb) * (closes[-20 + i] - yb) for i in range(20))
        den = sum((xm[i] - xb) ** 2 for i in range(20))
        if den > 0:
            s_drift20 = (num / den) / closes[-20] if closes[-20] else None
    # s_vol60：60 日收益波动（长窗波动体制——T+3/T+5 的波动容忍特征）
    s_vol60 = _std(rets[-60:]) if len(rets) >= 60 else None
    # s_vr60：量能比 10/60（长窗量能变化——趋势确认特征）
    s_vr60 = None
    if n >= 60:
        mv60 = _mean(vols[-60:]) or 0
        mv10 = _mean(vols[-10:])
        if mv60 > 0 and mv10 is not None:
            s_vr60 = mv10 / mv60
    # s_dd20：20 日最大回撤（风险特征——长持有期的回撤风险）
    # 逐日推进 running peak（只回看前缀），不得初始化为整窗最高价（否则变成先低后高的振幅）
    s_dd20 = None
    if n >= 20:
        peak = highs[-20]
        dd = 0.0
        for i in range(20):
            h = highs[-20 + i]
            if h > peak:
                peak = h
            if peak > 0:
                dd = max(dd, (peak - lows[-20 + i]) / peak)
        s_dd20 = -dd
    # s_sharpe20：20 日风险调整收益（收益/波动——长持有期的性价比特征）
    s_sharpe20 = None
    if n >= 20 and s_vol is not None:
        w_ret = sum(rets[-20:]) / 20.0
        s_sharpe20 = (w_ret / s_vol) if s_vol > 0 else None
    # s_range60：60 日振幅/收盘（长区间结构特征——窄幅整理的持续性）
    s_range60 = None
    if n >= 60 and c > 0:
        w_hi60 = max(highs[-60:])
        w_lo60 = min(lows[-60:])
        s_range60 = (w_hi60 - w_lo60) / c

    return {
        "s_trend": s_trend, "s_mom5": s_mom5, "s_mom20": s_mom20, "s_rev": s_rev,
        "s_vol": s_vol, "s_vr": s_vr, "s_profit": s_profit, "s_amp": s_amp,
        "s_macd": s_macd,
        "s_mom60": s_mom60, "s_drift20": s_drift20, "s_vol60": s_vol60,
        "s_vr60": s_vr60, "s_dd20": s_dd20, "s_sharpe20": s_sharpe20,
        "s_range60": s_range60,
    }


def beta_regime(stock_klines: Sequence[Dict[str, Any]],
                market_klines: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """个股 vs 大盘：beta、相关性、regime（follow / inverse / independent）。

    - beta 显著为负 ⇒ **反向票**：大盘贡献取反号
    - |corr| 低 且 |beta| 低 ⇒ **独立票**（或可能有庄主导）：压低大盘权重
    """
    if not market_klines or len(stock_klines) < 30 or len(market_klines) < 30:
        return {"beta": None, "corr": None, "regime": "unknown", "mkt_weight": 0.5}

    # 按日期对齐（取 stock 末 N 根，在 market 中找同日）
    def _by_day(ks):
        d = {}
        for k in ks:
            day = datetime.fromtimestamp(int(k["time"])).strftime("%Y-%m-%d")
            d[day] = float(k["close"])
        return d

    sd, md = _by_day(stock_klines), _by_day(market_klines)
    days = [d for d in sorted(sd.keys()) if d in md]
    days = days[-BETA_WINDOW:]
    if len(days) < 20:
        return {"beta": None, "corr": None, "regime": "unknown", "mkt_weight": 0.5}

    s_c = [sd[d] for d in days]
    m_c = [md[d] for d in days]
    s_r, m_r = _returns(s_c), _returns(m_c)
    beta = _beta(s_r, m_r)
    corr = _corr(s_r, m_r)

    if beta is None or corr is None:
        regime, mkt_w = "unknown", 0.5
    elif beta < -0.15 or corr < -0.2:
        regime, mkt_w = "inverse", 0.55
    elif corr < 0.15 or (beta is not None and abs(beta) < 0.3):
        regime, mkt_w = "independent", 0.2
    else:
        regime, mkt_w = "follow", 0.6

    return {
        "beta": round(beta, 4) if beta is not None else None,
        "corr": round(corr, 4) if corr is not None else None,
        "regime": regime,
        "mkt_weight": mkt_w,
    }


def zhuang_signal(stock_klines: Sequence[Dict[str, Any]],
                  chip_core: Optional[Dict[str, Any]],
                  market_klines: Optional[Sequence[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """「有庄 / 筹码异动」**代理指标**（不是穿透主力账户，是量价+筹码统计证据）。

    证据（可回测、可解释）：
      1. `vol_bulge`   — 近 20 日均量 / 前 40 日均量（代码 `vols[-60:-20]`），放量而不跌
      2. `hold_vs_mkt` — 大盘近 5 日收益为负时个股仍能收涨/横盘的次数占比（抗跌/逆市）
      3. `chip_focus`  — 筹码峰强度集中度（top2 peak strength / total）
      4. `profit_jump` — 获利盘快速抬升（吸筹迹象）

    返回 `score` 0~100（越高越像有庄在场），以及分项（进 extras）。
    """
    closes = _closes(stock_klines)
    vols = [float(k.get("volume") or 0) for k in stock_klines]
    n = len(closes)
    ev = {"vol_bulge": None, "hold_vs_mkt": None, "chip_focus": None, "profit_jump": None}

    if n < MIN_BARS:
        return {**ev, "score": None, "flags": []}

    # 1) 量能凸起
    if n >= ZHUANG_BASE_VOL_WINDOW:
        base = _mean(vols[-ZHUANG_BASE_VOL_WINDOW:-ZHUANG_VOL_WINDOW]) or 0
        recent = _mean(vols[-ZHUANG_VOL_WINDOW:]) or 0
        ev["vol_bulge"] = round(recent / base, 4) if base > 0 else None

    # 2) 抗跌/逆市
    if market_klines and len(market_klines) >= 10:
        md = {}
        for k in market_klines:
            day = datetime.fromtimestamp(int(k["time"])).strftime("%Y-%m-%d")
            md[day] = float(k["close"])
        days = []
        for k in stock_klines[-6:]:
            day = datetime.fromtimestamp(int(k["time"])).strftime("%Y-%m-%d")
            if day in md:
                days.append((day, float(k["close"]), md[day]))
        # 用 close 序列估日收益
        holds = total = 0
        for i in range(1, len(days)):
            s_ret = days[i][1] / days[i - 1][1] - 1 if days[i - 1][1] else 0
            m_ret = days[i][2] / days[i - 1][2] - 1 if days[i - 1][2] else 0
            if m_ret < -0.002:
                total += 1
                if s_ret >= -0.001:
                    holds += 1
        if total > 0:
            ev["hold_vs_mkt"] = round(holds / total, 4)

    # 3) 筹码集中
    if chip_core and "error" not in chip_core:
        peaks = chip_core.get("peaks") or []
        total_d = sum(p.get("strength") or 0 for p in peaks)
        if total_d > 0 and peaks:
            top2 = sorted((p.get("strength") or 0 for p in peaks), reverse=True)[:2]
            ev["chip_focus"] = round(sum(top2) / total_d, 4)

    # 4) 获利盘跳升（近 5 日 vs 前值——有 chip 时用当前 profit 与中位代理）
    #    无历史 chip 时用「收盘快速站上筹码均价」近似
    if chip_core and "error" not in chip_core:
        avg = chip_core.get("avg_cost_raw")
        cur = chip_core.get("current_price")
        if avg and cur and avg > 0:
            ev["profit_jump"] = round((cur / avg - 1), 4)

    # 加权成 0~100（先验系数，标定脚本可替换）
    z = model.zhuang_score(ev)
    return {**ev, **z}


# ═══════════════════════════════════════════════════════════════════
# 3. 合成：T+1 P(涨) + 预期收益
# ═══════════════════════════════════════════════════════════════════

#: 权重全局读写锁：horizon≠1 会临时装载 horizon_N 系数，必须与所有读权重的
#: 打分路径互斥（同进程内线程并发时防止 T+1 被 horizon 系数污染）。
_WEIGHTS_LOCK = threading.RLock()


def _snapshot_model_weights() -> Dict[str, Any]:
    """快照 model 模块的系数全局（含 SCORE_VERSION），供 finally 还原。"""
    return {
        "PRED_BIAS": model.PRED_BIAS,
        "MARKET_LOGIT_W": dict(model.MARKET_LOGIT_W),
        "STOCK_LOGIT_W": dict(model.STOCK_LOGIT_W),
        "PRED_EXTRA_W": dict(model.PRED_EXTRA_W),
        "SCORE_VERSION": model.SCORE_VERSION,
    }


def _restore_model_weights(snap: Dict[str, Any]) -> None:
    for k, v in snap.items():
        setattr(model, k, v)


def _horizon_weights(horizon: int) -> Optional[Dict[str, Any]]:
    """读同目录 pred_weights.json 的 horizon_N 子 dict（缺失/损坏/读盘失败 → None）。

    系数唯一真源 = 本文件同目录的 `pred_weights.json`（calibrate 唯一写入口，
    含 horizon_3/5 镜像规则）。本函数只做读取，不抛异常。
    """
    try:
        _wpath = Path(__file__).resolve().with_name("pred_weights.json")
        if not _wpath.is_file():
            return None
        _payload = json.loads(_wpath.read_text(encoding="utf-8"))
        _hw = _payload.get("horizon_%d" % max(1, int(horizon)))
        return _hw if isinstance(_hw, dict) and _hw else None
    except Exception:
        return None


def predict_next_day(stock_klines: Sequence[Dict[str, Any]],
                     market_klines: Sequence[Dict[str, Any]],
                     chip_core: Optional[Dict[str, Any]] = None,
                     horizon: int = 1) -> Optional[Dict[str, Any]]:
    """完整 v2 预测：大盘基础分 + 个股独立分 + beta/反向 + 庄代理 → P(T+horizon 涨)。

    horizon（2026-12-16 T+N 链）：T+1（默认）/ T+3 / T+5——不同 horizon 语义需要
    **各自标定的系数**（build_samples(horizon) 重标后才能精确）；horizon≠1 时装载
    pred_weights.json 的 horizon_N 子 dict 临时覆盖系数（单次调用隔离，try/finally 还原，
    并与其它读权重的打分互斥）。缺失 horizon_N 时**回退 T+1 并 warning**（不静默）。

    Returns:
        None ⇒ 数据不足，不产出（= 空白）。
        dict ⇒
          p_up, exp_ret_bp, score (=p_up*100), horizon,
          market: {p_up, logit, breakdown, degraded, features...},
          beta: {beta, corr, regime, mkt_weight},
          zhuang: {..., score, model_score},
          features: {进模型的全部有效特征},
          breakdown: {因子→贡献 logit}
    """
    if not stock_klines or len(stock_klines) < MIN_BARS:
        return None

    hz = max(1, int(horizon or 1))
    m_klines = list(market_klines or [])

    # ── 特征侧（不读全局权重）：先算完，避免长时间占锁 ──
    mfeats = market_raw_features(m_klines) if m_klines else {}
    sfeats = stock_raw_features(stock_klines, chip_core)
    br = beta_regime(stock_klines, m_klines)
    # 模型输入与 calibrate.build_samples 对齐：训练端 chip_core=None ⇒ `zhuang_score`
    # 只用 vol_bulge / hold_vs_mkt 两项；线上展示仍保留完整 zh（含 chip 分项）。
    zh = zhuang_signal(stock_klines, chip_core, m_klines)
    zh_model = model.zhuang_score({k: zh.get(k) for k in ("vol_bulge", "hold_vs_mkt")})
    market_degraded = (not m_klines) or (not mfeats) or not any(
        v is not None for v in (mfeats or {}).values())

    fallback = False
    pred = None
    mres: Dict[str, Any] = {"p_up": 0.5, "logit": 0.0, "breakdown": {}}
    with _WEIGHTS_LOCK:
        snap = _snapshot_model_weights() if hz != 1 else None
        try:
            if hz != 1:
                _loaded = False
                try:
                    _hw = _horizon_weights(hz)
                    if _hw:
                        model.load_pred_weights(_hw)
                        _loaded = True
                except Exception as e:
                    logger.warning("[label.predict] horizon_%d 系数装载失败，回退 T+1: %s",
                                   hz, e)
                if not _loaded:
                    fallback = True
                    logger.warning(
                        "[label.predict] horizon_%d 系数缺失，回退 T+1 系数（结果仍标 horizon=%d）",
                        hz, hz)

            if mfeats:
                mres = market_score_from_features(mfeats)
            pred = model.predict_from_features(
                stock_feats=sfeats,
                market_feats=mfeats,
                regime=br.get("regime") or "unknown",
                zhuang_score=zh_model.get("score"),
                beta=br.get("beta"),
            )
        finally:
            if snap is not None:
                _restore_model_weights(snap)

    if pred is None:
        return None

    return {
        "score": pred["score"],
        "p_up": pred["p_up"],
        "exp_ret_bp": pred["exp_ret_bp"],
        "horizon": hz,
        "horizon_weight_fallback": bool(fallback),
        "market": {"p_up": mres.get("p_up"), "logit": mres.get("logit"),
                   "breakdown": mres.get("breakdown"),
                   "degraded": bool(market_degraded),
                   **{k: mfeats.get(k) for k in mfeats}},
        "beta": br,
        "zhuang": {**zh, "model_score": zh_model.get("score")},
        "features": {**{k: v for k, v in sfeats.items() if v is not None},
                     **{k: v for k, v in (mfeats or {}).items() if v is not None}},
        "breakdown": pred.get("breakdown"),
    }
