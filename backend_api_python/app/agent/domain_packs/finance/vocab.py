# -*- coding: utf-8 -*-
"""finance 域词汇声明（pack 层，方案 P2-3 落地，2026-12-15）。

词表面（方向词/实体词）在 domain_profiles/finance（已拔插）——本文件是 pack 的
词汇声明面：域专属"通用让位名"（能力层判定 `shadows_domain_tool` 时哪些名字是
**域业务名**而非通用名，属于该域而保留语义）。

现状（行为冻结，渐进基建）：
  · `finance_generic_names`：金融域让位判定里的**域业务名**——lhb（龙虎榜）
    是 finance 业务代码不是通用名；域词表随 pack 声明，框架 `_GENERIC_NAMES`
    从 pack 拼（无 pack 时回退现状 frozenset，行为冻结）。

pack 化彻底后：框架通用名词表 zero 领域词（全部由 pack 声明），换域 = pack 切换。
"""
from __future__ import annotations

from typing import FrozenSet

# finance 域的让位判定 casualties：名字虽是业务代码（龙虎榜 lhb），但能力层判定
# "generic"时它仍让位（现状行为，冻结）——数据迁 pack，判定行为不变。
finance_generic_names: FrozenSet[str] = frozenset({"lhb"})
