# -*- coding: utf-8 -*-
"""用户显式最终输出长度契约（通用、零 LLM、零领域词）。

只识别“不超过/控制在/≤ N 字（字符）”及“N 字以内”等硬上限；“N 字左右”
和每条/每项的局部限制不冒充全文限制。字符数采用 Python Unicode codepoint
长度并 strip 首尾空白，最终交付包含系统标签。hold 采用短标签，正文为其预留空间。
"""
from __future__ import annotations

import re
from typing import Optional

COMPACT_HOLD_LABEL = "【复核】"

_LIMIT_PATTERNS = (
    re.compile(r"(?:不超过|最多|至多|控制在|限制在|≤|<=)\s*(\d+)\s*(?:个)?(?:字|字符)(?:以内|之内)?", re.I),
    re.compile(r"(?<![\d.])(\d+)\s*(?:个)?(?:字|字符)(?:以内|之内)"),
)
_PER_ITEM_RE = re.compile(r"(?:每|各)(?:条|项|个|段|行|只|次)")


def answer_char_limit(query: str) -> Optional[int]:
    """从原始用户问题提取最严格的显式全文硬上限；无硬约束返回 None。"""
    text = str(query or "")
    found = []
    for pattern in _LIMIT_PATTERNS:
        for match in pattern.finditer(text):
            clause = re.split(r"[。；;\n]", text[:match.start()])[-1]
            if _PER_ITEM_RE.search(clause):
                continue
            value = int(match.group(1))
            if value > 0:
                found.append(value)
    return min(found) if found else None


__all__ = ["COMPACT_HOLD_LABEL", "answer_char_limit"]
