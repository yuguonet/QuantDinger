# -*- coding: utf-8 -*-
"""_rs358_probe_20261207 —— 358 条 resolved_at::date<>data_as_of 的根因核对（只读）。"""
from __future__ import annotations
from ..paths import AGENT_ROOT, backend_root
import json
from pathlib import Path
try:
    from dotenv import load_dotenv
    load_dotenv(backend_root() / ".env", override=False)
except Exception:
    pass


def main():
    from app.utils.db import get_db_connection
    with get_db_connection() as conn:
        cur = conn.cursor()
        def q(sql):
            cur.execute(sql); return [dict(r) for r in cur.fetchall()]
        W = ("resolved_at IS NOT NULL AND data_as_of IS NOT NULL "
             "AND resolved_at::date <> data_as_of")
        print("SAMPLE:", json.dumps(q(
            f"SELECT as_of, data_as_of, resolved_at, (resolved_at::date - data_as_of) dd, "
            f" (resolved_at::date - as_of) da, horizon, verdict, canonical "
            f"FROM qd_agent_evaluation_outcomes WHERE {W} ORDER BY as_of LIMIT 20"),
            ensure_ascii=False, default=str))
        print("DD_DIST:", json.dumps(q(
            f"SELECT (resolved_at::date - data_as_of) dd, count(*) n "
            f"FROM qd_agent_evaluation_outcomes WHERE {W} GROUP BY 1 ORDER BY 1"),
            ensure_ascii=False, default=str))
        print("BY_HORIZON_VERDICT:", json.dumps(q(
            f"SELECT horizon, verdict, count(*) n FROM qd_agent_evaluation_outcomes "
            f"WHERE {W} GROUP BY horizon, verdict ORDER BY n DESC"),
            ensure_ascii=False, default=str))
        print("ASOF_RANGE:", json.dumps(q(
            f"SELECT min(as_of) lo, max(as_of) hi, min(resolved_at::date) rlo, "
            f" max(resolved_at::date) rhi FROM qd_agent_evaluation_outcomes WHERE {W}"),
            ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()