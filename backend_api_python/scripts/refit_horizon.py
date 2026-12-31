# -*- coding: utf-8 -*-
"""refit_horizon —— T+3/T+5 horizon 重标（P1-6 B2 档，2026-12-16）。

recalibrate(horizon=N) 全链：本地 kline → build_samples(horizon) → 按天切分 →
fit_logit → 验证窗质量门 → payload 写 `pred_weights.json["horizon_N"]`
（additive——不动 T+1 基键；predict_next_day(horizon=N) 运行时装载）。

2026-12-31 修订（预测单一真源合并的配套）：
  · horizon 写入改走 `load_weights_file()` 现读 + `_atomic_write_json()` 原子写，
    不再裸 write_text 全量覆写——旧写法绕过合并语义、并发/异常下会抹掉其它键；
  · 支持 `--horizon 1`：T+1 走 `cal.recalibrate(horizon=1)` 完整上线链
    （apply_weights：落盘 + score_version 自增 + 热加载），脚本不重复写盘；
  · `--sync-frozen`：把真源 pred_weights.json 同步为 agent 侧 frozen_predict 的
    只读快照（合并后 frozen 已委托 watchlist，快照仅供离线查阅/审计）。

用法：python scripts/refit_horizon.py [--horizon 1,3,5] [--force] [--sync-frozen]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv
load_dotenv()   # DATABASE_URL 等凭据（子进程 env 隔离）

from app.watchlist import calibrate as cal

WEIGHTS_PATH = Path(__file__).resolve().parents[1] / "app" / "watchlist" / "pred_weights.json"
FROZEN_SNAPSHOT = (Path(__file__).resolve().parents[1] / "app" / "agent" / "chain"
                   / "frozen_predict" / "pred_weights.json")


def _sync_frozen_snapshot() -> None:
    """把真源权重同步为 agent 侧只读快照（合并后 frozen 已委托 watchlist，
    快照仅供离线查阅/审计，不参与运行时装载）。"""
    if not WEIGHTS_PATH.is_file():
        print("  [sync] 真源权重不存在，跳过")
        return
    FROZEN_SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
    FROZEN_SNAPSHOT.write_text(WEIGHTS_PATH.read_text(encoding="utf-8"),
                               encoding="utf-8")
    print(f"  [sync] 已同步只读快照 → {FROZEN_SNAPSHOT}")


def _write_horizon_key(hz: int, payload: dict) -> None:
    """additive 写 horizon_N 子键：现读磁盘 → 只叠 horizon 两键 → 原子写。

    不触碰 T+1 基键与既有 horizon 镜像规则（_write_weights_file 的职责），
    也不裸覆写整个文件。
    """
    cur = cal.load_weights_file() or {}
    if not isinstance(cur, dict):
        cur = {}
    cur[f"horizon_{hz}"] = payload
    cur[f"horizon_{hz}_fit_window"] = {
        "horizon": hz,
        "day_train_max": (payload.get("fit_window") or {}).get("day_train_max"),
    }
    cal._atomic_write_json(cur)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--horizon", default="3,5",
                    help="逗号分隔 horizon 列表（1=T+1 完整上线）")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--sync-frozen", action="store_true",
                    help="重标后把真源权重同步为 agent 侧只读快照")
    args = ap.parse_args(argv)
    horizons = [int(h) for h in str(args.horizon).split(",") if h.strip()]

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
        if hz == 1:
            # T+1 已由 recalibrate 内部 apply_weights 完整上线（落盘+自增+热加载），
            # 此处不再重复写盘。
            rep = (res.get("report_valid") or {}).get("auc_xs")
            print(f"  ✓ T+1 已上线 score_version={res.get('score_version')}（auc_xs={rep}）")
            continue
        _write_horizon_key(hz, payload)
        rep = (res.get("report_valid") or {}).get("auc_xs")
        print(f"  ✓ horizon_{hz} 已写（auc_xs={rep}）")

    if args.sync_frozen:
        _sync_frozen_snapshot()
    print("── 完成 ── predict_next_day(horizon=N) 运行时装载 horizon_N 标定系数")
    return 0


if __name__ == "__main__":
    sys.exit(main())
