# -*- coding: utf-8 -*-
"""routing —— 词面域路由（agent 级中性基础设施，plan / chain / service 共用）。

【为什么在这】`classify_domain` / `_hit_scores` 是"卡片 domain_keywords ∪ 框架路由词"
的纯词面判定，不属于 chain 的编排/决策。原住 `chain/claims.py`，导致 plan（共现
权重的离线域面）反向 import chain（P2-3/P3 边界问题）。下沉到 agent 根后，plan 与
chain 都只向下依赖。

【为什么不放 domain_profiles/】该目录是**卡片目录**：`domain_profiles/__init__`
会把目录下每个 `.py` 当卡片装配（coverage_gap 显性）。本模块是框架路由基础设施，
不是域卡片（设计坑 2：跨域路由词留框架作路由基础设施，不进单卡）。

【口径（2026-12-19 随迁移原样保留，未改判定语义）】
  · 路由词表 `_ROUTING_KEYWORDS` 只留**无卡片域**的路由行（code/data 以
    enabled=False 预留）；各域内容词住卡片 `domain_keywords`。
  · 词面计分唯一事实源 = 各卡 `domain_keywords` ∪ 本表。
  · 同分裁决：**有卡片的域 > 仅路由词的域**（同级按登记序）——旧口径
    「finance 与 data 同分时 finance 优先」由此自然导出，框架不写域名判断。

调用面：
  · chain/claims（薄再导出，历史调用方零改动）
  · plan 层（预选退役后已瘦身；路由判定仍是唯一词面域源）
"""
from __future__ import annotations

from typing import Dict, List, Tuple

from .domain_profiles import load_profile, registered_domains

# 域判定路由词（设计坑 2：跨域路由词留框架作路由基础设施，不进单卡）。
# 本表只留无卡片域的路由行（code/data 以 enabled=False 预留，翻开关时补卡片即可）。
# CONSTRAINT-EXCEPTION: C2 —— 词面路由基础设施；code/data 暂无卡片以 enabled=False
# 预留，待补 data 卡片后迁 domain_keywords（原登记附录已归档，待迁入 app/agent/约束.md）。
_ROUTING_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "code": ("写代码", "写个", "函数", "脚本", "跑马灯", "报错", "bug", "实现一下",
             "python", "javascript", "vue", "组件", "接口", "重构"),
    "data": ("查一下", "查询", "是多少", "多少钱", "获取数据", "最新价", "现在多少",
             "帮我看看", "显示"),
}

# classify_domain 的"无域"哨兵：**不是领域名**，是分类器"判不出归属"的约定值。
# 消费方（如 qd_grounding 的审查门）靠它区分"未声明域"与"无域"，
# 不自行复制这个字面量。
NO_DOMAIN = "general"


def _hit_scores(text: str) -> Dict[str, int]:
    """词面计分（路由唯一事实源）：各卡 domain_keywords + 框架路由词（坑 2）。

    计分口径逐字保留旧 `_DOMAIN_KEYWORDS` 实现：每域命中**去重词数**；
    域顺序 = 卡片序（文件名升序）→ 路由词典序，兼容旧 tie-break。
    """
    t = text or ""
    # 卡片词表 ∪ 路由词（并集去重后计分）：旧实现第二段直接覆写同名域的分，
    # 注释承诺的并集并未发生——code/data 补卡片后归属会静默偏向路由词一侧
    # （P2-8，2026-12-20）。
    words: Dict[str, set] = {}
    for dom in registered_domains():
        # H8 修复 2026-12-26：不再吞 ProfileCoverageError——已装配域名读不到卡片属
        # 注册表损坏（fail-loud）；静默跳过会让词面路由塌缩而无人知情。
        kws = load_profile(dom).domain_keywords
        if kws:
            words.setdefault(dom, set()).update(kws)
    for dom, kws in _ROUTING_KEYWORDS.items():
        words.setdefault(dom, set()).update(kws)
    return {dom: sum(1 for k in kws if k in t) for dom, kws in words.items()}


def hit_domains(text: str) -> List[str]:
    """词面命中域集合（分数降序，同分按登记序）；只含命中数 > 0 的域。"""
    scores = _hit_scores(text)
    return [d for d, s in sorted(scores.items(), key=lambda kv: -kv[1]) if s > 0]


def classify_domain(query: str, answer: str = "") -> str:
    """粗粒度域判定（整篇视图）：finance / code / data / general。

    ★ 只分领域，不分类别（P1）——大盘与个股的差异在 `subject`，不在这里。
    ★ 域拔插化：词面计分事实源 = 各卡 `domain_keywords` ∪ `_ROUTING_KEYWORDS`
      （坑 2）；本函数是**整篇视图**（决策头/qd_service 路由提示用），抽取链路的
      权威归属是 claims 的 per-claim 判定（不留双路由事实源）。
    ★ 同分裁决（2026-12-19 A6 去字面量）：**有卡片的域 > 仅路由词的域**（域内容
      优先于框架路由词），同级保持登记序。旧口径「finance 与 data 同分时 finance
      优先」由这条通用规则自然导出（data 无卡片），框架不再写域名判断。
    """
    text = f"{query or ''}\n{answer or ''}"
    if not text.strip():
        return NO_DOMAIN
    scores = _hit_scores(text)
    carded = set(registered_domains())
    best_dom, best_score = NO_DOMAIN, 0
    for dom, sc in scores.items():
        if sc > best_score:
            best_dom, best_score = dom, sc
        elif sc == best_score and sc > 0 and dom in carded and best_dom not in carded:
            best_dom = dom
    return best_dom if best_score > 0 else NO_DOMAIN