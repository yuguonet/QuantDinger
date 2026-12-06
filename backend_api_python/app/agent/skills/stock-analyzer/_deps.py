# -*- coding: utf-8 -*-
"""stock-analyzer/_deps.py —— 依赖桥：取证/指标实现转给 `_deep` 层。

【2026-12-04 解耦】原桥指向 market-screener 的 _helpers/_facts/common 三模块
（该技能已移除），现改为指向**本技能目录内的本地副本**（取自 market-screener
v4.3 备份，拷入本目录消除跨技能依赖）。_deep.py 一行不用改——所有转出名
字与签名保持一致。

【边界】本模块只做名字转出，不含任何逻辑：
  · `_H` = 证据加工层（本地 _helpers 副本）
  · `_F` = 客观取数层（本地 _facts 副本）
  · `_C` = 公共口径（本地 common 副本）
"""

from . import _helpers as _H
from . import _facts as _F
from . import common as _C

SkillResult = _C.SkillResult
fetch_kline = _C.fetch_kline

select_strategy = _H.select_strategy
resolve_names = _H.resolve_names
build_report = _H.build_report
tech_summary = _H.tech_summary
cross_verdict = _H.cross_verdict
flow_summary = _H.flow_summary
seal_summary = _H.seal_summary
pump_dump_risk = _H.pump_dump_risk
zt_index = _H.zt_index
attach_prediction = _H.attach_prediction
same_time_batch = _H.same_time_batch
intraday_shape_batch = _H.intraday_shape_batch
fetch_rt_map = _H.fetch_rt_map
apply_rt_overlay = _H.apply_rt_overlay
_now_hhmm = _H._now_hhmm
_FETCH_TIMEOUT_S = _H._FETCH_TIMEOUT_S

_detect_patterns = _F.detect_patterns
_market_state = _F.market_state
_multitimeframe = _F.multitimeframe
intraday_bars = _F.intraday_bars

__all__ = [
    "SkillResult", "fetch_kline", "select_strategy", "resolve_names", "build_report",
    "tech_summary", "cross_verdict", "flow_summary", "seal_summary", "pump_dump_risk",
    "zt_index", "attach_prediction", "same_time_batch", "intraday_shape_batch",
    "fetch_rt_map", "apply_rt_overlay", "_now_hhmm", "_FETCH_TIMEOUT_S",
    "_detect_patterns", "_market_state", "_multitimeframe", "intraday_bars",
]
