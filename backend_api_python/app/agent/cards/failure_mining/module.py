# -*- coding: utf-8 -*-
"""failure_mining：trace 事故签名聚类 + 失败分布报告。

Phase B 第一版只做确定性聚类：
事件(tool_banned/step_error/run_exception/future_dates_fabricated/plan_replan)
→ 归一化 error（数字/ID 替换）→ 签名计数 / 首末时间 / 样本。
输出 JSON 供 Phase C 排期裁决。
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List

_TRACE = Path(__file__).resolve().parents[2] / "traces" / "qd_agent_runs.jsonl"
_EVENTS = {"tool_banned", "step_error", "run_exception",
           "future_dates_fabricated", "plan_replan", "delivery_check"}


def _norm(s: Any) -> str:
    s = str(s or "")
    s = re.sub(r"\d{6,}", "<num>", s)
    s = re.sub(r"\d+", "N", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:120]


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


def analyze(trace_path: str | None = None, top_n: int = 20) -> Dict[str, Any]:
    p = Path(trace_path or _TRACE)
    if not p.is_file():
        return {"ok": False, "error": f"trace 不存在: {p}"}
    segs = _segments(p)
    sig: Dict[str, Dict[str, Any]] = {}
    event_count: Counter = Counter()
    status: Counter = Counter()
    for seg in segs:
        finish = next((e for e in seg if e.get("event") == "run_finish"), {})
        st = str(finish.get("status") or "")
        if st:
            status[st] += 1
        for e in seg:
            ev = str(e.get("event") or "")
            if ev not in _EVENTS:
                continue
            event_count[ev] += 1
            tool = str(e.get("tool") or "")
            detail = e.get("error") or e.get("exc") or e.get("status") or ""
            key = f"{ev}|{tool}|{_norm(detail)}"
            rec = sig.setdefault(key, {"event": ev, "tool": tool,
                                       "detail": _norm(detail), "count": 0,
                                       "first_ts": e.get("ts"), "last_ts": e.get("ts")})
            rec["count"] += 1
            rec["last_ts"] = e.get("ts") or rec["last_ts"]
    top = sorted(sig.values(), key=lambda x: (-x["count"], x["event"], x["tool"]))[:top_n]
    return {"ok": True, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "runs": len(segs), "status_distribution": dict(status),
            "event_counts": dict(event_count), "top_signatures": top,
            "signature_total": len(sig)}


def write_report(out: str | None = None, trace_path: str | None = None) -> Path:
    data = analyze(trace_path)
    p = Path(out) if out else Path(__file__).resolve().parents[2] / "tmp" / "failure_report.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return p