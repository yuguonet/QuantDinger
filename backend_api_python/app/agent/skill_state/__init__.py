# -*- coding: utf-8 -*-
"""skill_state —— 技能治理状态（中性层，plan / chain 共用；2026-12-19 P3 边界收口）。

为什么从 `chain/` 搬出来：这两个模块被 **plan（候选索引/反馈排序）** 与
**chain（酿造/评估/盘后）** 共同消费。原住 chain 时，plan 必须反向 import
chain（隐藏反向依赖，P2-3/P3）；下沉到本包后两边都只向下依赖，互不引用。

内容职责（无编排/决策逻辑）：
  · `skill_registry` —— 稳定身份 / 生命周期 / 验证门禁 / 事务性发布；
  · `skill_events`   —— 技能选择事件链 + 版本级效果反馈（`weight_of` 唯一读口）。

指令示例：
    python -m app.agent.skill_state.skill_events --aggregate
"""