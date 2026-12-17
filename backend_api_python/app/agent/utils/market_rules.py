# -*- coding: utf-8 -*-
"""A 股市场规则原语（agent 侧自持，不依赖 app.market_cn.auto）。

提供 `nominal_up_pct` / `board_of`，语义与 auto 的 `MarketSpec` 同名方法逐位一致：
直接读市场事实源 `adapters/markets/a.yaml` 的 `bands`/`board_rules`/`band_default`，
不在 agent 内复制任何阈值数字（避免两份规则漂移）。

口径（与 a.yaml 注释同源）：
- `nominal_up_pct` = bands[board].up_pct，未命中取 `band_default` 档（gem_star）→ 0.098/0.198；
- `board_of` = board_rules 有序前缀匹配，未命中 → `board_default`（main）。

⚠ 这是**名义**涨幅（判涨停有效阈值 = up_pct × up_tol，由调用方自行乘容差），
不是 `skills/stock-analyzer/common.py:get_limit_pct` 的百分数（10.0/20.0/30.0）——
两者口径不同，勿互换。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Tuple

from app.agent.paths import backend_root

_RULES_PATH = backend_root() / "app" / "market_cn" / "auto" / "adapters" / "markets" / "a.yaml"
_CACHE: Dict[str, Any] | None = None


def _load() -> Dict[str, Any]:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    import yaml

    with _RULES_PATH.open(encoding="utf-8") as fh:
        doc = yaml.safe_load(fh) or {}
    bands = doc.get("bands") or {}
    nominal = {str(b): float(c.get("up_pct", 0.0)) for b, c in bands.items()}
    board_default = str(doc.get("board_default") or "default")
    band_default = str(doc["band_default"]) if doc.get("band_default") else None
    rules: List[Tuple[str, str]] = [
        (str(it[0]), str(it[1]))
        for it in (doc.get("board_rules") or [])
        if isinstance(it, (list, tuple)) and len(it) == 2
    ]
    _CACHE = {
        "nominal": nominal,
        "board_default": board_default,
        "band_default": band_default,
        "board_rules": rules,
    }
    return _CACHE


def board_of(code: Any) -> str:
    """代码 → 板块键（board_rules 有序前缀匹配，未命中取 board_default）。"""
    rules = _load()
    c = str(code)
    for prefix, board in rules["board_rules"]:
        if c.startswith(prefix):
            return board
    return rules["board_default"]


def nominal_up_pct(board_type: str) -> float:
    """板块的名义涨停幅度（未乘容差）；未命中取 band_default 档。"""
    rules = _load()
    v = rules["nominal"].get(board_type)
    if v is None and rules["band_default"] is not None:
        v = rules["nominal"].get(rules["band_default"])
    return float(v) if v is not None else 0.0
