# -*- coding: utf-8 -*-
"""num_linter：散文数字 vs Markdown 表格数字的确定性交叉检查。

Phase A 只做保守规则：表格第一列当标签，散文行出现「标签+数字」时，
若与表格同标签数值明显不一致则记一条 issue。只返回 issue，不自动改稿
（shadow；active 时宿主可据此 annotate/重写）。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

from ..runtime import Effect

_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])[+-]?\d[\d,]*(?:\.\d+)?%?")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}")


def _f(s: str):
    try:
        return float(str(s).replace(",", "").rstrip("%"))
    except Exception:
        return None


def _close(a: float, b: float) -> bool:
    if a == b:
        return True
    base = max(abs(a), abs(b), 1e-9)
    return abs(a - b) / base <= 0.005 or abs(a - b) <= 0.01


def _table_labels(text: str) -> Dict[str, List[float]]:
    labels: Dict[str, List[float]] = {}
    for line in (text or "").splitlines():
        if "|" not in line or _TABLE_SEP.search(line):
            continue
        cells = [c.strip().strip("*") for c in line.strip().strip("|").split("|")]
        if len(cells) < 2:
            continue
        label = re.sub(r"[*_`]", "", cells[0]).strip()
        if not label or len(label) < 2:
            continue
        vals = []
        for c in cells[1:]:
            for m in _NUM_RE.findall(c):
                f = _f(m)
                if f is not None:
                    vals.append(f)
        if vals:
            labels.setdefault(label, []).extend(vals)
    return labels


def lint_consistency(text: str) -> List[Dict[str, Any]]:
    """返回 [{label, prose, table, line}]；空/无表格返回 []。"""
    text = str(text or "")
    labels = _table_labels(text)
    if not labels:
        return []
    issues = []
    in_table = False
    for i, line in enumerate(text.splitlines(), 1):
        if "|" in line:
            in_table = True
            continue
        if in_table and not line.strip():
            in_table = False
        if "|" in line or (in_table and _TABLE_SEP.search(line)):
            continue
        for label, vals in labels.items():
            if label not in line:
                continue
            m = re.search(re.escape(label) + r"\s*(?:为|是|[:：=])?\s*([+-]?\d[\d,]*(?:\.\d+)?%?)", line)
            if not m:
                continue
            pf = _f(m.group(1))
            if pf is None:
                continue
            if not any(_close(pf, tv) for tv in vals):
                issues.append({"label": label, "prose": pf, "table": vals[:4], "line": i})
                break
    return issues


def _on_pre_deliver(ctx: dict) -> List[Effect]:
    text = str((ctx or {}).get("message") or "")
    issues = lint_consistency(text)
    effs = [Effect("metric", {"metric": "num_linter_mismatch_rate",
                              "value": 1.0 if issues else 0.0,
                              "window": "run", "card_id": "num_linter",
                              "card_version": 1})]
    if issues:
        effs.append(Effect("annotate", {"issues": issues[:6]}))
    return effs


def register(rt, card) -> None:
    rt.register(card, "pre_deliver", _on_pre_deliver, priority=40)