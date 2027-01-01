# -*- coding: utf-8 -*-
"""finance 域尾部二分类模型训练（工作流2·p0a_gbdt 重写，2027-01-01）。

【为什么重写】原训练代码在仓库根 `p0a_gbdt/`（app/agent 外，违反「目录外禁改」约束），
  且存在根因级 bug：
  - `tail_label_binary` 未先排序就 `groupby.shift(-1)`，而 panel 来自无 ORDER BY 的
    `load_db_ohlcv`（先验审计 122/1211 标的行序乱）⇒ 标签与特征错位，live 模型在错
    标签上训练（FATAL）；
  - 训练因子用 `alpha158_db.py`、推理用 `domain_packs/finance/alpha158.py`，两份可能漂移；
  - 硬编码 DB_URL / Windows 路径。
本模块迁入 app/agent/domain_packs/finance，修排序 bug，取数/因子与推理侧 tail_model.py
**共用** `screen_query.kline_batch_qfq` + `alpha158.compute_alpha158`，训练/推理零漂移。

【根因修复】`tail_label_binary` 强制先按 (instrument, datetime) 排序再 shift，结果按原
  df 索引 reindex 对齐——与取数来源是否有序解耦，杜绝静默错位。

【回归契约】tail_model.py（推理侧）与 models/ 现有资产**不动**；本模块只生产新模型
  （默认 tag=live 会覆盖，首次验证请用 --tag live_v2 对拍后再替换）。

【模型格式】与推理侧 load_model 兼容：LightGBM 原生 txt（booster.save_model）+
  <name>.meta.json，features 必须 == ALPHA158_COLS（推理侧严格校验）。

用法（离线训练，不进主链）：
  cd backend_api_python
  python -m app.agent.domain_packs.finance.tail_train --tag live_v2 --train_years 3
"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from .alpha158 import ALPHA158_COLS, compute_alpha158

log = logging.getLogger(__name__)

SEED = 20261122
BOARD_LIMIT = {"main": 0.098, "gem": 0.198, "star": 0.198, "bse": 0.298}
ST_LIMIT = 0.048
MODELS_DIR = Path(__file__).resolve().parent / "models"
# 标签口径：next-bar 收益 > 7%（相对尾部）或 ≥ 板块涨停线（绝对尾部）→ 正样本
TAIL_REL_THRESHOLD = 0.07


def board_of(instrument: str) -> str:
    """按证券代码判定板块（主板/创业板/科创板/北交所）。"""
    code = str(instrument).split(".")[0]
    if code.startswith(("300", "301")):
        return "gem"
    if code.startswith("688"):
        return "star"
    if code.startswith(("83", "87", "43", "92")):
        return "bse"
    return "main"


def limit_up_threshold(instrument: str, is_st: bool = False) -> float:
    """涨停阈值：ST ±5% 单列（4.8% 容差），其余按板块。"""
    return ST_LIMIT if is_st else BOARD_LIMIT[board_of(instrument)]


def tail_label_binary(df: pd.DataFrame,
                      st_codes: Optional[Iterable[str]] = None) -> pd.Series:
    """尾部二分类标签：next-bar 收益 > 7% 或达板块涨停线 → 1，否则 0。

    【根因修复（p0a_gbdt 重写）】原 p0a_gbdt/common.py 未排序就 groupby.shift(-1)，
      panel 行序乱时标签错位。本实现**强制先按 (instrument, datetime) 排序**再算 shift，
      结果按原 df 索引 reindex 返回，与调用方 df 行序对齐。
    段末行无次日 ⇒ NaN；调用方必须用 np.isfinite(y) 过滤，不得把 NaN 当 0（伪负样本）。

    Args:
      df: 含 instrument/datetime/close 的长表（前复权 close）。行序任意。
      st_codes: ST 股票代码集合（裸码）；命中则涨停阈值 4.8%。None ⇒ 不区分 ST。
    Returns:
      与 df 同索引的 float Series（1.0 / 0.0 / NaN）。
    """
    work = df[["instrument", "datetime", "close"]].copy()
    # 排序但保留原索引：在有序视图上算 shift，再 reindex 回原 df 顺序
    ordered = work.sort_values(["instrument", "datetime"])
    g = ordered.groupby("instrument", sort=False)
    nxt = g["close"].shift(-1)
    ret = nxt / ordered["close"] - 1.0
    if st_codes:
        is_st = ordered["instrument"].astype(str).str.split(".").str[0].isin(set(st_codes))
    else:
        is_st = pd.Series(False, index=ordered.index)
    thr = pd.Series(
        [limit_up_threshold(i, s) for i, s in zip(ordered["instrument"], is_st)],
        index=ordered.index,
    )
    y = ((ret > TAIL_REL_THRESHOLD) | (ret >= thr)).astype(float)
    y = y.where(nxt.notna())           # 段末无次日 ⇒ NaN，不当伪负样本
    return y.reindex(df.index)


# ---------------------------------------------------------------------------
# 取数 + 因子：与推理侧 tail_model.py 完全同源（screen_query.kline_batch_qfq +
# bars_to_panel + compute_alpha158）⇒ 训练/推理口径零漂移。
# ---------------------------------------------------------------------------

def _estimate_lookback_days(since: str, as_of: Optional[str]) -> int:
    """估算 screen_query 需要的回溯交易日数（含因子预热缓冲）。

    since 是因子预热起点；Alpha158 最长 60 日 rolling ⇒ 需 since 之前 ≥ 60 个交易日。
    自然日 ÷ 0.7 ≈ 交易日数，+30 缓冲盖长假。
    """
    end = pd.Timestamp(as_of) if as_of else pd.Timestamp.now().normalize()
    start = pd.Timestamp(since) - pd.Timedelta(days=150)   # 60 交易日预热 + 长假缓冲
    cal_days = (end - start).days
    return max(int(cal_days / 0.7) + 30, 200)


def load_training_panel(
    since: str,
    as_of: Optional[str] = None,
    codes: Optional[Iterable[str]] = None,
) -> pd.DataFrame:
    """构建训练/验证长表面板：取数（qfq）→ 清洗 → 全量 Alpha158 → 截断到 since。

    与推理侧同函数同口径；since 之前的数据仅用于因子预热（rolling），不进训练样本。
    返回列：datetime, instrument, open/high/low/close/volume + 158 因子列。
    """
    from app.data_sources.screen_query import kline_batch_qfq
    from .tail_model import _universe_codes, bars_to_panel

    if isinstance(codes, str):
        codes = [c.strip() for c in codes.split(",") if c.strip()]
    code_list = [str(c).split(".")[0] for c in (codes or _universe_codes(as_of)) if str(c).strip()]
    if not code_list:
        raise ValueError("empty code list")
    days = _estimate_lookback_days(since, as_of)
    log.info("[tail_train] fetching %d codes, lookback ~%d trade days (since=%s)",
             len(code_list), days, since)
    batch = kline_batch_qfq(code_list, days=days, as_of=as_of)
    panel = bars_to_panel(batch.get("codes") or {})
    if panel.empty:
        raise ValueError("no kline bars returned; cannot build panel")
    panel["datetime"] = pd.to_datetime(panel["datetime"])
    panel = panel.drop_duplicates(["datetime", "instrument"], keep="last").reset_index(drop=True)
    log.info("[tail_train] raw panel rows=%d", len(panel))

    # 全量算因子（含 since 前预热），再截断到 since 之后
    feat = compute_alpha158(panel)
    ohlc = panel.set_index(["datetime", "instrument"])[
        ["open", "high", "low", "close", "volume"]]
    keep = ohlc.index.get_level_values("datetime") >= pd.Timestamp(since)
    ohlc = ohlc[keep]
    feat = feat.reindex(ohlc.index)
    out = ohlc.join(feat).reset_index()
    log.info("[tail_train] panel since %s: %s", since, out.shape)
    return out


# ---------------------------------------------------------------------------
# 时间切分 + 训练 + 落盘（结构沿用 fit_live_model，修 bug 后口径等价）
# ---------------------------------------------------------------------------

def resolve_bounds(panel: pd.DataFrame, args: argparse.Namespace
                   ) -> Tuple[Dict[str, Tuple[pd.Timestamp, pd.Timestamp]], pd.Timestamp]:
    """显式区间优先；否则按 as_of 往前取 train_years 训练 + valid_months 验证（交易日数）。"""
    cal = np.array(sorted(panel["datetime"].unique()))
    if args.as_of:
        cal = cal[cal <= np.datetime64(pd.Timestamp(args.as_of))]
    if len(cal) == 0:
        raise ValueError(f"no trading day <= as_of={args.as_of}")
    if args.train_start:
        bounds = {
            "train": (pd.Timestamp(args.train_start), pd.Timestamp(args.train_end)),
            "valid": (pd.Timestamp(args.valid_start), pd.Timestamp(args.valid_end)),
        }
    else:
        t_n = int(252 * args.train_years)
        v_n = int(252 * args.valid_months / 12)
        if len(cal) < t_n + v_n:
            raise ValueError(f"need >= {t_n + v_n} trading days, got {len(cal)}")
        bounds = {
            "train": (pd.Timestamp(cal[-t_n - v_n]), pd.Timestamp(cal[-v_n - 1])),
            "valid": (pd.Timestamp(cal[-v_n]), pd.Timestamp(cal[-1])),
        }
    # data_last 必须 = 验证段末（模型实际见到的最后交易日），不是 DB 全局最新日
    return bounds, bounds["valid"][1]


def fit(panel: pd.DataFrame, bounds: Dict[str, Tuple[pd.Timestamp, pd.Timestamp]],
        args: argparse.Namespace,
        st_codes: Optional[Iterable[str]] = None
        ) -> Tuple[Any, int, int]:
    """LightGBM 尾部二分类训练（早停于验证段）。返回 (model, n_train, n_valid)。"""
    import lightgbm as lgb

    def seg(b):
        return panel[(panel["datetime"] >= b[0]) & (panel["datetime"] <= b[1])]

    tr, va = seg(bounds["train"]), seg(bounds["valid"])
    ytr = tail_label_binary(tr, st_codes=st_codes)
    yva = tail_label_binary(va, st_codes=st_codes)
    ok_tr = np.isfinite(tr["close"].to_numpy()) & np.isfinite(ytr.to_numpy())
    ok_va = np.isfinite(va["close"].to_numpy()) & np.isfinite(yva.to_numpy())
    log.info("[tail_train] train %d (pos %.3f)  valid %d (pos %.3f)",
             int(ok_tr.sum()), float(np.nanmean(ytr.to_numpy()[ok_tr])) if ok_tr.any() else 0.0,
             int(ok_va.sum()), float(np.nanmean(yva.to_numpy()[ok_va])) if ok_va.any() else 0.0)
    m = lgb.LGBMClassifier(
        n_estimators=args.num_boost_round,
        learning_rate=0.05,
        num_leaves=31,
        min_child_samples=100,
        subsample=0.8,
        colsample_bytree=0.8,
        random_state=SEED,
        n_jobs=args.n_jobs,
        verbosity=-1,
    )
    m.fit(
        tr.loc[ok_tr, list(ALPHA158_COLS)], ytr.to_numpy()[ok_tr],
        eval_set=[(va.loc[ok_va, list(ALPHA158_COLS)], yva.to_numpy()[ok_va])],
        callbacks=[lgb.early_stopping(50, verbose=False)],
    )
    return m, int(ok_tr.sum()), int(ok_va.sum())


def save_model(m: Any, tag: str, model_dir: Path, meta: Dict[str, Any]) -> Tuple[Path, Path]:
    """落盘 LightGBM txt + meta.json（与推理侧 load_model 兼容）。"""
    model_dir.mkdir(parents=True, exist_ok=True)
    model_path = model_dir / f"tail_cls_{tag}.txt"
    meta_path = model_dir / f"tail_cls_{tag}.meta.json"
    m.booster_.save_model(str(model_path))
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return model_path, meta_path


def run(args: argparse.Namespace) -> None:
    st_codes = _load_st_codes(args.st_file) if args.st_file else None
    panel = load_training_panel(args.since, as_of=args.as_of or None,
                                codes=args.codes or None)
    bounds, data_last = resolve_bounds(panel, args)
    log.info("[tail_train] train=%s..%s valid=%s..%s data_last=%s",
             bounds["train"][0].date(), bounds["train"][1].date(),
             bounds["valid"][0].date(), bounds["valid"][1].date(), data_last.date())
    m, n_tr, n_va = fit(panel, bounds, args, st_codes=st_codes)

    outdir = (MODELS_DIR / args.model_dir).resolve() \
        if not Path(args.model_dir).is_absolute() else Path(args.model_dir)
    meta = {
        "tag": args.tag,
        "model": f"tail_cls_{args.tag}.txt",
        "features": list(ALPHA158_COLS),
        "n_features": len(ALPHA158_COLS),
        "params": {
            "n_estimators": args.num_boost_round,
            "learning_rate": 0.05,
            "num_leaves": 31,
            "min_child_samples": 100,
            "subsample": 0.8,
            "colsample_bytree": 0.8,
            "random_state": SEED,
        },
        "best_iteration": int(m.best_iteration_),
        "train": [str(bounds["train"][0]), str(bounds["train"][1])],
        "valid": [str(bounds["valid"][0]), str(bounds["valid"][1])],
        "n_train": n_tr,
        "n_valid": n_va,
        "data_last": str(data_last),
        "factor_since": args.since,
        "label_rule": "next_close/close-1 > 0.07 OR >= board_limit (tail binary)",
        "feature_source": "app/agent/domain_packs/finance/alpha158.py (screen_query qfq, VWAP0=typical price proxy)",
        "st_codes": "from " + args.st_file if args.st_file else "none",
    }
    model_path, meta_path = save_model(m, args.tag, outdir, meta)
    log.info("[tail_train] MODEL_SAVED %s  best_iteration=%d  meta=%s",
             model_path, meta["best_iteration"], meta_path)


def _load_st_codes(path: str) -> List[str]:
    """从文本文件读 ST 裸码（每行一个，# 开头注释忽略）。"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"st_file not found: {p}")
    codes: List[str] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        codes.append(line.split(".")[0])
    return codes


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="train finance tail binary classifier")
    p.add_argument("--tag", default="live_v2",
                   help="model tag (output tail_cls_<tag>.txt); default live_v2 to avoid clobbering live")
    p.add_argument("--model_dir", default="",
                   help="relative to models/ or absolute; empty = models/ itself")
    p.add_argument("--since", default="2021-01-01",
                   help="factor warmup start (NOT training start); need >=60 trade days before train start")
    p.add_argument("--as_of", default="",
                   help="training data upper bound YYYY-MM-DD (default: data latest day)")
    p.add_argument("--train_years", type=int, default=3)
    p.add_argument("--valid_months", type=int, default=6)
    p.add_argument("--train_start", default="")
    p.add_argument("--train_end", default="")
    p.add_argument("--valid_start", default="")
    p.add_argument("--valid_end", default="")
    p.add_argument("--num_boost_round", type=int, default=2000)
    p.add_argument("--n_jobs", type=int, default=8)
    p.add_argument("--codes", default="",
                   help="comma-separated codes for a quick smoke run; empty = full market")
    p.add_argument("--st_file", default="",
                   help="optional ST codes file (one bare code per line) for 4.8%% threshold")
    args = p.parse_args(argv)
    if bool(args.train_start) != bool(args.train_end) \
            or bool(args.valid_start) != bool(args.valid_end):
        raise SystemExit("--train_start/--train_end and --valid_start/--valid_end must be given together")
    if args.train_start and not args.valid_start:
        raise SystemExit("explicit mode needs --valid_start/--valid_end as well")
    return args


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
    run(_parse_args())


if __name__ == "__main__":
    main()
