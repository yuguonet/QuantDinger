# -*- coding: utf-8 -*-
"""calibration（离线）：复用 chain/calib_feed 出可审计校准报告。

不新建算法；`build_report()` 已是单一口径（样本数/独立簇/胜率/β₀/来源层）。
"""
from __future__ import annotations
from ...paths import AGENT_ROOT, backend_root

import json
from pathlib import Path
from typing import Any, Dict


def report(refresh: bool = False) -> Dict[str, Any]:
    try:
        from ...chain import calib_feed
        rep = calib_feed.build_report(refresh=refresh)
        return {"ok": True, "report": rep}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def write_report(out: str | None = None, refresh: bool = False) -> Path:
    data = report(refresh=refresh)
    p = Path(out) if out else AGENT_ROOT / "tmp" / "calibration_report.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return p