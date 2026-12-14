# -*- coding: utf-8 -*-
"""Step 0：建立失败清单基线（pytest collect + qd_smoke --with-env）。

输出 app/agent/tmp/baseline_failures.jsonl，供后续 DoD「失败清单 diff 不新增」对照。
分类：stale_test / stale_assertion / env / real_or_unclassified。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
AGENT = HERE.parent.parent
BACKEND = AGENT.parent.parent
OUT = AGENT / "tmp" / "baseline_failures.jsonl"


def _classify(text: str) -> str:
    t = text.lower()
    if "importerror" in t or "error collecting" in t or "cannot import name" in t:
        return "stale_test"
    if any(k in text for k in ("未知技能", "白名单", "工具面数量", "OPENAI_",
                               "主流程调用", "一致率 < 80%", "成本比")):
        return "stale_assertion"
    if any(k in t for k in ("modulenotfound", "no module", "未找到", "环境",
                            "postgres", "database", "rg.exe", "缺件")):
        return "env"
    return "real_or_unclassified"


def run_collect() -> list:
    try:
        p = subprocess.run([sys.executable, "-m", "pytest", "tests/",
                            "--collect-only", "-q", "--continue-on-collection-errors",
                            "-p", "no:cacheprovider"],
                           cwd=str(BACKEND), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=180)
    except Exception as e:
        return [{"source": "pytest_collect", "test": "collect", "detail": str(e),
                 "class": "env"}]
    text = (p.stdout or "") + "\n" + (p.stderr or "")
    out = []
    for line in text.splitlines():
        if line.startswith("ERROR ") or "ImportError while importing test module" in line:
            out.append({"source": "pytest_collect", "test": line.strip()[:300],
                        "detail": line.strip()[:500], "class": _classify(line)})
    return out


def run_smoke() -> list:
    try:
        p = subprocess.run([sys.executable, str(AGENT / "scripts" / "qd_smoke.py"),
                            "--with-env"],
                           cwd=str(BACKEND), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=420)
    except Exception as e:
        return [{"source": "qd_smoke", "test": "smoke", "detail": str(e),
                 "class": "env"}]
    text = (p.stdout or "") + "\n" + (p.stderr or "")
    out = []
    cur = ""
    for line in text.splitlines():
        m = re.match(r"^\[(test_[0-9]+|.*?)\]\s", line)
        if m:
            cur = m.group(1)
        if "[FAIL]" in line:
            out.append({"source": "qd_smoke", "test": cur,
                        "detail": line.strip()[:500],
                        "class": _classify(line)})
    return out


def main() -> int:
    rows = run_collect() + run_smoke()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                   encoding="utf-8")
    by = {}
    for r in rows:
        by[r["class"]] = by.get(r["class"], 0) + 1
    print(f"[OK] {len(rows)} → {OUT}")
    print("  " + ", ".join(f"{k}={v}" for k, v in sorted(by.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())