# -*- coding: utf-8 -*-
"""tool_index.py — 工具倒排索引（纯叶子，2026-11-29 P7 拆分）。

低置信兜底通道：词典/词面覆盖不到的长尾，用 token 倒排索引找候选（只做
相关性判定，不自动改工具面）。零内部依赖，纯数据变形。
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Dict, List, Set, Tuple

__all__ = ["_tokens", "build_tool_index", "get_tool_index", "index_candidates"]


# ═══════════════════════════════════════════════════════════════════════════
#  二、倒排索引（低置信兜底：词典覆盖不到的长尾找候选）
# ═══════════════════════════════════════════════════════════════════════════
_INDEX_STOP = frozenset({
    "get", "data", "stock", "stocks", "list", "query", "info", "by", "code",
    "codes", "the", "and", "for", "with", "from", "day", "daily", "all", "of",
    "to", "in", "返回", "获取", "数据", "股票", "查询", "列表", "信息",
})

_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*")


def _tokens(text: str) -> List[str]:
    """分词：ASCII 词 + 中文 2-gram（中文无空格，2-gram 是够用的相关性近似）。"""
    cnt: Counter = Counter()
    for w in _TOKEN_RE.findall(str(text or "").lower()):
        if w not in _INDEX_STOP and len(w) > 2:
            cnt[w] += 1
    for seg in re.findall(r"[\u4e00-\u9fff]+", str(text or "")):
        for i in range(len(seg) - 1):
            g = seg[i:i + 2]
            if g not in _INDEX_STOP:
                cnt[g] += 1
    return list(cnt)


def build_tool_index(defs_by_name: Dict[str, dict]) -> Dict[str, Set[str]]:
    """建立 token → {工具名} 倒排索引（工具名 + 描述首段）。"""
    idx: Dict[str, Set[str]] = {}
    for name, d in (defs_by_name or {}).items():
        fn = (d or {}).get("function") or {}
        desc = str(fn.get("description") or "")[:300]
        for tk in set(_tokens(name + " " + desc)):
            idx.setdefault(tk, set()).add(name)
    return idx


# 进程级索引缓存：tools/ 目录运行期不变，建一次全程复用。
# 有界（8 份）：多会话/多 agent 场景下各持一份 defs，不让它无限长。
_INDEX_CACHE_MAX = 8
_INDEX_CACHE: Dict[int, Tuple[dict, Dict[str, Set[str]]]] = {}


def get_tool_index(defs_by_name: Dict[str, dict]) -> Dict[str, Set[str]]:
    """取（并缓存）工具倒排索引。

    ★★ 缓存命中必须校验**对象身份**（`is`），不能只认 `id()`
    （2026-10-13 P9 修：`id()` 是内存地址，旧 defs 被回收后新 defs 完全可能
    拿到同一地址 ⇒ 命中上一份工具面的索引。症状极隐蔽：新激活的工具不在索引里
    ⇒ lint 判它"零相关"⇒ 被裁掉，而工具面本身变了，索引却还停在旧版本。
    旧代码 `if key not in _INDEX_CACHE` 正是只认 id。）
    """
    if not defs_by_name:
        return {}
    hit = _INDEX_CACHE.get(id(defs_by_name))
    if hit is not None and hit[0] is defs_by_name:
        return hit[1]
    idx = build_tool_index(defs_by_name)
    if len(_INDEX_CACHE) >= _INDEX_CACHE_MAX:
        _INDEX_CACHE.pop(next(iter(_INDEX_CACHE)), None)
    _INDEX_CACHE[id(defs_by_name)] = (defs_by_name, idx)
    return idx


def index_candidates(text: str, index: Dict[str, Set[str]], available_names,
                     *, min_hits: int = 3, limit: int = 8) -> List[str]:
    """按 token 重合度给候选工具（**低置信，仅用于相关性判定，不自动改工具面**）。"""
    if not text or not index:
        return []
    avail = set(available_names or ())
    score: Dict[str, int] = {}
    for tk in set(_tokens(text)):
        for n in index.get(tk, ()):
            if avail and n not in avail:
                continue
            score[n] = score.get(n, 0) + 1
    return sorted((n for n, c in score.items() if c >= min_hits),
                  key=lambda n: (-score[n], n))[:limit]

