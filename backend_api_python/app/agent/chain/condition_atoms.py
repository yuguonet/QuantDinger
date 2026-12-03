# -*- coding: utf-8 -*-
"""condition_atoms — 决策快照的市场状态原子（Xₜ）采集（2026-12-03）。

经验库演化闭环方案第 0 步：冻结 (Xₜ, ŷ, y_{T+n}) 三元组。
Xₜ = 决策时点可见的**最近已收盘** context_frame 帧的六个市场状态原子
（regime / theme_heat / vol_bucket / index_ret / limit_up_cnt / turnover）。

PIT 安全：只取 as_of <= exec_date 的最新帧——盘中决策读到的是昨日收盘态
（诚实且无前视），当天盘后帧已生成时取当天。绝不读未来帧。

数据源：`chain/context_frame` 落盘的 jsonl（盘后一天一帧、同日覆盖）——
数据层中性模块，不 import 技能、零 SQL 字面量（经验库-技能零关系红线）。

失败语义：取不到 ⇒ None + 计数日志（一天一告警），不阻塞决策落库。
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any, Dict, Optional

from ..log import logger

# 六个原子 + 内部字段（as_of 转 data_day 作 PIT 血缘）
_ATOM_FIELDS = ("regime", "theme_heat", "vol_bucket", "index_ret",
                "limit_up_cnt", "turnover")

_warned: set = set()


def _frames_dir() -> Path:
    from . import context_frame
    return Path(context_frame.FRAMES_DIR)


def _monthly_path(d: date) -> Path:
    return _frames_dir() / ("context_frames_%s.jsonl" % d.strftime("%Y-%m"))


def _read_month(path: Path) -> list:
    if not path.exists():
        return []
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    logger.warning("[condition_atoms] 跳过损坏行: %s", path)
    except OSError as e:
        logger.warning("[condition_atoms] 读帧失败 %s: %s", path, e)
    return out


def collect_atoms(exec_date: Optional[date]) -> Optional[Dict[str, Any]]:
    """取 exec_date 时点可见的最近收盘帧的六个市场状态原子。

    Args:
        exec_date: 决策日（回答生成日）

    Returns:
        {"regime","theme_heat","vol_bucket","index_ret","limit_up_cnt",
         "turnover","data_day","market_closed"} 或 None（取不到，调用方
        置空 condition_key 不阻塞）。
    """
    if exec_date is None:
        return None
    # 最多看两个月（决策日所在月 + 上月；更早的帧对 exec_date 必然过时）
    candidates: list = []
    d = exec_date
    for _ in range(2):
        candidates.extend(_read_month(_monthly_path(d)))
        # 上月
        if d.month == 1:
            d = date(d.year - 1, 12, 1)
        else:
            d = date(d.year, d.month - 1, 1)
    usable = []
    for fr in candidates:
        try:
            as_of = str(fr.get("as_of") or "")[:10]
            if as_of and as_of <= exec_date.isoformat():
                usable.append((as_of, fr))
        except (TypeError, ValueError):
            continue
    if not usable:
        _warn_once("no_frame:%s" % exec_date)
        return None
    usable.sort(key=lambda kv: kv[0])
    _, fr = usable[-1]
    atoms = {k: fr.get(k) for k in _ATOM_FIELDS}
    atoms["data_day"] = usable[-1][0]
    atoms["market_closed"] = bool(fr.get("market_closed"))
    return atoms


def _warn_once(tag: str) -> None:
    day = str(date.today())
    key = (day, tag)
    if key in _warned:
        return
    _warned.add(key)
    logger.warning("[condition_atoms] %s ⇒ condition_key 置空（fail-soft）", tag)
