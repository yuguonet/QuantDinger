# -*- coding: utf-8 -*-
"""card_baseline.py — 能力卡 Phase A 基线回算（5 指标）。

输入：app/agent/traces/qd_agent_runs.jsonl（TraceAdapter 落盘）。
⚠ TraceAdapter 的 run_id 是会话实例级（同一 id 可含多轮 run_start），
因此按 run_start 事件序号分段，禁止按 run_id 分组。

输出：app/agent/tmp/card_metrics_baseline.jsonl（幂等）
行格式：{"ts","card_id","card_version","status","metric","value","window"}
"""
from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path
from typing import Any, Dict, List

HERE = Path(__file__).resolve()
AGENT = HERE.parent.parent
DEFAULT_TRACE = AGENT / "traces" / "qd_agent_runs.jsonl"
DEFAULT_OUT = AGENT / "tmp" / "card_metrics_baseline.jsonl"


def _segments(path: Path) -> List[List[dict]]:
    segs: List[List[dict]] = []
    cur: List[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        if e.get("event") == "run_start":
            if cur:
                segs.append(cur)
            cur = [e]
        elif cur:
            cur.append(e)
            if e.get("event") == "run_finish":
                segs.append(cur)
                cur = []
    if cur:
        segs.append(cur)
    return segs


def _num(x, default=0.0) -> float:
    try:
        return float(x)
    except Exception:
        return default


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trace", default=str(DEFAULT_TRACE))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args(argv)
    trace = Path(args.trace)
    out = Path(args.out)
    if not trace.is_file():
        print(f"[ENV] trace 不存在: {trace}")
        return 2
    segs = _segments(trace)
    runs = len(segs)
    statuses: Dict[str, int] = {}
    steps: List[int] = []
    plan_segs = 0
    plan_ok = 0
    tool_cover: List[float] = []
    failures: Dict[str, int] = {}
    grounding_failed = 0
    for seg in segs:
        finish = next((e for e in seg if e.get("event") == "run_finish"), {})
        st = str(finish.get("status") or "")
        if st:
            statuses[st] = statuses.get(st, 0) + 1
        if st == "grounding_failed":
            grounding_failed += 1
        if finish.get("steps") is not None:
            steps.append(int(_num(finish.get("steps"))))
        tools = [e.get("tool") for e in seg if e.get("event") == "tool_call" and e.get("tool")]
        # 工具覆盖：本轮 distinct 工具数 / 总调用数（>0 时）
        tool_cover.append((len(set(tools)) / len(tools)) if tools else 0.0)
        for e in seg:
            ev = str(e.get("event") or "")
            if ev in ("tool_banned", "step_error", "run_exception",
                      "future_dates_fabricated", "delivery_check", "plan_replan"):
                failures[ev] = failures.get(ev, 0) + 1
        plans = [e for e in seg if e.get("event") == "tool_plan"]
        if plans:
            # 分母只统计带 tool_plan 的段（否则绝大多数续跑轮无 plan，
            # 指标会被稀释成不可解释的极小值——2026-12-13 接管修复）
            plan_segs += 1
            p = plans[-1]
            if p.get("selected") or str(p.get("raw") or "").strip():
                plan_ok += 1
    ts = ""
    if segs and segs[0]:
        ts = str(segs[0][0].get("ts") or "")
    base = {
        "ts": ts, "card_id": "baseline", "card_version": 1,
        "status": "baseline", "window": "all",
    }
    rows = []
    rows.append({**base, "metric": "grounding_interception_rate",
                 "value": round(grounding_failed / runs, 4) if runs else 0.0})
    rows.append({**base, "metric": "grounding_false_positive_rate",
                 "value": None, "note": "需人工抽样标注（诱捕集+trace）"})
    rows.append({**base, "metric": "plan_parse_success_rate",
                 "value": round(plan_ok / plan_segs, 4) if plan_segs else None,
                 "plan_seg_total": plan_segs})
    if steps:
        rows.append({**base, "metric": "steps_mean", "value": round(statistics.mean(steps), 2)})
        s = sorted(steps)
        p90 = s[min(len(s) - 1, int(round(0.9 * (len(s) - 1))))]
        rows.append({**base, "metric": "steps_p90", "value": p90})
    else:
        rows.append({**base, "metric": "steps_mean", "value": None})
    rows.append({**base, "metric": "tool_coverage",
                 "value": round(statistics.mean(tool_cover), 4) if tool_cover else 0.0})
    rows.append({**base, "metric": "failure_type_distribution",
                 "value": failures})
    rows.append({**base, "metric": "run_total", "value": runs})
    rows.append({**base, "metric": "status_distribution", "value": statuses})
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                   encoding="utf-8")
    print(f"[OK] {runs} runs → {out}")
    for r in rows:
        print(f"  {r['metric']}: {r['value']}")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())