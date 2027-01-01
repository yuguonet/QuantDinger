# -*- coding: utf-8 -*-
"""metrics_readout —— 提智五指标读数（路线图 0-2，2026-12-15）。

用法：python -m app.agent.scripts.metrics_readout [--days 30]

五指标（0-0 口径后）：
  1. 候选管线命中率：候选池（tool_plan selected）覆盖最终被用工具的比率
     + 最终工具覆盖率——确定性口径，不度量 LLM 选择质量；
  2. weight 翻转率：weights 表 skill 层 weight 近 N 天变动行数（需 DB，无则显式不可用）；
  3. grounding 拦截率：status=grounding_failed / 总 run；
  4. 案例命中率：案例记忆注入 run 占比（无 case 事件显式 0，不冒充）；
  5. claim 抽取丢弃率：intake claims>0 段丢弃/抽出（无 claim 事件显式 None）；
  6. code_call 成功率：code_call_result.success / 执行次数；
  7. code_call 估算省步率：1 - 父 code_call 数 / 嵌套工具调用数（非实测 A/B）；
  8. prompt 缓存命中率（W-09，2026-12-26）：run_finish 的 cached/total（下界口径，
     分母为 0 显式 null；日更 JSONL 同步落 tokens/cached_tokens/cache_hit_rate）。

token=0 输出（fail-open：trace/DB 不可用时退出码 0 但 metrics 全 null+note）。

预选效用读数以 `tool_plan → tool_face_ready → tool_call` 执行轮为单位，计量单位是
**工具-轮次**（每轮去重集合，不是调用次数）：候选覆盖含常驻层（active∪core）；
未用 schema token 只覆盖按需层，且是 token-round 累积与 schema 长度估算，非 tokenizer
精确值。搜索结果只存哈希，无法可靠识别「未预选后经搜索发现」的工具名，该指标留空。
"""
from __future__ import annotations
from ..paths import AGENT_ROOT, backend_root

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

AGENT = AGENT_ROOT
TRACE = AGENT / "traces" / "qd_agent_runs.jsonl"
# daily_metrics.jsonl 路径的单一事实源 = chain.metrics.DAILY_METRICS_PATH；
# 本脚本的日更读数经 read_daily() 读取（见 main），已随 metrics.py 迁移，无需在此硬编码。


def _segments(days: int) -> list:
    """从 trace 切最近 N 天段（run_start 分段口径，同 card_baseline）。"""
    if not TRACE.is_file():
        return []
    cutoff = datetime.now() - timedelta(days=days)
    segs, cur = [], []
    for line in TRACE.read_text(encoding="utf-8", errors="replace").splitlines()[-50000:]:
        try:
            e = json.loads(line)
        except Exception:
            continue
        ts = e.get("ts")
        try:
            ts_t = float(ts) if ts else 0.0
        except (TypeError, ValueError):
            ts_t = 0.0
        if e.get("event") == "run_start":
            if cur:
                segs.append(cur)
            cur = [e]
        elif cur is not None:
            cur.append(e)
            if e.get("event") == "run_finish":
                segs.append(cur)
                cur = []
    if cur:
        segs.append(cur)
    # 按 ts 过滤
    out = []
    for seg in segs:
        first = seg[0].get("ts")
        try:
            t = float(first) if first else 0.0
        except (TypeError, ValueError):
            t = 0.0
        if t and t >= cutoff.timestamp():
            out.append(seg)
    return out


def _preselection_utility(days: int) -> dict:
    """Measure candidate use per execution round without changing online selection."""
    cutoff = (datetime.now() - timedelta(days=days)).timestamp()
    if not TRACE.is_file():
        return {"note": "trace 文件不存在", "rounds": 0}

    # TraceAdapter.run_id identifies a cached agent/session, not an individual
    # request. Pair events within that stream by tool-face boundaries instead.
    def event_ts(event):
        try:
            return float(event.get("ts") or 0)
        except (TypeError, ValueError):
            return 0

    streams: dict[str, list] = {}
    unidentified_events = 0
    for line in TRACE.read_text(encoding="utf-8", errors="replace").splitlines()[-50000:]:
        try:
            event = json.loads(line)
        except Exception:
            continue
        trace_id = str(event.get("run_id") or "")
        if trace_id:
            streams.setdefault(trace_id, []).append(event)
        elif event.get("event") in ("tool_plan", "tool_face_ready", "tool_call"):
            unidentified_events += int(event_ts(event) >= cutoff)

    rounds = []
    unpaired_plans = 0
    unpaired_faces = 0
    for events in streams.values():
        pending_candidates = None
        active_round = None

        def finish_round():
            nonlocal active_round
            if active_round is not None:
                rounds.append(active_round)
                active_round = None

        for event in events:
            kind = event.get("event")
            if kind == "tool_plan":
                if pending_candidates is not None:
                    unpaired_plans += int(pending_candidates["ts"] >= cutoff)
                pending_candidates = {
                    "selected": {
                        str(name) for name in (event.get("selected") or [])
                        if isinstance(name, str) and name
                    },
                    "task_mode": str(event.get("task_mode") or "").strip() or "unknown",
                    "ts": event_ts(event),
                }
            elif kind == "tool_face_ready":
                finish_round()
                if pending_candidates is None:
                    unpaired_faces += int(event_ts(event) >= cutoff)
                    active_round = None
                    continue
                active_round = {
                    "selected": pending_candidates["selected"],
                    "task_mode": pending_candidates["task_mode"],
                    "used": set(),
                    "active": {str(x) for x in (event.get("active_tool_names") or [])},
                    "core": {str(x) for x in (event.get("core_tool_names") or [])},
                    "tokens": event.get("per_tool_tokens") or {},
                    "started_at": event_ts(event),
                }
                pending_candidates = None
            elif kind == "tool_call" and active_round is not None:
                tool = str(event.get("tool") or "")
                if tool:
                    active_round["used"].add(tool)
            elif kind == "tool_face_final":
                finish_round()

        finish_round()
        if pending_candidates is not None:
            unpaired_plans += int(pending_candidates["ts"] >= cutoff)

    measured = [item for item in rounds if item["started_at"] >= cutoff]

    def _acc(bucket: dict, item: dict) -> None:
        bucket["rounds"] += 1
        bucket["candidate_pairs"] += len(item["selected"])
        bucket["candidate_pairs_used"] += len(item["selected"] & item["used"])
        bucket["used_pairs"] += len(item["used"])
        bucket["used_in_face_pairs"] += len(item["used"] & (item["active"] | item["core"]))

    def _empty() -> dict:
        return {"rounds": 0, "candidate_pairs": 0, "candidate_pairs_used": 0,
                "used_pairs": 0, "used_in_face_pairs": 0}

    def _ratio(num: int, den: int):
        return round(num / den, 4) if den else None

    def _row(bucket: dict) -> dict:
        return {
            "rounds": bucket["rounds"],
            "candidate_pairs": bucket["candidate_pairs"],
            "candidate_pairs_used": bucket["candidate_pairs_used"],
            "candidate_use_rate": _ratio(bucket["candidate_pairs_used"],
                                         bucket["candidate_pairs"]),
            "used_pairs": bucket["used_pairs"],
            "used_in_face_rate": _ratio(bucket["used_in_face_pairs"], bucket["used_pairs"]),
        }

    overall = _empty()
    by_mode: dict = {}
    unused_tool_rounds: dict = {}
    unused_schema_tokens = 0
    unused_tokens_unpriced = 0
    for item in measured:
        _acc(overall, item)
        mode = item["task_mode"] or "unknown"
        _acc(by_mode.setdefault(mode, _empty()), item)
        for name in (item["active"] - item["used"]):
            unused_tool_rounds[name] = unused_tool_rounds.get(name, 0) + 1
            if name in item["tokens"]:
                unused_schema_tokens += int(item["tokens"].get(name) or 0)
            else:
                unused_tokens_unpriced += 1

    return {
        "unit": "工具-轮次（每轮去重，不是调用次数）",
        "rounds": len(measured),
        "rounds_with_candidates": sum(1 for item in measured if item["selected"]),
        "candidate_pairs": overall["candidate_pairs"],
        "candidate_pairs_used": overall["candidate_pairs_used"],
        "candidate_pairs_unused": (
            overall["candidate_pairs"] - overall["candidate_pairs_used"]),
        "candidate_use_rate": _ratio(overall["candidate_pairs_used"],
                                     overall["candidate_pairs"]),
        "used_pairs": overall["used_pairs"],
        "used_in_face_pairs": overall["used_in_face_pairs"],
        "used_in_face_rate": _ratio(overall["used_in_face_pairs"], overall["used_pairs"]),
        "selected_share_of_used_tools": _ratio(overall["candidate_pairs_used"],
                                               overall["used_pairs"]),
        "unused_schema_tokens": unused_schema_tokens,
        "unused_tokens_unpriced": unused_tokens_unpriced,
        "unused_tool_rounds_top5": sorted(unused_tool_rounds.items(),
                                          key=lambda kv: -kv[1])[:5],
        "by_task_mode": {mode: _row(bucket) for mode, bucket in sorted(by_mode.items())},
        "unpaired_plan_events": unpaired_plans,
        "unpaired_tool_face_events": unpaired_faces,
        "unidentified_events": unidentified_events,
        "discovered_unselected_tool_names": None,
        "discovery_note": (
            "tool_result 仅记录输出哈希，无法还原搜索结果中的工具名；"
            "不能据此判定未预选后经搜索发现的工具。"
        ),
        "scope_note": (
            "used_in_face_rate 分子含常驻层（active∪core）；unused_schema_tokens 只覆盖"
            "按需层（core 仅有 core_schema_tokens 总数，无法逐工具归因），且为"
            "token-round 累积、schema 长度估算；unused_tool_rounds_top5 为工具在各轮"
            "未被调用的次数，不是唯一工具数。"
        ),
    }


def compute(days: int) -> dict:
    segs = _segments(days)
    total = len(segs)
    if total == 0:
        return {"note": "近 %d 天无 run 段（trace 空或全超龄）" % days,
                "total_runs": 0,
                "preselection_utility": _preselection_utility(days)}
    fields = {"tool_banned": 0, "status_grounding_failed": 0, "case_injected": 0,
              "claim_dropped": 0, "claim_extracted": 0,
              "candidate_cover_hit": 0, "candidate_cover_total": 0,
              "final_tool_seen": 0, "code_calls": 0, "code_call_successes": 0,
              "code_call_nested": 0, "code_call_nested_failed": 0,
              # W-09（2026-12-26）：prompt 前缀缓存读数（run_finish 已落 cached/total）
              "cache_cached": 0, "cache_total": 0}
    for seg in segs:
        finish = next((e for e in seg if e.get("event") == "run_finish"), {})
        st = str(finish.get("status") or "")
        fields["cache_cached"] += int(finish.get("cached_tokens") or 0)
        fields["cache_total"] += int(finish.get("total_tokens") or 0)
        if st == "grounding_failed":
            fields["status_grounding_failed"] += 1
        plan = next((e for e in seg if e.get("event") == "tool_plan"), {})
        candidates = set()
        for t in (plan.get("selected") or []):
            if isinstance(t, str):
                candidates.add(t)
        used = set()
        for e in seg:
            if e.get("event") == "tool_call":
                tool = e.get("tool")
                if tool:
                    used.add(str(tool))
        if candidates and used:
            fields["candidate_cover_total"] += 1
            hit = len(candidates & used)
            if hit / len(used) >= 0.5:
                fields["candidate_cover_hit"] += 1
        if any(e.get("event") == "card_shadow" and e.get("kind") == "memory"
                for e in seg):
            fields["case_injected"] += 1
        for e in seg:
            if e.get("event") == "code_call_result":
                fields["code_calls"] += 1
                fields["code_call_successes"] += int(bool(e.get("success")))
                fields["code_call_nested"] += int(e.get("nested_calls") or 0)
                fields["code_call_nested_failed"] += int(e.get("failed_nested_calls") or 0)
            if e.get("event") == "card_shadow" and (e.get("card") == "fewshot"
                                                     or e.get("card") == "memory_loop"):
                fields["case_injected"] += 1
            if e.get("event") == "card_metric":
                m = e.get("metric") or ""
                # 两卡已转 active ⇒ 不再产生 card_shadow，改按 metric 名口径计
                if m in ("fewshot_retrieved", "memory_loop_lessons"):
                    fields["case_injected"] += 1
                if m.startswith("claim"):
                    v = e.get("value")
                    try:
                        v = float(v)
                    except (TypeError, ValueError):
                        continue
                    if "dropped" in m:
                        fields["claim_dropped"] += int(v)
                    elif "extracted" in m:
                        fields["claim_extracted"] += int(v)

    # P0-2 步4：span 采纳率——final_answers.jsonl 含 [..] 标注的答案占比（协议采纳）
    span_adoption = None
    try:
        _fa = AGENT / "traces" / "final_answers.jsonl"
        if _fa.is_file():
            _ans = []
            for _l in _fa.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]:
                _l = _l.strip()
                if not _l:
                    continue
                try:
                    _r = json.loads(_l)
                except Exception:
                    continue
                _ans.append(str(_r.get("final_answer") or ""))
            if _ans:
                _import_re = __import__("re")
                span_adoption = round(
                    sum(1 for a in _ans if _import_re.search(r"\[\S{1,60}\]", a)) / len(_ans), 4)
    except Exception:
        span_adoption = None
    from app.agent.chain.metrics import read_daily
    daily = read_daily(days)

    weight_flip = None
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT count(*) FROM qd_agent_weights
                WHERE layer = 'skill' AND last_updated >= NOW() - INTERVAL '%s days'
            """ % max(1, int(days)))
            n = int(cur.fetchone()["count"])
            weight_flip = n
            # P1-7 Brier 数据面读数（2026-12-15）：outcome 表 brier 可用率——
            # 概率契约合规 claim 的 Brier 落盘率（数据诚实性：标定概率对真值的误差分布）。
            cur.execute("""
                SELECT count(*) AS total,
                       count(brier_score) AS with_brier
                  FROM qd_agent_evaluation_outcomes
                 WHERE resolved_at >= NOW() - INTERVAL '%s days'
            """ % max(1, int(days)))
            _r = cur.fetchone() or {}
            brier_total = int(_r.get("total") or 0)
            brier_n = int(_r.get("with_brier") or 0)
            # P1-8⑤（2026-12-16 T+N Brier 按 horizon）：outcome 表按 horizon 切——
            # claim 抽取层已产 T+3/T+5 horizon claim（Brier 随 P1-8 E 链接自然落）。
            cur.execute("""
                SELECT horizon, count(*) AS n, count(brier_score) AS brier
                  FROM qd_agent_evaluation_outcomes
                 WHERE resolved_at >= NOW() - INTERVAL '%s days'
                 GROUP BY horizon ORDER BY horizon
            """ % max(1, int(days)))
            brier_by_h = {str(r.get("horizon") or "?"): {"n": int(r.get("n") or 0),
                           "brier": int(r.get("brier") or 0)}
                           for r in (cur.fetchall() or [])}
    except Exception as e:
        weight_flip = None  # DB 不可用显式 None（不冒充）
        brier_total = 0
        brier_n = 0
        brier_by_h = {}

    return {
        "window_days": days,
        "total_runs": total,
        "preselection_utility": _preselection_utility(days),
        "metrics": {
            "candidate_pipeline_hit_rate": round(
                fields["candidate_cover_hit"] / fields["candidate_cover_total"], 4)
                if fields["candidate_cover_total"] else None,
            "weight_flip_rows": weight_flip,
            "brier_coverage_rate": round(brier_n / brier_total, 4)
                if brier_total else None,
            "grounding_interception_rate": round(
                fields["status_grounding_failed"] / total, 4) if total else None,
            "case_hit_rate": round(fields["case_injected"] / total, 4) if total else None,
            "claim_drop_rate": round(
                fields["claim_dropped"] / fields["claim_extracted"], 4)
                if fields["claim_extracted"] else None,
            "span_adoption_rate": span_adoption,
            "code_call_success_rate": round(
                fields["code_call_successes"] / fields["code_calls"], 4)
                if fields["code_calls"] else None,
            # 确定性估算：一次 code_call 若无嵌套调用不计省步；非实测 A/B。
            "code_call_estimated_step_savings": round(
                1 - fields["code_calls"] / fields["code_call_nested"], 4)
                if fields["code_call_nested"] else None,
            "brier_by_horizon": brier_by_h,
            # W-09：cached / total（分母缺/为 0 显式 None，不冒充 0）。
            # 口径是**下界**：total 含输出 token，命中只会发生在 input 前缀。
            "prompt_cache_hit_rate": round(
                fields["cache_cached"] / fields["cache_total"], 4)
                if fields["cache_total"] else None,
            "cache_cached_tokens": fields["cache_cached"],
            "cache_total_tokens": fields["cache_total"],
        },
        "raw": {k: v for k, v in fields.items()},
        "daily_rows": len(daily),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--preselection-only", action="store_true",
                    help="只读预选候选使用率，不查询数据库或其它指标")
    args = ap.parse_args(argv)
    out = ({"window_days": args.days,
            "preselection_utility": _preselection_utility(args.days)}
           if args.preselection_only else compute(args.days))
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
