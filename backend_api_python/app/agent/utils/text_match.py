# -*- coding: utf-8 -*-
"""utils/text_match.py — 工具名文本匹配（R3 统一，2026-11-29 P7）。

【为什么在这里】`names_in_text` 的词边界判据此前在 preselect/tool_preselect 与
skills_adapter **双实现**（P6 注明过分层理由）——项目规则「2 处及以上调用
相同代码段就生成统一接口」，下沉到本叶子模块一并解决。两侧均 re-export 原名，
外部调用面零变化。

判据：词边界正则（避免 get_fund_flow 命中其变体 get_fund_flow_daily）。
"""
from __future__ import annotations

import re
from typing import Iterable, List

__all__ = ["names_in_text"]


def names_in_text(text: str, names: Iterable[str]) -> List[str]:
    """回收文本中**逐字出现**的工具名（词边界扫描，避免 get_fund_flow 命中其变体）。"""
    if not text or not names:
        return []
    hits = []
    for n in sorted(set(names)):
        if re.search(r"(?<![A-Za-z0-9_])" + re.escape(n) + r"(?![A-Za-z0-9_])", text):
            hits.append(n)
    return hits

