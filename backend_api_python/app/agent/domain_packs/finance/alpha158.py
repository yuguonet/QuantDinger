# -*- coding: utf-8 -*-
"""finance 域 Alpha158 因子计算核（2026-12-28 从仓库根 `p0a_gbdt/alpha158_db.py` 迁入）。

【为什么搬进来】`app/agent/约束.md` 运行时路径条：运行时可读路径只允许 agent 子树。
p0a_gbdt 原在仓库根，属离线实验目录（Docker build context = backend_api_python），
生产 agent 读不到 ⇒ 预测能力只能留在离线。项目使命是「历史分析 + 未来预测」，
尾部分类模型的推理必须常驻生产，故计算核 + 模型资产迁入本子树；
训练/实验脚本（train_*、extract_tail_features、evaluate、tmp）保持离线，不迁。

【口径真源】qlib `contrib/data/loader.py::Alpha158DL.get_feature_config`：
kbar 9 + price 4(OPEN0/HIGH0/LOW0/VWAP0) + rolling 29 算子 × 5 窗口(5/10/20/30/60) = 158。

【易错点（改动前必读）】
  1. DB 无 amount 列 ⇒ `VWAP0` 用 (H+L+C)/3 典型价近似，与 qlib 的 amount/volume 有
     口径差异；引用该因子做结论时必须标注「典型价近似」。
  2. qlib 的 `Ref($x, d)` 是「d 天前」，rolling 统计窗口含当日 —— 与 pandas rolling(d)
     语义一致，勿改成 shift(d+1)。
  3. **无前视**：所有因子只用 t 及之前的信息，输出与输入长表同索引
     (datetime, instrument)。本文件不得引入任何跨日回填。
  4. RANK/IMAX/IMIN 用 `sliding_window_view` 向量化（rolling.apply 的 Python 循环在
     全市场 5000 列上会爆炸）。
  5. 入参 panel 必须是**已前复权**的长表：跨除权日不复权会让因子断裂。
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

ROLL_WINDOWS = [5, 10, 20, 30, 60]
EPS = 1e-12


def _wide(panel: pd.DataFrame, col: str) -> pd.DataFrame:
    """长表 → 宽表（index=datetime, columns=instrument），按日期升序。"""
    return panel.pivot(index="datetime", columns="instrument", values=col).sort_index()


def _rank_pct(y: np.ndarray, d: int) -> np.ndarray:
    w = sliding_window_view(y, d)
    return np.r_[np.full(d - 1, np.nan), (w < w[:, -1:]).mean(axis=1)]


def _idx_max(y: np.ndarray, d: int) -> np.ndarray:
    w = sliding_window_view(y, d)
    return np.r_[np.full(d - 1, np.nan), (w.argmax(axis=1) + 1) / d]


def _idx_min(y: np.ndarray, d: int) -> np.ndarray:
    w = sliding_window_view(y, d)
    return np.r_[np.full(d - 1, np.nan), (w.argmin(axis=1) + 1) / d]


def _rolling_regression(C: pd.DataFrame, d: int):
    """C: 宽表(date × instrument)。返回 slope/rsqr/resi 三个同形宽表。

    解析式：对每列 y，x=0..n-1 是等差数列，Σx/Σx² 有闭式 ⇒ 滚动协方差用
    rolling.sum 向量化，不逐窗回归。
    """
    n, _m = C.shape
    x = np.arange(n, dtype=float)
    sx = pd.Series(x).rolling(d).sum().to_numpy()[:, None]
    sxx = pd.Series(x * x).rolling(d).sum().to_numpy()[:, None]
    sy = C.rolling(d).sum().to_numpy()
    sxy = (C * x[:, None]).rolling(d).sum().to_numpy()
    syy = (C * C).rolling(d).sum().to_numpy()
    dx = d * sxx - sx * sx
    dy = d * syy - sy * sy
    cov = d * sxy - sx * sy
    slope = np.divide(cov, dx, out=np.full_like(cov, np.nan), where=np.abs(dx) > EPS)
    corr = np.divide(cov, np.sqrt(np.maximum(dx, EPS) * np.maximum(dy, EPS)),
                     out=np.full_like(cov, np.nan), where=(dx > EPS) & (dy > EPS))
    rsqr = corr * corr
    xbar = sx / d
    ybar = sy / d
    resi = C.to_numpy() - (ybar - slope * xbar + slope * x[:, None])
    idx, cols = C.index, C.columns
    return (pd.DataFrame(v, index=idx, columns=cols) for v in (slope, rsqr, resi))


def compute_alpha158(panel: pd.DataFrame) -> pd.DataFrame:
    """panel: 长表 DataFrame，含 instrument/datetime/open/high/low/close/volume（已前复权）。

    Returns: 158 因子宽表（index=MultiIndex(datetime, instrument)，列名同 qlib Alpha158）。
    调用方用 `panel.set_index(['datetime','instrument']).join(feat)` 对齐。
    """
    need = {"instrument", "datetime", "open", "high", "low", "close", "volume"}
    assert need.issubset(panel.columns), f"missing cols: {need - set(panel.columns)}"
    O = _wide(panel, "open")
    H = _wide(panel, "high")
    L = _wide(panel, "low")
    C = _wide(panel, "close")
    V = _wide(panel, "volume")
    VW = (H + L + C) / 3.0          # 易错点 1：典型价近似
    idx = C.index
    cols = C.columns
    out: dict = {}

    def put(name: str, mat) -> None:
        out[name] = pd.DataFrame(mat, index=idx, columns=cols).stack()

    # ---- kbar 9 ----
    denom = H - L + EPS
    put("KMID", (C - O) / O)
    put("KLEN", (H - L) / O)
    put("KMID2", (C - O) / denom)
    put("KUP", (H - np.maximum(O, C)) / O)
    put("KUP2", (H - np.maximum(O, C)) / denom)
    put("KLOW", (np.minimum(O, C) - L) / O)
    put("KLOW2", (np.minimum(O, C) - L) / denom)
    put("KSFT", (2 * C - H - L) / O)
    put("KSFT2", (2 * C - H - L) / denom)

    # ---- price 4 ----
    for nm, src in (("OPEN0", O), ("HIGH0", H), ("LOW0", L), ("VWAP0", VW)):
        put(nm, src / C)

    # ---- rolling 29 算子 × 5 窗口 ----
    dC = C.diff()
    logV = np.log(V + 1)
    for d in ROLL_WINDOWS:
        put(f"ROC{d}", C.shift(d) / C)
        put(f"MA{d}", C.rolling(d).mean() / C)
        put(f"STD{d}", C.rolling(d).std() / C)
        sl, rsq, resi = _rolling_regression(C, d)
        put(f"BETA{d}", sl)
        put(f"RSQR{d}", rsq)
        put(f"RESI{d}", resi / C)
        put(f"MAX{d}", H.rolling(d).max() / C)
        put(f"MIN{d}", L.rolling(d).min() / C)
        put(f"QTLU{d}", C.rolling(d).quantile(0.8) / C)
        put(f"QTLD{d}", C.rolling(d).quantile(0.2) / C)
        put(f"RANK{d}", pd.DataFrame(
            np.column_stack([_rank_pct(C[c].to_numpy(), d) for c in cols]),
            index=idx, columns=cols))
        put(f"RSV{d}", (C - L.rolling(d).min()) / (H.rolling(d).max() - L.rolling(d).min() + EPS))
        imax_w = pd.DataFrame(
            np.column_stack([_idx_max(H[c].to_numpy(), d) for c in cols]), index=idx, columns=cols)
        imin_w = pd.DataFrame(
            np.column_stack([_idx_min(L[c].to_numpy(), d) for c in cols]), index=idx, columns=cols)
        put(f"IMAX{d}", imax_w)
        put(f"IMIN{d}", imin_w)
        put(f"IMXD{d}", imax_w - imin_w)
        put(f"CORR{d}", C.rolling(d).corr(logV))
        put(f"CORD{d}", ((C / C.shift(1)).rolling(d).corr(
            np.log(V / V.shift(1) + 1))))
        up = dC.clip(lower=0)
        dn = (-dC).clip(lower=0)
        absd = dC.abs()
        cntp_w = (dC > 0).rolling(d).mean()
        cntn_w = (dC < 0).rolling(d).mean()
        put(f"CNTP{d}", cntp_w)
        put(f"CNTN{d}", cntn_w)
        put(f"CNTD{d}", cntp_w - cntn_w)
        sump_w = up.rolling(d).sum() / (absd.rolling(d).sum() + EPS)
        sumn_w = dn.rolling(d).sum() / (absd.rolling(d).sum() + EPS)
        put(f"SUMP{d}", sump_w)
        put(f"SUMN{d}", sumn_w)
        put(f"SUMD{d}", sump_w - sumn_w)
        put(f"VMA{d}", V.rolling(d).mean() / V)
        put(f"VSTD{d}", V.rolling(d).std() / V)
        ret_abs = (C / C.shift(1) - 1).abs()
        wvma_src = ret_abs * V
        put(f"WVMA{d}", wvma_src.rolling(d).std() / (wvma_src.rolling(d).mean() + EPS))
        dv = V.diff()
        dvup = dv.clip(lower=0)
        dvdn = (-dv).clip(lower=0)
        dvabs = dv.abs()
        vsump_w = dvup.rolling(d).sum() / (dvabs.rolling(d).sum() + EPS)
        vsumn_w = dvdn.rolling(d).sum() / (dvabs.rolling(d).sum() + EPS)
        put(f"VSUMP{d}", vsump_w)
        put(f"VSUMN{d}", vsumn_w)
        put(f"VSUMD{d}", vsump_w - vsumn_w)

    feat = pd.DataFrame(out)
    assert feat.shape[1] == 158, f"expected 158 factors, got {feat.shape[1]}"
    return feat


ALPHA158_COLS = (
    ["KMID", "KLEN", "KMID2", "KUP", "KUP2", "KLOW", "KLOW2", "KSFT", "KSFT2",
     "OPEN0", "HIGH0", "LOW0", "VWAP0"]
    + [f"{op}{d}" for d in ROLL_WINDOWS for op in (
        "ROC", "MA", "STD", "BETA", "RSQR", "RESI", "MAX", "MIN", "QTLU", "QTLD",
        "RANK", "RSV", "IMAX", "IMIN", "IMXD", "CORR", "CORD", "CNTP", "CNTN", "CNTD",
        "SUMP", "SUMN", "SUMD", "VMA", "VSTD", "WVMA", "VSUMP", "VSUMN", "VSUMD")]
)