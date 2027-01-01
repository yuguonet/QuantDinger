# -*- coding: utf-8 -*-
"""frozen_predict.model —— **只读兼容垫片**（2026-12-31 合并）。

原文件是 `app/watchlist/model.py` 的复制分叉（含 label 契约常量与权重常量），
与 watchlist 版实测仅 21 行注释/常量级差异、公开符号完全一致。两份模型 =
两套 `SCORE_VERSION` / 两套 `PRED_*` 全局，是预测口径漂移的第二处根。

现在整体 re-export `app.watchlist.model`：
  · `load_pred_weights` / `predict_from_features` / `market_p_up` / `zhuang_score`
    等函数与真源同一实现；
  · `PRED_BIAS` / `MARKET_LOGIT_W` / `STOCK_LOGIT_W` / `PRED_EXTRA_W` /
    `SCORE_VERSION` 等模块级系数**仍从 watchlist.model 读**（显式 import 同名，
    与 star import 同语义），调用方对它们的 `monkeypatch.setattr` 只改本命名空间、
    **不会**传导到真源——需要改系数请直接用 `app.watchlist.model`（或 calibrate.apply_weights）。

系数唯一落盘真源 = `app/watchlist/pred_weights.json`（watchlist.model 导入时
读它）。本目录原 `pred_weights.json` 已移入 del/ 归档，不再参与任何读写。
"""
from __future__ import annotations

# 显式 re-export（star import 已禁：test_v51_no_star_imports 守卫）；
# 下列名单为冻结预测面全部公开符号，漏项会静默丢能力。
from app.watchlist.model import (  # noqa: F401
    PRED_BIAS, MARKET_LOGIT_W, STOCK_LOGIT_W, PRED_EXTRA_W, SCORE_VERSION,
    load_pred_weights, predict_from_features, market_p_up, zhuang_score,
    score_from_features, LabelContractError,
)
