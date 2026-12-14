# -*- coding: utf-8 -*-
"""caliber：A股口径提示（pre_plan，shadow）。

判据全在 `judges/a_stock.yaml`；module 只做关键词命中与文本拼装。
"""
from __future__ import annotations

from pathlib import Path
from typing import List
import yaml

from ..runtime import Effect

_JUDGES = Path(__file__).resolve().parent / "judges" / "a_stock.yaml"


def _data() -> dict:
    try:
        return yaml.safe_load(_JUDGES.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def _on_pre_plan(ctx: dict) -> List[Effect]:
    task = str((ctx or {}).get("task") or "")
    data = _data()
    kws = [str(x) for x in (data.get("keywords") or []) if str(x)]
    if not task or not any(k in task for k in kws):
        return []
    lines = []
    for r in (data.get("rules") or []):
        t = str((r or {}).get("text") or "").strip()
        if t:
            lines.append("- " + t)
    if not lines:
        return []
    text = "【A股口径（先声明再比较）】\n" + "\n".join(lines)
    return [Effect("advise", text),
            Effect("metric", {"metric": "caliber_advice_rate", "value": 1.0,
                              "window": "run", "card_id": "caliber",
                              "card_version": 1})]


def register(rt, card) -> None:
    rt.register(card, "pre_plan", _on_pre_plan, priority=40)