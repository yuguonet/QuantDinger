# -*- coding: utf-8 -*-
"""scope.py — 卡片域装配判定（K0 原型 / 2026-12-18 TraeCode）

作用：卡片内容按域适配，避免"金融卡串进 code/control 域产生噪音"（总纲 §三.G）。

口径：
  · `card.yaml` 的 `domains` 缺省 = **全域通用**（机制与内容都通用）→ 恒加载；
  · `domains` 非空 = 仅当 run 域集合与之有交集时加载；
  · 未知卡片 / 元数据读取失败 → 按通用处理（fail-open，不因元数据缺失丢纪律卡）。

现状：K0 只交付标注与判定函数；**装配接线在 K4**（不在此改现网卡片注入行为）。

指令示例：
    card_applies(card_domains("caliber"), {"code"})   # False
    card_applies(card_domains("termination"), {"code"})  # True（universal）
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional, Sequence, Tuple

__all__ = ["card_domains", "card_applies", "CARDS_ROOT"]

CARDS_ROOT = Path(__file__).resolve().parent


@lru_cache(maxsize=256)
def card_domains(card_id: str, cards_root: str = "") -> Tuple[str, ...]:
    """读取卡片声明的域集合；空元组 = 通用。"""
    root = Path(cards_root) if cards_root else CARDS_ROOT
    p = root / card_id / "card.yaml"
    try:
        import yaml
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return ()
    doms = data.get("domains")
    if not doms:
        return ()
    if isinstance(doms, str):
        doms = [doms]
    return tuple(str(d).strip() for d in doms if str(d).strip())


def card_applies(domains: Sequence[str],
                 run_domains: Optional[Iterable[str]]) -> bool:
    """域集合有交集才加载；通用卡（空 domains）恒加载。"""
    if not domains:
        return True
    if not run_domains:
        return False
    return bool(set(domains) & {str(d) for d in run_domains})