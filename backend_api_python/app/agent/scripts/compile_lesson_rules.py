# -*- coding: utf-8 -*-
"""compile_lesson_rules —— W-14 离线驱动器：resolutions 失败 → advise 候选规则审查队列。

用法（backend_api_python 根）：
  python app/agent/scripts/compile_lesson_rules.py            # 编译+合并+退役+写队列
  python app/agent/scripts/compile_lesson_rules.py --dry-run  # 只看会产出什么，不落盘
  python app/agent/scripts/compile_lesson_rules.py --list     # 打印现有审查队列

数据源：`qd_agent_resolutions`（verdict ∈ miss/partial）JOIN claims/decisions 取
domain/claim_type/intent。DB 不可达 ⇒ 失败行空 ⇒ 只做退役 sweep（fail-open，不报错退出）。

边界（见 cards/anti_pattern/learn.py 与主报告 §9.5）：只生成 level=advise 的**候选**，
写入审查队列（默认 tmp/anti_pattern_candidates.jsonl），**不自动改运行时行为**；人工 review
后再落到 rules/*.yaml 并 `gen_guard_rules.py` 生成冻结副本。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 允许 `python app/agent/scripts/compile_lesson_rules.py` 直接跑（backend 根为 sys.path[0]）
_HERE = Path(__file__).resolve()
_BACKEND = _HERE.parents[2]           # scripts → agent → app → backend_api_python
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.agent.cards.anti_pattern import learn  # noqa: E402


def _as_obj(v):
    """jsonb 字段 → dict/list（psycopg2 可能给 str，统一解析；坏值原样回字符串）。"""
    if v is None or isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except (ValueError, TypeError):
        return v


def load_failures(limit: int = 2000) -> list:
    """读失败判定明细（DB 不可达 ⇒ []；失败是旁路，不打断编译）。"""
    try:
        from app.agent.chain.account_store import _conn
        with _conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT r.id AS resolution_id, r.claim_id, r.verdict,"
                "       r.verdict_score, r.actual, r.deviation, r.attribution,"
                "       r.resolved_at,"
                "       c.claim_type, c.subject,"
                "       d.domain, d.intent"
                "  FROM qd_agent_resolutions r"
                "  JOIN qd_agent_claims c ON c.id = r.claim_id"
                "  JOIN qd_agent_decisions d ON d.id = c.decision_id"
                " WHERE r.verdict IN ('miss','partial')"
                " ORDER BY r.resolved_at DESC NULLS LAST"
                " LIMIT %s", (int(limit),))
            rows = [dict(x) for x in (cur.fetchall() or [])]
    except Exception as e:  # noqa: BLE001 —— fail-open
        print(f"[warn] 读取 resolutions 失败（按 0 条失败处理）: {type(e).__name__}: {e}")
        return []
    for r in rows:
        r["actual"] = _as_obj(r.get("actual"))
        r["deviation"] = _as_obj(r.get("deviation"))
        if r.get("resolved_at") is not None:
            r["resolved_at"] = str(r["resolved_at"])
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="resolutions 失败 → advise 候选规则（W-14）")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写审查队列")
    ap.add_argument("--list", action="store_true", help="打印现有审查队列后退出")
    ap.add_argument("--limit", type=int, default=2000, help="最多读取的失败判定条数")
    args = ap.parse_args(argv)

    cfg = learn.store_config()
    if args.list:
        rules = learn.load_candidates()
        print(f"[list] 审查队列 {len(rules)} 条（{learn._store_path()}）")
        for r in rules:
            print(f"  - {r.get('id')} [{r.get('status')}] level={r.get('level')} "
                  f"support={r.get('support')} hit={r.get('hit_count')}")
            print(f"      {r.get('message')}")
        return 0

    failures = load_failures(limit=args.limit)
    fresh = learn.compile_rules(failures, min_support=cfg["min_support"])
    existing = learn.load_candidates()
    merged = learn.merge_rules(existing, fresh, max_rules=cfg["max_rules"])
    after, retired = learn.apply_retirement(merged, weeks=cfg["retire_weeks"])

    print(f"[compile] 失败判定 {len(failures)} 条 → 候选 {len(fresh)} 条；"
          f"合并后 {len(after)} 条，本次退役 {len(retired)} 条"
          f"（min_support={cfg['min_support']} / retire_weeks={cfg['retire_weeks']}）")
    for r in after:
        print(f"  - {r.get('id')} [{r.get('status')}] support={r.get('support')} "
              f"hit={r.get('hit_count')} :: {r.get('message')}")
    if retired:
        print(f"[retire] {retired}")
    if args.dry_run:
        print("[dry-run] 未写盘")
        return 0
    learn.save_candidates(after)
    print(f"[ok] 写入审查队列: {learn._store_path()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())