# -*- coding: utf-8 -*-
"""eval_trio：qd_bench / qd_prompt_eval / qd_smoke 的统一包装。

不重写评估器；只统一入口与输出摘要，便于 Phase C/仪表盘调用。
"""
from __future__ import annotations
from ...paths import AGENT_ROOT, backend_root

import subprocess
import sys
from pathlib import Path
from typing import Dict, List

_AGENT = AGENT_ROOT
_SCRIPTS = _AGENT / "scripts"
COMMANDS = {
    "bench": _SCRIPTS / "qd_bench.py",
    "prompt": _SCRIPTS / "qd_prompt_eval.py",
    "smoke": _SCRIPTS / "qd_smoke.py",
}


def commands() -> Dict[str, str]:
    return {k: str(v) for k, v in COMMANDS.items()}


def run(kind: str, extra: List[str] | None = None, timeout: int = 900) -> Dict:
    key = str(kind or "").strip()
    script = COMMANDS.get(key)
    if script is None or not script.is_file():
        return {"ok": False, "error": f"未知/缺失评估器: {key}"}
    argv = [sys.executable, str(script)] + list(extra or [])
    try:
        p = subprocess.run(argv, cwd=str(_AGENT.parent.parent),
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return {"ok": p.returncode == 0, "kind": key, "returncode": p.returncode,
                "tail": ((p.stdout or "") + "\n" + (p.stderr or ""))[-4000:]}
    except Exception as e:
        return {"ok": False, "kind": key, "error": f"{type(e).__name__}: {e}"}