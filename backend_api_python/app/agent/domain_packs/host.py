# -*- coding: utf-8 -*-
"""domain_packs/host.py —— pack 的**出站端口**（框架能力的稳定面）。

【为什么有它】pack 是 PLUGIN：只许依赖宿主公开基础设施，不许反向 import 消费层
（chain/plan/capabilities/qd_*），也不许掏框架 `_` 私有模块。但域块确实需要少量
框架能力（标定概率、按注册表执行函数工具）。本模块把这些能力收在一处，作为 pack
**唯一允许**的出站面：耦合被隔离在端口层，pack 侧保持可拔插。

【方向（与 wiring 对称）】
  · `wiring.py`：框架 → pack（按域名找 adapter / 注入块）
  · `host.py` ：pack → 框架（按能力取函数；不认域名，只给稳定函数名）

【为什么端口层可以 import 框架内部】装配/端口层是唯一允许"知道框架实现"的位置
（同 `wiring.py` 引 `utils.env_helpers._warn_once` 的既有先例）；插件不得直接抄近路，
否则插件与框架实现焊死，换域/搬目录即断。

【失败语义】保持调用方原语义，端口层不新增兜底：
  · `probability_base` 抛错由调用方 fail-open（原 `p_base_of` 调用即包在 try 里）；
  · `probability_caliber` 取不到时返回调用方给的 `default`（原 try/except 落点）；
  · `run_registered_tool` 未注册返回 `{}`（调用方按空结果处理）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional


def probability_base(code: str, horizon: int = 1) -> Optional[float]:
    """冻结基线 P(T+N 涨)（端口别名：`chain.c3p.p_base_of`）。"""
    from ..chain.c3p import p_base_of
    return p_base_of(code, horizon=horizon)


def probability_caliber(default: str = "") -> str:
    """概率口径标签（端口别名：`chain.prediction_contract.CALIBRATED`）。

    取不到时返回调用方给的 `default`——域文案留在 pack，端口层不带领域措辞。
    """
    try:
        from ..chain.prediction_contract import CALIBRATED
        return CALIBRATED
    except Exception:
        return default


def run_registered_tool(name: str, params: Dict[str, Any],
                        domain: str = "") -> Dict[str, Any]:
    """按工具注册表执行一个函数工具，返回适配后的 dict（含 output/success）。

    与 Agent/技能同管线：`ToolProvider.get` + `FnToolAdapter.execute`（观测/裁切
    行为一致）。工具未注册返回 `{}`，调用方按空结果处理。
    """
    from ..tools import ToolProvider
    from ..tools._fn_adapter import FnToolAdapter

    provider = ToolProvider.get_or_build()
    tool = provider.get(name)
    if tool is None:
        return {}
    return FnToolAdapter(tool, domain=domain or provider.get_domain(name)).execute(params or {})


__all__ = ["probability_base", "probability_caliber", "run_registered_tool"]