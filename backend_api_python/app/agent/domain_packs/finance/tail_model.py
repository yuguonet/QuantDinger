# -*- coding: utf-8 -*-
"""finance 域尾部分类模型推理核（2026-12-28 从仓库根 `p0a_gbdt/infer_daily.py` 迁入）。

【职责】把已训练的尾部二分类模型（LightGBM，158 维 Alpha158）作用到某交易日全市场
横截面，输出逐票 `prob = P(次日 close/close-1 > 7% 或 ≥ 板幅)`。

【为什么在这里】项目使命是「历史分析 + 未来预测」，预测概率必须来自**工具观测**
（天然可溯源），不能由模型口算。约束第 18 条要求运行时只读 agent 子树 ⇒ 模型资产
（`models/tail_cls_live.txt`）与计算核一起常驻本子树。

【与原 p0a 实现的差异（有意为之）】
  1. 取数复用 `app/data_sources/screen_query.kline_batch_qfq`（qfq 因子缓存，注释明示
     volume 口径与训练侧一致），**不再**自带 psycopg2 直连 + `D:\\...` 硬编码因子路径。
  2. 只在需要的窗口取数（默认 120 交易日），不再全表 680 万行。
  3. 目标日不在数据里 ⇒ 直接报错，绝不静默回落到前一交易日（沿用原口径）。
  4. `strict` 前视检查保留：`as_of < meta.data_last` 时模型见过该日之后的数据，拒绝推理。

【易错点】
  · 必须盘后调用：训练标签用 `shift(-1)`，盘中调用等于用半截日线，口径不成立。
  · `prob` 是**尾部事件概率**（涨超 7% 或达板），不是「上涨概率」，也不等于期望收益。
  · 全市场（约 5000 票）因子计算是重活：实测 2000 票×120 日 ≈ 36s（40 核），
    全市场 1~2 分钟；只要少数标的时请显式传 codes。
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from .alpha158 import ALPHA158_COLS, compute_alpha158

logger = logging.getLogger(__name__)

MODEL_DIR = Path(__file__).resolve().parent / "models"
DEFAULT_MODEL = MODEL_DIR / "tail_cls_live.txt"
# 60 日窗口 + 富余（节假日/停牌）；再长只增加成本不增加可用因子
DEFAULT_LOOKBACK_DAYS = 120

# 全市场推理结果缓存（进程级，无 TTL）：
# 同一交易日同一模型的全市场横截面在盘后是静态的，但一次 run 内可能被多次请求
# （select_tail_topk 与其他取数代码各算一遍，实测全市场单次 1~2 分钟 ⇒ 5 工具并行
# 时最慢那个 142s 拖垮整轮墙钟）。只缓存 codes=None 的全市场路径；显式传 codes 的
# 子集查询不缓存（参数组合多、命中低，缓存收益小且占内存）。命中返回复制，避免调用
# 方改写污染缓存；存也存副本，双向隔离。任何缓存异常都 fail-open 回落正常计算，
# 绝不影响正确性。
# 【跨日假设】盘后数据在次日收盘刷新前不变；as_of=""（取最新日）的键在刷新前恒等价。
# 进程重启即清空；若部署为长驻且盘中刷新了 K 线，需重启清缓存（无 TTL 旋钮，从简）。
_PROBS_CACHE: dict = {}
_PROBS_CACHE_LOCK = threading.Lock()


def _probs_cache_key(as_of, model_path, lookback_days, strict) -> tuple:
    """全市场推理缓存键：昂贵计算前即可确定（不依赖 load_model 结果）。"""
    return (str(as_of or ""), str(Path(model_path or DEFAULT_MODEL)),
            int(lookback_days), bool(strict))


def _probs_cache_get(key):
    """命中返回 (out_copy, meta_copy)；未命中/异常返回 None（fail-open 回落计算）。"""
    try:
        with _PROBS_CACHE_LOCK:
            hit = _PROBS_CACHE.get(key)
        if hit is None:
            return None
        out, meta = hit
        logger.info("[tail_model] 全市场推理缓存命中 key=%s rows=%d", key, len(out))
        return out.copy(), dict(meta)
    except Exception:  # noqa: BLE001
        return None


def _probs_cache_set(key, out, meta) -> None:
    """写入全市场推理缓存（存副本，隔离调用方改写；失败静默，fail-open）。"""
    try:
        with _PROBS_CACHE_LOCK:
            _PROBS_CACHE[key] = (out.copy(), dict(meta))
        logger.info("[tail_model] 全市场推理缓存写入 key=%s rows=%d", key, len(out))
    except Exception:  # noqa: BLE001
        pass


def load_model(model_path: Optional[str] = None) -> Tuple[Any, Dict[str, Any]]:
    """加载 LightGBM booster + meta，并校验特征列与代码一致。

    Raises:
        FileNotFoundError: 模型或 meta 缺失。
        ValueError: meta.features 与 `ALPHA158_COLS` 顺序/长度不一致（训练-推理漂移）。
    """
    import lightgbm as lgb

    path = Path(model_path).resolve() if model_path else DEFAULT_MODEL
    meta_path = path.with_name(path.stem + ".meta.json")
    if not path.exists():
        raise FileNotFoundError(f"tail model not found: {path}")
    if not meta_path.exists():
        raise FileNotFoundError(f"tail model meta not found: {meta_path}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    feats = list(meta.get("features") or [])
    if feats != list(ALPHA158_COLS):
        raise ValueError(
            f"feature mismatch: meta has {len(feats)} cols, code has {len(ALPHA158_COLS)}")
    booster = lgb.Booster(model_file=str(path))
    return booster, meta


def bars_to_panel(bars_by_code: Dict[str, List[Dict[str, Any]]]) -> pd.DataFrame:
    """`kline_batch_qfq` 的 {code: [bar...]} → 长表（instrument/datetime/OHLCV）。

    缺失价（None）与非正值行按训练侧口径剔除（训练 panel 只保留正价正量）。
    """
    rows: List[Dict[str, Any]] = []
    for code, bars in (bars_by_code or {}).items():
        for b in bars or []:
            o, h, l, c, v = (b.get("open"), b.get("high"), b.get("low"),
                             b.get("close"), b.get("volume"))
            if o is None or h is None or l is None or c is None or v is None:
                continue
            try:
                o, h, l, c, v = float(o), float(h), float(l), float(c), float(v)
            except (TypeError, ValueError):
                continue
            if not (c > 0 and v > 0 and np.isfinite([o, h, l, c, v]).all()):
                continue
            rows.append({"instrument": str(code),
                         "datetime": str(b.get("time") or b.get("date"))[:10],
                         "open": o, "high": h, "low": l, "close": c, "volume": v})
    if not rows:
        return pd.DataFrame(columns=["instrument", "datetime", "open", "high",
                                     "low", "close", "volume"])
    return pd.DataFrame(rows)


def _universe_codes(as_of: Optional[str]) -> List[str]:
    """全市场标的池：当日快照的票集合（盘后即当日有成交的票）。

    当日无任何快照 ⇒ 直接报错，不回落上一交易日（与原推理入口一致）。
    """
    from app.data_sources.screen_query import snapshot_latest

    res = snapshot_latest(end_day=as_of) if as_of else snapshot_latest()
    rows = (res or {}).get("rows") or {}
    if not rows:
        raise ValueError(
            f"no market snapshot for {as_of or 'today'}; cannot build universe "
            "(explicit `codes` required)")
    return sorted(str(c) for c in rows.keys())


def predict_probs(
    codes: Optional[Iterable[str]] = None,
    as_of: Optional[str] = None,
    model_path: Optional[str] = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    strict: bool = True,
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """逐票尾部概率。

    Args:
        codes: 标的集合（裸 6 位码）；None ⇒ 全市场（当日快照票集）。
        as_of: 目标交易日 YYYY-MM-DD；None ⇒ 数据里最新一天。
        model_path: 模型文件；None ⇒ 本目录 `models/tail_cls_live.txt`。
        lookback_days: 回溯交易日数（需 ≥61 才够 60 日窗口）。
        strict: True 时拒绝 `as_of < meta.data_last`（模型见过该日之后数据）。

    Returns:
        (DataFrame[instrument, prob, close] 按 prob 降序, run_meta)

    Raises:
        ValueError: 请求日早于库内最早日 / 前视 / 全市场池不可用。

    注：请求日在库内不存在（盘中传今天、节假日）**不报错**——回落「<= 请求日」的最新
    已收盘日，并在 run_meta.degraded 标注实际使用日（显式回落，不向前取，杜绝前视）。
    """
    # 全市场路径进程级缓存：同参数重复请求直接返回（盘后横截面静态，单次计算 1~2 分钟）
    if not codes:
        _key = _probs_cache_key(as_of, model_path, lookback_days, strict)
        _cached = _probs_cache_get(_key)
        if _cached is not None:
            return _cached
    from app.data_sources.screen_query import kline_batch_qfq

    booster, meta = load_model(model_path)
    code_list = ([str(c).split(".")[0] for c in codes if str(c).strip()]
                 if codes else _universe_codes(as_of))
    if not code_list:
        raise ValueError("empty code list")
    if int(lookback_days) < 61:
        raise ValueError(f"lookback_days={lookback_days} too short (need >= 61)")

    batch = kline_batch_qfq(code_list, days=int(lookback_days), as_of=as_of)
    panel = bars_to_panel(batch.get("codes") or {})
    if panel.empty:
        raise ValueError("no kline bars returned; cannot compute factors")

    days = sorted(panel["datetime"].unique())
    requested = str(as_of)[:10] if as_of else ""
    degraded = None
    if requested:
        # 2026-12-28 用户裁定：请求日未入库（盘中传今天 / 节假日）⇒ 取 <= 请求日 的
        # 最新已收盘日，并在返回里如实标注 degraded（显式回落，不是静默回退）。
        # ⚠ 只能向**过去**取：若向后取最近日，as_of=周末时会用到未来数据（前视）。
        avail = [d for d in days if d <= requested]
        if not avail:
            raise ValueError(
                f"{requested} is earlier than earliest kline day {days[0]}")
        target = avail[-1]
        if target != requested:
            degraded = (f"requested {requested} not in kline (unclosed/non-trading); "
                        f"used latest available {target}")
    else:
        target = str(days[-1])

    data_last = pd.Timestamp(meta["data_last"])
    if strict and pd.Timestamp(target) < data_last:
        raise ValueError(f"inference day {target} < model data_last "
                         f"{data_last.date()} (look-ahead)")

    feat = compute_alpha158(panel)
    ohlc = panel.set_index(["datetime", "instrument"])[["close"]]
    sec = ohlc.join(feat.reindex(ohlc.index)).reset_index()
    sec = sec[sec["datetime"] == target].copy()
    if sec.empty:
        raise ValueError(f"no cross-section on {target}")
    probs = booster.predict(
        sec[list(meta["features"])].to_numpy(dtype=float),
        num_iteration=int(meta["best_iteration"]))
    out = pd.DataFrame({"instrument": sec["instrument"].to_numpy(),
                        "prob": probs,
                        "close": sec["close"].to_numpy()})
    out = out.sort_values(["prob", "instrument"], ascending=[False, True],
                          kind="mergesort").reset_index(drop=True)
    meta_out = {
        "as_of": target,
        "as_of_requested": requested or target,
        "degraded": degraded,
        "universe": int(len(code_list)),
        "scored": int(len(out)),
        "model": Path(model_path or DEFAULT_MODEL).name,
        "model_tag": meta.get("tag"),
        "model_data_last": str(data_last.date()),
        "model_best_iteration": int(meta["best_iteration"]),
        "label_rule": meta.get("label_rule"),
        "kline_caliber": batch.get("caliber"),
        "factor_sig": (batch.get("meta") or {}).get("factor_sig"),
        "no_factor_n": (batch.get("meta") or {}).get("no_factor_n"),
        "note": "post-close inference; prob = P(next close/close-1 > 7% or >= limit)",
    }
    if not codes:
        _probs_cache_set(_key, out, meta_out)
    return out, meta_out


def select_topk(
    as_of: Optional[str] = None,
    top_k: int = 200,
    codes: Optional[Iterable[str]] = None,
    model_path: Optional[str] = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    strict: bool = True,
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """按尾部概率降序取 top_k（原 p0a「每日选 200」语义）。"""
    if int(top_k) <= 0:
        raise ValueError(f"top_k must be positive, got {top_k}")
    full, meta = predict_probs(codes=codes, as_of=as_of, model_path=model_path,
                               lookback_days=lookback_days, strict=strict)
    out = full.head(int(top_k)).copy()
    out.insert(0, "rank", np.arange(1, len(out) + 1))
    meta = dict(meta)
    meta["top_k"] = int(top_k)
    meta["returned"] = int(len(out))
    return out, meta