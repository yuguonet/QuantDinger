# -*- coding: utf-8 -*-
"""CLI：生成 calibration 报告。

  python app/agent/scripts/calibration_report.py [--refresh]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
AGENT = HERE.parent.parent
sys.path.insert(0, str(AGENT.parent.parent))

from app.agent.cards.calibration.module import report, write_report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--out", default=str(AGENT / "tmp" / "calibration_report.json"))
    args = ap.parse_args(argv)
    p = write_report(args.out, refresh=args.refresh)
    data = report(refresh=False)
    if not data.get("ok"):
        print(f"[ENV] {data.get('error')}（已写 {p}）")
        return 2
    rep = data.get("report") or {}
    print(f"[OK] {p} n_samples={rep.get('n_samples')} "
          f"cells={len(rep.get('cells') or {})} clusters={rep.get('n_clusters_total')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())