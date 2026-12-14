# -*- coding: utf-8 -*-
"""CLI：生成 failure_mining 报告。

  python app/agent/scripts/failure_report.py [--out tmp/failure_report.json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
AGENT = HERE.parent.parent
sys.path.insert(0, str(AGENT.parent.parent))

from app.agent.cards.failure_mining.module import write_report, analyze


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(AGENT / "tmp" / "failure_report.json"))
    ap.add_argument("--trace", default="")
    args = ap.parse_args(argv)
    p = write_report(args.out, args.trace or None)
    data = analyze(args.trace or None)
    print(f"[OK] {p}  runs={data.get('runs')} signatures={data.get('signature_total')}")
    for r in (data.get("top_signatures") or [])[:10]:
        print(f"  {r['count']:>4}  {r['event']:<24} {r['tool']:<18} {r['detail'][:80]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())