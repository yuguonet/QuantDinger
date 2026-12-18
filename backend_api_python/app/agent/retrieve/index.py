# -*- coding: utf-8 -*-
"""index.py — 工具统一检索索引（K0 原型 / 2026-12-18 TraeCode）

作用：解决"工具数量爆炸"——约 5 域 × 60 = 300 工具不可能全量注入 schema。
本模块只做**检索**：给定任务 query，挑出该注入的工具子集（k≈12）。

三级检索（口径见 内核重构_总纲_20261218_TraeCode.md §三.B）：
  ① 域先验：每域取"域内最高 BM25 分"排序，取 top-2 域**并集**
     （跨域任务如"写策略代码并回测"必须同时拿到 code + finance）；
  ② 域内分组：单域工具数 > GROUP_THRESHOLD(80) 时，先按 group 粗筛 top-2 组，
     把域内候选压到 15~20（阈值可测：召回@10 掉了就重新分组，别调大 k）；
  ③ 组内定选：BM25 + 别名（精确名/别名 = 1.0）+ 历史成功率加权。

关键设计：
  · 复用 `skills_adapter` 的 BM25 参数与分词（`_BM25_K1/_BM25_B/_skill_tokens`），
    **不重写第二套打分**——两套口径必然漂移；转正时把这三个符号提升为公共 API。
  · 常驻核心集（RESIDENT_DEFAULT）不参与检索、永远注入；必须**跨域通用**
    （禁止把 get_kline 之类领域工具放进常驻集，否则 code/control 域被污染）。
  · 域是"检索先验"不是归属：工具保留 owner_domain（维护归属）+ group（检索层级），
    同一工具可被多域查询命中。
  · fail-open：查询无线索 / 结果 < 3 → 全局 top-20 兜底，绝不因检索失败少给能力
    （"不降智"红线，见总纲 §三.I）。
  · 纯 CPU、无 embedding、无外部依赖；构建 O(N)，毫秒级。

指令示例：
    idx = ToolIndex.from_provider(provider)      # 或 ToolIndex(docs)
    picked = idx.search("茅台最近资金流和K线形态", k=12)
    tokens = idx.estimate_tokens(picked)         # schema 预算核算
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from ..skills_adapter import _BM25_B, _BM25_K1, _skill_tokens

#: 单域超过此数必须域内分组（总纲 §三.B 的规模阈值）
GROUP_THRESHOLD = 80

#: 常驻核心集：跨域通用工具，不参与检索、永远注入
RESIDENT_DEFAULT: Tuple[str, ...] = (
    "bash",            # common：执行脚本/取数兜底
    "read", "write", "edit",   # code：文件读写改
    "update_plan",     # 内核：计划清单
    "run_skill",       # common：技能执行
    "web_search",      # common：实时信息
    "read_artifact",   # runtime：读中间产物（K3 引入）
    "task",            # 内核：子代理
    "python_calc",     # code：确定性计算
    "call_capability", # common：能力层兜底
    "activate_tools",  # common：工具面扩展
)

#: schema 预算估算：单个工具 schema 的经验 token 数（实测口径可替换）
TOKENS_PER_TOOL = 400


@dataclass(frozen=True)
class ToolDoc:
    """索引中的一条工具文档（检索用，不含完整 schema）。

    domain：维护归属（owner domain）；group：检索层级（域内分组）；
    aliases：别名（精确匹配通道，来源同技能：连字符切词 + 显式声明）；
    calls / success_rate：历史使用与成功率（取优/加权，未调用按中性处理）。
    """
    name: str
    domain: str = ""
    group: str = ""
    desc: str = ""
    aliases: Tuple[str, ...] = ()
    calls: int = 0
    success_rate: float = 0.0

    def corpus(self) -> str:
        return " ".join([self.name or "", self.group or "", self.desc or "",
                         " ".join(self.aliases or ())])


def _bm25_scores(q_tokens: Sequence[str],
                 docs: Dict[str, List[str]]) -> Dict[str, float]:
    """BM25 归一化打分，口径与 `skills_adapter.match_skills_bm25` 一致。

    返回 name -> [0,1]；分母 = query 全部 token 的 IDF 之和（未见词按最大 IDF
    惩罚计入分母）。实现刻意与技能侧保持同公式，改一处必须同步另一处。
    """
    if not q_tokens or not docs:
        return {}
    n_docs = len(docs)
    df: Dict[str, int] = {}
    for toks in docs.values():
        for t in set(toks):
            df[t] = df.get(t, 0) + 1
    idf = {t: math.log((n_docs - d + 0.5) / (d + 0.5) + 1.0)
           for t, d in df.items()}
    avg_len = sum(len(t) for t in docs.values()) / max(1, n_docs)
    q_idf_max = math.log(n_docs + 1.0)
    out: Dict[str, float] = {}
    for name, toks in docs.items():
        tf: Dict[str, int] = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        num, denom = 0.0, 0.0
        for t in q_tokens:
            t_idf = idf.get(t)
            if t_idf is None:
                denom += q_idf_max
                continue
            denom += t_idf
            f = tf.get(t, 0)
            if f <= 0:
                continue
            norm = 1 - _BM25_B + _BM25_B * (len(toks) / max(1e-6, avg_len))
            num += t_idf * (f * (_BM25_K1 + 1)) / (f + _BM25_K1 * norm)
        out[name] = (num / denom) if denom > 0 else 0.0
    return out


class ToolIndex:
    """工具检索索引。构建一次、查询多次；纯确定性。"""

    def __init__(self, docs: Iterable[ToolDoc],
                 resident: Sequence[str] = RESIDENT_DEFAULT,
                 group_threshold: int = GROUP_THRESHOLD):
        self._docs: Dict[str, ToolDoc] = {d.name: d for d in docs}
        self._resident: Tuple[str, ...] = tuple(resident)
        self._group_threshold = int(group_threshold)
        self._tokens: Dict[str, List[str]] = {
            n: _skill_tokens(d.corpus()) for n, d in self._docs.items()}
        # 域/组 → 成员名（保持插入序，便于断言与复现）
        self._by_domain: Dict[str, List[str]] = {}
        self._by_group: Dict[str, List[str]] = {}
        for n, d in self._docs.items():
            self._by_domain.setdefault(d.domain or "", []).append(n)
            self._by_group.setdefault(d.group or "", []).append(n)

    # ── 构建 ────────────────────────────────────────────────────────

    @classmethod
    def from_provider(cls, provider, resident: Sequence[str] = RESIDENT_DEFAULT,
                      group_threshold: int = GROUP_THRESHOLD) -> "ToolIndex":
        """从 ToolProvider 构建（K0 原型：desc 取函数 docstring 首行）。

        provider 接口：`get_functions() -> {name: func}`、`get_domain(name)`。
        """
        docs: List[ToolDoc] = []
        for name, fn in (provider.get_functions() or {}).items():
            desc = (getattr(fn, "__doc__", "") or "").strip().splitlines()
            docs.append(ToolDoc(
                name=name,
                domain=_safe_domain(provider, name),
                group=_safe_group(provider, name),
                desc=desc[0][:200] if desc else "",
            ))
        return cls(docs, resident=resident, group_threshold=group_threshold)

    # ── 查询 ────────────────────────────────────────────────────────

    def search(self, query: str, k: int = 12,
               domains: Optional[Sequence[str]] = None,
               domains_top: int = 2) -> List[str]:
        """返回应注入的工具名列表（常驻集在前，其余按相关度降序）。"""
        resident = [n for n in self._resident if n in self._docs]
        q_tokens = _skill_tokens(query or "")
        resident_set = set(resident)
        scored = self._score_all(q_tokens, query)

        picked: List[str] = list(resident)
        if q_tokens:
            if domains:
                doms = [d for d in domains if d in self._by_domain][:max(1, domains_top)]
            else:
                doms = self._rank_domains(scored, domains_top)
            cand: List[str] = []
            for dom in doms:
                cand.extend(self._domain_candidates(dom, scored))
            cand = _dedupe(cand)
            cand.sort(key=lambda n: scored.get(n, 0.0), reverse=True)
            picked.extend(n for n in cand if n not in resident_set)

        picked = _dedupe(picked)[:len(resident) + k]
        # fail-open：检索候选不足 → 全局 top-20，不因检索失败少给能力
        if q_tokens and len([n for n in picked if n not in resident_set]) < 3:
            global_top = sorted(self._docs, key=lambda n: scored.get(n, 0.0),
                                reverse=True)[:20]
            picked = _dedupe(picked + [n for n in global_top
                                       if n not in set(picked)])
        return picked[:len(resident) + k]

    def _score_all(self, q_tokens: Sequence[str],
                   q_raw: str = "") -> Dict[str, float]:
        """全量 BM25 + 别名/精确通道 + 成功率加权。"""
        if not q_tokens:
            return {n: 0.0 for n in self._docs}
        bm = _bm25_scores(q_tokens, self._tokens)
        q_lower = (q_raw or "").strip().lower()
        out: Dict[str, float] = {}
        for n, d in self._docs.items():
            score = bm.get(n, 0.0)
            exact = (n.lower() == q_lower
                     or any((a or "").lower() == q_lower for a in d.aliases))
            if exact:
                score = 1.0
            # 成功率加权：未调用（calls=0）保持中性 1.0，避免冷启动惩罚
            if d.calls > 0:
                score *= 0.8 + 0.4 * max(0.0, min(1.0, d.success_rate))
            out[n] = score
        return out

    def _rank_domains(self, scored: Dict[str, float], top_n: int) -> List[str]:
        """域先验：每域取域内最高分，降序取 top_n（并集，非单选）。"""
        best: List[Tuple[str, float]] = []
        for dom, members in self._by_domain.items():
            best.append((dom, max((scored.get(n, 0.0) for n in members), default=0.0)))
        best.sort(key=lambda x: x[1], reverse=True)
        return [d for d, s in best[:max(1, top_n)] if s > 0]

    def _domain_candidates(self, dom: str, scored: Dict[str, float]) -> List[str]:
        """域内候选：工具数超阈值时先按 group 粗筛 top-2 组。"""
        members = self._by_domain.get(dom) or []
        if len(members) <= self._group_threshold:
            return members
        groups: Dict[str, List[str]] = {}
        for n in members:
            groups.setdefault(self._docs[n].group or "", []).append(n)
        ranked = sorted(
            groups.values(),
            key=lambda ms: max((scored.get(n, 0.0) for n in ms), default=0.0),
            reverse=True)
        out: List[str] = []
        for ms in ranked[:2]:
            out.extend(ms)
        return out

    # ── 预算 ────────────────────────────────────────────────────────

    @staticmethod
    def estimate_tokens(picked: Sequence[str],
                        per_tool: int = TOKENS_PER_TOOL) -> int:
        """schema 注入预算估算（k≈12 → 约 5k token，总纲 §三.B）。"""
        return len(picked) * int(per_tool)

    def stats(self) -> Dict[str, int]:
        return {"tools": len(self._docs), "domains": len(self._by_domain),
                "groups": len(self._by_group), "resident": len(self._resident)}


def _dedupe(items: Iterable[str]) -> List[str]:
    seen, out = set(), []
    for it in items:
        if it not in seen:
            seen.add(it)
            out.append(it)
    return out


def _safe_domain(provider, name: str) -> str:
    try:
        return str(provider.get_domain(name) or "")
    except Exception:
        return ""


def _safe_group(provider, name: str) -> str:
    """group 取工具名首段（`kline_daily` → `kline`）；provider 无此概念时降级。"""
    try:
        g = provider.get_group(name)          # type: ignore[attr-defined]
        if g:
            return str(g)
    except Exception:
        pass
    return (name or "").split("_")[0]