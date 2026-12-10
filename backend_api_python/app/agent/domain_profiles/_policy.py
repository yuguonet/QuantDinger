# -*- coding: utf-8 -*-
"""_policy — 域运维开关（enabled）的框架级住所（2026-12-09 域拔插化，设计坑 1）。

【为什么在 domain_profiles 而不是 chain】开关本体随步骤 1 从 `chain/claims.py`
迁来——否则注册表判 enabled 须反向 import chain，恰是 §3.1 要消灭的层次倒挂。
**开关不进卡片**：enabled 是运维行为（运维想停一个域不该改代码），不是领域内容。

【主从关系（现网事实，保持不变）】
  库表 `qd_domain_resolvers` 有行时 **库的 enabled 说了算**（配置驱动）；
  表未建 / DB 不通 / 空表 → 回落本文件的内置兜底 `DOMAIN_POLICY`（fail-open）。
  库里没有的域沿用内置默认（新增域只改库，不改代码）。
  与 `chain/account_store.load_domain_policy` **同源**（后者是唯一读库口）。

【消费方】闸门/抽取节点（claims）判 domain_enabled；resolvers/bridge 每 resolve
实时判选用（翻开关立即生效，无需重启——§5.1 生命周期）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

__all__ = ["DOMAIN_POLICY", "load_domain_policy", "is_domain_enabled",
           "enabled_domains"]

# 域策略：与 qd_domain_resolvers 表同源的**内置默认值**（兜底，逐字段照搬自
# 原 chain/claims.py——拆的是消费归属，不是把 dict 拆散；judge_enabled 等字段
# 必须齐全，否则 DB 不通时兜底缺字段 = 行为变化）。
#  只启用 finance；code/general/data 以 enabled=False 预留（翻开关）。
DOMAIN_POLICY: Dict[str, Dict[str, Any]] = {
    "finance": {"enabled": True, "horizon_default": "T+3", "judge_enabled": True},
    "code":    {"enabled": False, "horizon_default": "n/a", "judge_enabled": False},
    "general": {"enabled": False, "horizon_default": "n/a", "judge_enabled": True},
    "data":    {"enabled": False, "horizon_default": "n/a", "judge_enabled": False},
}


def load_domain_policy() -> Dict[str, Dict[str, Any]]:
    """域策略（库优先、内置兜底）——委托 `chain/account_store` 唯一读库口。

    懒 import（执行期调用）避免 domain_profiles ↔ chain 的导入环。
    任何失败回落内置兜底（fail-open，行为与配置一致）。
    """
    try:
        from ..chain.account_store import load_domain_policy as _load
        return _load()
    except Exception:
        return dict(DOMAIN_POLICY)


def is_domain_enabled(domain: str,
                      policy: Optional[Dict[str, Dict[str, Any]]] = None) -> bool:
    """该域是否允许进入追责/抽取（配置驱动；库里关掉的域不被内置默认值翻回来）。

    Args:
        domain: 域名。
        policy: 显式策略覆盖（调用方已持有策略快照时传入，避免重复读库）。
    """
    pol = policy if policy is not None else load_domain_policy()
    cfg = pol.get(domain) or {}
    return bool(cfg.get("enabled", False))


def enabled_domains(policy: Optional[Dict[str, Dict[str, Any]]] = None) -> frozenset:
    """当前启用的域集合（库优先、内置兜底，与 account_store.load_domain_policy 同源）。"""
    pol = policy if policy is not None else load_domain_policy()
    return frozenset(d for d, c in pol.items() if (c or {}).get("enabled"))
