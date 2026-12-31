# -*- coding: utf-8 -*-
"""frozen_predict.predict —— **单一真源委托层**（2026-12-31 合并）。

【为什么存在】本模块原为 `app/watchlist/predict.py` 的**复制分叉**（平移时声明
"路径独立、模型与系数不变"）。实测两份已各自漂移：s_dd20 回撤口径、指数取数路径、
horizon 系数装载（本侧静默回退 / watchlist 侧 warning+fallback 标记）、zhuang 进模型
口径（本侧全量 / watchlist 侧 vol_bulge+hold_vs_mkt 两项）。同一标的经 c3p 与经
watchlist 会得到不同的分——**谎报的根**就在这里。

【现在的形态】本文件**只 re-export**，不再持有任何实现：
  · 预测实现唯一真源 = `app.watchlist.predict`（calibrate 重标、refit_horizon、
    watchlist API、c3p 全部走它）；
  · 系数唯一真源 = `app/watchlist/pred_weights.json`（calibrate.apply_weights 唯一
    写入口，含 horizon_3/5 镜像规则）；
  · 本目录 `model.py` 降级为只读兼容垫片（re-export watchlist.model），
    `pred_weights.json` 降级为只读快照（同步自 watchlist，见 docs 记录）。

【兼容面】`c3p` / `kline_feed` / `test_v5_c3p` / H7 测试引用的公开名全部保留：
  predict_next_day / market_raw_features / stock_raw_features / beta_regime /
  zhuang_signal / load_market_klines / MIN_BARS / BETA_WINDOW /
  ZHUANG_VOL_WINDOW / ZHUANG_BASE_VOL_WINDOW。

【纪律】委托目标 `app.watchlist` **不得反向 import `app.agent.*`**（现状已满足，
加守卫测试 test_frozen_predict_single_source 锁定）。本文件不得内嵌任何预测
实现——发现实现漂移苗头时，改 watchlist 侧，不在本侧修补。
"""
from __future__ import annotations

from app.watchlist import predict as _src

# ── 预测入口（唯一真源）───────────────────────────────────────────────
predict_next_day = _src.predict_next_day
load_market_klines = _src.load_market_klines

# ── 特征/信号原语（测试与 c3p 直接引用）───────────────────────────────
market_raw_features = _src.market_raw_features
stock_raw_features = _src.stock_raw_features
beta_regime = _src.beta_regime
zhuang_signal = _src.zhuang_signal

# ── 常量（与 watchlist 同源，守卫测试锁定 MIN_BARS 与 c3p._MIN_BARS 同步）──
MIN_BARS = _src.MIN_BARS
BETA_WINDOW = _src.BETA_WINDOW
ZHUANG_VOL_WINDOW = _src.ZHUANG_VOL_WINDOW
ZHUANG_BASE_VOL_WINDOW = _src.ZHUANG_BASE_VOL_WINDOW

__all__ = [
    "predict_next_day", "load_market_klines",
    "market_raw_features", "stock_raw_features", "beta_regime", "zhuang_signal",
    "MIN_BARS", "BETA_WINDOW", "ZHUANG_VOL_WINDOW", "ZHUANG_BASE_VOL_WINDOW",
]
