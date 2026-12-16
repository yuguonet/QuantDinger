# -*- coding: utf-8 -*-
"""refit_horizon —— T+3/T+5 horizon 重标（P1-6 B2 档，2026-12-16）。

recalibrate(horizon=N) 全链：本地 kline → build_samples(horizon) → 按天切分 →
fit_logit → 验证窗质量门 → payload 写 `pred_weights.json["horizon_N"]`
（additive——不动 T+1 基键；predict_next_day(horizon=N) 运行时装载）。

用法：python scripts/refit_horizon.py [--horizon 3,5] [--force]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv
load_dotenv()   # DATABASE_URL 等凭据（子进程 env 隔离）

from app.watchlist import calibrate as cal


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--horizon", default="3,5", help="逗号分隔 horizon 列表")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    horizons = [int(h) for h in str(args.horizon).split(",") if h.strip()]
    wpath = Path(__file__).resolve().parents[1] / "app" / "watchlist" / "pred_weights.json"

    for hz in horizons:
        print(f"── horizon={hz} 重标 ──")
        try:
            res = cal.recalibrate(horizon=hz, use_sentiment=True)
        except Exception as e:
            print(f"  ✗ recalibrate 异常: {type(e).__name__}: {e}")
            continue
        if not res.get("ok"):
            print(f"  ✗ recalibrate 失败: {res.get('reason')}")
            continue
        payload = res.get("payload") or {}
        if not payload:
            # 质量门未过（auc_xs<floor）——T+N 模型不达标，**不写空键**（诚实：链通但模型弱）
            print(f"  ✗ 质量门未过（auc_xs 低于 floor）——T+{hz} 模型不达标，权重不写盘")
            print(f"     明细: {str(res.get('report_valid'))[:120]}")
            continue
        # additive T+N 键（不覆盖 T+1 基键）
        try:
            cur = json.loads(wpath.read_text(encoding="utf-8")) if wpath.is_file() else {}
        except Exception:
            cur = {}
        cur[f"horizon_{hz}"] = payload
        cur[f"horizon_{hz}_fit_window"] = {
            "horizon": hz, "day_train_max": (payload.get("fit_window") or {}).get("day_train_max")}
        wpath.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        rep = (res.get("report_valid") or {}).get("auc_xs")
        print(f"  ✓ horizon_{hz} 已写（auc_xs={rep}）")
    print("── 完成 ── predict_next_day(horizon=N) 运行时装载 horizon_N 标定系数")
    return 0


if __name__ == "__main__":
    sys.exit(main())
