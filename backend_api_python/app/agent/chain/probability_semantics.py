# -*- coding: utf-8 -*-
"""概率语义统一表 —— 四类概率的单一事实源（2027-01-01 补全）。

【为什么需要这个表】项目里并存四类概率，语义截然不同，但模型容易混用（把尾部概率
当上涨概率、把 LLM 把握度当标定概率、条件概率裸用不带条件）。此前 kind 字符串
字面量散落在 claims.py / 工具产出 / prediction 卡三处，必然漂移（历史教训：
magnitude 判据曾三处并存）。本文件是唯一事实源：
  · 产出方写 `probability_kind` 必须从这里取常量值；
  · 消费方判 Brier / 溯源 / 对账必须从这里查语义（`enters_brier()` 等）；
  · 新增概率类型只能在这里登记，不得在别处另起字符串。

【四类概率】
  TAIL_EVENT          尾部事件概率：P(某极端事件发生)，如次日大涨/涨停
  CALIBRATED          方向/标定概率：P(T+N 上涨)，冻结基线标定分
  HEURISTIC_CONFIDENCE LLM 研判把握度：模型主观给出的「把握 N%」
  CONDITIONAL         条件概率：给定某条件下的历史胜率 / lift

【不可混用规则（硬约束，消费方据此校验）】见 NON_MIXING_RULES。
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List


class ProbabilityKind(str, Enum):
    """概率类型枚举（str 子类，可直接当字符串比较 / JSON 序列化）。

    取值即事实标准的 kind 字符串，改动取值 = 破坏契约，禁止。
    """
    TAIL_EVENT = "tail_event"
    CALIBRATED = "calibrated"
    HEURISTIC_CONFIDENCE = "heuristic_confidence"
    CONDITIONAL = "conditional"


# 语义注册表：kind → 元数据（单一事实源）。新增类型必须在此登记。
SEMANTICS: Dict[str, Dict[str, Any]] = {
    ProbabilityKind.TAIL_EVENT.value: {
        "name": "尾部事件概率",
        "meaning": "P(某极端事件发生)，如次日涨幅>阈值或达涨停板",
        "enters_brier": False,          # 暂无评估回路（2027-01-01 核查：无 claim 挂载/Brier/胜负判定）
        "source_traceable": True,        # 来自工具观测，可溯源
        "is_tool_prob": True,
        "must_carry_condition": False,
    },
    ProbabilityKind.CALIBRATED.value: {
        "name": "方向/标定概率",
        "meaning": "P(T+N 上涨)，冻结基线标定分",
        "enters_brier": True,           # 唯一进 Brier 的源
        "source_traceable": True,
        "is_tool_prob": True,
        "must_carry_condition": False,
    },
    ProbabilityKind.HEURISTIC_CONFIDENCE.value: {
        "name": "LLM 研判把握度",
        "meaning": "模型主观给出的「把握 N%」",
        "enters_brier": False,
        "source_traceable": False,       # 模型口算，不可溯源
        "is_tool_prob": False,
        "must_carry_condition": False,
    },
    ProbabilityKind.CONDITIONAL.value: {
        "name": "条件概率",
        "meaning": "给定某条件下的历史胜率 / lift",
        "enters_brier": False,
        "source_traceable": True,
        "is_tool_prob": True,
        "must_carry_condition": True,    # 引用时必须说明「在 X 条件下」
    },
}


# 不可混用规则（消费方校验引用合法性的依据）
NON_MIXING_RULES: List[str] = [
    "工具概率 > LLM 研判：同段落同时出现时以工具概率为准，LLM 把握度仅作参考",
    "尾部概率 ≠ 上涨概率：tail_event 不可当成 direction 用",
    "条件概率必须带条件：CONDITIONAL 引用必须说明「在 X 条件下」，不得裸用数值",
    "仅 CALIBRATED 进 Brier：tail_event 暂无评估回路（不进方向 Brier、也不参与胜负判定），heuristic_confidence 不计分",
]


def is_valid_kind(kind: Any) -> bool:
    """kind 是否为已登记的合法概率类型。"""
    return str(kind) in SEMANTICS


def enters_brier(kind: Any) -> bool:
    """该概率类型是否计入方向 Brier 评分（只有 CALIBRATED 返回 True）。"""
    return bool(SEMANTICS.get(str(kind), {}).get("enters_brier"))


def source_traceable(kind: Any) -> bool:
    """该概率是否来自工具观测（可溯源）；LLM 研判返回 False。"""
    return bool(SEMANTICS.get(str(kind), {}).get("source_traceable"))


def must_carry_condition(kind: Any) -> bool:
    """该概率引用时是否必须附带条件（CONDITIONAL 返回 True）。"""
    return bool(SEMANTICS.get(str(kind), {}).get("must_carry_condition"))


def all_kinds() -> List[str]:
    """返回所有已登记的 kind 字符串。"""
    return list(SEMANTICS.keys())
