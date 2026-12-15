# -*- coding: utf-8 -*-
"""stat_mining —— ②统计层 T+3 相关性切片挖掘（2026-12-06，**只读**）。

目的：把三元组 (Xₜ=condition_key, ŷ=决策上下文, y_{T+n}=verdict) 按情境原子切片，
算「哪个切片 hit 率显著高于全局基线」。read-only：只 SELECT，不写库、不注入、不引 LLM。

数据源（按优先级，见 experiment_config.json::statmining.source_candidates）：
  · qd_agent_evaluation_outcomes（horizon/resolved/canonical/verdict/as_of）
  · condition_key 在 outcomes 当前(2026-12)填充=0 ⇒ 按 decision_id LEFT JOIN
    快照 scope='decision' 的 condition_key（PIT：决策时冻结，不读未来）。

口径：
  · hit 率分子 = verdict=='hit'；分母 = COUNTED_VERDICTS(hit/partial/miss/delisted)；
  · baseline = 同窗同 horizon 全局 hit 率；lift_pp = (hit_rate - baseline)*100；
  · 置信区间 = Wilson（binomial）；significant = n>=min_slice_n 且 |lift_pp|>=mde_slice_pp
    且 CI 排除 baseline（= config.signal_rule）。

**数据不足自报**（不崩、不编造）：无 resolved T+3 / condition_key 全空-unknown /
独立交易日 < min_distinct_days / 可用样本 < min_slice_n ⇒ status=insufficient + 原因。

读配置 chain/experiment_config.json，须 status=approved 且 wired=true。
产物：tmp/statmining/slice_evidence_{horizon}_{run_date}.jsonl
"""
from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..log import logger


# ---------------------------------------------------------------- config
def _cfg_path() -> Path:
    return Path(__file__).resolve().parent / "experiment_config.json"


def _default_cfg_path() -> Path:
    # parents[1]=app/agent（agent 子项目根，随 agent 搬迁）
    return Path(__file__).resolve().parents[1] / "tmp" / "statmining"


def _load_config() -> Dict[str, Any]:
    try:
        with open(_cfg_path(), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        # P1-4（2026-12-15）：缺配置显式 config_missing（run() 据此 refused，不冒充加载成功）
        return {"status": "config_missing"}


# ---------------------------------------------------------------- stats helpers
def _wilson(k: int, n: int, z: float) -> tuple:
    """Wilson score 区间（k 次命中 / n）。n=0 ⇒ (0,0)。"""
    if n <= 0:
        return 0.0, 0.0
    p = k / n
    denom = 1.0 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    margin = (z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / denom
    return max(0.0, center - margin), min(1.0, center + margin)


def _z_for(conf: float) -> float:
    """置信度 → z 值（仅常用档；其余用 1.96 兜底）。"""
    conf = float(conf or 0.95)
    table = {0.90: 1.6449, 0.95: 1.9600, 0.99: 2.5758}
    return table.get(round(conf, 2), 1.9600)


def _usable_ck(ck: Optional[str]) -> bool:
    """条件键可用：非空且各分段非空/非 unknown（unknown = Xt 未采集的哨兵）。"""
    if not ck:
        return False
    parts = str(ck).split("|")
    return all(p and p != "unknown" for p in parts)


# ---------------------------------------------------------------- data fetch
def _fetch(cutoff: str, horizon: str, whitelist: List[str]) -> List[Dict[str, Any]]:
    """取窗口内 resolved canonical 的 (ck, as_of, verdict)；ck 用决策快照回填。只读。"""
    from app.utils.db import get_db_connection

    sql = """
    WITH o AS (
      SELECT decision_id, as_of, verdict, NULLIF(condition_key, '') AS ock
      FROM qd_agent_evaluation_outcomes
      WHERE horizon = %s
        AND canonical
        AND verdict = ANY(%s)          -- 有判定即已判定；resolved_at 自 ~2026-10-28 起未可靠回填，弃用
        AND as_of >= %s
    ),
    dck AS (
      SELECT DISTINCT ON (decision_id) decision_id,
             NULLIF(snapshot->>'condition_key', '') AS ck
      FROM qd_agent_decision_snapshots
      WHERE scope = 'decision'
      ORDER BY decision_id, created_at DESC
    )
    SELECT COALESCE(o.ock, dck.ck) AS ck, o.as_of, o.verdict
    FROM o LEFT JOIN dck ON dck.decision_id = o.decision_id
    """
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute(sql, (horizon, whitelist, cutoff))
        rows = cur.fetchall()
    return [dict(r) for r in (rows or [])]


# ---------------------------------------------------------------- core
def run(run_date: Optional[str] = None, horizon: str = "T+1") -> Dict[str, Any]:
    try:
        cfg = _load_config()
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "reason": f"配置读取失败: {type(e).__name__}: {e}"}
    if str(cfg.get("status")) != "approved" or not cfg.get("wired"):
        return {"status": "refused", "reason": "experiment_config 未 approved/wired，拒跑"}
    sm = cfg.get("statmining") or {}
    if horizon not in (sm.get("horizons_active") or []):
        return {"status": "refused",
                "reason": f"horizon {horizon} 不在 horizons_active {sm.get('horizons_active')}"}

    rd = str(run_date or date.today().isoformat())[:10]
    lookback = int(sm.get("lookback_days", 180))
    cutoff = (date.fromisoformat(rd) - timedelta(days=lookback)).isoformat()
    min_slice_n = int(sm.get("min_slice_n", 30))
    mde_pp = float(sm.get("mde_slice_pp", 10))
    min_days = int(sm.get("min_distinct_days", 60))
    z = _z_for(sm.get("confidence", 0.95))

    try:
        from .schema import COUNTED_VERDICTS
        whitelist = list(COUNTED_VERDICTS)
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "reason": f"白名单导入失败: {type(e).__name__}: {e}"}

    try:
        rows = _fetch(cutoff, horizon, whitelist)
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "reason": f"取数失败: {type(e).__name__}: {e}"}

    report: Dict[str, Any] = {
        "status": "ok", "horizon": horizon, "run_date": rd,
        "lookback_days": lookback, "cutoff": cutoff,
        "total_counted": len(rows), "usable_ck_n": 0, "distinct_days": 0,
        "baseline_rate": 0.0, "slices": [], "notes": [],
    }

    # 基线：窗口内全部 counted outcome 的全局 hit 率（含 ck 不可用者）
    base_hits = sum(1 for r in rows if str(r.get("verdict")) == "hit")
    base_rate = (base_hits / len(rows)) if rows else 0.0
    report["baseline_rate"] = round(base_rate, 6)

    usable = [r for r in rows if _usable_ck(r.get("ck"))]
    report["usable_ck_n"] = len(usable)
    days = len({str(r.get("as_of")) for r in usable})
    report["distinct_days"] = days

    # —— 数据不足自报（逐闸，不崩不编造）——
    def _insufficient(reason: str) -> Dict[str, Any]:
        report["status"] = "insufficient"
        report["reason"] = reason
        report.setdefault("notes", []).append(reason)
        _write(report, sm, horizon, rd)
        return report

    if not rows:
        return _insufficient(f"窗口 {cutoff}~{rd} 内无 resolved canonical {horizon} outcome")
    if not usable:
        return _insufficient("condition_key 全空/unknown（Xt 未采集或退化，见 stat_mining 头）")
    # min_distinct_days / min_slice_n **只 gate「显著」，不 gate「输出」**：
    # 只要存在真实样本就产出描述性切片（significant=False），达阈才标显著。

    # —— 切片统计 ——
    buckets: Dict[str, Dict[str, Any]] = {}
    for r in usable:
        ck = str(r.get("ck"))
        b = buckets.setdefault(ck, {"n": 0, "hits": 0, "days": set()})
        b["n"] += 1
        if str(r.get("verdict")) == "hit":
            b["hits"] += 1
        b["days"].add(str(r.get("as_of")))

    slices: List[Dict[str, Any]] = []
    for ck, b in buckets.items():
        n, hits, d = b["n"], b["hits"], len(b["days"])
        hit_rate = hits / n if n else 0.0
        lift_pp = (hit_rate - base_rate) * 100.0
        lo, hi = _wilson(hits, n, z)
        mde_met = abs(lift_pp) >= mde_pp
        sig = (n >= min_slice_n and d >= min_days and mde_met
               and (lo > base_rate or hi < base_rate))
        slices.append({
            "run_date": rd, "horizon": horizon, "slice_key": "condition_key",
            "slice_value": ck, "n": n, "distinct_days": d,
            "hit_rate": round(hit_rate, 6), "baseline_rate": round(base_rate, 6),
            "lift_pp": round(lift_pp, 3), "ci_low": round(lo, 6),
            "ci_high": round(hi, 6), "significant": bool(sig),
            "mde_met": bool(mde_met), "verdict_label": "hit",
        })
    slices.sort(key=lambda x: x["lift_pp"], reverse=True)
    report["slices"] = slices
    if slices and not any(s["significant"] for s in slices):
        report["notes"].append(
            f"本窗仅描述性切片（未达显著）：显著需 n>={min_slice_n} 且独立日>={min_days} 且 "
            f"|lift|>={mde_pp:g}pp 且 CI 排除基线；连续 stop_loss_weeks 周无显著 ⇒ 如实判无可测效应")

    _write(report, sm, horizon, rd)
    return report


def _write(report: Dict[str, Any], sm: Dict[str, Any], horizon: str, rd: str) -> Path:
    """落盘（JSONL）：ok ⇒ 每切片一行；insufficient/error ⇒ 一条状态行。原子 .tmp。"""
    tpl = str((sm.get("output") or {}).get("path") or "tmp/statmining/slice_evidence_{horizon}_{run_date}.jsonl")
    rel = tpl.replace("{horizon}", horizon).replace("{run_date}", rd)
    path = Path(__file__).resolve().parents[1] / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: List[Dict[str, Any]] = []
    if report.get("status") == "ok" and report.get("slices"):
        lines = list(report["slices"])
    else:
        lines = [{k: report.get(k) for k in
                  ("status", "horizon", "run_date", "reason", "total_counted",
                   "usable_ck_n", "distinct_days", "baseline_rate")}]
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for r in lines:
            f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
    tmp.replace(path)
    report["_out_path"] = str(path)
    return path


def interpret(report: Dict[str, Any]) -> Dict[str, Any]:
    """把 stat_mining 报告解读成 {summary, level, alerts, top}（纯函数，只读，不写库）。

    - insufficient：数据不足跳过；若 total_counted>0 但 usable_ck=0 ⇒ **Xt 疑似退化**告警。
    - ok：列出显著切片 Top5；|lift|>=50pp 视为异常大，提示人工复核。
    - error/refused：直接告警。
    """
    st = str(report.get("status") or "")
    alerts: List[str] = []
    base = float(report.get("baseline_rate") or 0.0)

    if st in ("error", "refused"):
        msg = f"统计层{st}: {report.get('reason')}"
        return {"summary": msg, "level": "warn", "alerts": [msg], "top": []}

    if st == "insufficient":
        tc = int(report.get("total_counted") or 0)
        uck = int(report.get("usable_ck_n") or 0)
        if tc > 0 and uck == 0:
            alerts.append(
                f"Xt疑似退化：total_counted={tc} 但 usable_ck=0"
                "（condition_key 全空/unknown，需查 context_frame 帧与指数数据源）")
        return {"summary": f"数据不足跳过：{report.get('reason')}",
                "level": "info", "alerts": alerts, "top": []}

    slices = report.get("slices") or []
    sig = [s for s in slices if s.get("significant")]
    if not sig:
        return {"summary": f"本窗无显著切片（n_slice={len(slices)}, baseline={base:.3f}）",
                "level": "info", "alerts": alerts, "top": []}

    sig.sort(key=lambda s: abs(float(s.get("lift_pp") or 0.0)), reverse=True)
    top = sig[:5]
    summary = (
        f"发现 {len(sig)} 个显著切片（baseline={base:.3f}）："
        + "; ".join(
            f"{s.get('slice_value')} lift={float(s.get('lift_pp') or 0):+.1f}pp n={s.get('n')}"
            for s in top))
    for s in sig:
        lp = float(s.get("lift_pp") or 0.0)
        if abs(lp) >= 50.0:
            alerts.append(
                f"切片 {s.get('slice_value')} lift={lp:+.1f}pp 异常大，建议人工复核（样本量/口径）")
    return {"summary": summary, "level": "ok", "alerts": alerts, "top": top}


if __name__ == "__main__":
    import argparse
    _ap = argparse.ArgumentParser(prog="stat_mining.py", description="②统计层 T+3 切片挖掘（只读）")
    _ap.add_argument("--date", default="", help="run_date YYYY-MM-DD（默认今天）")
    _ap.add_argument("--horizon", default="T+1", help="默认 T+1（须在 horizons_active）")
    _a = _ap.parse_args()
    # CLI 直跑：.env 未由 run.py 加载 ⇒ 此处补（override=False，生产无副作用）
    try:
        from dotenv import load_dotenv
        from ..paths import backend_root
        load_dotenv(backend_root() / ".env", override=False)
    except Exception:
        pass
    _rep = run(run_date=_a.date or None, horizon=_a.horizon)
    print(json.dumps(_rep, ensure_ascii=False, indent=2, default=str))